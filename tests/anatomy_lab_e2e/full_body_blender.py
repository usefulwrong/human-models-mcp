"""Check the reopened full Blender scene against both source contracts at all states."""

import json
from pathlib import Path
import resource
import sys
from time import perf_counter

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/anatomy_lab"))
from moving.blender import digest, organ_receipts, source_anchor_receipt, source_skinning_receipt  # noqa: E402
from moving.glb import array, unpack  # noqa: E402


TOLERANCE = .0001  # Existing regional rendering control-point limit, in metres.


def points(obj, indices):
    world = np.asarray(obj.matrix_world)
    xyz = np.asarray([obj.data.vertices[i].co for i in indices])
    return xyz @ world[:3, :3].T + world[:3, 3]


def add_dynamic(folder, motion):
    doc, raw = unpack((folder / "motion.glb").read_bytes())
    rows = [(row, [f["source_m_to_world_m"] for f in binding["frames"]])
            for _, binding in organ_receipts(folder, motion) for row in binding["organs"]]
    if anchors := source_anchor_receipt(folder, motion):
        rows.extend((row, np.asarray(anchors["tracks"][row["anchor_body"]]["body_to_world_m"])
                     @ np.asarray(row["source_mm_to_anchor_m"]) @ np.diag([1000., 1000., 1000., 1.]))
                    for row in anchors["objects"].values())
    controls = []
    for row, transform in rows:
        fj = row["fj_id"]
        obj = bpy.data.objects[fj]
        assert obj["display_role"] == "ANIMATED_ILLUSTRATION" and obj["source_sha256"] == row["source_sha256"]
        node = doc["nodes"][row["node"]]
        primitive, = doc["meshes"][node["mesh"]]["primitives"]
        source = array(doc, raw, primitive["attributes"]["POSITION"])
        used = np.unique(array(doc, raw, primitive["indices"]))
        assert len(obj.data.vertices) == len(used)
        indices = np.linspace(0, len(used) - 1, 7, dtype=int)
        source_indices = used[indices]
        transform = np.asarray(transform)
        reference = source[source_indices] @ transform[:, :3, :3].transpose(0, 2, 1) + transform[:, None, :3, 3]
        controls.append(({"fj_id": fj, "node": row["node"], "indices": source_indices.tolist(),
                          "source_sha256": row["source_sha256"]}, obj, indices, reference))
    if skinned := source_skinning_receipt(folder, motion):
        comparison = bpy.data.collections["MyoSuite replacements · comparison"]
        assert comparison.hide_render
        for fj, row in skinned["objects"].items():
            obj = bpy.data.objects[fj]
            assert obj["display_role"] == "ANIMATED_ILLUSTRATION" and obj["source_sha256"] == row["source_sha256"]
            node = doc["nodes"][row["node"]]
            donor = bpy.context.scene.objects.get(doc["nodes"][row["donor_node"]]["name"])
            assert donor is None or donor in list(comparison.objects)
            primitive, = doc["meshes"][node["mesh"]]["primitives"]
            used = np.unique(array(doc, raw, primitive["indices"]))
            indices = np.searchsorted(used, row["indices"])
            assert used[indices].tolist() == row["indices"] and len(obj.data.vertices) == len(used)
            controls.append(({"fj_id": fj, "node": row["node"], "indices": row["indices"],
                              "source_sha256": row["source_sha256"], "mode": "SKINNING_PREVIEW"},
                             obj, indices, np.array(row["world_m"])))
    return controls


