"""Run Blender triangle overlap checks on original muscle candidates and their donors."""

from collections import defaultdict
from itertools import combinations
import json
from pathlib import Path
import sys

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cranial_screen import bounds, digest, native_meshes, overlap, source_mesh, source_tree  # noqa: E402
from glb import BASIS, skin_geometry, skin_points, skin_tracks, unpack  # noqa: E402


def self_pair_ids(tree, welded):
    return {(a, b) for a, b in tree.overlap(tree) if a < b and not set(welded[a]).intersection(welded[b])}


def world_matrix(matrix, points):
    return points @ matrix[:3, :3].T + matrix[:3, 3]


def run(atlas, clip, folder):
    motion = json.loads((clip / "motion.json").read_bytes())
    receipt = json.loads((folder / "screen.json").read_bytes())
    catalog_path = atlas / "catalog.json"
    scene = bpy.context.scene
    motion_sha = digest(clip / "motion.json")
    if (scene["motion_sha256"] != motion_sha or motion_sha != receipt["motion_sha256"]
            or digest(catalog_path) != motion["catalog_sha256"]
            or digest(clip / "motion.glb") != receipt["donor_glb_sha256"]
            or [f["state_sha256"] for f in motion["frames"]] != receipt["state_sha256"]):
        raise ValueError("candidate collision inputs differ from saved scene")
    doc, blob = unpack((clip / "motion.glb").read_bytes())
    clock = np.array([f["frame_time"] for f in motion["frames"]])
    deltas = skin_tracks(doc, blob, (clock - clock[0]).astype("<f4"))
    catalog = {row["fj_id"]: row for row in json.loads(catalog_path.read_bytes())["meshes"]}
    source, donor, neutral, rows = {}, {}, {}, {}
    for fj, row in sorted(receipt["rows"].items()):
        if row["status"] != "LOCAL_QA_PASS_COLLISION_PENDING":
            continue
        path = folder / (fj + ".npz")
        if path.stat().st_size > 2 << 20 or row["source_sha256"] != catalog[fj]["sha256"]:
            raise ValueError("invalid source candidate receipt")
        with np.load(path, allow_pickle=False) as pack:
            p, f, joints, weights = (pack[k] for k in ("positions", "faces", "joints", "weights"))
        original, faces = source_mesh(atlas, catalog[fj])
        if not np.array_equal(faces, f):
            raise ValueError("candidate topology differs from the original OBJ")
        matrix = np.asarray(row["source_m_to_donor_rest_glb_m"])
        if not np.allclose(world_matrix(matrix, original), p, atol=1e-6, rtol=0):
            raise ValueError("candidate geometry differs from its original OBJ and fit")
        _, welded = np.unique(original, axis=0, return_inverse=True)
        tree = source_tree(original, faces)
        neutral[fj] = bounds(original), tree
        source[fj] = p, joints, weights, f, welded[f], self_pair_ids(tree, welded[f])
        donor[fj] = skin_geometry(doc, blob, row["donor_node"])
        rows[fj] = {"npz_sha256": digest(path), "states": [], "novel_source_pairs": {},
                    "source_self_pairs": len(source[fj][-1])}
    native = native_meshes(scene)
    native_corners = np.array([[v[:] for v in corners] for _, corners, _, _ in native])
    original_pairs = {(a, b) for a, b in combinations(source, 2)
                      if overlap(neutral[a][0], neutral[b][0]) and neutral[a][1].overlap(neutral[b][1])}
    post_pairs = defaultdict(list)
    for index, delta in enumerate(deltas):
        scene.frame_set(index)
        matrices = np.array([np.asarray(obj.matrix_world) for obj, *_ in native])
        bounds_world = native_corners @ matrices[:, :3, :3].transpose(0, 2, 1) + matrices[:, None, :3, 3]
        native_lo, native_hi = bounds_world.min(1), bounds_world.max(1)
        native_trees, current = {}, {}
        for fj, (p, ids, weights, f, welded, preexisting) in source.items():
            target, target_ids, target_weights, target_faces = donor[fj]
            moved = skin_points(p, ids, weights, delta) @ BASIS
            reference = skin_points(target, target_ids, target_weights, delta) @ BASIS
            lo, hi = bounds(moved)
            tree = source_tree(moved, f)
            current[fj] = (lo, hi), tree
            novel_self = len(self_pair_ids(tree, welded) - preexisting)
            donor_tree = source_tree(reference, target_faces)
            bones = np.flatnonzero(np.all((native_hi >= lo) & (native_lo <= hi), axis=1))
            found, baseline = {}, {}
            for k in bones:
                obj, _, npv, npf = native[k]
                if k not in native_trees:
                    native_trees[k] = source_tree(world_matrix(matrices[k], npv), npf)
                if hits := tree.overlap(native_trees[k]):
                    found[obj.name] = len(hits)
                    baseline[obj.name] = len(donor_tree.overlap(native_trees[k]))
            rows[fj]["states"].append({"index": index, "novel_self_pairs": novel_self,
                                      "candidate_bone_pairs": found, "donor_bone_pairs": baseline,
                                      "novel_native_bones": sorted(k for k, n in baseline.items() if not n)})
        for a, b in combinations(current, 2):
            if (a, b) not in original_pairs and overlap(current[a][0], current[b][0]) and current[a][1].overlap(current[b][1]):
                post_pairs[a, b].append(index)
    individual = {fj for fj, r in rows.items()
                  if not any(f["novel_self_pairs"] or f["novel_native_bones"] for f in r["states"])}
    cohort_conflicts = set()
    for (a, b), frames in post_pairs.items():
        rows[a]["novel_source_pairs"][b] = rows[b]["novel_source_pairs"][a] = frames
        if a in individual and b in individual:
            cohort_conflicts.update((a, b))
    for fj, row in rows.items():
        row["status"] = ("PASS_VISUAL_APPROXIMATION" if fj in individual - cohort_conflicts else
                         "REJECTED_NEW_COHORT_INTERSECTION" if fj in cohort_conflicts else
                         "REJECTED_SELF_OR_NATIVE_INTERSECTION")
    return {"format": "hmm.anatomy.source-skinning-collision/1", "motion_sha256": motion_sha,
            "trajectory_sha256": motion["trajectory_sha256"], "state_sha256": receipt["state_sha256"],
            "catalog_sha256": motion["catalog_sha256"], "screen_sha256": digest(folder / "screen.json"),
            "native_geometries": len(native),
            "limitations": ["Zero-baseline native bone object overlap relative to authored donor at each frame.",
                            "Self-hit triangle identities compared with original OBJ.",
                            "Cross-source candidate pairs compared with source rest. No clinical clearance."],
            "rows": rows}


if __name__ == "__main__":
    atlas, clip, folder, output = map(Path, sys.argv[sys.argv.index("--") + 1:])
    result = run(atlas, clip, folder)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, sort_keys=True, allow_nan=False, separators=(",", ":"))
        stream.write("\n")
    print({status: sum(row["status"] == status for row in result["rows"].values())
           for status in {row["status"] for row in result["rows"].values()}})
