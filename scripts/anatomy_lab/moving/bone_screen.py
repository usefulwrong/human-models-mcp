"""Compare each BodyParts3D trial bone to its native counterpart over saved states."""

import json
from itertools import product
from pathlib import Path
import sys

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cranial_screen import bounds, digest, native_meshes, source_mesh, source_tree


def transform(pose, points):
    return points @ pose[:3, :3].T + pose[:3, 3]


def screen(atlas, motion, fit, fit_sha):
    scene = bpy.context.scene
    packet = json.loads(motion.read_bytes())
    hypotheses = json.loads(fit.read_bytes())
    catalog_path = atlas / "catalog.json"
    if (digest(fit) != fit_sha or hypotheses["motion_sha256"] != digest(motion)
            or scene["motion_sha256"] != hypotheses["motion_sha256"]
            or hypotheses["trajectory_sha256"] != packet["trajectory_sha256"]
            or hypotheses["source_catalog_sha256"] != digest(catalog_path)
            or not 1 <= len(hypotheses["rows"]) <= 379):
        raise ValueError("trial geometry screen inputs differ from the installed replay")
    catalog = {row["fj_id"]: row for row in json.loads(catalog_path.read_bytes())["meshes"]}
    targets = native_meshes(scene)
    index = {obj.name: i for i, (obj, _, _, _) in enumerate(targets)}
    if len(index) != len(targets):
        raise ValueError("native bone name is ambiguous")
    native_corners = np.asarray([[corner[:] for corner in corners] for _, corners, _, _ in targets])
    trials, rows = {}, {}
    for fj, trial in hypotheses["rows"].items():
        if trial["source_sha256"] != catalog[fj]["sha256"]:
            raise ValueError("trial source mesh identity differs")
        points, triangles = source_mesh(atlas, catalog[fj])
        local = np.asarray(trial["source_mm_to_native_geom_m"]) @ np.diag([1000., 1000., 1000., 1.])
        rotation = local[:3, :3]
        if (not np.isfinite(local).all() or not np.allclose(local[3], [0, 0, 0, 1])
                or not np.allclose(rotation.T @ rotation, np.eye(3), atol=1e-9)
                or abs(np.linalg.det(rotation) - 1) > 1e-9):
            raise ValueError("trial bone local transform is not proper and rigid")
        aligned = transform(local, points)
        lo, hi = bounds(aligned)
        corners = np.array(list(product(*zip(lo, hi, strict=True))))
        trials[fj] = (index[trial["target_geom"]], aligned, triangles, corners)
        rows[fj] = {"target_geom": trial["target_geom"], "source_sha256": trial["source_sha256"],
                    "frames_with_novel_surface_crossings": [], "novel_pairs_by_native_geom": {}}

    for frame in packet["frames"]:
        i = frame["state_index"]
        scene.frame_set(i)
        matrices = np.array([np.asarray(obj.matrix_world) for obj, _, _, _ in targets])
        corners = native_corners @ matrices[:, :3, :3].transpose(0, 2, 1) + matrices[:, None, :3, 3]
        native_lo, native_hi = corners.min(1), corners.max(1)
        trees, pair_hits = {}, {}

        def native_tree(k):
            if k not in trees:
                _, _, points, triangles = targets[k]
                trees[k] = source_tree(transform(matrices[k], points), triangles)
            return trees[k]

        for fj, (k, aligned, triangles, corners) in trials.items():
            lo, hi = bounds(transform(matrices[k], corners))
            candidates = np.flatnonzero(np.all((native_hi >= lo) & (native_lo <= hi), axis=1))
            neighbours = [int(j) for j in candidates if j != k]
            if not neighbours:
                continue
            bvh = source_tree(transform(matrices[k], aligned), triangles)
            added = {}
            for j in neighbours:
                pair = tuple(sorted((j, k)))
                if pair not in pair_hits:
                    pair_hits[pair] = len(native_tree(k).overlap(native_tree(j)))
                if not pair_hits[pair] and (overlap := bvh.overlap(native_tree(j))):
                    added[targets[j][0].name] = len(overlap)
            if added:
                row = rows[fj]
                row["frames_with_novel_surface_crossings"].append(i)
                for name, count in added.items():
                    values = row["novel_pairs_by_native_geom"].setdefault(name, {"states": 0, "max_pairs": 0})
                    values["states"] += 1
                    values["max_pairs"] = max(values["max_pairs"], count)
    for row in rows.values():
        row["screen"] = ("REJECTED_NOVEL_SURFACE_CROSSING" if row["frames_with_novel_surface_crossings"]
                         else "NO_NOVEL_ZERO_BASELINE_PAIR_FOUND")
    return {"format": "hmm.anatomy.bone-screen/1", "fit_sha256": fit_sha,
            "motion_sha256": hypotheses["motion_sha256"], "source_catalog_sha256": hypotheses["source_catalog_sha256"],
            "states": len(packet["frames"]), "native_geometries": len(targets),
            "method": "Candidate vs native neighbour surface intersections with zero native baseline overlap",
            "limitations": ["A zero count does not establish anatomical correspondence, space, or containment.",
                            "Comparisons whose native counterpart already overlaps are outside the novel-pair count.",
                            "Candidate does not replace any native mesh in the installed replay."],
            "rows": rows}


if __name__ == "__main__":
    atlas, motion_file, fit_receipt, fit_sha, output = sys.argv[sys.argv.index("--") + 1:]
    result = screen(Path(atlas), Path(motion_file), Path(fit_receipt), fit_sha)
    with Path(output).open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write("\n")
