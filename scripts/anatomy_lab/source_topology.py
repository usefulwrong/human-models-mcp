"""Audit possible source-only seams before inferring a branched tissue attachment."""

import argparse
from collections import Counter, defaultdict
from itertools import combinations
import json
from pathlib import Path

import numpy as np

from anatomy_lab import MAX_MESH_BYTES, canonical, digest, read_bounded
from audit_static import source_geometry
from source_coverage import MAX_LEDGER_BYTES

NETWORKS = {"artery", "vein", "nervous"}
LAYERS = NETWORKS | {"organ", "cartilage", "ligament", "fascia"}


def topology(points, faces):
    vertices, weld = np.unique(points, axis=0, return_inverse=True)
    faces = weld[faces]
    edges = np.concatenate((faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]))
    edges, incidence = np.unique(np.sort(edges, axis=1), axis=0, return_counts=True)
    boundary = edges[incidence == 1]
    marked = np.unique(boundary)
    degree = Counter(boundary.flat)
    return vertices[marked], {
        "triangles": len(faces), "welded_boundary_edges": len(boundary),
        "welded_nonmanifold_edges": int(np.count_nonzero(incidence > 2)),
        "boundary_vertices": len(marked), "boundary_degree_other_than_two": sum(n != 2 for n in degree.values()),
    }


def screen(atlas, ledger_path, expected):
    ledger_raw = read_bounded(ledger_path, MAX_LEDGER_BYTES)
    ledger = json.loads(ledger_raw)
    if digest(ledger_raw) != expected or len({row["fj_id"] for row in ledger["rows"]}) != 3210:
        raise ValueError("topology needs the pinned complete source ledger")
    inventory = {}
    seams = defaultdict(list)
    for row in ledger["rows"]:
        if row["layer"] not in LAYERS:
            continue
        fj, layer = row["fj_id"], row["layer"]
        raw = read_bounded(atlas / "meshes" / f"{fj}.obj", MAX_MESH_BYTES)
        if len(raw) != row["source_bytes"] or digest(raw) != row["source_sha256"]:
            raise ValueError(f"topology source changed: {fj}")
        points, faces, status = source_geometry(raw)
        open_vertices, result = topology(points, faces)
        inventory[fj] = {**result, "layer": layer, "region": row["region"], "source_sha256": row["source_sha256"],
                         "open_boundary_sha256": digest(open_vertices.tobytes()),
                         "source_issue_count": status["bad_face_records"] + status["zero_area_triangles"],
                         "motion_mode": row["motion_mode"], "membership_refs": row["membership_refs"],
                         "named_anchors": row["anchor_candidates"],
                         "method": "EXACT_WELDED_SOURCE_TOPOLOGY_AND_SAME_LAYER_SHARED_BOUNDARY",
                         "continuity_decision": "UNRESOLVED_BOUNDARY_DOES_NOT_IDENTIFY_ANATOMICAL_BRANCH"
                         if layer in NETWORKS else "REQUIRES_NAMED_STRUCTURE_AND_ATTACHMENT_EVIDENCE"}
        if layer in NETWORKS and result["boundary_degree_other_than_two"] == 0:
            for vertex in open_vertices:
                seams[layer, tuple(vertex)].append(fj)
    candidates = defaultdict(Counter)
    for fjs in seams.values():
        for a, b in combinations(fjs, 2):
            candidates[a][b] += 1
            candidates[b][a] += 1
    for fj, result in inventory.items():
        result["same_layer_shared_boundary_candidates"] = {key: n for key, n in candidates.get(fj, {}).items() if n >= 2}
    return {"format": "hmm.anatomy.source-topology/1", "coverage_sha256": expected,
            "catalog_sha256": ledger["catalog_sha256"], "trajectory_sha256": ledger["trajectory_sha256"],
            "method_limit": "Source surface edges and shared coordinates alone cannot distinguish anatomical endpoints, truncation or artefacts.",
            "counts": dict(Counter(r["layer"] for r in inventory.values())), "rows": inventory}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("atlas", type=Path)
    parser.add_argument("coverage", type=Path)
    parser.add_argument("coverage_sha")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = screen(args.atlas, args.coverage, args.coverage_sha)
    with args.output.open("xb") as stream:
        stream.write(canonical(result) + b"\n")
    print(result["counts"])
