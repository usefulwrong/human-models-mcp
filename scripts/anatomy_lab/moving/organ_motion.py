"""Publish a cranial illustration onto an existing pinned MotionScene."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter

import mujoco as mj
import numpy as np

from anatomy_lab import MAX_CATALOG_BYTES, MAX_MESH_BYTES, canonical, digest, read_bounded
from audit_static import source_geometry
from human_models_mcp.atlas import atlas_lock
from human_models_mcp.atlas_registration import nearest
from human_models_mcp.scene_export import load_saved_run, restore_state
from moving_transport import ARTIFACTS, WholeMotion
from organ_bindings import BindingRegistry
from build import apply, matrix, write
from glb import B4, Clip, array, face_vectors, unpack


VAULT = ("FJ3200", "FJ3274", "FJ3309", "FJ3380")
PILOT = ("FJ1759", "FJ1807")
LIMITATIONS = [
    "Illustrative rigid head following. Organ placement and human kinematics are NOT_VALIDATED.",
    "Geometric skull fit uses surface samples. Independently annotated cranial landmarks are unavailable.",
    "Only the listed FJ are bound. FMA50801 also refers to unbound source geometry.",
    "Intracranial motion, deformation, heartbeat, pulsation, respiration and tissue mechanics are NOT_MODELED.",
]


def cranial_registration(source, target):
    # Use a fixed proper anatomical basis and a superior-vault mask on both anatomies.
    source = source[source[:, 2] >= (source[:, 2].max() + source[:, 2].min()) / 2]
    target = target[target[:, 2] >= (target[:, 2].max() + target[:, 2].min()) / 2]
    source = source[np.linspace(0, len(source) - 1, min(1600, len(source)), dtype=int)]
    if (len(source) < 3 or len(target) < 3
            or min(np.linalg.matrix_rank(source - source[0]), np.linalg.matrix_rank(target - target[0])) < 2):
        raise ValueError("cranial fit needs noncoincident vault surfaces")
    offset = (target.max(0) + target.min(0) - source.max(0) - source.min(0)) / 2

    def residuals(shift):
        i, forward = nearest(source + shift, target)
        j, reverse = nearest(target, source + shift)
        return i, j, forward, reverse

    def metrics(forward, reverse):
        return {"atlas_to_native_rms": float(np.sqrt(np.mean(forward**2))),
                "native_to_atlas_rms": float(np.sqrt(np.mean(reverse**2))),
                "atlas_to_native_p95": float(np.quantile(forward, .95)),
                "native_to_atlas_p95": float(np.quantile(reverse, .95))}

    result = {"seed_" + key: value for key, value in metrics(*residuals(offset)[2:]).items()}
    for _ in range(20):
        i, j, forward, reverse = residuals(offset)
        f, r = forward <= np.quantile(forward, .9), reverse <= np.quantile(reverse, .9)
        offset = ((target[i[f]] - source[f]).mean(0) + (target[r] - source[j[r]]).mean(0)) / 2
        offset[1] = 0.0  # Preserve the source midsagittal plane in the neutral native model.
    result.update(metrics(*residuals(offset)[2:]))
    return offset, result


def source_part(atlas, sources, fj):
    row = sources[fj]
    if (row["filename"] != fj + ".obj" or row["identity_status"] != "MATCH"
            or row["fma_id"] != row["pinned_filename_fma_id"]
            or f"FMA{row['fma_id']}" != row["obj_concept_id"]):
        raise ValueError("source identity conflict: " + fj)
    path = atlas / "meshes" / row["filename"]
    raw = read_bounded(path, MAX_MESH_BYTES)
    if len(raw) != row["bytes"] or digest(raw) != row["sha256"]:
        raise ValueError("organ or anchor source SHA-256 differs: " + fj)
    points, faces, qa = source_geometry(raw)
    if (qa["obj_version"] != "4.3" or qa["bad_face_records"] or qa["zero_area_triangles"]
            or not 3 <= len(points) <= 100000 or not 1 <= len(faces) <= 200000
            or not 1 <= np.ptp(points, axis=0).max() <= 400):
        raise ValueError("invalid or unsupported organ or anchor OBJ geometry: " + fj)
    return row, points.astype(float), faces


def anchor_poses(model, data, states, times, qpos, spec, frames, body):
    if len(frames) != len(states):
        raise ValueError("saved motion and source state count differ")
    poses = []
    for i, frame in enumerate(frames):
        t = times[i]
        if (frame["state_index"] != i or frame["frame_time"] != t
                or frame["state_sha256"] != digest(states[i].tobytes())):
            raise ValueError("saved state hash, clock or index differs")
        restore_state(model, data, states[i], spec, qpos[i], t)
        poses.append(matrix(data.xmat[body], data.xpos[body]))
    return np.asarray(poses)


def part_metrics(points, faces, transforms, anchor, basis):
    placed = apply(transforms[:, None], points)
    static = placed[0]
    origin = anchor[:, :3, 3]
    centers = placed.mean(axis=1)
    edge_indices = faces[:, [0, 1]]
    edges = np.linalg.norm(np.diff(placed[:, edge_indices], axis=2), axis=-1).squeeze(-1)
    undirected = np.sort(faces[:, [[0, 1], [1, 2], [2, 0]]].reshape(-1, 2), axis=1)
    directed = faces[:, [[0, 1], [1, 2], [2, 0]]].reshape(-1, 2)
    _, inverse, counts = np.unique(undirected, axis=0, return_inverse=True, return_counts=True)
    closed = bool(np.all(counts == 2) and np.all(np.bincount(
        inverse, weights=np.where(directed[:, 0] < directed[:, 1], 1, -1)) == 0))
    volume = None
    if closed:
        centered = placed - centers[:, None, :]
        volume = np.abs(np.einsum("fti,fti->f", centered[:, faces[:, 0]], face_vectors(centered, faces))) / 6
    return {"closed_oriented_topology": closed,
            "volume_m3": volume.tolist() if volume is not None else None,
            "max_edge_length_change_m": np.max(np.abs(edges - edges[0]), axis=1).tolist(),
            "rigid_center_world_m": centers.tolist(), "static_center_world_m": static.mean(0).tolist(),
            "rigid_center_to_anchor_m": np.linalg.norm(centers - origin, axis=1).tolist(),
            "static_center_to_anchor_m": np.linalg.norm(static.mean(0) - origin, axis=1).tolist(),
            "rigid_center_step_m": np.linalg.norm(np.diff(centers, axis=0), axis=1).tolist(),
            "rigid_bbox_min_world_m": placed.min(1).tolist(), "rigid_bbox_max_world_m": placed.max(1).tolist(),
            "control_bbox_min_world_m": static.min(0).tolist(), "control_bbox_max_world_m": static.max(0).tolist(),
            "neutral_min_max_left_axis_m": [float((points @ basis.T)[:, 1].min()),
                                            float((points @ basis.T)[:, 1].max())]}


def verified_screen(path, expected, scene, registration, frames, original_motion):
    raw = read_bounded(path, ARTIFACTS["cranial-screen.json"])
    if digest(raw) != expected:
        raise ValueError("cranial screen SHA-256 differs")
    screen = json.loads(raw)
    if (screen["format"] != "hmm.anatomy.cranial-screen/1" or screen["run_id"] != scene["run_id"]
            or screen["catalog_sha256"] != scene["catalog_sha256"]
            or screen["trajectory_sha256"] != scene["trajectory_sha256"]
            or screen["original_motion_sha256"] != original_motion
            or screen["head_matrices_sha256"] != digest(canonical(frames))
            or screen["rest_registration_sha256"] != digest(canonical(registration))
            or screen["states"] != len(frames) or not 1 <= len(screen["rows"]) <= 16):
        raise ValueError("cranial screen does not describe the exact atlas, rest fit and saved states")
    selected = {fj: row for fj, row in screen["rows"].items()
                if row["screen"] == "GEOMETRIC_SCREEN_PASS" and not row["crossings_by_state"]}
    if not set(PILOT) <= selected.keys():
        raise ValueError("cranial screen excludes the original passing source parts")
    overlaps = {fj: [] for fj in selected}
    for pair, count in screen["source_source_overlaps"].items():
        a, b = pair.split("/")
        if a in selected and b in selected and count > 0:
            overlaps[a].append(b)
            overlaps[b].append(a)
    return raw, selected, overlaps


def publish(args):
    started = perf_counter()
    atlas = args.atlas
    raw_catalog = read_bounded(atlas / "catalog.json", MAX_CATALOG_BYTES)
    catalog_sha = digest(raw_catalog)
    previous = WholeMotion(args.motion, args.motion_sha, args.run_root, catalog_sha)
    scene = previous.verified()
    if scene["layers"]["ORGANS"]["available"] or "bindings.json" in scene["artifacts"]:
        raise ValueError("source MotionScene already contains organs")
    run_dir = args.run_root / scene["run_id"]
    run = json.loads(read_bounded(run_dir / "manifest.json", 1 << 20))
    for name, limit in (("model_recipe.json", 4 << 20), ("series.csv", 16 << 20),
                        ("contact_manifest.json", 4 << 20)):
        if name in run["artifacts"] and digest(read_bounded(run_dir / name, limit)) != run["artifacts"][name]["sha256"]:
            raise ValueError("saved input SHA-256 differs: " + name)
    if (scene["scenario_id"] not in {"pushup_flat_palm", "pushup_palms"}
            or run["scenario_id"] != scene["scenario_id"]
            or run["scientific"]["acceptance"] != scene["acceptance"]):
        raise ValueError("cranial binding requires the recorded palm replay and its scientific contract")
    _, model, data, _, _, states, times, qpos, spec, _ = load_saved_run(run_dir)
    body, geom = model.body("head_neck").id, model.geom("skull").id
    if body <= 0 or model.geom_bodyid[geom] != body or scene["model"] != run["model"]:
        raise ValueError("native cranial body or model identity differs")
    neutral = mj.MjData(model)
    mj.mj_forward(model, neutral)
    neutral_anchor = matrix(neutral.xmat[body], neutral.xpos[body])
    anchor = anchor_poses(model, data, states, times, qpos, spec, scene["frames"], body)
    mid = model.geom_dataid[geom]
    v, f = model.mesh_vertadr[mid], model.mesh_faceadr[mid]
    verts = model.mesh_vert[v:v + model.mesh_vertnum[mid]]
    faces = model.mesh_face[f:f + model.mesh_facenum[mid]]
    target = apply(matrix(neutral.geom_xmat[geom], neutral.geom_xpos[geom]), verts)
    catalog = json.loads(raw_catalog)
    sources = {row["fj_id"]: row for row in catalog["meshes"]}
    if len(sources) != len(catalog["meshes"]) or catalog["manifest"]["version"] != "4.3":
        raise ValueError("duplicate source identifiers or unsupported catalog")
    basis = np.asarray(atlas_lock()["source_coordinates"]["world_basis"])
    references = [source_part(atlas, sources, fj) for fj in VAULT]
    source = np.concatenate([points for _, points, _ in references]) @ basis.T / 1000
    offset, residuals = cranial_registration(source, target)
    rest = matrix(basis, offset)
    transforms = anchor @ np.linalg.inv(neutral_anchor) @ rest
    if (np.linalg.det(basis) != 1 or not np.allclose(neutral_anchor @ np.linalg.inv(neutral_anchor) @ rest, rest)
            or not np.allclose(np.linalg.det(transforms[:, :3, :3]), 1, atol=1e-10)):
        raise ValueError("invalid proper rest or saved rigid transforms")
    scale = np.diag([.001, .001, .001, 1.])
    registration = {"method": "fixed_basis_bidirectional_trimmed_superior_cranial_vault_translation",
                    "source_mm_to_neutral_world_m": (rest @ scale).tolist(),
                    "anchor_neutral_to_world_m": neutral_anchor.tolist(),
                    "source_mm_to_anchor_m": (np.linalg.inv(neutral_anchor) @ rest @ scale).tolist(),
                    "reference_source_sha256": {row["fj_id"]: row["sha256"] for row, _, _ in references},
                    "native_skull_geometry_sha256": digest(verts.tobytes() + faces.tobytes()),
                    "fit_metrics_m": residuals}
    frames = [{"state_index": i, "state_sha256": row["state_sha256"], "source_m_to_world_m": x.tolist()}
              for i, (row, x) in enumerate(zip(scene["frames"], transforms, strict=True))]
    screen_raw, measured, overlaps = None, {}, {}
    if args.cranial_screen:
        screen_raw, measured, overlaps = verified_screen(
            args.cranial_screen, args.cranial_screen_sha, scene, registration, frames, args.motion_sha)
    selection = sorted(measured) if screen_raw else PILOT

    with previous.open_artifact("motion.glb", scene) as (stream, metadata):
        doc, blob = unpack(stream.read(ARTIFACTS["motion.glb"]))
    if len(doc["animations"]) != 1 or len(doc["buffers"]) != 1 or doc["buffers"][0].get("uri"):
        raise ValueError("expected one embedded MotionScene animation")
    clocks = {s["input"] for s in doc["animations"][0]["samplers"]}
    if len(clocks) != 1:
        raise ValueError("MotionScene tracks do not share the saved state clock")
    clock = clocks.pop()
    if not np.array_equal(array(doc, blob, clock), np.asarray(times - times[0], dtype="<f4")):
        raise ValueError("GLB clock differs from saved states")
    clip = Clip(times)
    clip.doc, clip.blob, clip.clock = doc, bytearray(blob), clock
    material = clip.material("BodyParts3D cranial structures" if screen_raw else "BodyParts3D hippocampus",
                             [.87, .35, .10])
    members = {(row["fma_id"], row["fj_id"]) for row in catalog["components"]
               if row["source_id"] == "bp3d_43_components" and row["mapping"] == "part_of"}
    organs, qa = [], {}
    for fj in selection:
        raw, points, faces = source_part(atlas, sources, fj)
        if (50801, fj) not in members or raw["bp_id"] != raw["obj_representation_id"]:
            raise ValueError("missing explicit FMA membership or conflicting BP identity")
        points /= 1000
        side = {"left": 1, "right": -1}.get(raw["side"])
        if side and (points[:, 0] * side < 0).any():
            raise ValueError("source side and atlas coordinates disagree")
        organ = {"fj_id": fj, "fma_id": f"FMA{raw['fma_id']}", "composite_fma": "FMA50801",
                 "source_sha256": raw["sha256"], "label": raw["label"], "side": raw["side"]}
        if screen_raw:
            evidence = measured[fj]
            if any(evidence[key] != organ[key] for key in ("source_sha256", "fma_id", "side")):
                raise ValueError("organ selection differs from the screened source mesh")
            organ["existing_source_overlap_fj"] = sorted(overlaps[fj])
        node, _ = clip.mesh(fj, "ORGANS", points, faces, material, **organ,
                            display_status="RIGID_FOLLOW_ILLUSTRATIVE", human_validation="NOT_VALIDATED",
                            scientific_status="EXPERIMENTAL_UNVERIFIED", anchor_body="head_neck",
                            license="CC-BY-SA-2.1-JP", attribution="BodyParts3D © DBCLS")
        motion = B4 @ transforms
        clip.transforms(node, motion)
        organs.append({**organ, "node": node})
        qa[fj] = part_metrics(points, faces, transforms, anchor, basis)
    registry = BindingRegistry(
        catalog_sha256=catalog_sha, model_sha256=scene["model"]["asset_sha256"],
        model_recipe_sha256=run["artifacts"]["model_recipe.json"]["sha256"], run_id=scene["run_id"],
        trajectory_sha256=scene["trajectory_sha256"], source_motion_sha256=args.motion_sha,
        anchor_body="head_neck", anchor_body_id=body, skeletal_geometry="skull", skeletal_geometry_id=geom,
        neutral_qpos_sha256=sha256(neutral.qpos.astype("<f8").tobytes()).hexdigest(), limitations=LIMITATIONS,
        rest_registration=registration, organs=organs, frames=frames,
        geometric_screen_sha256=digest(screen_raw) if screen_raw else None,
    )
    args.output.mkdir()
    with previous.open_artifact("coverage.json", scene) as (stream, _):
        coverage = json.loads(stream.read(ARTIFACTS["coverage.json"]))
    binding = canonical(registry.model_dump(mode="json", exclude_none=True)) + b"\n"
    (args.output / "bindings.json").write_bytes(binding)
    doc["asset"]["extras"] = {"binding_sha256": digest(binding), "format": registry.format,
                              "display_status": registry.display_status, "human_validation": registry.human_validation}
    clip.finish(args.output / "motion.glb")
    scene["layers"]["ORGANS"] = {"mode": registry.display_status, "available": True,
                                 "description": "Selected BodyParts3D FJ · illustrative · NOT_VALIDATED"}
    coverage.update(layers=scene["layers"], source_organs=organs, organ_binding_sha256=digest(binding))
    write(args.output / "coverage.json", coverage)
    artifacts = ["motion.glb", "bindings.json", "coverage.json"]
    if screen_raw:
        (args.output / "cranial-screen.json").write_bytes(screen_raw)
        artifacts.append("cranial-screen.json")
    for name in artifacts:
        path = args.output / name
        scene["artifacts"][name] = {"sha256": digest(path.read_bytes()), "bytes": path.stat().st_size}
    write(args.output / "motion.json", scene)
    write(args.output / "registration-qa.json", {
        "status": "EXPERIMENTAL_UNVERIFIED", "registration": registration,
        "rest_definition": "compiled default model qpos, distinct from saved state 0",
        "comparison": {"rigid": "head_neck saved poses", "static": "frozen at saved state 0",
                       "blend": "REJECTED: no independently evidenced second cranial anchor or weights"},
        "fit_mask": "upper half of Z bounds of each vault surface set in neutral coordinates",
        "source_fj_total": len(sources), "animated_source_fj": list(selection), "per_fj": qa,
        "baseline_glb_bytes": metadata["bytes"], "organ_motion_glb_bytes": scene["artifacts"]["motion.glb"]["bytes"],
        "build_elapsed_s": perf_counter() - started,
    })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("atlas", "motion", "run-root", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--motion-sha", required=True)
    parser.add_argument("--cranial-screen", type=Path)
    parser.add_argument("--cranial-screen-sha")
    args = parser.parse_args()
    if bool(args.cranial_screen) != bool(args.cranial_screen_sha):
        parser.error("cranial screen and its SHA-256 are required together")
    publish(args)
