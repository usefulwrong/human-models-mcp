"""Verify a shared-track anatomy assembly against the installed saved replay."""

from collections import defaultdict
import json

import mujoco as mj
import numpy as np

from anatomy_lab import MAX_CATALOG_BYTES, digest, read_bounded
from audit_static import source_geometry
from human_models_mcp.scene_export import load_saved_run, restore_state
from moving.glb import B4, array, unpack
from regional_census import FORMAT, TABLES, obj_identity, summarize
from regional_validation import geometry, pose, verified_obj

METRES_TO_MM = np.diag([1000., 1000., 1000., 1.])


def same(a, b):
    return np.allclose(a, b, atol=1e-9, rtol=0)


def geometry_source(organ, row, mesh_dir):
    expected = (organ.fj_id, organ.fma_id, organ.bp_id, organ.label, organ.side, organ.source_id, organ.source_sha256)
    if expected != (row["fj_id"], row["obj_concept_id"], row["obj_representation_id"], row["label"], row["side"],
                    row["source_id"], row["sha256"]):
        raise ValueError("batch source OBJ identity, side or SHA differs")
    if (row["identity_status"] != "MATCH" or f"FMA{row['fma_id']}" != organ.fma_id
            or row["pinned_filename_fma_id"] != row["fma_id"] or row["bp_id"] != organ.bp_id):
        raise ValueError("batch catalog identity disagrees with the original OBJ")
    raw = verified_obj(mesh_dir, row)
    header = obj_identity(raw)
    if (header.get("File ID"), header.get("Concept ID"), header.get("Representation ID"),
            header.get("English name", "").casefold()) != (*expected[:3], organ.label.casefold()):
        raise ValueError("batch OBJ header identity differs")
    points, triangles, qa = source_geometry(raw)
    if qa["obj_version"] != "4.3" or not len(triangles) or qa["bad_face_records"] or qa["zero_area_triangles"]:
        raise ValueError("batch source has invalid version or triangle geometry")
    return (points.astype(float) / 1000).astype("<f4"), triangles


def verify_track(doc, blob, targets, times, track, matrices):
    channels = targets[track.node]
    if sorted(path for path, _ in channels) != ["rotation", "translation"]:
        raise ValueError("batch GLB needs one shared translation and rotation track per body")
    expected = B4 @ matrices
    for path, sampler in channels:
        values = array(doc, blob, sampler["output"])
        if (sampler["interpolation"] != "LINEAR" or len(values) != len(times) or not np.isfinite(values).all()
                or not np.array_equal(array(doc, blob, sampler["input"]), (times - times[0]).astype("<f4"))):
            raise ValueError("batch GLB track differs from the saved clock")
        if path == "rotation":
            rotations = np.empty((len(times), 9))
            for i, quat in enumerate(values):
                if abs(np.linalg.norm(quat) - 1) > 1e-6:
                    raise ValueError("batch GLB rotation quaternion must be normalized")
                mj.mju_quat2Mat(rotations[i], quat[[3, 0, 1, 2]].astype(float))
            error = np.max(np.abs(rotations.reshape(-1, 3, 3) - expected[:, :3, :3]))
        else:
            error = np.max(np.abs(values - expected[:, :3, 3]))
        if error > 1e-6:
            raise ValueError("batch GLB track disagrees with verified MuJoCo poses")


def verify_coverage(coverage, catalog, packet, legacy):
    if (coverage["format"] != FORMAT or coverage["catalog_sha256"] != packet.catalog_sha256
            or coverage["source_frame"] != catalog["manifest"]["coordinate_frame"]
            or coverage["pinned_atlas_fj"] != len(catalog["meshes"])):
        raise ValueError("batch census atlas, coordinate frame or format differs")
    groups = {group.composite_fma: group for group in packet.groups}
    membership = defaultdict(set)
    for row in catalog["components"]:
        if row["mapping"] in ("primary", "part_of", "is_a"):
            fma = f"FMA{row['fma_id']}"
            membership[fma].add((row["fj_id"], row["source_id"], row["mapping"]))
    for fma, census_group in coverage["groups"].items():
        records = census_group["records"]
        actual = [(fj, row["source_id"], row["mapping"]) for fj, item in records.items()
                  for row in item["membership"]]
        if (set(actual) != membership[fma] or len(actual) != len(set(actual))
                or any(item["fj_id"] != fj for fj, item in records.items())):
            raise ValueError("batch census membership differs from the installed catalog")
        for source, (_, version) in TABLES.items():
            exact = sorted(fj for fj, s, predicate in membership[fma] if s == source and predicate == "part_of")
            if census_group["membership_fj_by_version"][version] != exact:
                raise ValueError("batch census per-version membership differs")
        group = groups.get(fma)
        accepted = ({row.fj_id for row in group.organs} | set(group.inherited_fj) if group else
                    {row.fj_id for region in legacy for row in region.organs if row.composite_fma == fma})
        promoted = {fj for fj, row in records.items() if row["evidence_class"] == "ACCEPTED_ILLUSTRATIVE_BINDING"}
        if (accepted != promoted or sorted(accepted) != census_group["accepted_fj"]
                or any(records[fj]["identity_status"] != "EXACT_SOURCE_MATCH"
                       or records[fj]["motion_status"] != packet.display_status for fj in accepted)
                or (group and (group.recorded_fj_count != len(records) or group.region != census_group["region"]))):
            raise ValueError("batch coverage and accepted parts differ")
    metrics = json.loads(json.dumps(coverage))
    summarize(metrics)
    if (metrics["regions"] != coverage["regions"] or any(
            metrics["groups"][name]["counts"] != row["counts"] or metrics["groups"][name]["coverage"] != row["coverage"]
            for name, row in coverage["groups"].items())):
        raise ValueError("batch coverage counts differ from part ledger")
    return membership


