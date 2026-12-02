"""Render a verified Anatomy Lab scene or reference atlas with Cycles."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import resource
import sys
from time import perf_counter

import bpy
from mathutils import Matrix, Vector
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "scripts/anatomy_lab/moving")]
from blender import binding_receipt, camera, digest, organ_receipts  # noqa: E402
from cranial_screen import source_mesh  # noqa: E402
from visceral_blender import pin_device, render  # noqa: E402


def select_layer(collections, visible):
    for name, collection in collections.items():
        collection.hide_render = name not in visible
        layer = bpy.context.view_layer.layer_collection.children.get(collection.name)
        if layer is not None:
            layer.hide_viewport = collection.hide_render


def material(name, color, alpha=1):
    mat = bpy.data.materials.new(name)
    mat.diffuse_color = (*color, alpha)
    mat.use_nodes = True
    shader = mat.node_tree.nodes.get("Principled BSDF")
    shader.inputs["Base Color"].default_value = (*color, 1)
    shader.inputs["Alpha"].default_value = alpha
    shader.inputs["Roughness"].default_value = .64
    return mat


def base_anatomy_shaders(collections):
    return {node for name in ("SKELETON", "MUSCLES") for obj in collections[name].all_objects
            if obj.type == "MESH" for mat in obj.data.materials if mat and mat.use_nodes
            for node in mat.node_tree.nodes if node.type == "BSDF_PRINCIPLED"}


def frame_camera(view, state):
    targets = view.get("target_by_state", {})
    target = targets.get(str(state), view["target"])
    position = [x - prev + now for x, prev, now in zip(view["position"], view["target"], target, strict=True)]
    return {**{k: v for k, v in view.items() if k != "target_by_state"}, "position": position, "target": target}


def source_poses(clip, motion):
    indexes = (0, 55)
    matrices = {}
    for _, binding in organ_receipts(clip, motion):
        for row in binding["organs"]:
            matrices[row["fj_id"]] = {i: np.asarray(binding["frames"][i]["source_m_to_world_m"]) for i in indexes}
    anchors = binding_receipt(clip, motion, "anatomy-anchors.json", 8 << 20, "hmm.anatomy.binding/4")
    if anchors:
        assert anchors["state_sha256"] == [row["state_sha256"] for row in motion["frames"]]
        mm = np.diag([1000.] * 3 + [1.])
        for fj, row in anchors["objects"].items():
            local = np.asarray(row["source_mm_to_anchor_m"]) @ mm
            track = anchors["tracks"][row["anchor_body"]]["body_to_world_m"]
            matrices[fj] = {i: np.asarray(track[i]) @ local for i in indexes}
    return matrices


def overlay(scene, motion, rows, poses, atlas, output, basis, studio, name, targets):
    """Compare a neutral source and the edited scene at a common camera and saved state."""
    root = bpy.context.view_layer.layer_collection
    for collection in root.children:
        collection.hide_viewport = False
    chosen = [scene.objects[fj] for fj in targets]
    index = 55
    placed = {}
    for state in (0, index):
        scene.frame_set(state)
        placed[state] = {fj: obj.matrix_world.copy() for fj, obj in zip(targets, chosen, strict=True)}
    reference_color = material("Original source at state 0", (.045, .48, .77), .54)
    moved_color = material("Saved replay at selected state", (.81, .19, .045), .82)
    paired = bpy.data.collections.new(f"Exact source comparison · {name}")
    scene.collection.children.link(paired)
    variant = defaultdict(list)
    residuals = {}
    for fj, obj in zip(targets, chosen, strict=True):
        row = rows[fj]
        assert obj["source_sha256"] == row["sha256"]
        points, faces = source_mesh(atlas, row)
        used = np.unique(faces)
        assert len(obj.data.vertices) == len(used)
        samples = np.linspace(0, len(used) - 1, min(len(used), 7), dtype=int)
        loaded = np.asarray([obj.data.vertices[i].co for i in samples])
        original = points[used[samples]]
        residuals[fj] = {}
        for state in (0, index):
            transform = np.asarray(placed[state][fj])
            expected = poses[fj][state]
            actual = loaded @ transform[:3, :3].T + transform[:3, 3]
            world = original @ expected[:3, :3].T + expected[:3, 3]
            error = float(np.linalg.norm(world - actual, axis=1).max())
            assert error < .0001, (fj, state, error)
            residuals[fj][state] = error
        mesh = bpy.data.meshes.new(fj + " original")
        mesh.from_pydata(points.tolist(), [], faces.tolist(), shade_flat=False)
        mesh.materials.append(reference_color)
        source = bpy.data.objects.new(fj + " neutral original", mesh)
        paired.objects.link(source)
        source.matrix_world = Matrix(poses[fj][0].tolist())
        source["fj_id"], source["source_sha256"] = fj, row["sha256"]
        source["state_sha256"] = motion["frames"][0]["state_sha256"]
        variant["source"].append(source)
        copy = obj.copy()
        copy.parent = None
        copy.animation_data_clear()
        copy.matrix_world = placed[index][fj]
        copy.data = obj.data.copy()
        copy.data.materials.clear()
        copy.data.materials.append(moved_color)
        paired.objects.link(copy)
        variant["motion"].append(copy)
    for collection in scene.collection.children:
        if collection not in (studio, paired):
            collection.hide_render = True
    corners = np.array([basis @ (obj.matrix_world @ Vector(p)) for objects in variant.values()
                        for obj in objects for p in obj.bound_box])
    low, high = corners.min(0), corners.max(0)
    center = (low + high) / 2
    fov = 36
    distance = max(.43, .68 * float(np.linalg.norm(high - low)) / np.tan(np.deg2rad(fov / 2)))
    view = {"position": (center + distance * np.array([.31, .22, .93])).tolist(), "target": center.tolist(), "fov": fov}
    scene.camera = camera(scene, studio, "Matched " + name + " overlay", view, basis)
    names = {}
    for tag, shown in (("source", ["source"]), ("motion", ["motion"]), ("overlay", ["source", "motion"])):
        for group, objects in variant.items():
            for obj in objects:
                obj.hide_render = group not in shown
        file = output / f"{name}-{tag}-055.png"
        render(scene, file)
        names[tag] = {"file": file.name, "sha256": digest(file), "bytes": file.stat().st_size}
    return {"artifacts": names, "camera": view, "source_fj": {fj: rows[fj]["sha256"] for fj in targets},
            "source_to_blender_world_7_point_error_m": residuals,
            "source_state": 0, "source_state_sha256": motion["frames"][0]["state_sha256"],
            "motion_state": index, "motion_state_sha256": motion["frames"][index]["state_sha256"],
            "colors": {"source": "cyan", "motion": "amber"},
            "meaning": "Original OBJ in the state-0 registered pose, compared with the same FJ at state 55."}


def main(args):
    opened = Path(bpy.data.filepath)
    assert opened.is_file()
    args.output.mkdir(parents=True, exist_ok=True)
    scene = bpy.context.scene
    plan = json.loads((HERE / "full_anatomy_views.json").read_bytes())
    path = args.clip / "motion.json"
    motion = json.loads(path.read_bytes())
    basis = np.asarray(motion["coordinates"]["world_to_glb"])[:3, :3]
    if args.role in {"motion", "combined", "comparison"}:
        assert scene["motion_sha256"] == digest(path)
        assert scene["trajectory_sha256"] == motion["trajectory_sha256"]
        studio = scene.collection.children["STUDIO"]
        collections = {coll.name: coll for coll in scene.collection.children if coll != studio}
        shaders = base_anatomy_shaders(collections)
        states = (55,) if args.probe else plan["states"]
    else:
        assert scene["atlas_sha256"] == digest(args.atlas / "catalog.json")
        sources = {obj["fj_id"]: obj for obj in scene.objects if obj.get("fj_id")}
        assert len(sources) == 3210
        assert set(sources) == {row["fj_id"] for row in json.loads(
            (args.atlas / "catalog.json").read_bytes())["meshes"]}
        studio = scene.collection.children["Studio"]
        collections = {item["display_layer"]: item for item in scene.collection.children if item.get("display_layer")}
        shaders = []
        for obj in sources.values():
            obj.hide_render = False
            obj.hide_set(False)
        states = (None,)
    if args.role == "combined":
        reference = collections["Static BodyParts3D reference"]
        fjs = sorted(obj["fj_id"] for obj in reference.all_objects if obj.get("fj_id"))
        assert fjs == sorted(row["fj_id"] for row in json.loads((args.atlas / "catalog.json").read_bytes())["meshes"])
        root = bpy.context.view_layer.layer_collection.children[reference.name]
        for sub in reference.children:
            sub.hide_render = False
            root.children[sub.name].hide_viewport = False
        views = {"motion-and-reference": {"layers": [*plan["motion"]["full-anatomy"]["layers"], reference.name]}}
        scene.camera = bpy.data.objects["Both · same metric scale"]
    elif args.role != "comparison":
        views = plan[args.role]
    else:
        views = {}
    devices = pin_device(args.backend) if args.backend != "CPU" else []
    scene.render.engine = "CYCLES"
    scene.cycles.device = "GPU" if devices else "CPU"
    scene.cycles.samples = 20
    scene.cycles.use_denoising = True
    scene.render.resolution_x, scene.render.resolution_y = 1000, 660
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGB"
    scene.render.film_transparent = False
    records = []
    for name, view in views.items():
        if args.probe and args.role != "combined" and name != "full-anatomy":
            continue
        view = {**view, "layers": [layer for layer in view["layers"] if layer in collections]}
        if args.source_only:
            view["layers"] = [layer for layer in view["layers"] if layer not in {"MUSCLES", "OVERLAYS"}]
        select_layer(collections, view["layers"])
        for shader in shaders:
            shader.inputs["Alpha"].default_value = view.get("base_anatomy_opacity", 1)
        if args.role == "static" and name == "full-anatomy":
            skin = material("Reference skin, translucent", (.54, .36, .24), .16)
            for obj in collections["skin"].all_objects:
                obj.data.materials[0] = skin
        camera_obj = scene.camera if args.role == "combined" else None
        for index in states:
            frame = motion["frames"][index] if index is not None else None
            if index is not None:
                scene.frame_set(index)
            placed_camera = frame_camera(view, index) if args.role != "combined" else view
            if camera_obj is None or "target_by_state" in view:
                scene.camera = camera_obj = camera(scene, studio, "Audit · " + name, placed_camera, basis)
            before = perf_counter()
            tag = f"motion-{name}-{index:03}" if index is not None else f"reference-{name}"
            file = args.output / f"{tag}.png"
            render(scene, file)
            records.append({"file": file.name, "sha256": digest(file), "bytes": file.stat().st_size,
                            "view": placed_camera, "state": index, "state_sha256": frame["state_sha256"] if frame else None,
                            "wall_seconds": perf_counter() - before})
    comparisons = {}
    if args.role in {"motion", "comparison"} and not args.probe:
        rows = {row["fj_id"]: row for row in json.loads((args.atlas / "catalog.json").read_bytes())["meshes"]}
        poses = source_poses(args.clip, motion)
        groups = {"thorax": ["FJ2421", "FJ2433", "FJ2439", "FJ2443", "FJ2444", "FJ2447",
                            "FJ2453", "FJ2454", "FJ2458"],
                  "lumbar": ["FJ3159", "FJ3162", "FJ3165", "FJ3168"]}
        for name, targets in groups.items():
            if all(fj in scene.objects for fj in targets):
                comparisons[name] = overlay(scene, motion, rows, poses, args.atlas, args.output, basis, studio, name, targets)
    report = {"version": bpy.app.version_string, "cycles_devices": devices, "backend": args.backend,
              "role": args.role, "blend_bytes": opened.stat().st_size, "blend_sha256": digest(opened),
              "motion_sha256": digest(path), "catalog_sha256": digest(args.atlas / "catalog.json"),
              "acceptance": motion["acceptance"], "process_peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
              "records": records, "overlays": comparisons}
    (args.output / f"BLENDER_{args.role.upper()}_{args.backend}.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("clip", type=Path)
    parser.add_argument("atlas", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("role", choices=("motion", "static", "combined", "comparison"))
    parser.add_argument("backend", choices=("CUDA", "OPTIX", "CPU"))
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--source-only", action="store_true", help="Hide comparison muscles and contact overlays")
    main(parser.parse_args(sys.argv[sys.argv.index("--") + 1:]))
