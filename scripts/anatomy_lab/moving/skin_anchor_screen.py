"""Check exact source-space skin control coverage before attempting a deformation."""

from collections import defaultdict
import json
from pathlib import Path
import sys

from mathutils.kdtree import KDTree
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cranial_screen import digest, source_mesh  # noqa: E402
from regional_screen import mesh_metrics, signed_volume  # noqa: E402


# Existing pectoralis registration proximity limit. Diagnostic only for skin.
ATTACHMENT_PROXIMITY_M = .035


def enclosing_volume(points, faces, welded, boundary, nonmanifold):
    if boundary or nonmanifold:
        return None
    directed = np.concatenate([welded[:, [0, 1]], welded[:, [1, 2]], welded[:, [2, 0]]])
    _, edge = np.unique(np.sort(directed, axis=1), axis=0, return_inverse=True)
    if np.any(np.bincount(edge, weights=np.where(directed[:, 0] < directed[:, 1], 1, -1))):
        return None
    return signed_volume(points, faces)


def screen(atlas, clip, census, fit_path=None, fit_sha=None):
    catalog_path = atlas / "catalog.json"
    motion_path = clip / "motion.json"
    motion = json.loads(motion_path.read_bytes())
    anchors_path = clip / "anatomy-anchors.json"
    brain_path = clip / "bindings.json"
    audited = json.loads(census.read_bytes())
    if (digest(catalog_path) != motion["catalog_sha256"] or audited["catalog_sha256"] != motion["catalog_sha256"]
            or digest(anchors_path) != motion["artifacts"]["anatomy-anchors.json"]["sha256"]
            or digest(brain_path) != motion["artifacts"]["bindings.json"]["sha256"]):
        raise ValueError("skin screen does not describe the installed source and kinetic anchors")
    catalog = {row["fj_id"]: row for row in json.loads(catalog_path.read_bytes())["meshes"]}
    bindings = json.loads(anchors_path.read_bytes())
    brain = json.loads(brain_path.read_bytes())
    sources = defaultdict(dict)
    for fj, row in bindings["objects"].items():
        if row["source_sha256"] != catalog[fj]["sha256"]:
            raise ValueError("skin screen sampled a mismatched source bone")
        sources[row["anchor_body"]][fj] = row["source_sha256"]
    for fj, sha in brain["rest_registration"]["reference_source_sha256"].items():
        row = catalog[fj]
        if sha != row["sha256"]:
            raise ValueError("skin screen sampled a mismatched skull reference")
        if row["identity_status"] == "MATCH" and row["bp_id"] == row["obj_representation_id"]:
            sources[brain["anchor_body"]][fj] = sha
    if fit_path:
        fit = json.loads(fit_path.read_bytes())
        if (digest(fit_path) != fit_sha or fit["source_catalog_sha256"] != motion["catalog_sha256"]
                or fit["model_sha256"] != motion["model"]["asset_sha256"]
                or fit["trajectory_sha256"] != motion["trajectory_sha256"]):
            raise ValueError("skin control candidates differ from the exact model or source")
        verified = {row["fj_id"] for row in audited["rows"] if row["layer"] == "bone"
                    and row["status"]["MESH_VALID"] == "PASS"}
        for fj, trial in fit["rows"].items():
            row = catalog[fj]
            if (fj not in verified or row["identity_status"] != "MATCH"
                    or row["bp_id"] != row["obj_representation_id"] or row["sha256"] != trial["source_sha256"]):
                continue
            if trial["rotation_angle_deg"] <= 90 and all(
                    metric["rms_m"] <= .018 for metric in trial["fitted_held_out"].values()):
                sources[trial["target_body"]][fj] = row["sha256"]
    landmarks, source_side = {}, {}
    for anchor, entries in sorted(sources.items()):
        inputs = [source_mesh(atlas, catalog[fj])[0] for fj in sorted(entries)]
        merged = np.concatenate(inputs)
        tree = KDTree(len(merged))
        for i, point in enumerate(merged):
            tree.insert(point, i)
        tree.balance()
        landmarks[anchor] = tree
        documented = {catalog[fj]["side"] for fj in entries}
        source_side[anchor] = documented.pop() if len(documented) == 1 else "unknown"
    rows = {}
    for audited_row in audited["rows"]:
        if audited_row["layer"] != "skin":
            continue
        fj = audited_row["fj_id"]
        if catalog[fj]["sha256"] != audited_row["source_sha256"]:
            raise ValueError("skin source census geometry changed")
        points, faces = source_mesh(atlas, catalog[fj])
        welded, boundary, nonmanifold = mesh_metrics(points, faces)
        distances = np.empty((len(points), len(landmarks)))
        for j, (anchor, tree) in enumerate(landmarks.items()):
            distances[:, j] = [tree.find(point)[2] for point in points]
            # Exclude wrong-side controls before counting available supports.
            if sign := {"left": 1, "right": -1}.get(source_side[anchor]):
                distances[sign * points[:, 0] < 0, j] = np.inf
        nearby = distances <= ATTACHMENT_PROXIMITY_M
        counts = nearby.sum(1)
        smallest = np.sort(distances, axis=1)[:, :2]
        rows[fj] = {
            "status": "STATIC_REFERENCE", "source_sha256": catalog[fj]["sha256"], "label": catalog[fj]["label"],
            "vertices": len(points), "triangles": len(faces), "source_welded_boundary_edges": boundary,
            "source_welded_nonmanifold_edges": nonmanifold,
            "source_closed_oriented_signed_volume_m3": enclosing_volume(points, faces, welded, boundary, nonmanifold),
            "nearest_distances_mm": {key: [float(v * 1000) for v in np.quantile(col, [0., .5, .95, 1.])]
                                     for key, col in zip(("first", "second"), smallest.T, strict=True)},
            "source_space_vertices_without_nearby_segment": int(np.count_nonzero(counts == 0)),
            "source_space_vertices_near_one_segment": int(np.count_nonzero(counts == 1)),
            "source_space_vertices_near_multiple_segments": int(np.count_nonzero(counts > 1)),
            "bound_by_anchor": {name: int(n) for name, n in zip(landmarks, nearby.sum(0), strict=True)},
            "method_result": "REJECTED_AT_CONTROL_SUPPORT_PREFLIGHT",
            "reason": "The measured source-space control support does not establish a continuous skin attachment field.",
            "deformation": "NOT_RUN_WITHOUT_EVIDENCED_WEIGHTS",
            "seam_and_volume_qa": "SOURCE_TOPOLOGY_MEASURED; DYNAMIC_NOT_APPLICABLE",
        }
    return {"format": "hmm.anatomy.skin-anchor-screen/1", "motion_sha256": digest(motion_path),
            "catalog_sha256": motion["catalog_sha256"], "trajectory_sha256": motion["trajectory_sha256"],
            "static_census_sha256": digest(census), "control_source_meshes_by_anchor": sources,
            "candidate_bone_fit_sha256": fit_sha,
            "proximity_cutoff_m": ATTACHMENT_PROXIMITY_M,
            "scope": "Same-version bone/skin vertex distances; coverage diagnostic only. Proximity does not supply attachment weights.",
            "cutoff_origin": "Existing atlas pectoralis engineering registration control proximity. Not a skin validity threshold.",
            "distance_quantiles": [0., .5, .95, 1.], "rows": rows}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("atlas", "motion", "census", "output"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--control-fit", type=Path)
    parser.add_argument("--control-fit-sha")
    args = parser.parse_args(sys.argv[sys.argv.index("--") + 1:])
    result = screen(args.atlas, args.motion, args.census, args.control_fit, args.control_fit_sha)
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(result, out, sort_keys=True, allow_nan=False, separators=(",", ":"))
        out.write("\n")
