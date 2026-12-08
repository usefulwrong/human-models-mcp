"""Compare exact OBJ, GLB and reopened Blender meshes, then render aligned layers."""

import json
from pathlib import Path
import resource
import sys
from time import perf_counter

import bpy
from mathutils import Vector
import numpy as np

sys.path[:0] = [str(Path(__file__).resolve().parent),
                str(Path(__file__).resolve().parents[2] / "scripts/anatomy_lab/moving")]
from blender import camera, digest, organ_receipts  # noqa: E402
from cranial_screen import source_mesh  # noqa: E402
from glb import array, unpack  # noqa: E402
from visceral_blender import pin_device, render  # noqa: E402

ALIGNED = (0, 27, 55, 83, 110)
STATIC_CONTEXT = {"FMA7088": "FJ2655", "FMA7309": "FJ2509", "FMA7310": "FJ2467"}


def source_point_parity(clip, atlas, scene, motion):
    doc, raw = unpack((clip / "motion.glb").read_bytes())
    rows = {row["fj_id"]: row for row in json.loads((atlas / "catalog.json").read_bytes())["meshes"]}
    measurements = {}
    for name, binding in organ_receipts(clip, motion):
        for row in binding["organs"]:
            fj = row["fj_id"]
            obj = scene.objects[fj]
            source, triangles = source_mesh(atlas, rows[fj])
            assert rows[fj]["sha256"] == obj["source_sha256"] == row["source_sha256"]
            p, = doc["meshes"][doc["nodes"][row["node"]]["mesh"]]["primitives"]
            gltf = array(doc, raw, p["attributes"]["POSITION"])
            assert np.array_equal(array(doc, raw, p["indices"]), triangles.ravel())
            vertex_error = float(np.linalg.norm(source - gltf, axis=1).max())
            indices = np.unique(triangles)
            probe = np.linspace(0, len(indices) - 1, 7, dtype=int)
            source_probe = source[indices[probe]]
            local_probe = np.array([obj.data.vertices[i].co for i in probe])
            maximum = 0.
            sample = {}
            for frame in binding["frames"]:
                index = frame["state_index"]
                scene.frame_set(index)
                actual = local_probe @ np.array(obj.matrix_world)[:3, :3].T + np.array(obj.matrix_world)[:3, 3]
                matrix = np.asarray(frame["source_m_to_world_m"])
                expected = source_probe @ matrix[:3, :3].T + matrix[:3, 3]
                maximum = max(maximum, float(np.linalg.norm(actual - expected, axis=1).max()))
                if index in ALIGNED:
                    sample[index] = {"state_sha256": frame["state_sha256"], "world_control_m": actual.tolist()}
            assert maximum <= .0001 and vertex_error <= .0001
            measurements[fj] = {"source_sha256": row["source_sha256"], "node": row["node"], "source_vertices": len(source),
                                "source_triangles": len(triangles), "vertex_indices": indices[probe].tolist(),
                                "receipt": name, "source_to_glb_max_m": vertex_error,
                                "source_to_blender_max_m": maximum, "frames_checked": len(binding["frames"]),
                                "sampled_states": sample}
    return measurements


def closeup_camera(scene, organ_ids, basis):
    corners = [obj.matrix_world @ Vector(corner) for fj in organ_ids for obj in (scene.objects[fj],)
               for corner in obj.bound_box]
    points = np.array(corners)
    center = (points.min(0) + points.max(0)) / 2
    limb = np.array([.14, -.48, .18])
    if center[1] > .015:
        limb[1] *= -1
    return {"target": (basis @ center).tolist(), "position": (basis @ (center + limb)).tolist(), "fov": 34}


