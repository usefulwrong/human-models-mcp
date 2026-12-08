"""Render QA and compare reopened Blender points directly with the pinned original OBJ."""

import json
from pathlib import Path
import sys

import bpy
from mathutils import Vector
import numpy as np

script_dir = Path(__file__).resolve().parents[2] / "scripts/anatomy_lab/moving"
sys.path.insert(0, str(script_dir))
from blender import camera, digest  # noqa: E402
from cranial_screen import source_mesh, source_tree  # noqa: E402
from glb import array, unpack  # noqa: E402


def render(scene, dest):
    scene.render.filepath = str(dest)
    bpy.ops.render.render(write_still=True)
    assert dest.stat().st_size > 0


def pin_device(backend):
    preferences = bpy.context.preferences.addons["cycles"].preferences
    preferences.compute_device_type = backend
    preferences.refresh_devices()
    devices = [(d.name, d.type) for d in preferences.devices if d.type == backend]
    assert devices, f"no Cycles {backend} device"
    for device in preferences.devices:
        device.use = device.type == backend
    print("Cycles render devices", devices, flush=True)
    return devices


def frame_points(clip, atlas, scene, basis):
    binding = json.loads((clip / "anatomy-regions.json").read_bytes())
    region, = binding["regions"]
    organ, = region["organs"]
    fj = organ["fj_id"]
    mesh = atlas / "meshes" / (fj + ".obj")
    source, faces = source_mesh(atlas, {**organ, "bytes": mesh.stat().st_size, "sha256": organ["source_sha256"]})
    doc, raw = unpack((clip / "motion.glb").read_bytes())
    part, = doc["meshes"][doc["nodes"][organ["node"]]["mesh"]]["primitives"]
    local = array(doc, raw, part["attributes"]["POSITION"])
    assert np.array_equal(array(doc, raw, part["indices"]), faces.ravel())
    geometry_error = float(np.linalg.norm(local - source, axis=1).max())
    assert geometry_error < .0001
    used = np.unique(faces)
    control = np.linspace(0, len(used) - 1, 7, dtype=int)
    obj = scene.objects[fj]
    assert len(used) == len(obj.data.vertices)
    maximum = 0.
    samples = {}
    for frame in region["frames"]:
        index = frame["state_index"]
        scene.frame_set(index)
        world = np.array(obj.matrix_world)
        positions = np.asarray([obj.data.vertices[i].co for i in control]) @ world[:3, :3].T + world[:3, 3]
        x = np.array(frame["source_m_to_world_m"])
        expected = source[used[control]] @ x[:3, :3].T + x[:3, 3]
        error = float(np.linalg.norm(positions - expected, axis=1).max())
        maximum = max(maximum, error)
        if index in (0, 27, 55, 83, 110):
            samples[index] = {"expected_world_m": expected.tolist(), "expected_gltf_m": (expected @ basis.T).tolist(),
                              "blender_world_m": positions.tolist(), "world_point_max_m": error}
    assert maximum < .0001
    return {"fj_id": fj, "source_sha256": digest(mesh), "original_vertices": len(source), "original_triangles": len(faces),
            "direct_obj_to_glb_vertex_error_m": geometry_error, "direct_obj_to_blender_world_error_m": maximum,
            "control_vertex_indices": used[control].tolist(), "frames_compared": len(region["frames"]),
            "sampled_frames": samples, "blender_version": bpy.app.version_string,
            "blend_sha256": digest(Path(bpy.data.filepath))}


def source_overlaps(clip, atlas, output):
    group = json.loads((clip / "organ-coverage.json").read_bytes())["groups"]["FMA7088"]
    records = group["records"]
    selected = source_tree(*source_mesh(atlas, records["FJ2439"]))
    counts, unavailable = {}, []
    for fj, row in records.items():
        if "sha256" not in row:
            unavailable.append(fj)
        elif fj != "FJ2439":
            counts[fj] = len(selected.overlap(source_tree(*source_mesh(atlas, row))))
    result = {"selected_fj": "FJ2439", "method": "Original atlas coordinates, Blender BVHTree triangle pairs",
              "source_coverage_sha256": digest(clip / "organ-coverage.json"),
              "unavailable": unavailable, "intersecting_triangle_pairs": counts}
    (output / "SOURCE_OVERLAP.json").write_text(json.dumps(result, indent=2) + "\n")
    print(len(counts), "source surfaces tested;", sum(n > 0 for n in counts.values()), "intersect the atrial wall")


