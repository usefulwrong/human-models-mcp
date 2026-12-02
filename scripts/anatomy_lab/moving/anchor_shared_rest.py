"""Evaluate a common neutral registration for intersecting original bone fits."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from anatomy_lab import MAX_CATALOG_BYTES, read_bounded
from anchor_kinematics import neutral_pose
from atlas_motion_mapping import distances, fit_groups, source_points, split
from human_models_mcp.atlas import atlas_lock
from human_models_mcp.scene_export import load_saved_run
from regional_validation import geometry, pose


def compare(args):
    fit_raw = read_bounded(args.fit, 4 << 20)
    fit = json.loads(fit_raw)
    motion_path = args.provisional / "motion.json"
    motion = json.loads(read_bounded(motion_path, 1 << 20))
    cohort = json.loads(read_bounded(args.cohort, 4 << 20))
    catalog_raw = read_bounded(args.atlas / "catalog.json", MAX_CATALOG_BYTES)
    if (sha256(motion_path.read_bytes()).hexdigest() != cohort["motion_sha256"]
            or motion["anchor_parent_sha256"] != fit["motion_sha256"]
            or sha256(catalog_raw).hexdigest() != fit["source_catalog_sha256"]
            or motion["trajectory_sha256"] != fit["trajectory_sha256"]):
        raise ValueError("shared rest inputs differ from the screened original replay")
    catalog = {row["fj_id"]: row for row in json.loads(catalog_raw)["meshes"]}
    _, model, *_ = load_saved_run(args.run_root / motion["run_id"])
    neutral = neutral_pose(model)
    basis = np.asarray(atlas_lock()["source_coordinates"]["world_basis"])
    components = {}
    for pair in cohort["introduced_nonrest_pairs"]:
        a, b = pair.split("/")
        if a not in fit["rows"] or b not in fit["rows"]:
            continue
        component = components.get(a, {a}) | components.get(b, {b})
        for part in component:
            components[part] = component

    for component in sorted({tuple(sorted(x)) for x in components.values()}):
        trials = {}
        for fj in component:
            trial = fit["rows"][fj]
            points = source_points(args.atlas, catalog[fj])
            geom = model.geom(trial["target_geom"]).id
            v, _ = geometry(model, geom)
            geom_frame = pose(neutral.geom_xmat[geom], neutral.geom_xpos[geom])
            target = v @ geom_frame[:3, :3].T + geom_frame[:3, 3]
            training, held = zip(split(points @ basis.T / 1000, 192), split(target, 192), strict=True)
            trials[fj] = trial, geom_frame, training, held
        rotation, offset = fit_groups([training for _, _, training, _ in trials.values()])
        world = np.eye(4)
        world[:3, :3], world[:3, 3] = rotation.T @ basis / 1000, offset
        for fj, (trial, geom_frame, _, held) in trials.items():
            trial["individual_held_out"] = trial["fitted_held_out"]
            trial["fitted_held_out"] = distances(held[0] @ rotation + offset, held[1])
            trial["rotation_angle_deg"] = float(np.degrees(np.arccos(np.clip((np.trace(rotation) - 1) / 2, -1, 1))))
            trial["source_mm_to_neutral_world_m"] = world.tolist()
            trial["source_mm_to_native_geom_m"] = np.linalg.solve(geom_frame, world).tolist()
            trial["shared_neutral_source_fj"] = list(component)
    fit["shared_rest"] = {"input_fit_sha256": sha256(fit_raw).hexdigest(),
                          "cohort_screen_sha256": sha256(args.cohort.read_bytes()).hexdigest(),
                          "groups": sorted({tuple(sorted(x)) for x in components.values()})}
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(fit, stream, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        stream.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("atlas", "fit", "cohort", "provisional", "run-root", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    compare(parser.parse_args())
