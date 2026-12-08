"""Test source and registered triangle intersections within the accepted FJ cohort."""

from collections import defaultdict
from itertools import combinations
import json
from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cranial_screen import bounds, digest, overlap, source_mesh, source_tree  # noqa: E402
from regional_screen import mesh_metrics, self_pairs  # noqa: E402


def track_rows(clip):
    scale = np.diag([1000., 1000., 1000., 1.])
    cranial = json.loads((clip / "bindings.json").read_bytes())
    regional = json.loads((clip / "anatomy-regions.json").read_bytes())
    batch = json.loads((clip / "anatomy-batch.json").read_bytes())
    anchors = json.loads((clip / "anatomy-anchors.json").read_bytes())
    rows = {}

    def add(row, neutral, frames):
        if row["fj_id"] in rows:
            raise ValueError("duplicate original anatomy in cohort")
        rows[row["fj_id"]] = row["source_sha256"], np.concatenate([(neutral @ scale)[None], frames])

    for region in [cranial, *regional["regions"]]:
        frames = np.array([frame["source_m_to_world_m"] for frame in region["frames"]])
        for row in region["organs"]:
            add(row, np.array(region["rest_registration"]["source_mm_to_neutral_world_m"]), frames)
    for group in batch["groups"]:
        rest = group["rest_registration"]
        track = np.array(batch["tracks"][group["track_id"]]["body_to_world_m"])
        frames = track @ rest["source_mm_to_anchor_m"] @ scale
        for row in group["organs"]:
            add(row, np.array(rest["source_mm_to_neutral_world_m"]), frames)
    for row in anchors["objects"].values():
        track = np.array(anchors["tracks"][row["anchor_body"]]["body_to_world_m"])
        frames = track @ row["source_mm_to_anchor_m"] @ scale
        add(row, np.array(row["source_mm_to_neutral_world_m"]), frames)
    return rows


def hits(points, faces, inventory):
    boxes = {fj: bounds(p) for fj, p in points.items()}
    trees, result = {}, {}
    for a, b in inventory:
        if not overlap(boxes[a], boxes[b]):
            continue
        for fj in (a, b):
            if fj not in trees:
                trees[fj] = source_tree(points[fj], faces[fj])
        n = len(trees[a].overlap(trees[b]))
        if n:
            result[f"{a}/{b}"] = n
    return result


def screen(clip, atlas):
    motion = json.loads((clip / "motion.json").read_bytes())
    catalog_path = atlas / "catalog.json"
    if digest(catalog_path) != motion["catalog_sha256"]:
        raise ValueError("cohort screen catalog changed")
    for name in ("bindings.json", "anatomy-regions.json", "anatomy-batch.json", "anatomy-anchors.json"):
        if digest(clip / name) != motion["artifacts"][name]["sha256"]:
            raise ValueError("cohort track digest differs")
    catalog = {row["fj_id"]: row for row in json.loads(catalog_path.read_bytes())["meshes"]}
    tracks = track_rows(clip)
    n_states = len(motion["frames"])
    if any(poses.shape != (n_states + 1, 4, 4) or not np.isfinite(poses).all() for _, poses in tracks.values()):
        raise ValueError("cohort saved clock or rigid matrix is malformed")
    points, faces, self_intersections = {}, {}, {}
    for fj, (sha, _) in tracks.items():
        row = catalog[fj]
        if row["sha256"] != sha:
            raise ValueError("cohort mesh identity differs")
        points[fj], faces[fj] = source_mesh(atlas, row)
        welded, _, _ = mesh_metrics(points[fj], faces[fj])
        self_intersections[fj] = self_pairs(source_tree(points[fj], faces[fj]), welded)

    inventory = list(combinations(sorted(tracks), 2))
    original = hits(points, faces, inventory)
    by_frame, introduced = [], defaultdict(list)
    for i in range(n_states + 1):
        use = {}
        for fj, (_, poses) in tracks.items():
            matrix = poses[i]
            use[fj] = points[fj] @ matrix[:3, :3].T + matrix[:3, 3]
        intersections = hits(use, faces, inventory)
        for pair in intersections.keys() - original.keys():
            introduced[pair].append(i - 1)
        by_frame.append({"state_index": i - 1 if i else None,
                         "state_sha256": motion["frames"][i - 1]["state_sha256"] if i else None,
                         "triangle_pairs": intersections})
    return {"format": "hmm.anatomy.anchor-cohort-qc/1", "motion_sha256": digest(clip / "motion.json"),
            "trajectory_sha256": motion["trajectory_sha256"], "saved_states": n_states, "count": len(tracks),
            "method": "AABB broadphase and Blender BVHTree epsilon=0 on the selected original FJ only",
            "source_nonadjacent_self_intersections": self_intersections, "source_rest_triangle_pairs": original,
            "introduced_nonrest_pairs": dict(introduced), "measured_neutral_and_saved_states": by_frame}


if __name__ == "__main__":
    clip_dir, atlas_dir, target = map(Path, sys.argv[sys.argv.index("--") + 1:])
    with target.open("x", encoding="utf-8") as out:
        json.dump(screen(clip_dir, atlas_dir), out, sort_keys=True, allow_nan=False, separators=(",", ":"))
        out.write("\n")