def neutral_comparison(scene, stage, output):
    data = np.load(stage / "screen-input.npz", allow_pickle=False)
    candidates = json.loads((stage / "candidates.json").read_bytes())["alternatives"]
    reference = np.array(candidates["sternum_cage"]["rest_registration"]["source_mm_to_neutral_world_m"])
    organ = bpy.data.materials.get("BodyParts3D right atrial wall")
    bone = bpy.data.materials.new("Reference thoracic bone")
    bone.diffuse_color = (.65, .56, .44, 1.)
    context = bpy.data.collections.new("Neutral registration inspection")
    scene.collection.children.link(context)
    for name in ("BODY", "SKELETON", "ORGANS"):
        bpy.data.collections[name].hide_render = True

    def display(name, v, f, material):
        mesh = bpy.data.meshes.new(name)
        mesh.from_pydata(v.tolist(), [], f.tolist())
        mesh.materials.append(material)
        obj = bpy.data.objects.new(name, mesh)
        context.objects.link(obj)
        return obj

    def place(x, v):
        return v @ x[:3, :3].T + x[:3, 3]

    source = [display(key, place(reference, data[key] * 1000), data[key[:-2] + "_f"], bone)
              for key in data.files if key.startswith("atlas_") and key.endswith("_v")]
    native = [display(key, place(data[key[:-2] + "_pose"][0], data[key]), data[key[:-2] + "_f"], bone)
              for key in data.files if key.startswith("native_") and key.endswith("_v")]
    for obj in native:
        obj.hide_render = True
    target = place(reference, data["organ_v"] * 1000).mean(axis=0)
    scene.camera.location = Vector(target + np.array([.43, -.55, .09]))
    scene.camera.rotation_euler = (Vector(target) - scene.camera.location).to_track_quat("-Z", "Y").to_euler()
    bpy.data.objects["Soft key"].location.z += 1.
    bpy.data.objects["Fill"].location = scene.camera.location
    bpy.data.objects["Fill"].rotation_euler = scene.camera.rotation_euler
    obj = display("Original FJ2439 in atlas alignment", place(reference, data["organ_v"] * 1000), data["organ_f"], organ)
    render(scene, output / "neutral-atlas-source.png")
    for other in source:
        other.hide_render = True
    for other in native:
        other.hide_render = False
    for name, candidate in candidates.items():
        x = np.array(candidate["rest_registration"]["source_mm_to_neutral_world_m"])
        moved = place(x, data["organ_v"] * 1000)
        for vertex, point in zip(obj.data.vertices, moved, strict=True):
            vertex.co = point
        obj.data.update()
        render(scene, output / f"neutral-{name}.png")


def main(clip, atlas, stage, output, backend):
    scene = bpy.context.scene
    motion = json.loads((clip / "motion.json").read_bytes())
    basis = np.asarray(motion["coordinates"]["world_to_glb"])[:3, :3]
    evidence = frame_points(clip, atlas, scene, basis)
    evidence["cycles_devices"] = pin_device(backend)
    scene.cycles.device = "GPU"
    scene.cycles.samples = 24
    scene.render.resolution_x, scene.render.resolution_y = 960, 650
    scene.camera = bpy.data.objects["Research side"]
    bpy.data.collections["MUSCLES"].hide_render = True
    bpy.data.collections["ORGANS"].hide_render = False
    for mesh in bpy.data.collections["ORGANS"].objects:
        mesh.hide_render = mesh.name != evidence["fj_id"]
    for frame in ((55,) if backend == "OPTIX" else (0, 27, 55, 83, 110)):
        scene.frame_set(frame)
        render(scene, output / f"{backend}-matched-state-{frame:03}.png")
    if backend == "CUDA":
        scene.frame_set(55)
        organ = scene.objects[evidence["fj_id"]]
        target = np.array(organ.matrix_world @ (sum((Vector(c) for c in organ.bound_box), Vector()) / 8))
        view = {"target": (basis @ target).tolist(), "position": (basis @ (target + np.array([.18, -.45, .12]))).tolist(),
                "fov": 38}
        scene.camera = camera(scene, bpy.data.collections["STUDIO"], "QA organ close-up", view, basis)
        for bone in bpy.data.collections["SKELETON"].objects:
            if bone.type == "MESH":
                for material in bone.data.materials:
                    if material and material.use_nodes:
                        for node in material.node_tree.nodes:
                            if node.type == "BSDF_PRINCIPLED":
                                node.inputs["Alpha"].default_value = .28
        render(scene, output / "CUDA-thorax-frame-055.png")
        evidence["thorax_camera_gltf"] = view
        neutral_comparison(scene, stage, output)
    (output / f"{backend}-qa.json").write_text(json.dumps(evidence, indent=2) + "\n")
    print("Control points, max error vs original OBJ, metres", evidence["direct_obj_to_blender_world_error_m"], flush=True)


if __name__ == "__main__":
    clip, atlas, stage, output, backend = sys.argv[sys.argv.index("--") + 1:]
    if backend == "SOURCE_OVERLAP":
        source_overlaps(Path(clip), Path(atlas), Path(output))
    else:
        main(Path(clip), Path(atlas), Path(stage), Path(output), backend)
