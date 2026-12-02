"""Append independently screened original FJ bones to a pinned saved replay."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from anatomy_lab import MAX_CATALOG_BYTES, canonical, digest, read_bounded
from anchor_bindings import (
    ARTIFACT, DECISIONS, DISPLAY_LAYERS, LIMIT, AnchorObject, AnchorRegistry, mesh_extras, verify_anchors,
)
from anchor_kinematics import bone_correspondence, body_tracks, neutral_pose, rest_to_segment, verify_side
from audit_static import source_geometry
from batch_validation import METRES_TO_MM, geometry_source, same
from human_models_mcp.atlas_registration import BONE_RMSE_LIMIT_M
from human_models_mcp.scene_export import load_saved_run
from moving.glb import B4, Clip, array, face_vectors, unpack
from moving_transport import ARTIFACTS, WholeMotion
from regional_validation import geometry, pose, verified_obj


FLOOR_TOLERANCE_M = 0.00005
RIGID_QA_M = 1e-9
METHOD = "EXACT_ANATOMICAL_LABEL_LEVEL_AND_SIDE_BIDIRECTIONAL_RIGID_SURFACE_FIT"


def load(path, limit, expected):
    raw = read_bounded(path, limit)
    if digest(raw) != expected:
        raise ValueError(f"pinned original registration input differs: {path.name}")
    return json.loads(raw)


def write(path, value):
    with path.open("xb") as out:
        out.write(canonical(value) + b"\n")


def apply(points, matrix):
    return points @ matrix[:3, :3].T + matrix[:3, 3]


def mesh_comparison(points, faces, neutral, track, z_floor, native_vertices, geom, model, data):
    points = points.astype(float)
    rest = apply(points, neutral)
    edges = np.linalg.norm(points[faces] - points[faces[:, [1, 2, 0]]], axis=-1)
    reference_faces = face_vectors(points, faces)
    _, welded = np.unique(points, axis=0, return_inverse=True)
    welded = welded[faces]
    face_edges = np.concatenate([welded[:, [0, 1]], welded[:, [1, 2]], welded[:, [2, 0]]])
    _, edge_id, edges_per_pair = np.unique(np.sort(face_edges, axis=1), axis=0, return_inverse=True,
                                           return_counts=True)
    oriented = np.bincount(edge_id, weights=np.where(face_edges[:, 0] < face_edges[:, 1], 1, -1))
    closed = bool(np.all(edges_per_pair == 2) and np.all(oriented == 0))

    def volume(vertices):
        a, b, c = (vertices - vertices.mean(0))[faces].transpose(1, 0, 2)
        return float(np.einsum("ij,ij->", a, np.cross(b, c)) / 6)

    rest_volume = volume(points) if closed else None
    ref_body = pose(data.xmat[model.geom_bodyid[geom]], data.xpos[model.geom_bodyid[geom]])
    geom_local = np.linalg.solve(ref_body, pose(data.geom_xmat[geom], data.geom_xpos[geom]))
    iterations, novel_floor, previous = [], [], None
    for i, (body, matrix) in enumerate(track):
        moved = apply(points, matrix)
        native = apply(native_vertices, body @ geom_local)
        depths = [max(0., z_floor - y[:, 2].min()) for y in (rest, moved, native)]
        if depths[1] > max(FLOOR_TOLERANCE_M, depths[2] + FLOOR_TOLERANCE_M):
            novel_floor.append(i)
        lengths = np.linalg.norm(moved[faces] - moved[faces[:, [1, 2, 0]]], axis=-1)
        vectors = face_vectors(moved, faces)
        iterations.append({
            "edge_length_abs_error_m": float(np.max(np.abs(lengths - edges))),
            "closed_volume_relative_error": abs(volume(moved) / rest_volume - 1) if rest_volume else None,
            "triangle_flips": int(np.count_nonzero(np.sum(vectors * (reference_faces @ matrix[:3, :3].T), axis=1) <= 0)),
            "zero_area_faces": int(np.count_nonzero(~vectors.any(axis=1))),
            "finite": bool(np.isfinite(moved).all()),
            "floor_depth_m": dict(zip(("static", "rigid", "native_target"), map(float, depths), strict=True)),
            "static_attachment_drift_m": float(np.max(np.linalg.norm(moved - rest, axis=1))),
            "rigid_attachment_drift_m": 0.,
            "rigid_frame_step_m": float(np.max(np.linalg.norm(previous - moved, axis=1))) if i else 0.,
        })
        previous = moved
    return {
        "source_vertices": len(points), "source_triangles": len(faces),
        "topology": "CLOSED_EDGE_MANIFOLD" if closed else "OPEN_OR_NONMANIFOLD",
        "source_boundary_edges": int(np.count_nonzero(edges_per_pair == 1)),
        "source_nonmanifold_edges": int(np.count_nonzero(edges_per_pair > 2)),
        "source_signed_volume_m3": rest_volume, "new_floor_crossing_frames": novel_floor,
        "fit_landmark_drift": "NOT_MEASURED_NO_INDEPENDENT_LANDMARKS",
        "attachment_drift_basis": "Geometric points coplaced at registered neutral; rigid attachment is true by construction",
        "states": iterations,
    }


def graph_inputs(args, scene, sources):
    fit = load(args.fit, LIMIT, args.fit_sha)
    screen = load(args.screen, LIMIT, args.screen_sha)
    if (fit["source_catalog_sha256"] != scene["catalog_sha256"] or fit["motion_sha256"] != args.motion_sha
            or fit["model_sha256"] != scene["model"]["asset_sha256"] or fit["trajectory_sha256"] != scene["trajectory_sha256"]
            or screen["format"] != "hmm.anatomy.bone-screen/1" or screen["fit_sha256"] != args.fit_sha
            or screen["source_catalog_sha256"] != scene["catalog_sha256"] or screen["motion_sha256"] != args.motion_sha
            or screen["states"] != len(scene["frames"]) or screen["rows"].keys() != fit["rows"].keys()
            or not fit["rows"].keys() <= sources.keys()):
        raise ValueError("bone registration/surface QA describes a different source clip or run")
    return fit, screen


def fits_by_region(readiness):
    counters = defaultdict(Counter)
    for row in readiness["rows"]:
        if row["layer"] != "bone":
            continue
        candidate = row.get("native_geometry_candidate")
        if candidate:
            region = bone_correspondence(row["label"], row["side"], candidate["geom"])
            counters[region]["identified_candidates"] += 1
        else:
            counters["unmapped_bone_region"]["without_exact_named_target"] += 1
    return counters


def choose_representations(decisions, concept_inventory):
    """Allow one screened original per target only when all competing fits were tested."""
    groups = defaultdict(list)
    for fj, decision in decisions.items():
        groups[decision["object"]["anchor_geom"]].append(fj)
    for group in groups.values():
        fmas = {decisions[fj]["object"]["fma_id"] for fj in group}
        eligible = [fj for fj in group if not decisions[fj]["reasons"]]
        if len(group) == len(eligible) == 1 and len(concept_inventory[next(iter(fmas))]) == 1:
            continue
        unique = (len(group) > 1 and len(fmas) == len(eligible) == 1
                  and set(group) == concept_inventory[next(iter(fmas))])
        for fj in group:
            row = decisions[fj]
            row["representation_selection"] = {
                "screened_source_fj": group, "passing_source_fj": eligible,
                "method": "UNIQUE_FRAMEWISE_QA_SURVIVOR_OF_COMPLETE_CONCEPT_GROUP",
                "alias_authorized": False,
            }
            if not unique or fj != eligible[0]:
                row["reasons"].append("NONUNIQUE_SOURCE_CONCEPT_OR_NATIVE_TARGET")


def attach(args, destination):
    catalog_path = args.atlas / "catalog.json"
    catalog = load(catalog_path, MAX_CATALOG_BYTES, args.catalog_sha)
    sources = {row["fj_id"]: row for row in catalog["meshes"]}
    previous = WholeMotion(args.motion, args.motion_sha, args.run_root, args.catalog_sha, catalog=catalog_path)
    scene = previous.verified()
    inherited = previous.regional_registry(scene, previous.binding_registry(scene))
    batch = previous.batch_registry(scene, inherited)
    if ARTIFACT in scene["artifacts"] or batch is None:
        raise ValueError("anchor assembly requires an unchanged v3 source clip")
    bound_fj = {row.fj_id for group in inherited for row in group.organs}
    bound_fj.update(row.fj_id for group in batch[0].groups for row in group.organs)
    conflicts = {fj for group in batch[1]["groups"].values() for fj, row in group["records"].items()
                 if row["identity_status"] != "EXACT_SOURCE_MATCH"}
    fit, screen = graph_inputs(args, scene, sources)
    readiness = load(args.readiness, LIMIT, args.readiness_sha)
    if readiness["motion_sha256"] != args.motion_sha or readiness["catalog_sha256"] != args.catalog_sha:
        raise ValueError("bone readiness catalog or clip differs")
    by_region = fits_by_region(readiness)
    names = {row["fj_id"]: row for row in readiness["rows"]}
    source_concepts = defaultdict(set)
    for fj, row in sources.items():
        if names[fj]["layer"] == "bone":
            source_concepts[f"FMA{row['fma_id']}"].add(fj)
    run, model, data, _, _, states, times, qpos, spec, _ = load_saved_run(args.run_root / scene["run_id"])
    neutral = neutral_pose(model)
    floor_z = float(neutral.geom_xpos[model.geom("floor").id, 2])
    world_midline = neutral.xpos[model.body("pelvis").id, 1]
    body_poses = body_tracks(model, data, states, times, qpos, spec,
                             {model.body(trial["target_body"]).id for trial in fit["rows"].values()})
    with previous.open_artifact("motion.glb", scene) as (stream, meta):
        doc, blob = unpack(stream.read(meta["bytes"]))
    anim, = doc["animations"]
    clock, = {sampler["input"] for sampler in anim["samplers"]}
    if not np.array_equal(array(doc, blob, clock), (times - times[0]).astype("<f4")):
        raise ValueError("registered source GLB clock differs from recorded states")
    clip = Clip(times)
    clip.doc, clip.blob, clip.clock = doc, bytearray(blob), clock
    bones_material = clip.material("BodyParts3D 4.3 · illustrative bones", [.91, .79, .57])
    decisions, measurements, objects, tracks, candidates = {}, {}, {}, {}, {}
    for fj, trial in sorted(fit["rows"].items()):
        geom_name = trial["target_geom"]
        body_name = trial["target_body"]
        native = model.geom(geom_name).id
        body = model.body(body_name).id
        src = sources[fj]
        pair_screen = screen["rows"][fj]
        region = bone_correspondence(src["label"], src["side"], geom_name)
        counters = by_region[region]
        counters["attempted"] += 1
        v, f = geometry(model, native)
        if (model.geom_bodyid[native] != body or pair_screen["target_geom"] != geom_name
                or trial["source_sha256"] != src["sha256"] or pair_screen["source_sha256"] != src["sha256"]):
            raise ValueError(f"misidentified screened source or model anchor for {fj}")
        anchor = pose(neutral.xmat[body], neutral.xpos[body])
        rest = np.asarray(trial["source_mm_to_neutral_world_m"])
        source_local = rest_to_segment(anchor, rest)
        geom_rest = pose(neutral.geom_xmat[native], neutral.geom_xpos[native])
        if not same(geom_rest @ trial["source_mm_to_native_geom_m"], rest):
            raise ValueError(f"source fit and neutral geometry pose disagree: {fj}")
        row = AnchorObject(
            fj_id=fj, fma_id=f"FMA{src['fma_id']}", bp_id=src["bp_id"], source_id=src["source_id"], label=src["label"],
            side=src["side"], source_sha256=src["sha256"], layer="bone", region=region, anchor_body=body_name,
            anchor_geom=geom_name, anchor_geom_id=native,
            anchor_geometry_sha256=digest(v.tobytes() + f.tobytes()), node=0,
            source_mm_to_neutral_world_m=rest.tolist(), source_mm_to_anchor_m=source_local.tolist(),
        )
        reasons = []
        if fj in bound_fj or fj in conflicts:
            reasons.append("INHERITED_OR_CONFLICTING_IDENTITY")
        if "PRIOR_BONE_TRIAL_NOT_ACCEPTED" in names[fj]["reason_codes"]:
            reasons.append("PRIOR_BONE_TRIAL_NOT_ACCEPTED")
        fitted, baseline = trial["fitted_held_out"], trial["baseline_held_out"]
        if max(row["rms_m"] for row in fitted.values()) > BONE_RMSE_LIMIT_M:
            reasons.append("REGISTRATION_OUTSIDE_EXISTING_ENGINEERING_RMSE_LIMIT")
        if any(value["rms_m"] > baseline[axis]["rms_m"] for axis, value in fitted.items()):
            reasons.append("DIRECTIONAL_SURFACE_FIT_WORSE_THAN_CENTROID_SHIFT")
        if trial["rotation_angle_deg"] > 90:
            reasons.append("ROTATION_EXCEEDS_EXISTING_ENGINEERING_SANITY_BOUND")
        if pair_screen["frames_with_novel_surface_crossings"]:
            reasons.append("NOVEL_SURFACE_INTERSECTIONS_WITH_NATIVE_BONE")
        try:
            points, faces = geometry_source(row, src, args.atlas / "meshes")
        except ValueError as exc:
            reasons.append("SOURCE_IDENTITY_OR_GEOMETRY_REJECTED")
            decision_detail = str(exc)
        else:
            try:
                verify_side(src["side"], points, apply(v, geom_rest), world_midline)
            except ValueError as exc:
                reasons.append("SOURCE_OR_TARGET_PATIENT_SIDE_REJECTED")
                decision_detail = str(exc)
            else:
                decision_detail = None
            track = body_poses[body]
            world = track @ source_local @ METRES_TO_MM
            qc = mesh_comparison(points, faces, rest @ METRES_TO_MM, zip(track, world, strict=True),
                                 floor_z, v, native, model, neutral)
            measurements[fj] = qc
            if qc["new_floor_crossing_frames"]:
                reasons.append("POSE_EXCEEDS_REFERENCE_FLOOR_DEPTH")
            if any(not x["finite"] or x["triangle_flips"] or x["zero_area_faces"]
                   or x["edge_length_abs_error_m"] > RIGID_QA_M
                   or (x["closed_volume_relative_error"] or 0) > RIGID_QA_M for x in qc["states"]):
                reasons.append("RIGID_GEOMETRY_INVARIANT_REJECTED")
        decisions[fj] = {
            "reasons": reasons, "detail": decision_detail, "method": METHOD,
            "object": row.model_dump(mode="json", exclude={"node"}),
            "held_out_translation_only": baseline, "held_out_rigid_fit": fitted,
            "rotation_fit_deg": trial["rotation_angle_deg"], "native_crossing_qa": pair_screen,
            "independent_validation": "NOT_VALIDATED",
        }
        if "shared_neutral_source_fj" in trial:
            decisions[fj].update(method="COMMON_NEUTRAL_MULTIPART_BIDIRECTIONAL_RIGID_SURFACE_FIT",
                                 shared_neutral_source_fj=trial["shared_neutral_source_fj"],
                                 prior_individual_held_out=trial["individual_held_out"])
        if not reasons:
            candidates[fj] = row

    choose_representations(decisions, source_concepts)
    for fj, decision in decisions.items():
        state = "REJECTED_STATIC" if decision["reasons"] else "ACCEPTED_ILLUSTRATIVE"
        decision["status"] = state
        by_region[decision["object"]["region"]][state.casefold()] += 1
        if decision["reasons"]:
            continue
        row = candidates[fj]
        body_name, source_local = row.anchor_body, np.asarray(row.source_mm_to_anchor_m)
        body = model.body(body_name).id
        points, faces = geometry_source(row, sources[fj], args.atlas / "meshes")
        if body_name not in tracks:
            n = clip.node(f"BodyParts3D anchor {body_name}", extras={"layer": DISPLAY_LAYERS[row.layer],
                                                                  "anatomy_track_id": body_name}, children=[])
            clip.transforms(n, B4 @ body_poses[body])
            tracks[body_name] = {"body_id": body, "node": n, "body_to_world_m": body_poses[body].tolist()}
        node, _ = clip.mesh(fj, DISPLAY_LAYERS[row.layer], points, faces, bones_material, root=False, **mesh_extras(row))
        clip.doc["nodes"][node]["matrix"] = (source_local @ METRES_TO_MM).T.ravel().tolist()
        clip.doc["nodes"][tracks[body_name]["node"]]["children"].append(node)
        objects[fj] = row.model_copy(update={"node": node})
    if not objects:
        raise ValueError("no original bone passed source, rest and dynamic checks; retain the baseline clip")

    identity = {"catalog_sha256": args.catalog_sha, "trajectory_sha256": scene["trajectory_sha256"],
                "source_motion_sha256": args.motion_sha}
    decisions_packet = {**identity, "format": "hmm.anatomy.anchor-decisions/1", "source_version": "4.3",
                        "source_fit_sha256": args.fit_sha, "bone_screen_sha256": args.screen_sha,
                        "geometry_qa": "GEOMETRY_QA.json", "existing_rms_limit_m": BONE_RMSE_LIMIT_M,
                        "regions": dict(by_region), "rows": decisions}
    if "shared_rest" in fit:
        decisions_packet["shared_rest"] = fit["shared_rest"]
    write(destination / DECISIONS, decisions_packet)
    registry = AnchorRegistry(**identity, run_id=run["run_id"], model_sha256=scene["model"]["asset_sha256"],
                              model_recipe_sha256=run["artifacts"]["model_recipe.json"]["sha256"],
                              neutral_qpos_sha256=digest(neutral.qpos.astype("<f8").tobytes()),
                              decisions_sha256=digest((destination / DECISIONS).read_bytes()),
                              state_sha256=[f["state_sha256"] for f in scene["frames"]], tracks=tracks, objects=objects)
    write(destination / ARTIFACT, registry.model_dump(mode="json"))
    clip.finish(destination / "motion.glb")
    scene["anchor_parent_sha256"] = args.motion_sha
    scene["layers"]["BP3D_BONES"] = {"available": True, "mode": "RIGID_FOLLOW_ILLUSTRATIVE",
                                    "description": "Screened original BodyParts3D bones · NOT_VALIDATED"}
    for artifact, info in scene["artifacts"].items():
        if artifact == "motion.glb":
            continue
        with previous.open_artifact(artifact, scene) as (stream, _):
            raw = stream.read(info["bytes"])
        with (destination / artifact).open("xb") as out:
            out.write(raw)
    for artifact in ("motion.glb", ARTIFACT, DECISIONS):
        item = destination / artifact
        raw = read_bounded(item, ARTIFACTS.get(artifact, LIMIT))
        scene["artifacts"][artifact] = {"bytes": len(raw), "sha256": digest(raw)}
    write(destination / "motion.json", scene)
    finished = WholeMotion(destination / "motion.json", digest((destination / "motion.json").read_bytes()),
                           args.run_root, args.catalog_sha, catalog=catalog_path)
    verify_anchors(finished, finished.verified(), registry, bound_fj)
    print(f"{len(objects)} original FJ bone meshes, {len(tracks)} shared anchors, {len(states)} saved states; "
          f"retained {len(bound_fj)} prior bindings")
    return identity, previous, scene, inherited[0], batch, decisions, measurements


def add_methods(clip, output, measured):
    identity, previous, scene, cranial, batch, decisions, metrics = measured
    stem = {"format": "hmm.anatomy.method-comparison/1", **identity, "saved_states": len(scene["frames"]),
            "human_validation": "NOT_VALIDATED", "scientific_status": "EXPERIMENTAL_UNVERIFIED"}
    landmarks = "NOT_RUN_NO_IDENTIFIED_HOMOLOGOUS_ATTACHMENT_WEIGHTS_FOR_ORIGINAL_FJ"
    regions = {
        "head_neck": next(iter(cranial.organs)).fj_id,
        "thorax": next(row.fj_id for group in batch[0].groups if group.composite_fma == "FMA7088" for row in group.organs),
        "abdomen_lumbar_spine": "lumbar_spine", "pelvis": "pelvis",
        "upper_limb_shoulder": "shoulder", "lower_limb_foot": "foot",
    }
    packet = load(clip / ARTIFACT, LIMIT, scene["artifacts"][ARTIFACT]["sha256"])
    for key, target in regions.items():
        if target.startswith("FJ"):
            if key == "head_neck":
                f = next(iter(cranial.organs))
                artifact = "cranial-screen.json"
                registration = cranial.rest_registration.model_dump(mode="json")
                frames = np.asarray([row.source_m_to_world_m for row in cranial.frames])
            else:
                group = next(g for g in batch[0].groups if any(row.fj_id == target for row in g.organs))
                f = next(row for row in group.organs if row.fj_id == target)
                artifact = "regional-transform-qa.json"
                registration = group.rest_registration.model_dump(mode="json")
                frames = np.asarray(batch[0].tracks[group.track_id].body_to_world_m) @ np.asarray(
                    registration["source_mm_to_anchor_m"]) @ METRES_TO_MM
            src = next(row for row in json.loads(previous.catalog.read_bytes())["meshes"] if row["fj_id"] == target)
            if f.source_sha256 != src["sha256"]:
                raise ValueError("inherited representative geometry differs")
            raw = verified_obj(previous.catalog.parent / "meshes", src)
            points, triangles, _ = source_geometry(raw)
            points = points.astype(float) / 1000
            rest = np.asarray(registration["source_mm_to_neutral_world_m"]) @ METRES_TO_MM
            sample = points[np.linspace(0, len(points) - 1, min(64, len(points)), dtype=int)]
            projected = np.asarray([apply(sample, frame) for frame in frames])
            metrics_key = {
                "fresh_sampled_fixed_attachment_max_drift_m": float(np.linalg.norm(projected - apply(sample, rest), axis=-1).max()),
                "fresh_sampled_frame_step_m": float(np.linalg.norm(np.diff(projected, axis=0), axis=-1).max()),
                "sample_points": len(sample), "source_triangles": len(triangles),
                "prior_geometry_receipt": {"file": artifact, **scene["artifacts"][artifact]},
            }
            regions[key] = {"fj_id": target, "static": "COMPARED_AT_IDENTICAL_REGISTERED_NEUTRAL",
                            "rigid": "INHERITED_ILLUSTRATIVE", "metrics": metrics_key, "lbs": landmarks}
            continue
        trials = sorted(fj for fj, d in decisions.items() if d["object"]["region"] == target)
        fj = next((fj for fj in trials if fj in packet["objects"]), trials[0])
        values = metrics[fj]["states"]
        regions[key] = {
            "fj_id": fj, "static": "COMPARED_AT_IDENTICAL_REGISTERED_NEUTRAL", "rigid": decisions[fj]["status"],
            "lbs": landmarks, "metrics": {
                "max_static_attachment_drift_m": max(v["static_attachment_drift_m"] for v in values),
                "max_rigid_attachment_drift_m": max(v["rigid_attachment_drift_m"] for v in values),
                "max_rigid_frame_step_m": max(v["rigid_frame_step_m"] for v in values),
                "max_edge_length_abs_error_m": max(v["edge_length_abs_error_m"] for v in values),
                "new_floor_crossing_frames": metrics[fj]["new_floor_crossing_frames"],
                "native_crossing_frames": decisions[fj]["native_crossing_qa"]["frames_with_novel_surface_crossings"],
            },
        }
    stem["regions"] = regions
    stem["dual_quaternion_or_cage"] = "NOT_RUN_NO_INDEPENDENT_DEFORMATION_TARGET"
    write(output / "METHOD_COMPARISON.json", stem)
    write(output / "GEOMETRY_QA.json", {**identity, "format": "hmm.anatomy.anchor-geometry/1", "rows": metrics,
                                       "floor_tolerance_m": FLOOR_TOLERANCE_M, "rigid_tolerance": RIGID_QA_M,
                                       "limitations": ["Prior Blender native-neighbour BVH pairs are linked in anchor decisions.",
                                                       "No measured human landmarks, temporal tissue seams or self-intersection baseline for every source layer.",
                                                       "An atlas bone may overlap its model native counterpart by design."]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("atlas", "motion", "run-root", "fit", "screen", "readiness", "output", "evidence"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("catalog", "motion", "fit", "screen", "readiness"):
        parser.add_argument("--" + name + "-sha", required=True)
    args = parser.parse_args()
    if args.output.exists() or args.output.is_symlink():
        parser.error("new immutable clip requires a new output directory")
    with TemporaryDirectory(prefix=".anchor-clip-", dir=args.output.parent) as temp:
        destination = Path(temp) / "clip"
        destination.mkdir()
        measured = attach(args, destination)
        add_methods(destination, args.evidence, measured)
        destination.rename(args.output)


if __name__ == "__main__":
    main()
