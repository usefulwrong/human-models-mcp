"""Screen both rigid-registration candidates with Blender mesh operations."""

from hashlib import sha256
import json
from pathlib import Path
import sys

import bmesh
from mathutils.bvhtree import BVHTree
import numpy as np


def transform(matrix, points):
    return points @ matrix[:3, :3].T + matrix[:3, 3]


def tree(v, f):
    return BVHTree.FromPolygons(v.tolist(), f.tolist(), all_triangles=True, epsilon=0.)


def cage_planes(points):
    mesh = bmesh.new()
    try:
        vertices = [mesh.verts.new(p) for p in points.tolist()]
        faces = bmesh.ops.convex_hull(mesh, input=vertices, use_existing_faces=False)["geom"]
        mesh.normal_update()
        planes = [(*face.normal, -face.normal.dot(face.verts[0].co))
                  for face in faces if isinstance(face, bmesh.types.BMFace)]
        return np.unique(np.round(planes, 8), axis=0)
    finally:
        mesh.free()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def screen(stage, output):
    raw = (stage / "candidates.json").read_bytes()
    candidates = json.loads(raw)
    arrays = (stage / "screen-input.npz").read_bytes()
    from io import BytesIO

    data = np.load(BytesIO(arrays), allow_pickle=False)
    v, f = data["organ_v"], data["organ_f"]
    native = {k.removeprefix("native_").removesuffix("_v"): (data[k], data[k[:-2] + "_f"], data[k[:-2] + "_pose"])
              for k in data.files if k.startswith("native_") and k.endswith("_v")}
    atlas = {k.removeprefix("atlas_").removesuffix("_v"): (data[k], data[k[:-2] + "_f"])
             for k in data.files if k.startswith("atlas_") and k.endswith("_v")}
    source = tree(v, f)
    source_crossings = {fj: len(source.overlap(tree(av, af))) for fj, (av, af) in atlas.items()}
    source_planes = cage_planes(np.concatenate([av for av, _ in atlas.values()]))
    source_inside = float(np.mean(np.max(v @ source_planes[:, :3].T + source_planes[:, 3], axis=1) <= .0001))
    alternatives = candidates["alternatives"]
    limits = candidates["limits"]
    metrics = {key: [] for key in alternatives}
    frame_count = len(next(iter(alternatives.values()))["frames"])
    edges = f[:, :2]
    edge_lengths = np.linalg.norm(v[edges[:, 0]] - v[edges[:, 1]], axis=1)
    for i in range(-1, frame_count):
        cage = {name: (transform(poses[i + 1], points), faces) for name, (points, faces, poses) in native.items()}
        planes = cage_planes(np.concatenate([p for p, _ in cage.values()]))
        trees = {name: tree(p, faces) for name, (p, faces) in cage.items()}
        for key, row in alternatives.items():
            x = (np.array(row["frames"][i]["source_m_to_world_m"]) if i >= 0 else
                 np.array(row["rest_registration"]["source_mm_to_neutral_world_m"]) @ np.diag([1000.] * 3 + [1.]))
            if np.linalg.det(x[:3, :3]) <= 0 or not np.allclose(x[:3, :3].T @ x[:3, :3], np.eye(3), atol=1e-9, rtol=0):
                raise ValueError("improper screened rigid transfer")
            moved = transform(x, v)
            moved_tree = tree(moved, f)
            crossed = {name: len(moved_tree.overlap(other)) for name, other in trees.items()}
            outside = np.max(moved @ planes[:, :3].T + planes[:, 3], axis=1)
            lengths = np.linalg.norm(moved[edges[:, 0]] - moved[edges[:, 1]], axis=1)
            metrics[key].append({
                "state_index": i if i >= 0 else None, "state_sha256": row["frames"][i]["state_sha256"] if i >= 0 else None,
                "center_world_m": moved.mean(axis=0).tolist(),
                "bbox_world_m": [moved.min(axis=0).tolist(), moved.max(axis=0).tolist()],
                "point_inside_convex_cage_fraction": float(np.mean(outside <= .0001)),
                "max_outside_convex_cage_m": float(max(0, outside.max())),
                "intersecting_triangle_pairs": {name: n for name, n in crossed.items() if n},
                "max_edge_length_error_m": float(np.max(np.abs(lengths - edge_lengths))),
                "proper_rotation_determinant": float(np.linalg.det(x[:3, :3])),
            })
    for key, rows in metrics.items():
        rms = list(alternatives[key]["rest_registration"]["fit_metrics_m"].values())
        neutral, *frames = rows
        # The native neutral frame has no organ. Compare its placed overlay with the source atlas and saved frames.
        added = max(max(0, sum(row["intersecting_triangle_pairs"].values()) -
                        sum(neutral["intersecting_triangle_pairs"].values())) for row in frames)
        acceptable = (max(rms) <= limits["max_centroid_residual_m"]
                      and min(r["point_inside_convex_cage_fraction"] for r in rows) >= limits["min_convex_cage_vertex_fraction"]
                      and sum(source_crossings.values()) == sum(neutral["intersecting_triangle_pairs"].values()) == 0
                      and added <= limits["new_cage_intersection_pairs"]
                      and min(r["bbox_world_m"][0][2] for r in frames) > 0)
        centers = np.array([r["center_world_m"] for r in frames])
        metrics[key] = {"screen": "GEOMETRIC_SCREEN_PASS" if acceptable else "REJECTED",
                        "neutral": neutral, "frames": frames, "max_added_triangle_pairs": added,
                        "max_centroid_residual_m": max(rms),
                        "rms_centroid_residual_m": float(np.sqrt(np.mean(np.square(rms)))),
                        "max_displacement_from_state_0_m": float(np.linalg.norm(centers - centers[0], axis=1).max()),
                        "max_frame_step_m": float(np.linalg.norm(np.diff(centers, axis=0), axis=1).max())}
    passing = [k for k, r in metrics.items() if r["screen"] == "GEOMETRIC_SCREEN_PASS"]
    chosen = min(passing, key=lambda k: metrics[k]["rms_centroid_residual_m"]) if passing else None
    result = {key: candidates[key] for key in ("catalog_sha256", "trajectory_sha256", "source_motion_sha256", "limits")}
    result.update(format="hmm.anatomy.region-screen/1", candidates_sha256=sha256(raw).hexdigest(),
                  geometry_input_sha256=sha256(arrays).hexdigest(),
                  atlas_source_intersections=source_crossings, atlas_source_cage_inside_fraction=source_inside,
                  method="Blender BVHTree triangle pairs and convex cage half-spaces; open cage is not a tissue boundary",
                  alternatives=metrics, accepted={candidates["composite_fma"]: {
                      "candidate": chosen, "screen": metrics[chosen]["screen"],
                      "frames_sha256": sha256(canonical(alternatives[chosen]["frames"])).hexdigest(),
                  }} if chosen else {})
    with output.open("xb") as stream:
        stream.write(canonical(result) + b"\n")
    print({key: {k: v for k, v in evidence.items() if k not in {"neutral", "frames"}}
           for key, evidence in metrics.items()}, "selected", chosen, flush=True)


if __name__ == "__main__":
    screen(*map(Path, sys.argv[sys.argv.index("--") + 1:]))