def add_static(plan, pack_dir, basis, scene):
    reference = bpy.data.collections["Static BodyParts3D reference"]
    atlas = {obj["fj_id"]: obj for obj in reference.all_objects}
    assert len(atlas) == len(reference.all_objects) == 3210
    assert atlas.keys() == plan["parts"].keys()
    per_layer = {}
    for fj, row in sorted(plan["parts"].items()):
        obj = atlas[fj]
        assert (obj["sha256"] == row["sha256"] and obj["motion_mode"] == row["motion_mode"]
                and obj["display_role"] == "STATIC_REFERENCE" and obj.animation_data is None
                and obj.parent is None and obj.type == "MESH")
        assert obj["identity_status"] == row["identity_status"]
        per_layer.setdefault(row["layer"], fj)
    controls = []
    offset = np.asarray(reference["reference_offset_glb_m"])
    assert np.array_equal(offset, [-.55, 0, 0])
    for layer, fj in sorted(per_layer.items()):
        row, obj = plan["parts"][fj], atlas[fj]
        path = pack_dir / row["pack"]
        assert digest(path) == plan["packs"][row["pack"]]["sha256"]
        doc, raw = unpack(path.read_bytes())
        node, = (node for node in doc["nodes"] if node["name"] == fj)
        primitive, = doc["meshes"][node["mesh"]]["primitives"]
        vertices = array(doc, raw, primitive["attributes"]["POSITION"])
        assert len(vertices) == len(obj.data.vertices)
        indices = np.linspace(0, len(vertices) - 1, 7, dtype=int)
        expected = (vertices[indices] + offset) @ basis
        controls.append(({"fj_id": fj, "layer": layer, "indices": indices.tolist()}, obj, indices, expected))
    return controls


def main(folder, plan_path, pack_dir, output):
    start = perf_counter()
    plan = json.loads(plan_path.read_bytes())
    motion = json.loads((folder / "motion.json").read_bytes())
    scene = bpy.context.scene
    assert scene["source_coverage_sha256"] == plan["source_coverage_sha256"]
    assert scene["motion_sha256"] == plan["motion_sha256"] == digest(folder / "motion.json")
    assert scene["trajectory_sha256"] == motion["trajectory_sha256"]
    assert {key: scene[key] for key in motion["acceptance"]} == motion["acceptance"]
    assert scene.unit_settings.system == "METRIC" and scene.render.fps == 25
    basis = np.asarray(motion["coordinates"]["world_to_glb"])[:3, :3]
    axes = np.eye(4)
    axes[:3, :3] = basis
    dynamic = add_dynamic(folder, motion)
    static = add_static(plan, pack_dir, basis, scene)
    assert len(static) == 10
    results, maximum = [], 0.
    for f in motion["frames"]:
        index = f["state_index"]
        scene.frame_set(index)
        graph = bpy.context.evaluated_depsgraph_get()
        frame = {"state_index": index, "state_sha256": f["state_sha256"], "dynamic": [], "dynamic_matrices": [], "static": []}
        for class_, rows in (("dynamic", dynamic), ("static", static)):
            for probe, obj, indices, expected in rows:
                actual = points(obj.evaluated_get(graph) if probe.get("mode") == "SKINNING_PREVIEW" else obj, indices)
                target = expected[index] if class_ == "dynamic" else expected
                residual = float(np.linalg.norm(actual - target, axis=1).max())
                if not np.isfinite(residual) or residual > TOLERANCE:
                    raise ValueError(f"Reopened Blender {class_} geometry differs for {probe['fj_id']} at saved state {index}")
                frame[class_].append(actual.tolist())
                if class_ == "dynamic":
                    frame["dynamic_matrices"].append((np.asarray(obj.matrix_world) @ axes.T).tolist())
                maximum = max(maximum, residual)
        results.append(frame)
    result = {"status": "PASS", "motion_sha256": scene["motion_sha256"], "saved_states": len(results),
              "point_max_m": maximum, "tolerance_m": TOLERANCE, "frames": results,
              "probes": [row[0] for row in dynamic], "static_probes": [row[0] for row in static],
              "static_fj": sorted(plan["parts"]), "verification_seconds": perf_counter() - start,
              "process_peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    output.write_text(json.dumps(result, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"Verified {len(results)} saved states, {len(dynamic)} animated FJ and {len(plan['parts'])} static FJ."
          f" Maximum sampled error {maximum:.3g} m.")


if __name__ == "__main__":
    main(*map(Path, sys.argv[sys.argv.index("--") + 1:]))
