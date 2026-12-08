"""Stage, screen and append a BodyParts3D right atrial wall to a saved palm replay."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import shutil

import mujoco as mj
import numpy as np

from anatomy_lab import MAX_CATALOG_BYTES, canonical, digest, read_bounded
from human_models_mcp.scene_export import load_saved_run, restore_state
from moving.glb import B4, Clip, array, unpack
from moving_transport import ARTIFACTS, WholeMotion
from organ_bindings import RegionalRegistry
from regional_validation import geometry, pose, verified_obj
from organ_motion import source_part


HEART = "FMA7088"
WALL = "FJ2439"
MEMBERSHIP = "bp3d_43_components"
REFERENCE = {
    "Sternum": ("FJ3178", "FJ3290"),
    **{f"thoracic{i}": (fj,) for i, fj in enumerate(
        ("FJ3166", "FJ3169", "FJ3171", "FJ3173", "FJ3174", "FJ3175"), 4)},
    **{f"Rib{i}L": (fj,) for i, fj in enumerate(
        ("FJ3231", "FJ3232", "FJ3233", "FJ3234", "FJ3235", "FJ3236"), 4)},
    **{f"Rib{i}R": (fj,) for i, fj in enumerate(
        ("FJ3340", "FJ3342", "FJ3344", "FJ3346", "FJ3347", "FJ3348"), 4)},
}
CAGE = ["Sternum", *(f"thoracic{i}" for i in range(1, 13)),
        *(f"Rib{i}{side}" for i in range(1, 13) for side in "LR")]
FIT_LIMITS = {"max_centroid_residual_m": .035, "min_convex_cage_vertex_fraction": .95,
              "new_cage_intersection_pairs": 0, "max_world_point_parity_m": .0001}
LIMITS = [
    "Rigid torso following is an illustration. Independent homologous landmarks and human validation are unavailable.",
    "This partial heart representation contains the original right atrial wall only.",
    "No heart contraction, respiration, flow, pressure, soft tissue deformation or patient anatomy is modelled.",
    "Thoracic surface centroids and the rib cage envelope are engineering proxies.",
]
SCALE = np.diag([.001, .001, .001, 1.])


def write(path, obj):
    with path.open("xb") as stream:
        stream.write(canonical(obj) + b"\n")


def place(transform, points):
    return points @ transform[:3, :3].T + transform[:3, 3]


def centroid(points, faces):
    a, b, c = points[faces].transpose(1, 0, 2)
    weights = np.linalg.norm(np.cross(b - a, c - a), axis=1)
    return np.average((a + b + c) / 3, axis=0, weights=weights), weights.sum()


def registration(source, target, names):
    # Proper BP3D native millimetre axes map to an upright native neutral model.
    basis = np.array([[0., -1., 0.], [1., 0., 0.], [0., 0., 1.]])
    a = np.asarray([source[name] @ basis.T for name in names])
    b = np.asarray([target[name] for name in names])
    sagittal = np.ix_([0, 2], [0, 2])
    u, _, vt = np.linalg.svd(((a - a.mean(0)).T @ (b - b.mean(0)))[sagittal])
    pitch = np.eye(3)
    pitch[sagittal] = vt.T @ np.diag([1, np.linalg.det(vt.T @ u.T)]) @ u.T
    rotation = pitch @ basis
    shift = (b - a @ pitch.T).mean(0)
    shift[1] = 0.
    return pose(rotation, shift)


def coverage(catalog, sources, atlas, atlas_sha):
    links = defaultdict(list)
    for link in catalog["components"]:
        if link["fma_id"] == 7088:
            links[link["fj_id"]].append(link)
    records = {}
    identities = defaultdict(list)
    for fj, membership in sorted(links.items()):
        source = sources.get(fj)
        if source is None:
            records[fj] = {"membership": membership, "status": "UNAVAILABLE_SOURCE_GEOMETRY"}
            continue
        verified_obj(atlas / "meshes", source)
        identity = (source["obj_concept_id"], source["obj_representation_id"])
        identities[identity].append(fj)
        conflict = source["identity_status"] != "MATCH" or source["bp_id"] != source["obj_representation_id"]
        records[fj] = {
            **{key: source[key] for key in ("fj_id", "fma_id", "bp_id", "obj_concept_id", "obj_representation_id",
                                           "label", "side", "identity_status", "source_id", "sha256", "bytes")},
            "membership": membership,
            "status": "ACCEPTED" if fj == WALL else "AMBIGUOUS_IDENTITY" if conflict else "OUTSIDE_SELECTED_SUBSET",
        }
    for same in identities.values():
        if len(same) > 1:
            for fj in same:
                records[fj]["same_fma_bp_other_fj"] = [other for other in same if other != fj]
    if WALL not in records or "same_fma_bp_other_fj" in records[WALL]:
        raise ValueError("right atrial wall representation missing or ambiguous")
    return {"format": "hmm.anatomy.region-coverage/1", "catalog_sha256": atlas_sha, "groups": {HEART: {
        "coverage": "PARTIAL", "accepted_fj": [WALL], "records": records,
        "status_counts": Counter(row["status"] for row in records.values()),
        "membership_sources": [r for r in catalog["sources"] if r["id"] in {MEMBERSHIP, "bp3d_43i_components"}],
        "full_intended_representation": "All source visual memberships for the chosen catalog scope.",
        "selected_representation": "Right atrial wall only. No source OBJ with primary identity FMA7088.",
        "source_overlap": "Triangle overlap screened for the selected mesh versus reference cage. Repeated FMA/BP identities do not establish mesh overlap.",
        "unknown_membership": "No inference beyond the two pinned membership tables.",
    }}}


def prepare(args):
    raw = read_bounded(args.atlas / "catalog.json", MAX_CATALOG_BYTES)
    atlas_sha, catalog = digest(raw), json.loads(raw)
    if atlas_sha != args.catalog_sha or catalog["manifest"]["version"] != "4.3":
        raise ValueError("pinned BodyParts3D catalog differs")
    previous = WholeMotion(args.motion, args.motion_sha, args.run_root, atlas_sha)
    scene = previous.verified()
    legacy = previous.binding_registry(scene)
    run_dir = args.run_root / scene["run_id"]
    run, model, data, _, _, states, times, qpos, spec, _ = load_saved_run(run_dir)
    if (legacy is None or "anatomy-regions.json" in scene["artifacts"]
            or scene["scenario_id"] not in {"pushup_flat_palm", "pushup_palms"}
            or run["scenario_id"] != scene["scenario_id"]
            or run["model"] != scene["model"] or run["scientific"]["acceptance"] != scene["acceptance"]
            or len(states) != 111 or model.nu != 700
            or [(i, digest(s.tobytes()), t) for i, (s, t) in enumerate(zip(states, times, strict=True))]
            != [(f["state_index"], f["state_sha256"], f["frame_time"]) for f in scene["frames"]]):
        raise ValueError("expected a verified palm replay with its cranial binding")
    sources = {record["fj_id"]: record for record in catalog["meshes"]}
    membership = coverage(catalog, sources, args.atlas, atlas_sha)
    wall, points, faces = source_part(args.atlas, sources, WALL)
    links = membership["groups"][HEART]["records"][WALL]["membership"]
    if (wall["obj_concept_id"] != "FMA9457" or wall["bp_id"] != wall["obj_representation_id"]
            or wall["side"] != "right" or not any(r["source_id"] == MEMBERSHIP and r["mapping"] == "part_of" for r in links)
            or points[:, 0].mean() >= 0):
        raise ValueError("right atrial wall identity, explicit membership or patient side differs")
    points /= 1000
    neutral = mj.MjData(model)
    mj.mj_forward(model, neutral)
    geoms = {name: model.geom(name).id for name in CAGE}
    native = {name: geometry(model, geom) for name, geom in geoms.items()}
    cage_pose = {name: [pose(neutral.geom_xmat[geom], neutral.geom_xpos[geom])] for name, geom in geoms.items()}
    atlas_cage = {fj: source_part(args.atlas, sources, fj)[1:] for fjs in REFERENCE.values() for fj in fjs}
    source_centers, target_centers = {}, {}
    for name, fjs in REFERENCE.items():
        centers, weights = zip(*(centroid(atlas_cage[fj][0] / 1000, atlas_cage[fj][1]) for fj in fjs), strict=True)
        source_centers[name] = np.average(centers, weights=weights, axis=0)
        vertices, triangles = native[name]
        target_centers[name] = centroid(place(cage_pose[name][0], vertices), triangles)[0]

    candidates = {}
    for key, body_name, geom_name, reference in (
            ("sternum_cage", "sternum", "Sternum", list(REFERENCE)),
            ("thoracic6_spine", "thoracic6", "thoracic6", [name for name in REFERENCE if name.startswith("thoracic")])):
        rest = registration(source_centers, target_centers, reference)
        body, geom = model.body(body_name).id, geoms[geom_name]
        if model.geom_bodyid[geom] != body:
            raise ValueError("reference geometry does not belong to the selected native body")
        anchor = pose(neutral.xmat[body], neutral.xpos[body])
        local = np.linalg.inv(anchor) @ rest
        residuals = {name: float(np.linalg.norm(place(rest, source_centers[name]) - target_centers[name]))
                     for name in REFERENCE}
        candidates[key] = {"anchor_body": body_name, "anchor_body_id": body, "anchor_geom": geom_name,
                           "anchor_geom_id": geom, "anchor_geometry_sha256": digest(
                               native[geom_name][0].tobytes() + native[geom_name][1].tobytes()),
                           "rest_registration": {
                               "method": "sagittal_rigid_fit_to_area_weighted_thoracic_surface_centroids",
                               "source_mm_to_neutral_world_m": (rest @ SCALE).tolist(),
                               "anchor_neutral_to_world_m": anchor.tolist(),
                               "source_mm_to_anchor_m": (local @ SCALE).tolist(),
                               "reference_source_sha256": {fj: sources[fj]["sha256"] for name in reference for fj in REFERENCE[name]},
                               "neutral_qpos_sha256": digest(neutral.qpos.astype("<f8").tobytes()),
                               "fit_metrics_m": residuals,
                           }, "frames": []}
    for i, t in enumerate(times):
        restore_state(model, data, states[i], spec, qpos[i], t)
        for name, g in geoms.items():
            cage_pose[name].append(pose(data.geom_xmat[g], data.geom_xpos[g]))
        for binding in candidates.values():
            b = binding["anchor_body_id"]
            local = np.asarray(binding["rest_registration"]["source_mm_to_anchor_m"]) @ np.linalg.inv(SCALE)
            binding["frames"].append({"state_index": i, "state_sha256": scene["frames"][i]["state_sha256"],
                                      "source_m_to_world_m": (pose(data.xmat[b], data.xpos[b]) @ local).tolist()})

    args.output.mkdir()
    write(args.output / "organ-coverage.json", membership)
    write(args.output / "candidates.json", {
        "format": "hmm.anatomy.region-candidates/1", "catalog_sha256": atlas_sha, "run_id": scene["run_id"],
        "source_motion_sha256": previous.sha, "trajectory_sha256": scene["trajectory_sha256"],
        "limits": FIT_LIMITS, "region": "thorax", "composite_fma": HEART, "fj_id": WALL,
        "source_sha256": wall["sha256"], "references": REFERENCE, "alternatives": candidates,
        "source_reference_records": {fj: sources[fj] for fj in atlas_cage},
    })
    arrays = {"organ_v": points, "organ_f": faces}
    for name, (v, f) in native.items():
        arrays.update({f"native_{name}_v": v, f"native_{name}_f": f, f"native_{name}_pose": cage_pose[name]})
    for fj, (v, f) in atlas_cage.items():
        arrays.update({f"atlas_{fj}_v": v / 1000, f"atlas_{fj}_f": f})
    np.savez_compressed(args.output / "screen-input.npz", **arrays)


def publish(args):
    raw = read_bounded(args.atlas / "catalog.json", MAX_CATALOG_BYTES)
    atlas_sha, catalog = digest(raw), json.loads(raw)
    if atlas_sha != args.catalog_sha:
        raise ValueError("pinned registration catalog differs")
    previous = WholeMotion(args.motion, args.motion_sha, args.run_root, atlas_sha)
    scene = previous.verified()
    legacy = previous.binding_registry(scene)
    stage = json.loads(read_bounded(args.stage / "candidates.json", 1 << 20))
    screen_raw = read_bounded(args.screen, ARTIFACTS["region-screen.json"])
    screen = json.loads(screen_raw)
    if (digest(screen_raw) != args.screen_sha or screen["format"] != "hmm.anatomy.region-screen/1"
            or screen["candidates_sha256"] != digest(read_bounded(args.stage / "candidates.json", 1 << 20))
            or any(stage[key] != expected or screen[key] != expected for key, expected in (
                ("source_motion_sha256", previous.sha), ("catalog_sha256", atlas_sha),
                ("trajectory_sha256", scene["trajectory_sha256"])))
            or stage["limits"] != FIT_LIMITS or legacy is None):
        raise ValueError("screen is stale or does not describe the pinned replay")
    selected = screen["accepted"].get(HEART)
    if not selected or selected["screen"] != "GEOMETRIC_SCREEN_PASS":
        raise ValueError("BLOCKED: no thoracic candidate passed the geometric screen")
    candidate = stage["alternatives"][selected["candidate"]]
    if selected["frames_sha256"] != digest(canonical(candidate["frames"])):
        raise ValueError("screened frame matrices differ")
    sources = {record["fj_id"]: record for record in catalog["meshes"]}
    row, points, faces = source_part(args.atlas, sources, WALL)
    if row["sha256"] != stage["source_sha256"]:
        raise ValueError("screened source geometry differs")
    organ = {"fj_id": WALL, "fma_id": f"FMA{row['fma_id']}", "bp_id": row["bp_id"],
             "composite_fma": HEART, "source_sha256": row["sha256"], "label": row["label"],
             "side": row["side"], "source_id": row["source_id"], "membership_source": MEMBERSHIP}
    with previous.open_artifact("motion.glb", scene) as (stream, _):
        doc, blob = unpack(stream.read(ARTIFACTS["motion.glb"]))
    anim, = doc["animations"]
    clock, = {s["input"] for s in anim["samplers"]}
    times = np.array([f["frame_time"] for f in scene["frames"]])
    if not np.array_equal(array(doc, blob, clock), (times - times[0]).astype("<f4")):
        raise ValueError("source GLB shared clock differs")
    clip = Clip(times)
    clip.doc, clip.blob, clip.clock = doc, bytearray(blob), clock
    material = clip.material("BodyParts3D right atrial wall", [.83, .15, .10])
    node, _ = clip.mesh(WALL, "ORGANS", points / 1000, faces, material, **organ,
                        region="thorax", coverage="PARTIAL", human_validation="NOT_VALIDATED",
                        display_status="RIGID_FOLLOW_ILLUSTRATIVE", scientific_status="EXPERIMENTAL_UNVERIFIED",
                        license="CC-BY-SA-2.1-JP", attribution="BodyParts3D © DBCLS")
    clip.transforms(node, B4 @ np.asarray([f["source_m_to_world_m"] for f in candidate["frames"]]))
    coverage_raw = read_bounded(args.stage / "organ-coverage.json", ARTIFACTS["organ-coverage.json"])
    packet = RegionalRegistry(catalog_sha256=atlas_sha, model_sha256=legacy.model_sha256,
                              model_recipe_sha256=legacy.model_recipe_sha256, run_id=scene["run_id"],
                              trajectory_sha256=scene["trajectory_sha256"], source_motion_sha256=previous.sha,
                              coverage_sha256=digest(coverage_raw), geometry_screen_sha256=digest(screen_raw),
                              regions=[{**candidate, "region": "thorax", "composite_fma": HEART,
                                        "composite_label": "Heart", "coverage": "PARTIAL",
                                        "recorded_fj_count": sum(any(r["source_id"] == MEMBERSHIP and r["mapping"] == "part_of"
                                                                     for r in v["membership"]) for v in json.loads(coverage_raw)
                                                                 ["groups"][HEART]["records"].values()),
                                        "limitations": LIMITS, "organs": [{**organ, "node": node}]}])
    args.output.mkdir()
    clip.finish(args.output / "motion.glb")
    for name in ("bindings.json", "cranial-screen.json"):
        with previous.open_artifact(name, scene) as (stream, _), (args.output / name).open("xb") as target:
            shutil.copyfileobj(stream, target)
    (args.output / "organ-coverage.json").write_bytes(coverage_raw)
    (args.output / "region-screen.json").write_bytes(screen_raw)
    write(args.output / "anatomy-regions.json", packet.model_dump(mode="json", exclude_none=True))
    with previous.open_artifact("coverage.json", scene) as (stream, _):
        summary = json.load(stream)
    summary["source_organs"].append(packet.regions[0].organs[0].model_dump(mode="json", exclude_none=True))
    summary["regional_binding_sha256"] = digest((args.output / "anatomy-regions.json").read_bytes())
    write(args.output / "coverage.json", summary)
    scene["parent_motion_sha256"] = previous.sha
    for name in ("motion.glb", "coverage.json", "anatomy-regions.json", "organ-coverage.json", "region-screen.json"):
        raw = read_bounded(args.output / name, ARTIFACTS[name])
        scene["artifacts"][name] = {"sha256": digest(raw), "bytes": len(raw)}
    write(args.output / "motion.json", scene)
    installed = WholeMotion(args.output / "motion.json", digest((args.output / "motion.json").read_bytes()),
                            args.run_root, atlas_sha, catalog=args.atlas / "catalog.json")
    installed.regional_registry(installed.verified(), legacy)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "publish"))
    for key in ("atlas", "motion", "run-root", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--catalog-sha", required=True)
    parser.add_argument("--motion-sha", required=True)
    parser.add_argument("--stage", type=Path)
    parser.add_argument("--screen", type=Path)
    parser.add_argument("--screen-sha")
    args = parser.parse_args()
    if args.operation == "publish" and not (args.stage and args.screen and args.screen_sha):
        parser.error("publish requires --stage, --screen and --screen-sha")
    (prepare if args.operation == "prepare" else publish)(args)
