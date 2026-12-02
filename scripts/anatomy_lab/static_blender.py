"""Build the editable static reference atlas from the Registry's verified display packs."""

from hashlib import file_digest, sha256
import json
from math import radians
from pathlib import Path
import re
import sys

import bpy
from mathutils import Vector
import numpy as np


sys.path.insert(0, str(Path(__file__).resolve().parent))
from moving.glb import array, BASIS, unpack  # noqa: E402


ATTRIBUTION = ("BodyParts3D, © The Database Center for Life Science (DBCLS). "
               "CC BY-SA 2.1 Japan, https://creativecommons.org/licenses/by-sa/2.1/jp/. "
               "Derived display transform, normals and materials. Static reference adult male atlas.")


def configure_camera(scene, view):
    if scene.camera is None:
        data = bpy.data.cameras.new("Atlas camera")
        scene.camera = obj = bpy.data.objects.new("Atlas camera", data)
        bpy.data.collections["Studio"].objects.link(obj)
    obj, data = scene.camera, scene.camera.data
    data.lens_unit = "FOV"
    data.sensor_fit = "VERTICAL"
    data.angle = radians(view["fov_degrees"])
    obj.location = BASIS.T @ np.asarray(view["position"])
    target = Vector(BASIS.T @ np.asarray(view["target"]))
    delta = target - obj.location
    obj.rotation_euler = delta.to_track_quat("-Z", "Y").to_euler()
    data.clip_start = max(.001, delta.length * .02)
    data.clip_end = delta.length * 20 + 10
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type == "VIEW_3D":
                area.spaces.active.region_3d.view_perspective = "CAMERA"
                area.spaces.active.shading.color_type = "OBJECT"


def material(opacity):
    name = f"Atlas · opacity {opacity:g}"
    if name in bpy.data.materials:
        return bpy.data.materials[name]
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    tree = mat.node_tree
    shader = tree.nodes.get("Principled BSDF")
    shader.inputs["Roughness"].default_value = .66
    tree.links.new(tree.nodes.new("ShaderNodeObjectInfo").outputs["Color"], shader.inputs["Base Color"])
    if opacity < 1:
        transparent = tree.nodes.new("ShaderNodeBsdfTransparent")
        mix = tree.nodes.new("ShaderNodeMixShader")
        mix.inputs[0].default_value = opacity
        tree.links.new(transparent.outputs[0], mix.inputs[1])
        tree.links.new(shader.outputs[0], mix.inputs[2])
        tree.links.new(mix.outputs[0], tree.nodes.get("Material Output").inputs["Surface"])
    return mat


def apply_view(scene, plan):
    visible = plan["visible"]
    bpy.ops.object.select_all(action="DESELECT")
    bpy.context.view_layer.objects.active = None
    for obj in scene.objects:
        fj = obj.get("fj_id")
        if not fj:
            continue
        shown = fj in visible
        obj.hide_render = not shown
        obj.hide_set(not shown)
        obj.data.materials[0] = material(visible.get(fj, 1))
        if shown and fj == plan["inspected_fj"]:
            obj.select_set(True)
            bpy.context.view_layer.objects.active = obj
    configure_camera(scene, plan["camera"])


def import_parts(plan, pack_dir, parent, *, offset=0):
    layers = {}
    for name in sorted({part["layer"] for part in plan["parts"].values()}):
        layer = bpy.data.collections.new(name.title())
        layer["display_layer"] = name
        parent.children.link(layer)
        layers[name] = layer
    loaded, regions = {}, {}
    for name, pin in plan["packs"].items():
        if not re.fullmatch(r"pack-[0-9]{2,4}(?:-[0-9]{2,4})?\.glb", name):
            raise ValueError(f"Invalid atlas pack name: {name}")
        path = pack_dir / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size != pin["bytes"]:
            raise ValueError(f"Display pack unavailable: {name}")
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != pin["sha256"]:
            raise ValueError(f"Display pack hash differs: {name}")
        doc, binary = unpack(raw)
        for node in doc["nodes"]:
            fj = node["name"]
            part = plan["parts"][fj]
            if fj in loaded or part["pack"] != name or set(node) != {"name", "mesh"}:
                raise ValueError(f"Unexpected atlas node: {fj}")
            primitive, = doc["meshes"][node["mesh"]]["primitives"]
            pos = array(doc, binary, primitive["attributes"]["POSITION"])
            points = pos[:, [0, 2, 1]].copy()
            points[:, 1] *= -1
            faces = array(doc, binary, primitive["indices"]).astype(np.int32).reshape(-1, 3)
            if len(faces) != part["triangles"] or not np.isfinite(points).all() or faces.min() < 0 or faces.max() >= len(points):
                raise ValueError(f"Invalid display triangles: {fj}")
            mesh = bpy.data.meshes.new(fj)
            mesh.from_pydata(points, [], faces, shade_flat=False)
            mesh.materials.append(material(1))
            obj = bpy.data.objects.new(f"Reference {fj}" if offset else fj, mesh)
            layer = layers[part["layer"]]
            if region := part.get("region"):
                key = part["layer"], region
                if key not in regions:
                    regions[key] = bpy.data.collections.new(f"{part['layer'].title()} · {region}")
                    layer.children.link(regions[key])
                layer = regions[key]
            layer.objects.link(obj)
            obj.location.x = offset
            loaded[fj] = obj
            color = [c / 12.92 if c < .04045 else ((c + .055) / 1.055) ** 2.4 for c in part["color"]]
            obj.color = (*color, 1)
            obj["fj_id"] = fj
            obj["source_version"] = "4.3"
            for key in ("sha256", "source_fma", "source_bp", "patient_side", "identity_status"):
                if part[key] is not None:
                    obj[key] = part[key]
            for key in ("region", "motion_mode", "motion_reason"):
                if part.get(key) is not None:
                    obj[key] = part[key]
            if offset:
                obj["display_role"] = "STATIC_REFERENCE"
    if loaded.keys() != plan["parts"].keys():
        raise ValueError("Blender and display FJ inventories differ")
    return loaded


