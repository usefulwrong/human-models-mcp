"""Validate installed regional receipts against the catalog, GLB and saved model."""

from collections import defaultdict
import json

import mujoco as mj
import numpy as np

from anatomy_lab import MAX_CATALOG_BYTES, MAX_MESH_BYTES, canonical, digest, read_bounded
from audit_static import source_geometry
from human_models_mcp.scene_export import load_saved_run, restore_state
from moving.glb import B4, array, unpack


def pose(rotation, position):
    result = np.eye(4)
    result[:3, :3] = np.reshape(rotation, (3, 3))
    result[:3, 3] = position
    return result


def geometry(model, geom):
    mesh = model.geom_dataid[geom]
    if mesh < 0 or model.geom_type[geom] != mj.mjtGeom.mjGEOM_MESH:
        raise ValueError("regional anchor must reference a compiled mesh geometry")
    v, f = model.mesh_vertadr[mesh], model.mesh_faceadr[mesh]
    return (model.mesh_vert[v:v + model.mesh_vertnum[mesh]],
            model.mesh_face[f:f + model.mesh_facenum[mesh]])


def verified_obj(mesh_dir, record):
    raw = read_bounded(mesh_dir / (record["fj_id"] + ".obj"), MAX_MESH_BYTES)
    if len(raw) != record["bytes"] or digest(raw) != record["sha256"]:
        raise ValueError("regional source OBJ size or SHA-256 differs")
    return raw