def static_context(scene, atlas, binding, output, basis):
    """Render selected and unselected source geometry together at neutral."""
    rows = {row["fj_id"]: row for row in json.loads((atlas / "catalog.json").read_bytes())["meshes"]}
    fma = binding["composite_fma"]
    motion_ids = [*binding["inherited_fj"], *(row["fj_id"] for row in binding["organs"])]
    context = bpy.data.collections.new(f"{fma} source neutral context")
    scene.collection.children.link(context)
    source_registration = np.asarray(binding["rest_registration"]["source_mm_to_neutral_world_m"])
    linear = source_registration[:3, :3] * 1000
    for fj in [*motion_ids, STATIC_CONTEXT[fma]]:
        points, faces = source_mesh(atlas, rows[fj])
        vertices = points @ linear.T + source_registration[:3, 3]
        mesh = bpy.data.meshes.new(f"{fj} original neutral geometry")
        mesh.from_pydata(vertices.tolist(), [], faces.tolist())
        obj = bpy.data.objects.new(f"{fj} neutral source", mesh)
        context.objects.link(obj)
        material = bpy.data.materials.new(f"{fj} {'selected' if fj in motion_ids else 'static reference'}")
        material.diffuse_color = (.78, .12, .055, 1.) if fj in motion_ids else (.18, .55, .66, 1.)
        mesh.materials.append(material)
    scene.camera = camera(scene, bpy.data.collections["STUDIO"], f"{fma} neutral source camera",
                          closeup_camera(scene, [f"{fj} neutral source" for fj in motion_ids], basis), basis)
    render(scene, output / f"{fma}-source-neutral.png")
    context.hide_render = True


def main(clip, atlas, output, backend):
    output.mkdir(exist_ok=True)
    start = perf_counter()
    scene = bpy.context.scene
    motion = json.loads((clip / "motion.json").read_bytes())
    basis = np.asarray(motion["coordinates"]["world_to_glb"])[:3, :3]
    parts = source_point_parity(clip, atlas, scene, motion)
    devices = pin_device(backend)
    scene.cycles.device = "GPU"
    scene.cycles.samples = 20
    scene.render.resolution_x, scene.render.resolution_y = 1000, 700
    scene.camera = bpy.data.objects["Research side"]
    bpy.data.collections["MUSCLES"].hide_render = True
    bpy.data.collections["ORGANS"].hide_render = False
    groups = {}
    for obj in list(bpy.data.collections["ORGANS"].all_objects):
        if obj.type == "MESH":
            obj.hide_render = obj.get("composite_fma") not in STATIC_CONTEXT
    for bone in bpy.data.collections["SKELETON"].objects:
        if bone.type != "MESH":
            continue
        for material in bone.data.materials:
            if material and material.use_nodes:
                for node in material.node_tree.nodes:
                    if node.type == "BSDF_PRINCIPLED":
                        node.inputs["Alpha"].default_value = .24
    timings = {}
    for state in ALIGNED if backend == "CUDA" else (55,):
        scene.frame_set(state)
        before = perf_counter()
        render(scene, output / f"{backend}-aligned-{state:03}.png")
        timings[state] = perf_counter() - before
    if backend == "CUDA":
        scene.frame_set(55)
        for receipt, binding in organ_receipts(clip, motion):
            if receipt != "anatomy-batch.json":
                continue
            fma = binding["composite_fma"]
            moving = [*binding["inherited_fj"], *(row["fj_id"] for row in binding["organs"])]
            for obj in list(bpy.data.collections["ORGANS"].all_objects):
                if obj.type == "MESH":
                    obj.hide_render = obj.name not in moving
            view = closeup_camera(scene, moving, basis)
            scene.camera = camera(scene, bpy.data.collections["STUDIO"], f"{fma} close-up", view, basis)
            render(scene, output / f"{fma}-055.png")
            groups[fma] = {"moving": sorted(moving), "view": view, "static_source_context": STATIC_CONTEXT[fma]}
        if groups:
            for layer in ("BODY", "SKELETON", "ORGANS"):
                bpy.data.collections[layer].hide_render = True
            for receipt, binding in organ_receipts(clip, motion):
                if receipt == "anatomy-batch.json":
                    static_context(scene, atlas, binding, output, basis)
    f = Path(bpy.data.filepath)
    output.joinpath(f"{backend}-qa.json").write_text(json.dumps({
        "blend_sha256": digest(f), "blend_bytes": f.stat().st_size, "parts": parts, "closeups": groups,
        "render_seconds_by_state": timings, "total_seconds": perf_counter() - start,
        "process_peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "cycles_devices": devices, "version": bpy.app.version_string}, indent=2) + "\n")


if __name__ == "__main__":
    clip, atlas, output, backend = sys.argv[sys.argv.index("--") + 1:]
    main(Path(clip), Path(atlas), Path(output), backend)
