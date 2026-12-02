"""Screen atlas cranial components against the pinned native animation in Blender."""

from collections import Counter
from hashlib import file_digest, sha256
from itertools import combinations
import json
from pathlib import Path
import sys

import bpy
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree
import numpy as np


# Named intracranial structures with a distinct primary FMA. Membership alone
# is insufficient, including for vessels and peripheral nerves in the composite.
INTRACRANIAL = {
    "FJ1730": 78454, "FJ1731": 78469, "FJ1743": 62032, "FJ1749": 72977,
    "FJ1759": 72714, "FJ1767": 78450, "FJ1779": 73423, "FJ1788": 72655,
    "FJ1789": 72686, "FJ1795": 62033, "FJ1807": 72713, "FJ1810": 73434,
    "FJ7470": 72718, "FJ7472": 72690, "FJ7476": 72706,
}


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def json_sha(value):
    return sha256(json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
                             allow_nan=False).encode()).hexdigest()


def source_mesh(atlas, row):
    path = atlas / "meshes" / (row["fj_id"] + ".obj")
    if path.is_symlink() or not 0 < row["bytes"] <= 16 << 20:
        raise ValueError("unsafe atlas mesh path or size")
    with path.open("rb") as stream:
        raw = stream.read(row["bytes"] + 1)
    if len(raw) != row["bytes"] or sha256(raw).hexdigest() != row["sha256"]:
        raise ValueError("cranial source identity differs")
    vertices = np.asarray([line.split()[1:] for line in raw.splitlines() if line.startswith(b"v ")],
                          dtype=float)
    triangles = np.asarray([[int(v.split(b"/")[0]) - 1 for v in line.split()[1:]]
                            for line in raw.splitlines() if line.startswith(b"f ")], dtype=int)
    if (vertices.ndim != 2 or vertices.shape[1] != 3 or not np.isfinite(vertices).all()
            or triangles.ndim != 2 or triangles.shape[1] != 3
            or triangles.min() < 0 or triangles.max() >= len(vertices)):
        raise ValueError("invalid cranial geometry coordinates or indices")
    return vertices / 1000, triangles


def bounds(points):
    return points.min(0), points.max(0)


def overlap(first, second):
    return (first[0] <= second[1]).all() and (second[0] <= first[1]).all()


def source_tree(points, triangles):
    return BVHTree.FromPolygons(points.tolist(), triangles.tolist(), all_triangles=True, epsilon=0)


def native_meshes(scene):
    native = []
    for obj in scene.objects:
        if obj.type != "MESH" or not any(c.name == "SKELETON" for c in obj.users_collection):
            continue
        obj.data.calc_loop_triangles()
        native.append((obj, [Vector(corner) for corner in obj.bound_box],
                       np.asarray([vertex.co[:] for vertex in obj.data.vertices]),
                       np.asarray([triangle.vertices[:] for triangle in obj.data.loop_triangles])))
    return native