def verify_regions(whole, scene, legacy, packet):
    from moving_transport import ARTIFACTS

    def receipt(name, expected):
        with whole.open_artifact(name, scene) as (stream, meta):
            if meta["sha256"] != expected:
                raise ValueError("regional evidence SHA-256 differs")
            return json.loads(stream.read(ARTIFACTS[name]))

    if (whole.catalog is None or str(packet.run_id) != scene["run_id"]
            or packet.catalog_sha256 != whole.atlas_sha
            or packet.model_sha256 != scene["model"]["asset_sha256"]
            or packet.trajectory_sha256 != scene["trajectory_sha256"]
            or packet.source_motion_sha256 != scene.get("parent_motion_sha256")
            or (legacy and (legacy.model_recipe_sha256 != packet.model_recipe_sha256
                           or {row.fj_id for row in legacy.organs} & {
                               row.fj_id for region in packet.regions for row in region.organs}
                           or {row.node for row in legacy.organs} & {
                               row.node for region in packet.regions for row in region.organs}))
            or scene["layers"]["ORGANS"]["mode"] != "RIGID_FOLLOW_ILLUSTRATIVE"
            or scene["coordinates"]["world_to_glb"] != B4.tolist()):
        raise ValueError("regional binding differs from MotionScene or conflicts with legacy bindings")
    raw = read_bounded(whole.catalog, MAX_CATALOG_BYTES)
    if digest(raw) != packet.catalog_sha256:
        raise ValueError("regional catalog SHA-256 differs")
    catalog = json.loads(raw)
    sources = {row["fj_id"]: row for row in catalog["meshes"]}
    memberships = defaultdict(set)
    for row in catalog["components"]:
        if row["mapping"] == "part_of":
            memberships[f"FMA{row['fma_id']}", row["source_id"]].add(row["fj_id"])
    coverage = receipt("organ-coverage.json", packet.coverage_sha256)
    screen = receipt("region-screen.json", packet.geometry_screen_sha256)
    if (coverage["format"] != "hmm.anatomy.region-coverage/1"
            or screen["format"] != "hmm.anatomy.region-screen/1"
            or coverage["catalog_sha256"] != packet.catalog_sha256
            or screen["catalog_sha256"] != packet.catalog_sha256
            or screen["source_motion_sha256"] != packet.source_motion_sha256
            or screen["trajectory_sha256"] != packet.trajectory_sha256
            or len(coverage["groups"]) != len(packet.regions) or len(screen["accepted"]) != len(packet.regions)):
        raise ValueError("regional coverage or geometric screen scope differs")
    run_dir = whole.run_root / scene["run_id"]
    run = json.loads(read_bounded(run_dir / "manifest.json", 1 << 20))
    for name, limit in (("model_recipe.json", 4 << 20), ("series.csv", 16 << 20)):
        if digest(read_bounded(run_dir / name, limit)) != run["artifacts"][name]["sha256"]:
            raise ValueError("regional source run artifact SHA-256 differs")
    if packet.model_recipe_sha256 != run["artifacts"]["model_recipe.json"]["sha256"] or run["model"] != scene["model"]:
        raise ValueError("regional model recipe or asset differs")
    _, model, data, _, _, states, times, qpos, spec, _ = load_saved_run(run_dir)
    state_ids = [(i, digest(state.tobytes())) for i, state in enumerate(states)]
    if (state_ids != [(f["state_index"], f["state_sha256"]) for f in scene["frames"]]
            or list(times) != [f["frame_time"] for f in scene["frames"]]
            or run["scientific"]["acceptance"] != scene["acceptance"]):
        raise ValueError("regional scene clock, saved state fingerprint or acceptance differs")
    neutral = mj.MjData(model)
    mj.mj_forward(model, neutral)
    with whole.open_artifact("motion.glb", scene) as (stream, _):
        doc, blob = unpack(stream.read(ARTIFACTS["motion.glb"]))
    anim, = doc["animations"]
    mesh_dir = whole.catalog.parent / "meshes"
    targets = defaultdict(list)
    for channel in anim["channels"]:
        targets[channel["target"]["node"]].append((channel["target"]["path"], anim["samplers"][channel["sampler"]]))

    local = []
    for region in packet.regions:
        group = coverage["groups"][region.composite_fma]
        frames = [frame.model_dump(mode="json") for frame in region.frames]
        quality = screen["accepted"][region.composite_fma]
        if (quality["screen"] != "GEOMETRIC_SCREEN_PASS"
                or quality["frames_sha256"] != digest(canonical(frames))
                or group["coverage"] != region.coverage
                or sorted(group["accepted_fj"]) != sorted(row.fj_id for row in region.organs)
                or [(frame.state_index, frame.state_sha256) for frame in region.frames] != state_ids):
            raise ValueError("regional screen, accepted membership or state fingerprints differ")
        body, geom = model.body(region.anchor_body).id, model.geom(region.anchor_geom).id
        vertices, faces = geometry(model, geom)
        rest = region.rest_registration
        if (body != region.anchor_body_id or geom != region.anchor_geom_id or model.geom_bodyid[geom] != body
                or digest(vertices.tobytes() + faces.tobytes()) != region.anchor_geometry_sha256
                or digest(neutral.qpos.astype("<f8").tobytes()) != rest.neutral_qpos_sha256
                or not np.allclose(pose(neutral.xmat[body], neutral.xpos[body]),
                                   rest.anchor_neutral_to_world_m, atol=1e-9, rtol=0)):
            raise ValueError("regional compiled body, geometry or neutral frame differs")
        for fj, expected in rest.reference_source_sha256.items():
            if digest(verified_obj(mesh_dir, sources[fj])) != expected:
                raise ValueError("regional reference source differs")
        frame_matrices = np.asarray([frame.source_m_to_world_m for frame in region.frames])
        local.append((body, np.asarray(rest.source_mm_to_anchor_m) @ np.diag([1000., 1000., 1000., 1.]),
                      frame_matrices))
        member_ids = set().union(*(memberships[region.composite_fma, row.membership_source]
                                   for row in region.organs))
        if len(member_ids) != region.recorded_fj_count:
            raise ValueError("regional recorded coverage count differs from the catalog")
        for row in region.organs:
            source = sources[row.fj_id]
            if (row.fj_id not in memberships[region.composite_fma, row.membership_source]
                    or source["identity_status"] != "MATCH" or f"FMA{source['fma_id']}" != row.fma_id
                    or source["obj_concept_id"] != row.fma_id or source["pinned_filename_fma_id"] != source["fma_id"]
                    or source["bp_id"] != row.bp_id or source["obj_representation_id"] != row.bp_id
                    or source["side"] != row.side or source["source_id"] != row.source_id
                    or source["sha256"] != row.source_sha256 or source["label"] != row.label):
                raise ValueError("regional source mesh identity or membership differs")
            points, triangles, qa = source_geometry(verified_obj(mesh_dir, source))
            node = doc["nodes"][row.node]
            primitive, = doc["meshes"][node["mesh"]]["primitives"]
            if (node["name"] != row.fj_id or node.get("skin") is not None or "matrix" in node
                    or row.node not in doc["scenes"][doc["scene"]]["nodes"]
                    or any(node["extras"].get(k) != v for k, v in {
                        "layer": "ORGANS", "fj_id": row.fj_id, "source_sha256": row.source_sha256,
                        "fma_id": row.fma_id, "bp_id": row.bp_id}.items())
                    or qa["obj_version"] != packet.source_version or qa["bad_face_records"] or qa["zero_area_triangles"]
                    or not np.array_equal(array(doc, blob, primitive["attributes"]["POSITION"]),
                                          (points.astype(float) / 1000).astype("<f4"))
                    or not np.array_equal(array(doc, blob, primitive["indices"]), triangles.ravel())):
                raise ValueError("regional GLB geometry differs from original OBJ")
            tracks = targets[row.node]
            if sorted(path for path, _ in tracks) != ["rotation", "translation"]:
                raise ValueError("regional GLB must contain rigid translation and rotation tracks")
            expected = B4 @ frame_matrices
            for path, sampler in tracks:
                values = array(doc, blob, sampler["output"])
                if (sampler["interpolation"] != "LINEAR"
                        or not np.array_equal(array(doc, blob, sampler["input"]), (times - times[0]).astype("<f4"))
                        or len(values) != len(states) or not np.isfinite(values).all()):
                    raise ValueError("regional GLB track differs from the saved state clock")
                if path == "rotation":
                    rotations = np.empty((len(states), 9))
                    for i, quat in enumerate(values):
                        mj.mju_quat2Mat(rotations[i], quat[[3, 0, 1, 2]].astype(float))
                    error = np.max(np.abs(rotations.reshape(-1, 3, 3) - expected[:, :3, :3]))
                else:
                    error = np.max(np.abs(values - expected[:, :3, 3]))
                if error > 1e-6:
                    raise ValueError("regional GLB pose differs from verified rigid matrices")

    for i, (state, time) in enumerate(zip(states, times, strict=True)):
        restore_state(model, data, state, spec, qpos[i], time)
        for body, registration, matrices in local:
            if not np.allclose(pose(data.xmat[body], data.xpos[body]) @ registration, matrices[i], atol=1e-9, rtol=0):
                raise ValueError("regional transform contradicts the exact saved body pose")
