"""Append a screened batch of original BP3D meshes to an immutable saved MotionScene."""

import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from anatomy_lab import MAX_CATALOG_BYTES, digest, read_bounded  # noqa: E402
from batch_validation import METRES_TO_MM, geometry_source, same  # noqa: E402
from moving.glb import B4, Clip, array, unpack  # noqa: E402
from moving_transport import ARTIFACTS, WholeMotion  # noqa: E402
from organ_bindings import BatchObject, BatchRegistry  # noqa: E402
from regional_census import summarize  # noqa: E402
from visceral_motion import write  # noqa: E402


QA_ARTIFACTS = {"regional-transform-qa.json": "TRANSFORM_QA.json", "regional-overlap.json": "SOURCE_OVERLAP.json",
                "regional-boundary-qa.json": "REGIONAL_BOUNDARY_QA.json"}
LIMITATIONS = ["Source surfaces follow two illustrative rigid registrations. Human validation is unavailable.",
               "Thoracic centroid fits and surface intersections are engineering proxies.",
               "No contraction, respiration, blood flow or deformation is modelled.",
               "Lung selections contain bronchial surfaces only. Parenchyma and moving skin are unavailable."]
COLORS = {"left": [.57, .70, .82], "right": [.29, .64, .72], "unknown": [.94, .46, .24]}


def load(path, maximum, expected=None):
    raw = read_bounded(path, maximum)
    if expected and digest(raw) != expected:
        raise ValueError(f"pinned assembly input differs: {path.name}")
    return json.loads(raw)


def track_node(clip, tracks, candidate, source_poses):
    key = candidate["anchor_body"]
    local = np.asarray(candidate["rest_registration"]["source_mm_to_anchor_m"]) @ METRES_TO_MM
    matrices = source_poses @ np.linalg.inv(local)
    if key in tracks:
        if not same(tracks[key]["body_to_world_m"], matrices):
            raise ValueError("shared track candidates disagree on the compiled body pose")
        return tracks[key]["node"], local
    node = clip.node(f"Anatomy frame {key}", children=[], extras={"layer": "ORGANS", "regional_track_id": key})
    clip.transforms(node, B4 @ matrices)
    tracks[key] = {"body_id": candidate["anchor_body_id"], "geom": candidate["anchor_geom"],
                   "geom_id": candidate["anchor_geom_id"], "geometry_sha256": candidate["anchor_geometry_sha256"],
                   "node": node, "body_to_world_m": matrices.tolist()}
    return node, local