def screen(atlas, motion_path, binding_path):
    scene, *_ = bpy.data.scenes
    motion = json.loads(motion_path.read_bytes())
    binding = json.loads(binding_path.read_bytes())
    catalog_path = atlas / "catalog.json"
    catalog = json.loads(catalog_path.read_bytes())
    catalog_sha, binding_sha = digest(catalog_path), digest(binding_path)
    if (catalog_sha != binding["catalog_sha256"] or scene["motion_sha256"] != digest(motion_path)
            or scene["organ_binding_sha256"] != binding_sha
            or motion["artifacts"]["bindings.json"]["sha256"] != binding_sha):
        raise ValueError("cranial screen inputs differ from the source replay")
    members = {row["fj_id"] for row in catalog["components"] if row["fma_id"] == 50801
               and row["mapping"] == "part_of" and row["source_id"] == "bp3d_43_components"}
    meshes = {row["fj_id"]: row for row in catalog["meshes"]}
    concepts = Counter(meshes[fj]["fma_id"] for fj in members)
    candidates, records = {}, {}
    for fj, fma in INTRACRANIAL.items():
        row = meshes[fj]
        if (fj not in members or row["fma_id"] != fma or concepts[fma] != 1
                or row["pinned_filename_fma_id"] != fma or row["obj_concept_id"] != f"FMA{fma}"
                or row["bp_id"] != row["obj_representation_id"] or row["historical_mirror_component"]):
            raise ValueError("cranial screen source identity or representation changed")
        points, faces = source_mesh(atlas, row)
        records[fj] = {"fma_id": f"FMA{fma}", "label": row["label"], "source_sha256": row["sha256"],
                       "side": row["side"], "vertices": len(points), "triangles": len(faces),
                       "source_left_axis_extent_m": [float(points[:, 0].min()), float(points[:, 0].max())],
                       "crossings_by_state": {}}
        side = {"left": 1, "right": -1}.get(row["side"])
        if side and np.any(side * points[:, 0] < 0):
            records[fj]["screen"] = "REJECTED_OPPOSITE_SIDE_VERTICES"
            continue
        corners = points[faces]
        if np.any(~np.any(np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]), axis=1)):
            records[fj]["screen"] = "REJECTED_DEGENERATE_TRIANGLES"
            continue
        candidates[fj] = bounds(points), source_tree(points, faces)
    known_overlaps = {}
    for (a, (abox, atree)), (b, (bbox, btree)) in combinations(candidates.items(), 2):
        if overlap(abox, bbox) and (pairs := atree.overlap(btree)):
            known_overlaps[f"{a}/{b}"] = len(pairs)

    native = native_meshes(scene)
    for frame, key in zip(binding["frames"], motion["frames"], strict=True):
        i = frame["state_index"]
        if i != key["state_index"] or frame["state_sha256"] != key["state_sha256"]:
            raise ValueError("cranial screen saved state differs")
        scene.frame_set(i)
        to_source = Matrix(frame["source_m_to_world_m"]).inverted()
        for obj, corners, points, faces in native:
            transform = to_source @ obj.matrix_world
            box = bounds(np.asarray([transform @ corner for corner in corners]))
            near = [fj for fj, (region, _) in candidates.items() if overlap(box, region)]
            if not near:
                continue
            transform = np.asarray(transform)
            bone = source_tree(points @ transform[:3, :3].T + transform[:3, 3], faces)
            for fj in near:
                if hits := candidates[fj][1].overlap(bone):
                    records[fj]["crossings_by_state"].setdefault(str(i), {})[obj.name] = len(hits)
    for fj in candidates:
        row = records[fj]
        row["screen"] = "REJECTED_NATIVE_SURFACE_CROSSING" if row["crossings_by_state"] else "GEOMETRIC_SCREEN_PASS"
    return {
        "format": "hmm.anatomy.cranial-screen/1", "catalog_sha256": catalog_sha,
        "motion_sha256": digest(motion_path), "binding_sha256": binding_sha,
        "original_motion_sha256": binding["source_motion_sha256"],
        "head_matrices_sha256": json_sha(binding["frames"]),
        "rest_registration_sha256": json_sha(binding["rest_registration"]),
        "run_id": motion["run_id"], "trajectory_sha256": motion["trajectory_sha256"],
        "native_meshes": len(native), "states": len(binding["frames"]),
        "measurement": "Triangle surface overlaps, epsilon zero, in common rigid source axes with AABB broad phase",
        "limitations": ["Surface intersections do not measure containment or in vivo kinematics.",
                        "Source-to-source overlaps are measured at rest and retained by a shared rigid transform."],
        "source_source_overlaps": known_overlaps, "rows": records,
    }


if __name__ == "__main__":
    atlas, motion_file, binding_file, output = map(Path, sys.argv[sys.argv.index("--") + 1:])
    result = screen(atlas, motion_file, binding_file)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write("\n")
