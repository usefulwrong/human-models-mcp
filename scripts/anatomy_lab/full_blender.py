"""Compose the verified saved replay and the editable upright source atlas."""

import json
import sys
from time import perf_counter

import bpy
from mathutils import Vector

from moving.blender import build, camera, digest
from static_blender import ATTRIBUTION, import_parts, material


def build_full(folder, motion, basis, plan_path, pack_dir):
    start = perf_counter()
    if plan_path.stat().st_size > 8 << 20 or plan_path.is_symlink():
        raise ValueError("invalid full Blender recipe file")
    plan = json.loads(plan_path.read_bytes())
    if (plan["schema_version"] != "hmm.anatomy.full-blender-recipe/1"
            or plan["motion_sha256"] != digest(folder / "motion.json")
            or plan["atlas_sha256"] != motion["catalog_sha256"]
            or plan["trajectory_sha256"] != motion["trajectory_sha256"]
            or plan["acceptance"] != motion["acceptance"] or plan["run_id"] != motion["run_id"]):
        raise ValueError("full Blender recipe belongs to a different saved state source")
    build(folder, motion, basis, save=False)
    scene = bpy.context.scene
    scene.name = "BodyParts3D 4.3 · Saved replay and reference"
    reference = bpy.data.collections.new("Static BodyParts3D reference")
    reference["reference_offset_glb_m"] = [-.55, 0, 0]
    reference["source_mesh_inventory_sha256"] = plan["source_mesh_inventory_sha256"]
    scene.collection.children.link(reference)
    for fj, obj in import_parts(plan, pack_dir, reference, offset=-.55).items():
        obj.data.materials[0] = material(plan["visible"][fj])
    for collection in reference.children:
        shown = collection["display_layer"] in {"bone", "organ"}
        collection.hide_render = not shown
        bpy.context.view_layer.layer_collection.children[reference.name].children[collection.name].hide_viewport = not shown
    studio = bpy.data.collections["STUDIO"]
    light = bpy.data.lights.new("Atlas softbox", "AREA")
    light.energy, light.size = 110, 1.6
    light_obj = bpy.data.objects.new(light.name, light)
    light_obj.location = (-1, -1.4, 2.1)
    light_obj.rotation_euler = (Vector((-.55, 0, .95)) - light_obj.location).to_track_quat("-Z", "Y").to_euler()
    studio.objects.link(light_obj)
    camera(scene, studio, "Both · same metric scale", {"fov": 40, "position": [.52, 1, 4.3],
                                                       "target": [.52, .78, 0]}, basis)
    camera(scene, studio, "Static reference", {"fov": 40, "position": [-.55, 1.07, 2.98],
                                              "target": [-.55, .85, 0]}, basis)
    reference.hide_render = True
    bpy.context.view_layer.layer_collection.children[reference.name].hide_viewport = True
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type == "VIEW_3D":
                area.spaces.active.region_3d.view_perspective = "CAMERA"
                area.spaces.active.shading.color_type = "OBJECT"
    scene["source_coverage_sha256"] = plan["source_coverage_sha256"]
    scene["source_mesh_inventory_sha256"] = plan["source_mesh_inventory_sha256"]
    scene["source_atlas_sha256"] = plan["atlas_sha256"]
    bpy.data.texts.new("Static atlas citation and display placement").write(
        ATTRIBUTION + "\n\nThe upright source atlas retains the packed atlas orientation and metric scale. "
        "A display-only translation of -0.55 m along glTF x separates the reference from the saved-state scene. "
        "Motion-scene poses retain the saved-state world coordinates.\n"
        "The anatomical binding and native skinned motion are illustrative; human validation is NOT_VALIDATED.\n")
    target = folder / "render/full-atlas.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(target), compress=True)
    result = {"schema_version": "hmm.anatomy.full-blender/1", "sha256": digest(target),
              "bytes": target.stat().st_size, "blender_version": bpy.app.version_string,
              "motion_sha256": scene["motion_sha256"], "source_coverage_sha256": scene["source_coverage_sha256"],
              "atlas_sha256": plan["atlas_sha256"], "trajectory_sha256": plan["trajectory_sha256"],
              "saved_states": len(motion["frames"]), "static_fj": len(plan["parts"]),
              "acceptance": motion["acceptance"], "build_seconds": perf_counter() - start}
    if sys.platform == "linux":
        import resource

        result["process_peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    target.with_suffix(".json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