def verify_batch(whole, scene, legacy, packet):
    from moving_transport import ARTIFACTS

    def receipt(name, expected):
        with whole.open_artifact(name, scene) as (stream, meta):
            if meta["sha256"] != expected:
                raise ValueError("batch evidence file SHA-256 differs")
            return json.loads(stream.read(ARTIFACTS[name]))

    if (whole.catalog is None or str(packet.run_id) != scene["run_id"]
            or packet.catalog_sha256 != whole.atlas_sha
            or packet.model_sha256 != scene["model"]["asset_sha256"]
            or packet.trajectory_sha256 != scene["trajectory_sha256"]
            or packet.source_motion_sha256 != scene.get("regional_batch_parent_sha256")
            or packet.state_sha256 != [f["state_sha256"] for f in scene["frames"]]
            or list(range(len(packet.state_sha256))) != [f["state_index"] for f in scene["frames"]]
            or scene["layers"]["ORGANS"]["mode"] != packet.display_status
            or scene["coordinates"]["world_to_glb"] != B4.tolist()):
        raise ValueError("batch identity, saved state clock or coordinate frame differs")
    coverage = receipt("regional-census.json", packet.coverage_sha256)
    screen = receipt("regional-transform-qa.json", packet.geometry_screen_sha256)
    overlap = receipt("regional-overlap.json", packet.overlap_sha256)
    boundaries = receipt("regional-boundary-qa.json", packet.boundary_sha256)
    if (screen["format"] != "hmm.anatomy.regional-screen/1" or screen["catalog_sha256"] != packet.catalog_sha256
            or screen["trajectory_sha256"] != packet.trajectory_sha256
            or screen["baseline_motion_sha256"] != packet.source_motion_sha256
            or screen["census_sha256"] != coverage["initial_census_sha256"]
            or packet.source_motion_sha256 != coverage["source_motion_sha256"]
            or packet.geometry_screen_sha256 != coverage["geometry_screen_sha256"]
            or screen["selected"] != {g.composite_fma: g.screen_candidate for g in packet.groups}
            or boundaries["status"] != "UNKNOWN" or len(overlap["frames"]) != len(packet.state_sha256) + 1):
        raise ValueError("batch geometric screen or boundary scope differs")
    raw = read_bounded(whole.catalog, MAX_CATALOG_BYTES)
    if digest(raw) != packet.catalog_sha256:
        raise ValueError("batch catalog SHA-256 differs")
    catalog = json.loads(raw)
    sources = {row["fj_id"]: row for row in catalog["meshes"]}
    membership = verify_coverage(coverage, catalog, packet, legacy)
    mesh_dir = whole.catalog.parent / "meshes"
    run_dir = whole.run_root / scene["run_id"]
    run, model, data, _, _, states, times, qpos, spec, _ = load_saved_run(run_dir)
    recipe = run["artifacts"]["model_recipe.json"]["sha256"]
    if (recipe != packet.model_recipe_sha256 or digest(read_bounded(run_dir / "model_recipe.json", 4 << 20)) != recipe
            or run["model"] != scene["model"] or run["scientific"]["acceptance"] != scene["acceptance"]
            or [digest(state.tobytes()) for state in states] != packet.state_sha256
            or list(times) != [frame["frame_time"] for frame in scene["frames"]]):
        raise ValueError("batch model, exact replay clock or acceptance differs")
    neutral = mj.MjData(model)
    mj.mj_forward(model, neutral)
    with whole.open_artifact("motion.glb", scene) as (stream, _):
        doc, blob = unpack(stream.read(ARTIFACTS["motion.glb"]))
    old = {row.fj_id: (region, row) for region in legacy for row in region.organs}
    old_nodes = {row.node for _, row in old.values()}
    new_rows = [row for group in packet.groups for row in group.organs]
    new_nodes = [row.node for row in new_rows] + [track.node for track in packet.tracks.values()]
    if any(row.fj_id in old for row in new_rows) or old_nodes.intersection(new_nodes):
        raise ValueError("batch FJ or node duplicates an existing object")
    if max(new_nodes) >= len(doc["nodes"]):
        raise ValueError("batch scene node index is unavailable")
    anim, = doc["animations"]
    targets = defaultdict(list)
    for channel in anim["channels"]:
        target = channel["target"]
        targets[target["node"]].append((target["path"], anim["samplers"][channel["sampler"]]))
    roots = doc["scenes"][doc["scene"]]["nodes"]
    parents = defaultdict(list)
    for index, node in enumerate(doc["nodes"]):
        for child in node.get("children", ()):
            parents[child].append(index)
    track_poses = {}
    for track_id, track in packet.tracks.items():
        body, geom = model.body(track_id).id, model.geom(track.geom).id
        v, f = geometry(model, geom)
        node = doc["nodes"][track.node]
        children = sorted(row.node for g in packet.groups if g.track_id == track_id for row in g.organs)
        if (body != track.body_id or geom != track.geom_id or model.geom_bodyid[geom] != body
                or digest(v.tobytes() + f.tobytes()) != track.geometry_sha256
                or track.node not in roots or parents[track.node] or "mesh" in node or "matrix" in node
                or node["extras"].get("regional_track_id") != track_id or sorted(node["children"]) != children):
            raise ValueError("batch track does not match the exact compiled body or scene hierarchy")
        matrices = track_poses[track_id] = np.asarray(track.body_to_world_m)
        verify_track(doc, blob, targets, times, track, matrices)
    touched = set()
    for group in packet.groups:
        track = packet.tracks[group.track_id]
        rest = group.rest_registration
        local = np.asarray(rest.source_mm_to_anchor_m) @ METRES_TO_MM
        if (not screen["group_scores"][group.composite_fma][group.screen_candidate]["pass"]
                or rest.model_dump(mode="json") != screen["registration"][group.screen_candidate]
                or digest(neutral.qpos.astype("<f8").tobytes()) != rest.neutral_qpos_sha256
                or not same(pose(neutral.xmat[track.body_id], neutral.xpos[track.body_id]),
                            rest.anchor_neutral_to_world_m)):
            raise ValueError("batch neutral registration disagrees with its screened compiled body")
        for fj, sha in rest.reference_source_sha256.items():
            if digest(verified_obj(mesh_dir, sources[fj])) != sha:
                raise ValueError("batch registration reference OBJ differs")
        world = track_poses[group.track_id] @ local
        for fj in group.inherited_fj:
            region, previous = old[fj]
            if (previous.composite_fma != group.composite_fma or region.anchor_body != group.track_id
                    or not same(world, [frame.source_m_to_world_m for frame in region.frames])):
                raise ValueError("batch inherited mesh contradicts the accepted original group pose")
        for row in group.organs:
            if (row.fj_id, row.membership_source, "part_of") not in membership[group.composite_fma]:
                raise ValueError("batch FJ lacks exact membership")
            points, triangles = geometry_source(row, sources[row.fj_id], mesh_dir)
            ledger = coverage["groups"][group.composite_fma]["records"][row.fj_id]
            screened = screen["structures"][row.fj_id]
            if (ledger["source_sha256"] != row.source_sha256 or screened["source_sha256"] != row.source_sha256
                    or ledger["geometry"]["vertices"] != len(points) or screened["triangles"] != len(triangles)):
                raise ValueError("batch screened mesh or census geometry differs")
            node = doc["nodes"][row.node]
            primitive, = doc["meshes"][node["mesh"]]["primitives"]
            if (row.node in roots or parents[row.node] != [track.node] or targets[row.node]
                    or node["name"] != row.fj_id or {"rotation", "scale", "translation", "skin", "children"} & node.keys()
                    or not same(np.array(node["matrix"]).reshape(4, 4).T, local)
                    or any(node["extras"].get(key) != value for key, value in {
                        "layer": "ORGANS", "fj_id": row.fj_id, "composite_fma": row.composite_fma,
                        "fma_id": row.fma_id, "bp_id": row.bp_id, "side": row.side, "region": group.region,
                        "display_status": packet.display_status, "human_validation": packet.human_validation,
                        "source_sha256": row.source_sha256}.items())
                    or not np.array_equal(array(doc, blob, primitive["attributes"]["POSITION"]), points)
                    or not np.array_equal(array(doc, blob, primitive["indices"]), triangles.ravel())):
                raise ValueError("batch GLB object moved independently or differs from pinned geometry")
            touched.add(row.node)
    organ_nodes = {i for i, node in enumerate(doc["nodes"]) if node.get("extras", {}).get("layer") == "ORGANS"
                   and "mesh" in node}
    if organ_nodes != old_nodes | touched:
        raise ValueError("motion GLB organ inventory differs from its receipts")
    for i, (state, time) in enumerate(zip(states, times, strict=True)):
        restore_state(model, data, state, spec, qpos[i], time)
        for name, track in packet.tracks.items():
            body = track.body_id
            if not same(pose(data.xmat[body], data.xpos[body]), track_poses[name][i]):
                raise ValueError("batch track differs from an exact saved compiled pose")
    return coverage
