"""Screen a bounded transfer from an authored MyoSuite rig to original BodyParts3D muscle surfaces."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

import numpy as np

from anatomy_lab import MAX_MESH_BYTES, canonical, digest, read_bounded
from audit_static import source_geometry
from human_models_mcp.atlas_registration import BONE_RMSE_LIMIT_M, rigid_fit
from moving.glb import BASIS, array, face_vectors, skin_geometry, skin_points, skin_tracks, unpack
from source_coverage import MAX_LEDGER_BYTES

FORMAT = "hmm.anatomy.source-skinning-screen/1"
METHOD = "NAMED_FJ_DONOR_RIGID_REST_FIT_AND_SPARSE_WEIGHT_TRANSFER"
FLOAT_POSITION_ATOL_M = 1e-6
FIT_ROTATION_MAX_DEG = 35
FIT_RELATIVE_P95 = .08
MAX_VERTICES = 24_000
MAX_STEP_M = .04
MIN_EDGE_RATIO = .5
MAX_EDGE_RATIO = 2.
RATE_RATIO_LIMIT = 2.5


def neighbours(points, target, k=1):
    """Bounded exact nearest vertices with stable, index-ordered tie breaking."""
    all_indices, all_distances = [], []
    for start in range(0, len(points), 96):
        batch = points[start:start + 96]
        delta = batch[:, None] - target
        distances = np.einsum("...i,...i->...", delta, delta)
        if k == 1:
            indices = distances.argmin(axis=1)[:, None]
        else:
            indices = distances.argsort(axis=1, kind="stable")[:, :k]
        all_indices.append(indices)
        all_distances.append(np.sqrt(np.take_along_axis(distances, indices, axis=1)))
    return np.concatenate(all_indices), np.concatenate(all_distances)


def sample(points, seed, maximum):
    return points[np.random.default_rng(seed).permutation(len(points))[:maximum]]


def fit_surface(points, target):
    left = sample(points, 343, 1024)
    right = sample(target, 343, 1024)
    a, b = left[::2], right[::2]
    rotation = np.eye(3)
    translation = b.mean(0) - a.mean(0)
    baseline = translation.copy()
    for _ in range(14):
        aligned = a @ rotation + translation
        ids, distance = neighbours(aligned, b)
        reverse, residual = neighbours(b, aligned)
        f = distance[:, 0] <= np.quantile(distance, .9)
        r = residual[:, 0] <= np.quantile(residual, .9)
        rotation, translation = rigid_fit(np.concatenate([a[f], a[reverse[r, 0]]]),
                                          np.concatenate([b[ids[f, 0]], b[r]]))
    fit = left[1::2] @ rotation + translation
    held = right[1::2]
    errors = [float(np.quantile(neighbours(a, b)[1], .95)) for a, b in ((fit, held), (held, fit))]
    shift = left[1::2] + baseline
    initial = [float(np.quantile(neighbours(a, b)[1], .95)) for a, b in ((shift, held), (held, shift))]
    transform = np.eye(4)
    transform[:3, :3] = rotation.T @ BASIS
    transform[:3, 3] = translation
    return transform, errors, initial, float(np.degrees(np.arccos(np.clip((np.trace(rotation) - 1) / 2, -1, 1))))


def transfer_weights(points, donor, ids, weights):
    nearest, distances = neighbours(points, donor, min(len(donor), 4))
    coefficients = 1 / np.maximum(distances, FLOAT_POSITION_ATOL_M) ** 2
    coefficients /= coefficients.sum(1, keepdims=True)
    active = np.unique(ids[weights > 0])
    combined = ids[nearest]
    mapped = weights[nearest] * coefficients[..., None]
    candidates = np.array([np.where(combined == joint, mapped, 0).sum(axis=(1, 2)) for joint in active]).T
    chosen = np.argsort(-candidates, axis=1, kind="stable")[:, :4]
    projected = np.take_along_axis(candidates, chosen, axis=1)
    discarded = float((1 - projected.sum(1)).max())
    projected /= projected.sum(1, keepdims=True)
    pad = ((0, 0), (0, 4 - chosen.shape[1]))
    return np.pad(active[chosen], pad).astype("u1"), np.pad(projected, pad).astype("<f4"), discarded


def geometry_metrics(points, faces, joints, weights, donor, deltas, floor):
    source_lengths = np.linalg.norm(points[faces] - points[faces[:, [1, 2, 0]]], axis=-1)
    original_normals = face_vectors(points, faces)
    nearest, _ = neighbours(points, donor[0])
    keys = np.unique(np.linspace(0, len(points) - 1, min(7, len(points)), dtype=int))
    framewise, probes = [], []
    prior = prior_target = None
    for delta in deltas:
        moved = skin_points(points, joints, weights, delta)
        baseline = skin_points(*donor, delta)
        vectors = face_vectors(moved, faces)
        normals = np.einsum("...ij,...j->...i", delta[joints[faces[:, 0]], :3, :3], original_normals[:, None])
        normals = (normals * weights[faces[:, 0], :, None]).sum(1)
        lengths = np.linalg.norm(moved[faces] - moved[faces[:, [1, 2, 0]]], axis=-1)
        length_ratio = lengths / source_lengths
        step = float(np.linalg.norm(moved - prior, axis=1).max()) if prior is not None else 0.
        target_step = float(np.linalg.norm(baseline - prior_target, axis=1).max()) if prior_target is not None else 0.
        framewise.append({
            "edge_ratio": [float(length_ratio.min()), float(length_ratio.max())],
            "fold_proxy_faces": int(np.count_nonzero(np.einsum("ij,ij->i", vectors, normals) <= 0)),
            "degenerate_faces": int(np.count_nonzero(np.linalg.norm(vectors, axis=1) < 1e-12)),
            "min_height_m": float(moved[:, 1].min() - floor),
            "donor_min_height_m": float(baseline[:, 1].min() - floor),
            "step_m": step, "donor_step_m": target_step,
            "distance_to_rest_nearest_donor_p95_m": float(np.quantile(
                np.linalg.norm(moved - baseline[nearest[:, 0]], axis=1), .95)),
        })
        if not np.isfinite(moved).all():
            raise ValueError("nonfinite weight transfer")
        probes.append((moved[keys] @ BASIS).tolist())
        prior, prior_target = moved, baseline
    return framewise, {"source_indices": keys.tolist(), "world_m": probes}


def screen(clip, expected, atlas, coverage, coverage_sha, output):
    motion_raw = read_bounded(clip / "motion.json", 1 << 20)
    ledger_raw = read_bounded(coverage, MAX_LEDGER_BYTES)
    if digest(motion_raw) != expected or digest(ledger_raw) != coverage_sha:
        raise ValueError("source skinning input SHA-256 differs")
    motion, ledger = map(json.loads, (motion_raw, ledger_raw))
    if ledger["motion_sha256"] != expected or ledger["catalog_sha256"] != motion["catalog_sha256"]:
        raise ValueError("source skinning ledger describes another atlas/replay")

    def load(name, limit):
        payload = read_bounded(clip / name, limit)
        if (len(payload), digest(payload)) != (motion["artifacts"][name]["bytes"], motion["artifacts"][name]["sha256"]):
            raise ValueError("source skinning artifact differs: " + name)
        return payload

    mesh_index = json.loads(load("coverage.json", 4 << 20))
    doc, blob = unpack(load("motion.glb", 32 << 20))
    clock = np.array([f["frame_time"] for f in motion["frames"]])
    deltas = skin_tracks(doc, blob, (clock - clock[0]).astype("<f4"))
    correspondences = {row["joint"]: row for row in mesh_index["bind_correspondences"]}
    midline = float(np.median([row["source_bind_glb"][0][3] for row in correspondences.values()
                               if row["target"] is not None and row["target"]["body"] == "pelvis"]))
    sources = defaultdict(list)
    for row in mesh_index["source_surfaces"]:
        if row["dataset"] == "myosuite":
            sources[row["fj_id"]].append(row)
    floor_node, = (node for node in doc["nodes"] if node["name"] == "World floor")
    floor_mesh, = doc["meshes"][floor_node["mesh"]]["primitives"]
    floor_points = array(doc, blob, floor_mesh["attributes"]["POSITION"])
    floor = float(floor_points[0, 1])
    if not np.isfinite(floor) or not np.all(floor_points[:, 1] == floor):
        raise ValueError("original muscle screening requires a flat verified display floor")
    output.mkdir()
    results = {}
    for row in ledger["rows"]:
        if row["layer"] != "muscle":
            continue
        fj = row["fj_id"]
        donors = sources[fj]
        result = {"source_sha256": row["source_sha256"], "method": METHOD, "status": "STATIC_REFERENCE",
                  "identity_status": row["identity_status"], "candidate_nodes": [r.get("node") for r in donors]}
        results[fj] = result
        if (row["identity_status"] != "EXACT_SOURCE_MATCH" or not row["renderable"]):
            result["reason"] = "SOURCE_IDENTITY_OR_DISPLAY_GEOMETRY_UNRESOLVED"
            continue
        if len(donors) != 1 or donors[0]["mode"] != "skinned_illustrative":
            result["reason"] = "NO_UNIQUE_USABLE_AUTHORED_DONOR_RIG"
            continue
        donor = donors[0]
        primary = next(claim for claim in row["identities"] if claim["source_id"] == "bp3d_43_primary")
        if (donor["fma_id"], donor["bp_id"], donor["name"]) != (
                primary["fma_id"], primary["bp_id"], f"{row['label']} [{fj}]"):
            result["reason"] = "DONOR_IDENTIFIER_LABEL_OR_SIDE_DIFFERS"
            continue
        raw = read_bounded(atlas / "meshes" / f"{fj}.obj", MAX_MESH_BYTES)
        if digest(raw) != row["source_sha256"] or len(raw) != row["source_bytes"]:
            raise ValueError(f"changed original OBJ: {fj}")
        raw_points, faces, qa = source_geometry(raw)
        if qa["bad_face_records"] or qa["zero_area_triangles"] or len(raw_points) > MAX_VERTICES:
            result["reason"] = "SOURCE_TOPOLOGY_OR_BOUNDED_VERTEX_BUDGET"
            continue
        target, joints, weights, _ = skin_geometry(doc, blob, donor["node"])
        if (not np.isfinite(target).all() or not np.isfinite(weights).all() or np.any(weights < 0)
                or not np.allclose(weights.sum(1), 1, rtol=0, atol=1e-6)):
            raise ValueError(f"invalid authored donor weights: {fj}")
        if len(target) < 8 or len(raw_points) < 8:
            result["reason"] = "INSUFFICIENT_SURFACE_SAMPLES"
            continue
        transform, error, initial, angle = fit_surface(raw_points @ BASIS.T / 1000, target)
        source_glb = (raw_points.astype(float) @ transform[:3, :3].T / 1000 + transform[:3, 3]).astype("<f4")
        tolerance = min(BONE_RMSE_LIMIT_M, FIT_RELATIVE_P95 * float(np.linalg.norm(np.ptp(target, axis=0))))
        centers = [np.median(target[:, 0]), np.median(source_glb[:, 0])]
        result.update(donor_node=donor["node"], donor_mesh_sha256=donor["source_mesh_sha256"],
                      source_m_to_donor_rest_glb_m=transform.tolist(), angle_deg=angle,
                      fit_p95_m=error, centroid_shift_p95_m=initial, fit_p95_limit_m=tolerance,
                      anchors=[correspondences[i]["target"] for i in donor["authored_joint_indices"]])
        if (max(error) > tolerance or max(error) > max(initial) + FLOAT_POSITION_ATOL_M
                or angle > FIT_ROTATION_MAX_DEG
                or (row["side"] in ("left", "right") and any(
                    (x - midline) * (1 if row["side"] == "left" else -1) <= 0 for x in centers))):
            result["reason"] = "HELD_OUT_SURFACE_OR_LATERALITY_FIT_REJECTED"
            continue
        ids, projected, discarded = transfer_weights(source_glb, target, joints, weights)
        framewise, probes = geometry_metrics(source_glb, faces, ids, projected, (target, joints, weights), deltas, floor)
        result.update(frames=framewise, probes=probes, discarded_weight_max=discarded)
        if discarded > .02 or any(
                frame["fold_proxy_faces"] or frame["degenerate_faces"]
                or frame["edge_ratio"][0] < MIN_EDGE_RATIO or frame["edge_ratio"][1] > MAX_EDGE_RATIO
                or frame["min_height_m"] < -5e-5
                or frame["step_m"] > max(MAX_STEP_M, RATE_RATIO_LIMIT * frame["donor_step_m"])
                or frame["distance_to_rest_nearest_donor_p95_m"] > max(2 * tolerance, .006)
                for frame in framewise):
            result["reason"] = "FRAMEWISE_DEFORMATION_OR_FLOOR_REJECTED"
            continue
        result.update(status="LOCAL_QA_PASS_COLLISION_PENDING", reason="REQUIRES_NATIVE_AND_SELF_INTERSECTION_QA")
        np.savez(output / f"{fj}.npz", positions=source_glb, faces=faces, joints=ids, weights=projected)
    receipt = {"format": FORMAT, "motion_sha256": expected, "trajectory_sha256": motion["trajectory_sha256"],
               "catalog_sha256": motion["catalog_sha256"], "state_sha256": [row["state_sha256"] for row in motion["frames"]],
               "source_ledger_sha256": coverage_sha, "donor_glb_sha256": motion["artifacts"]["motion.glb"]["sha256"],
               "frame": "BodyParts3D native metres -> donor rest glTF metres -> existing saved skin joint world matrices",
               "counts": dict(Counter(row["reason"] for row in results.values())), "rows": results}
    (output / "screen.json").write_bytes(canonical(receipt) + b"\n")
    print(receipt["counts"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("clip", "atlas", "coverage", "output"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--motion-sha", required=True)
    parser.add_argument("--coverage-sha", required=True)
    args = parser.parse_args()
    screen(args.clip, args.motion_sha, args.atlas, args.coverage, args.coverage_sha, args.output)