def build(plan, pack_dir):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.name = "BodyParts3D 4.3 · Static reference"
    scene.unit_settings.system = "METRIC"
    scene.unit_settings.length_unit = "METERS"
    studio = bpy.data.collections.new("Studio")
    scene.collection.children.link(studio)
    scene.world = bpy.data.worlds.new("Atlas studio")
    scene.world.use_nodes = True
    bg = scene.world.node_tree.nodes["Background"]
    bg.inputs[0].default_value = (.19, .23, .29, 1)
    bg.inputs[1].default_value = .6
    for name, location, power, size in [
        ("Anterior key", (-.65, -1.5, 2.3), 105, 1.6),
        ("Posterior key", (.65, 1.4, 1.85), 90, 1.8),
        ("Fill", (1.4, -.8, 1.1), 50, 1.25),
    ]:
        lamp = bpy.data.lights.new(name, "AREA")
        lamp.energy, lamp.size = power, size
        obj = bpy.data.objects.new(name, lamp)
        studio.objects.link(obj)
        obj.location = location
        obj.rotation_euler = (Vector((0, 0, .95)) - obj.location).to_track_quat("-Z", "Y").to_euler()
    import_parts(plan, pack_dir, scene.collection)
    for name in ("scene_sha256", "atlas_sha256", "source_mesh_inventory_sha256", "asset_manifest_sha256",
                 "display_metadata_sha256", "scientific_status", "human_experimental_validation"):
        scene[name] = plan[name]
    text = bpy.data.texts.new("Evidence and attribution")
    text.write(ATTRIBUTION + "\n\n" + json.dumps(
        {key: value for key, value in plan.items() if key not in {"parts", "packs", "visible"}},
        ensure_ascii=False, indent=2))
    scene.render.engine = "CYCLES"
    scene.cycles.samples = 12
    scene.cycles.use_denoising = True
    scene.cycles.transparent_max_bounces = 16
    scene.render.resolution_x, scene.render.resolution_y = 720, 760
    scene.render.resolution_percentage = 100
    scene.view_settings.view_transform = "AgX"
    bpy.context.view_layer.update()
    apply_view(scene, plan)
    return scene


def main():
    recipe_path, pack_dir = map(Path, sys.argv[sys.argv.index("--") + 1:])
    plan = json.loads(recipe_path.read_bytes())
    if plan["schema_version"] != "hmm.anatomy.blender-recipe/1":
        raise ValueError("unknown static Blender recipe")
    build(plan, pack_dir)
    bpy.context.preferences.filepaths.save_version = 0
    path = recipe_path.with_name("atlas.blend")
    bpy.ops.wm.save_as_mainfile(filepath=str(path), compress=True)
    with path.open("rb") as stream:
        sha = file_digest(stream, "sha256").hexdigest()
    evidence = {"format": "hmm.anatomy.blender/1", "sha256": sha, "bytes": path.stat().st_size,
                "scene_sha256": plan["scene_sha256"], "mesh_count": len(plan["parts"]),
                "visible_mesh_count": len(plan["visible"]), "visible_fj_sha256": sha256(
                    json.dumps(sorted(plan["visible"]), separators=(",", ":")).encode()).hexdigest(),
                "coverage": plan["coverage"], "undisplayed_count": len(plan["uncatalogued_display"]),
                "blender_version": bpy.app.version_string, "source_revision": plan["source_revision"],
                "scientific_status": plan["scientific_status"], "human_experimental_validation": "NOT_VALIDATED"}
    recipe_path.with_name("receipt.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
