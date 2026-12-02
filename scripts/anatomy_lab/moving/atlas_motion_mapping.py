"""Build an atlas-wide motion readiness ledger and measure candidate bone fits."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

import mujoco as mj
import numpy as np

from anatomy_lab import MAX_CATALOG_BYTES, MAX_MESH_BYTES, canonical, digest, read_bounded
from anchor_kinematics import bone_labels
from audit_static import source_geometry
from build import TRIAL_BONES, apply, clean_faces, geometry, geom_pose, write
from human_models_mcp.atlas import atlas_lock
from human_models_mcp.atlas_registration import nearest, rigid_fit
from human_models_mcp.scene_export import load_saved_run
from moving_transport import ARTIFACTS, WholeMotion


GROUPS = {50801: "brain", 7088: "heart", 7310: "left lung", 7309: "right lung"}


def source_points(atlas, row):
    fj = row["fj_id"]
    data = read_bounded(atlas / "meshes" / (fj + ".obj"), MAX_MESH_BYTES)
    if len(data) != row["bytes"] or digest(data) != row["sha256"]:
        raise ValueError("source mesh digest or length differs: " + fj)
    points, faces, info = source_geometry(data)
    if info["obj_version"] != "4.3" or info["bad_face_records"] or info["zero_area_triangles"] >= len(faces):
        raise ValueError("source mesh is unsuitable for fitting: " + fj)
    return points.astype(float)


def split(points, budget):
    # A deterministic disjoint vertex split measures repeatable surface agreement.
    indices = np.random.default_rng(343).permutation(len(points))[:2 * budget]
    return points[indices[::2]], points[indices[1::2]]


def distances(first, second):
    def summarize(values):
        return {"rms_m": float(np.sqrt(np.mean(values**2))), "p95_m": float(np.quantile(values, .95))}

    return {"source_to_native": summarize(nearest(first, second)[1]),
            "native_to_source": summarize(nearest(second, first)[1])}


def fit_groups(training, iterations=16):
    """Fit a proper rigid pose. Nearest neighbours are restricted to each named geometry."""
    rotation = np.eye(3)
    offset = np.mean([b.mean(0) - a.mean(0) for a, b in training], axis=0)
    for _ in range(iterations):
        source, target = [], []
        for a, b in training:
            aligned = a @ rotation + offset
            forward, df = nearest(aligned, b)
            reverse, dr = nearest(b, aligned)
            f, r = df <= np.quantile(df, .9), dr <= np.quantile(dr, .9)
            source.extend((a[f], a[reverse[r]]))
            target.extend((b[forward[f]], b[r]))
        rotation, offset = rigid_fit(np.concatenate(source), np.concatenate(target))
    return rotation, offset


def bone_fit(row, source, target, basis):
    a, ah = split(source @ basis.T / 1000, 192)
    b, bh = split(target, 192)
    if min(len(a), len(ah), len(b), len(bh)) < 3:
        raise ValueError("not enough vertices for train and held-out bone fit: " + row["fj_id"])
    shift = b.mean(0) - a.mean(0)
    rotation, offset = fit_groups([(a, b)])
    transform = np.eye(4)
    transform[:3, :3], transform[:3, 3] = rotation.T @ basis / 1000, offset
    return {
        "status": "EXPERIMENTAL_UNVERIFIED", "source_mm_to_neutral_world_m": transform.tolist(),
        "rotation_angle_deg": float(np.degrees(np.arccos(np.clip((np.trace(rotation) - 1) / 2, -1, 1)))),
        "vertex_counts": {"train": [len(a), len(b)], "held_out": [len(ah), len(bh)]},
        "baseline_held_out": distances(ah + shift, bh),
        "fitted_held_out": distances(ah @ rotation + offset, bh),
        "anatomical_landmarks": "NOT_AVAILABLE", "dynamic_neighbour_crossing_qa": "NOT_RUN",
    }


def thorax_fit(ribs, basis):
    """Hold out whole odd-numbered rib levels from a translation and rotation candidate."""
    groups = defaultdict(list)
    targets = {}
    for source, target, name in ribs:
        groups[name].append(source)
        targets[name] = target
    training, held = [], []
    for name, variants in sorted(groups.items()):
        # Equalize the contribution of each native rib, including alternate source FJ.
        points = np.concatenate([split(points, 48 // len(variants))[0] for _, points in variants])
        source = points @ basis.T / 1000
        target = split(targets[name], 48)[0]
        value = (name, [fj for fj, _ in variants], source, target)
        (training if int(name[3:-1]) % 2 == 0 else held).append(value)
    if not training or not held:
        return {"status": "NOT_RUN", "reason": "insufficient source ribs of both held and fit levels"}
    rotation, offset = fit_groups([(a, b) for _, _, a, b in training])
    transform = np.eye(4)
    transform[:3, :3], transform[:3, 3] = rotation.T @ basis / 1000, offset
    return {
        "status": "EXPERIMENTAL_UNVERIFIED", "source_mm_to_neutral_world_m": transform.tolist(),
        "fit_native_geoms": {name: ids for name, ids, _, _ in training},
        "held_out_ribs": {name: {"source_fj": ids, **distances(a @ rotation + offset, b)}
                          for name, ids, a, b in held},
        "organ_transport": "STATIC_REFERENCE",
        "missing": ["independent homologous mediastinal, pleural and hilar landmarks",
                    "non-rigid and whole-organ ground truth", "dynamic cage-to-organ crossing comparison"],
    }


def claims(row):
    return {key: row.get(key) for key in ("fma_id", "pinned_filename_fma_id", "obj_concept_id", "bp_id",
                                         "obj_representation_id", "identity_status")}


def native_actuator_links(path, expected, motion_sha, scene, model, source):
    data = read_bounded(path, 8 << 20)
    if digest(data) != expected:
        raise ValueError("muscle crosswalk SHA-256 differs")
    crosswalk = json.loads(data)
    rows = crosswalk["rows"]
    if (crosswalk["schema_version"] != "hmm.muscle.crosswalk/1"
            or crosswalk["source_model_sha256"] != scene["model"]["asset_sha256"]
            or crosswalk["anatomy_revision"] != scene["catalog_sha256"]
            or crosswalk["run_id"] != scene["run_id"] or crosswalk["trajectory_sha256"] != scene["trajectory_sha256"]
            or crosswalk["motion_sha256"] != motion_sha or len(rows) != model.nu
            or any(row["id"] != i or row["exact_name"] != model.actuator(i).name for i, row in enumerate(rows))):
        raise ValueError("muscle crosswalk does not describe the exact native actuator run")
    links = defaultdict(list)
    for row in rows:
        if row["status_axes"]["anatomical_concept"] != "REVIEWED_ANATOMICAL":
            continue
        for evidence in row["bodyparts3d"]:
            fj = evidence["mesh_id"]
            raw = source[fj]
            if (evidence["geometry_sha256"] != raw["sha256"] or evidence["fma_id"] != f"FMA{raw['fma_id']}"
                    or evidence["side"] != raw["side"]):
                raise ValueError("muscle concept evidence differs from the atlas: " + fj)
            links[fj].append({"id": row["id"], "name": row["exact_name"], "tendon": row["tendon_name"],
                              "relationship": row["relationship"], "scope": "REVIEWED_ANATOMICAL_CONCEPT"})
    return links, {"sha256": expected, "actuators": len(rows), "counts": crosswalk["counts"]}


def mapping(args):
    raw = read_bounded(args.atlas / "catalog.json", MAX_CATALOG_BYTES)
    catalog_sha = digest(raw)
    catalog = json.loads(raw)
    motion = WholeMotion(args.motion, args.motion_sha, args.run_root, catalog_sha)
    scene = motion.verified()
    bound = motion.binding_registry(scene)
    bound = {row.fj_id: row for row in bound.organs} if bound else {}
    with motion.open_artifact("coverage.json", scene) as (stream, _):
        coverage = json.loads(stream.read(ARTIFACTS["coverage.json"]))
    cranial = {}
    if "cranial-screen.json" in scene["artifacts"]:
        with motion.open_artifact("cranial-screen.json", scene) as (stream, _):
            cranial = json.loads(stream.read(ARTIFACTS["cranial-screen.json"]))["rows"]
    census_raw = read_bounded(args.census, 12 << 20)
    census = json.loads(census_raw)
    if digest(census_raw) != args.census_sha or census["catalog_sha256"] != catalog_sha:
        raise ValueError("static census bytes or source catalog differs")
    audited = {row["fj_id"]: row for row in census["rows"]}
    source = {row["fj_id"]: row for row in catalog["meshes"]}
    if not len(source) == len(catalog["meshes"]) == len(audited) == census["expected_fj"] or set(source) != set(audited):
        raise ValueError("census and atlas inventory differ")
    run_path = args.run_root / scene["run_id"]
    run_manifest = json.loads(read_bounded(run_path / "manifest.json", 1 << 20))
    for name in ("model_recipe.json", "series.csv", "contact_manifest.json"):
        if name in run_manifest["artifacts"] and digest(read_bounded(run_path / name, 16 << 20)) != (
                run_manifest["artifacts"][name]["sha256"]):
            raise ValueError("saved input content differs: " + name)
    run, model, *_ = load_saved_run(run_path)
    if run["model"] != scene["model"] or run["scientific"]["acceptance"] != scene["acceptance"]:
        raise ValueError("native replay model or acceptance differs")
    links, muscle = {}, None
    if args.crosswalk:
        links, muscle = native_actuator_links(
            args.crosswalk, args.crosswalk_sha, args.motion_sha, scene, model, source)
    neutral = mj.MjData(model)
    mj.mj_forward(model, neutral)
    basis = np.asarray(atlas_lock()["source_coordinates"]["world_basis"])
    if not np.array_equal(basis @ basis.T, np.eye(3)) or np.linalg.det(basis) != 1:
        raise ValueError("atlas frame is not a proper orthonormal basis")

    native = {row["name"]: row for row in coverage["native_bones"]}
    if len(native) != len(coverage["native_bones"]):
        raise ValueError("duplicate native geometry labels")
    overlays, membership = defaultdict(list), defaultdict(set)
    for row in coverage["source_surfaces"]:
        if (fj := row.get("fj_id")) in source and row.get("node") is not None and row.get("fma_id") == (
                f"FMA{source[fj]['fma_id']}"):
            overlays[fj].append({"dataset": row["dataset"], "node": row["node"],
                                 "source_mesh_sha256": row["source_mesh_sha256"], "mode": row["mode"]})
    for row in catalog["components"]:
        if row["fma_id"] in GROUPS and row["source_id"] == "bp3d_43_components":
            membership[row["fj_id"]].add(row["fma_id"])
    aliases = bone_labels()
    same_fma = Counter(row["fma_id"] for fj, row in source.items() if audited[fj]["layer"] == "bone")
    rows, fits, ribs, rib_alternates, rib_representation_conflicts = [], {}, [], [], []
    for fj, raw in sorted(source.items()):
        original = audited[fj]
        if raw["sha256"] != original["source_sha256"] or original["status"]["SHA_VERIFIED"] != "PASS":
            raise ValueError("unverified source FJ: " + fj)
        layer = original["layer"]
        conflicts = []
        if raw["identity_status"] != "MATCH" or original.get("conflicting_fma_claims"):
            conflicts.append("FMA_IDENTITY_CONFLICT")
        if raw["bp_id"] != raw["obj_representation_id"]:
            conflicts.append("BP_REPRESENTATION_CONFLICT")
        if fj in TRIAL_BONES:
            conflicts.append("PRIOR_BONE_TRIAL_NOT_ACCEPTED")
        row = {"fj_id": fj, "source_sha256": raw["sha256"], "label": raw["label"], "identity_claims": claims(raw),
               "layer": layer, "side": raw["side"], "static_mode": "STATIC_REFERENCE",
               "static_geometry_status": original["status"]["MESH_VALID"],
               "motion_binding": "UNMAPPED", "motion_display": "NOT_ANIMATED",
               "related_motion_assets": overlays[fj], "reason_codes": conflicts,
               "review_composite_fma_43": [f"FMA{k}" for k in sorted(membership[fj])]}
        if fj in links:
            row["related_native_actuators"] = links[fj]
        guess = aliases.get(raw["label"].casefold()) if layer == "bone" else None
        if fj in bound:
            if bound[fj].source_sha256 != raw["sha256"] or conflicts:
                raise ValueError("active binding differs from atlas identity")
            row.update(motion_binding="EXPERIMENTAL_UNVERIFIED", motion_display="RIGID_FOLLOW_ILLUSTRATIVE",
                       binding_node=bound[fj].node)
        elif fj in cranial:
            row["motion_binding"] = "EXPERIMENTAL_UNVERIFIED"
            conflicts.append(cranial[fj]["screen"])
        elif guess and guess[0] in native and (guess[1] is None or guess[1] == raw["side"]):
            geom = native[guess[0]]
            g = model.geom(geom["name"]).id
            if g != geom["geom_id"] or model.body(model.geom_bodyid[g]).name != geom["body"]:
                raise ValueError("candidate target replay identity differs: " + geom["name"])
            row["native_geometry_candidate"] = {
                "geom": geom["name"], "body": geom["body"], "geom_id": g,
                "method": "EXACT_ANATOMICAL_LABEL_LEVEL_AND_SIDE", "status": "CANDIDATE"}
            if same_fma[raw["fma_id"]] > 1:
                conflicts.append("MULTIPLE_SOURCE_REPRESENTATIONS")
            allow_fit = not {"FMA_IDENTITY_CONFLICT", "BP_REPRESENTATION_CONFLICT"}.intersection(conflicts)
            rib = geom["name"].startswith("Rib") and "FMA_IDENTITY_CONFLICT" not in conflicts
            if allow_fit or rib:
                points = source_points(args.atlas, raw)
                v, f = geometry(model, model.geom_dataid[g])
                f = clean_faces(v, f)
                if digest(v.tobytes() + f.tobytes()) != geom["source_mesh_sha256"]:
                    raise ValueError("candidate native geometry bytes differ: " + geom["name"])
                target = apply(geom_pose(neutral, g), v)
            if rib:
                rib_alternates.append(((fj, points), target, geom["name"]))
                if allow_fit:
                    ribs.append(((fj, points), target, geom["name"]))
                else:
                    rib_representation_conflicts.append(fj)
            if allow_fit:
                result = bone_fit(raw, points, target, basis)
                local = np.linalg.inv(geom_pose(neutral, g)) @ result["source_mm_to_neutral_world_m"]
                fits[fj] = {"target_geom": geom["name"], "target_body": geom["body"],
                            "source_sha256": raw["sha256"], "source_mm_to_native_geom_m": local.tolist(), **result}
                row.update(motion_binding="EXPERIMENTAL_UNVERIFIED", registration_fit_id=fj)
                conflicts.append("INDEPENDENT_LANDMARKS_AND_NEIGHBOUR_QA_REQUIRED")
        elif overlays[fj]:
            conflicts.append("RELATED_DISPLAY_MESH_ONLY")
        else:
            conflicts.append("NO_EVIDENCED_SOURCE_TO_RIG_REGISTRATION")
        if fj in cranial:
            if cranial[fj]["source_sha256"] != raw["sha256"]:
                raise ValueError("cranial screen mesh digest differs")
            row["geometric_screen"] = cranial[fj]["screen"]
        rows.append(row)
    ledger = {"format": "hmm.anatomy.motion-readiness/1", "catalog_sha256": catalog_sha,
              "motion_sha256": args.motion_sha, "run_id": scene["run_id"], "trajectory_sha256": scene["trajectory_sha256"],
              "model_sha256": scene["model"]["asset_sha256"], "source_fj_count": len(rows),
              "static_census_sha256": args.census_sha, "rows": rows}
    if muscle:
        ledger["native_muscle_crosswalk_sha256"] = muscle["sha256"]
    fit_receipt = {
        "source_catalog_sha256": catalog_sha, "model_sha256": ledger["model_sha256"],
        "motion_sha256": args.motion_sha, "trajectory_sha256": scene["trajectory_sha256"],
        "coordinate_frame": "BodyParts3D native millimetres to compiled neutral MuJoCo Z-up metres",
        "fit": "Rigid nearest-surface hypothesis. Held-out vertices are not independent anatomical landmarks.",
        "rows": fits, "thorax_cross_validation": thorax_fit(ribs, basis),
        "thorax_bp_sensitivity": {"scope": "Geometry-only sensitivity including disputed BP representations",
                                 "bp_representation_conflicts": rib_representation_conflicts,
                                 **thorax_fit(rib_alternates, basis)},
    }
    fit_raw = json.dumps(fit_receipt, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    dynamic_counts = None
    if args.bone_screen:
        screen_raw = read_bounded(args.bone_screen, 4 << 20)
        screen = json.loads(screen_raw)
        if (digest(screen_raw) != args.bone_screen_sha or screen["format"] != "hmm.anatomy.bone-screen/1"
                or screen["fit_sha256"] != digest(fit_raw) or screen["motion_sha256"] != args.motion_sha
                or screen["source_catalog_sha256"] != catalog_sha or screen["states"] != len(scene["frames"])
                or screen["rows"].keys() != fits.keys()):
            raise ValueError("bone collision evidence does not describe these exact source-to-rig fits")
        for row in rows:
            if current := screen["rows"].get(row["fj_id"]):
                if current["source_sha256"] != row["source_sha256"]:
                    raise ValueError("bone collision evidence source mesh differs")
                row["geometric_screen"] = current["screen"]
                row["frames_with_novel_surface_crossings"] = len(current["frames_with_novel_surface_crossings"])
                row["reason_codes"].remove("INDEPENDENT_LANDMARKS_AND_NEIGHBOUR_QA_REQUIRED")
                row["reason_codes"].append("INDEPENDENT_LANDMARKS_REQUIRED")
        ledger["bone_screen_sha256"] = args.bone_screen_sha
        dynamic_counts = dict(Counter(row["screen"] for row in screen["rows"].values()))
    args.output.mkdir()
    (args.output / "MOTION_READINESS.json").write_bytes(canonical(ledger) + b"\n")
    (args.output / "BONE_REGISTRATION_QA.json").write_bytes(fit_raw)
    write(args.output / "MAPPING_SUMMARY.json", {
        "source_fj_count": len(rows), "native_bone_geometries": len(native),
        "native_geometry_candidates": sum("native_geometry_candidate" in row for row in rows),
        "unique_candidate_geometries": len({row["native_geometry_candidate"]["geom"]
                                           for row in rows if "native_geometry_candidate" in row}),
        "bone_fits": len(fits),
        "bone_dynamic_screen": dynamic_counts,
        "with_related_overlays": sum(bool(row["related_motion_assets"]) for row in rows),
        "with_reviewed_actuator_links": len(links), "muscle_crosswalk": muscle,
        "display_counts": dict(Counter(row["motion_display"] for row in rows)),
        "reasons": dict(Counter(reason for row in rows for reason in row["reason_codes"])),
        "layers": {layer: dict(Counter(row["motion_display"] for row in rows if row["layer"] == layer))
                   for layer in sorted({row["layer"] for row in rows})},
    })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("atlas", "motion", "run-root", "census", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    for key in ("motion-sha", "census-sha"):
        parser.add_argument("--" + key, required=True)
    for option in ("crosswalk", "bone-screen"):
        parser.add_argument("--" + option, type=Path)
        parser.add_argument("--" + option + "-sha")
    args = parser.parse_args()
    if bool(args.crosswalk) != bool(args.crosswalk_sha):
        parser.error("muscle crosswalk and its SHA-256 are required together")
    if bool(args.bone_screen) != bool(args.bone_screen_sha):
        parser.error("bone collision screen and its SHA-256 are required together")
    mapping(args)