def assemble(args, destination):
    catalog_path = args.atlas / "catalog.json"
    catalog = load(catalog_path, MAX_CATALOG_BYTES, args.catalog_sha)
    sources = {row["fj_id"]: row for row in catalog["meshes"]}
    previous = WholeMotion(args.motion, args.motion_sha, args.run_root, args.catalog_sha, catalog=catalog_path)
    scene = previous.verified()
    legacy = previous.binding_registry(scene)
    legacy_regions = previous.regional_registry(scene, legacy)
    if previous.batch_registry(scene, legacy_regions) or legacy is None:
        raise ValueError("assembly requires an unmodified legacy source clip")
    census = load(args.census, ARTIFACTS["regional-census.json"])
    plan = load(args.plan, 1 << 20)
    screen = load(args.qa / "TRANSFORM_QA.json", ARTIFACTS["regional-transform-qa.json"], args.screen_sha)
    stage = load(args.candidates, 2 << 20, screen["candidates_sha256"])
    if (screen["format"] != "hmm.anatomy.regional-screen/1" or screen["baseline_motion_sha256"] != previous.sha
            or screen["catalog_sha256"] != args.catalog_sha or screen["trajectory_sha256"] != scene["trajectory_sha256"]
            or digest(args.census.read_bytes()) != screen["census_sha256"]
            or digest(args.plan.read_bytes()) != screen["plan_sha256"] or plan["limits"] != screen["limits"]):
        raise ValueError("screen is stale or inconsistent with the pinned census, plan or saved run")
    if not screen["selected"]:
        raise ValueError("no multi-FJ group passed geometric screening")
    with previous.open_artifact("motion.glb", scene) as (stream, _):
        doc, blob = unpack(stream.read(ARTIFACTS["motion.glb"]))
    times = np.array([row["frame_time"] for row in scene["frames"]])
    anim, = doc["animations"]
    clock, = {s["input"] for s in anim["samplers"]}
    if not np.array_equal(array(doc, blob, clock), (times - times[0]).astype("<f4")):
        raise ValueError("source GLB clock differs")
    clip = Clip(times)
    clip.doc, clip.blob, clip.clock = doc, bytearray(blob), clock
    tracks, groups = {}, []
    fingerprints = [row["state_sha256"] for row in scene["frames"]]
    inherited = {row.fj_id: row for region in legacy_regions for row in region.organs}
    for fma, details in sorted(plan["groups"].items()):
        ledger = census["groups"][fma]
        for fj in details["parts"]:
            if ledger["records"][fj]["identity_status"] != "EXACT_SOURCE_MATCH":
                raise ValueError("assembly candidate identity is disputed")
            ledger["records"][fj].update(evidence_class="CANDIDATE_RIGID_BINDING",
                                         motion_reason="Candidate was not promoted after geometric screening.")
        for fj, row in ledger["records"].items():
            if fj in inherited and inherited[fj].composite_fma == fma:
                row.update(evidence_class="ACCEPTED_ILLUSTRATIVE_BINDING", confidence="ILLUSTRATIVE_ONLY",
                           motion_status="RIGID_FOLLOW_ILLUSTRATIVE", motion_reason="Inherited exact v2 binding.")
        if fma not in screen["selected"]:
            continue
        name = screen["selected"][fma]
        candidate = stage["alternatives"][name]
        frames = candidate["frames"]
        if (not screen["group_scores"][fma][name]["pass"] or [f["state_sha256"] for f in frames] != fingerprints
                or [f["state_index"] for f in frames] != list(range(len(fingerprints)))
                or set(details["existing"]) != set(details["parts"]) & inherited.keys()
                or details["region"] != ledger["region"]):
            raise ValueError("screened cohort no longer matches its saved states, region or inherited components")
        node, local = track_node(clip, tracks, candidate, np.asarray([f["source_m_to_world_m"] for f in frames]))
        organs = []
        color = COLORS[ledger["concept"]["side"]]
        material = clip.material(f"BodyParts3D {details['label']}", color)
        for fj in sorted(details["parts"]):
            ledger["records"][fj].update(evidence_class="ACCEPTED_ILLUSTRATIVE_BINDING", confidence="ILLUSTRATIVE_ONLY",
                                         motion_status="RIGID_FOLLOW_ILLUSTRATIVE",
                                         motion_reason="Inherits exact v2 binding." if fj in inherited
                                         else f"Passed batch engineering screens on {candidate['anchor_body']}.")
            if fj in inherited:
                continue
            source = sources[fj]
            row = BatchObject(fj_id=fj, fma_id=f"FMA{source['fma_id']}", bp_id=source["bp_id"],
                              source_id=source["source_id"], label=source["label"], side=source["side"],
                              source_sha256=source["sha256"], composite_fma=fma,
                              membership_source="bp3d_43_components", node=len(doc["nodes"]))
            points, triangles = geometry_source(row, source, args.atlas / "meshes")
            identity = row.model_dump(mode="json", exclude={"node"}, exclude_none=True)
            child, _ = clip.mesh(fj, "ORGANS", points, triangles, material, root=False, **identity,
                                 region=details["region"], coverage="PARTIAL", human_validation="NOT_VALIDATED",
                                 scientific_status="EXPERIMENTAL_UNVERIFIED", license="CC-BY-SA-2.1-JP",
                                 attribution="BodyParts3D © DBCLS")
            doc["nodes"][child]["matrix"] = local.T.ravel().tolist()
            doc["nodes"][node]["children"].append(child)
            organs.append(row)
        groups.append({"region": details["region"], "composite_fma": fma, "composite_label": details["label"],
                       "coverage": "PARTIAL", "track_id": candidate["anchor_body"], "screen_candidate": name,
                       "source_membership_basis": details["anatomical_basis"], "recorded_fj_count": len(ledger["records"]),
                       "rest_registration": candidate["rest_registration"], "inherited_fj": details["existing"],
                       "organs": organs})
    census["initial_census_sha256"] = screen["census_sha256"]
    census["geometry_screen_sha256"] = args.screen_sha
    census["source_motion_sha256"] = previous.sha
    summarize(census)
    write(destination / "regional-census.json", census)
    for name, file in QA_ARTIFACTS.items():
        (destination / name).write_bytes(read_bounded(args.qa / file, ARTIFACTS[name]))
    hashes = {name: digest((destination / name).read_bytes()) for name in (*QA_ARTIFACTS, "regional-census.json")}
    packet = BatchRegistry(catalog_sha256=previous.atlas_sha, model_sha256=legacy.model_sha256,
                           model_recipe_sha256=legacy.model_recipe_sha256, run_id=scene["run_id"],
                           trajectory_sha256=scene["trajectory_sha256"], source_motion_sha256=previous.sha,
                           state_sha256=fingerprints, tracks=tracks, groups=groups, limitations=LIMITATIONS,
                           coverage_sha256=hashes["regional-census.json"], geometry_screen_sha256=args.screen_sha,
                           overlap_sha256=hashes["regional-overlap.json"], boundary_sha256=hashes["regional-boundary-qa.json"])
    write(destination / "anatomy-batch.json", packet.model_dump(mode="json", exclude_none=True))
    clip.finish(destination / "motion.glb")
    with previous.open_artifact("coverage.json", scene) as (stream, _):
        summary = json.load(stream)
    summary["source_organs"].extend(row.model_dump(mode="json", exclude_none=True)
                                    for group in packet.groups for row in group.organs)
    summary["batch_binding_sha256"] = digest((destination / "anatomy-batch.json").read_bytes())
    write(destination / "coverage.json", summary)
    for name in scene["artifacts"].keys() - {"motion.glb", "coverage.json"}:
        with previous.open_artifact(name, scene) as (stream, _):
            (destination / name).write_bytes(stream.read(ARTIFACTS[name]))
    scene["regional_batch_parent_sha256"] = previous.sha
    for path in sorted(destination.iterdir()):
        raw = read_bounded(path, ARTIFACTS[path.name])
        scene["artifacts"][path.name] = {"sha256": digest(raw), "bytes": len(raw)}
    write(destination / "motion.json", scene)
    installed = WholeMotion(destination / "motion.json", digest((destination / "motion.json").read_bytes()),
                            args.run_root, previous.atlas_sha, catalog=catalog_path)
    verified = installed.verified()
    installed.batch_registry(verified, installed.regional_registry(verified, installed.binding_registry(verified)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("atlas", "motion", "run-root", "output", "census", "candidates", "plan", "qa"):
        parser.add_argument("--" + key, type=Path, required=True)
    for key in ("catalog-sha", "motion-sha", "screen-sha"):
        parser.add_argument("--" + key, required=True)
    args = parser.parse_args()
    if args.output.exists() or args.output.is_symlink():
        parser.error("new immutable clip requires a new output path")
    with TemporaryDirectory(prefix=".anatomy-batch-", dir=args.output.parent) as directory:
        stage = Path(directory) / "clip"
        stage.mkdir()
        assemble(args, stage)
        stage.rename(args.output)


if __name__ == "__main__":
    main()
