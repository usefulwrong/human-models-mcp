"""Typed additive original-mesh bindings over the MotionScene /1 replay."""

from collections import defaultdict
import json
from typing import Literal
from uuid import UUID

import numpy as np
from pydantic import Field, model_validator

from anatomy_lab import MAX_CATALOG_BYTES, digest, read_bounded
from anchor_kinematics import bone_correspondence, body_tracks, neutral_pose, proper_poses, verify_rest, verify_side
from batch_validation import METRES_TO_MM, geometry_source, same, verify_track
from human_models_mcp.scene_export import load_saved_run
from moving.glb import B4, array, unpack
from organ_bindings import Bp, Contract, Fj, Fma, Matrix, Name, Sha
from regional_validation import geometry, pose


ARTIFACT = "anatomy-anchors.json"
DECISIONS = "anchor-decisions.json"
DISPLAY_LAYERS = {"bone": "BP3D_BONES"}
LIMIT = 8 << 20


class AnchorTrack(Contract):
    body_id: int = Field(strict=True, gt=0)
    node: int = Field(strict=True, ge=0)
    body_to_world_m: list[Matrix] = Field(min_length=3, max_length=401)

    @model_validator(mode="after")
    def check_track(self):
        proper_poses(self.body_to_world_m)
        return self


class AnchorObject(Contract):
    fj_id: Fj
    fma_id: Fma
    bp_id: Bp
    source_id: Name
    label: Name
    side: Literal["left", "right", "unpaired", "midline", "unknown"]
    source_sha256: Sha
    layer: Literal["bone"]
    region: Name
    anchor_body: Name
    anchor_geom: Name
    anchor_geom_id: int = Field(strict=True, ge=0)
    anchor_geometry_sha256: Sha
    node: int = Field(strict=True, ge=0)
    source_mm_to_neutral_world_m: Matrix
    source_mm_to_anchor_m: Matrix
    display_status: Literal["RIGID_FOLLOW_ILLUSTRATIVE"] = "RIGID_FOLLOW_ILLUSTRATIVE"
    scientific_status: Literal["EXPERIMENTAL_UNVERIFIED"] = "EXPERIMENTAL_UNVERIFIED"
    human_validation: Literal["NOT_VALIDATED"] = "NOT_VALIDATED"


class AnchorRegistry(Contract):
    format: Literal["hmm.anatomy.binding/4"] = "hmm.anatomy.binding/4"
    source_dataset: Literal["BodyParts3D"] = "BodyParts3D"
    source_version: Literal["4.3"] = "4.3"
    source_frame: Literal["bp3d_native_mm"] = "bp3d_native_mm"
    vertex_frame: Literal["bp3d_native_m"] = "bp3d_native_m"
    world_frame: Literal["mujoco_world_m_z_up"] = "mujoco_world_m_z_up"
    catalog_sha256: Sha
    model_sha256: Sha
    model_recipe_sha256: Sha
    run_id: UUID
    trajectory_sha256: Sha
    source_motion_sha256: Sha
    neutral_qpos_sha256: Sha
    decisions_sha256: Sha
    state_sha256: list[Sha] = Field(min_length=3, max_length=401)
    tracks: dict[Name, AnchorTrack] = Field(min_length=1, max_length=3210)
    objects: dict[Fj, AnchorObject] = Field(min_length=1, max_length=3210)

    @model_validator(mode="after")
    def check_inventory(self):
        rows = list(self.objects.values())
        tracks = list(self.tracks.values())
        nodes = {row.node for row in rows} | {track.node for track in tracks}
        if (any(fj != row.fj_id for fj, row in self.objects.items())
                or len(nodes) != len(rows) + len(tracks)
                or len({row.anchor_geom_id for row in rows}) != len(rows)
                or len({track.body_id for track in tracks}) != len(tracks)
                or {row.anchor_body for row in rows} != self.tracks.keys()
                or any(len(track.body_to_world_m) != len(self.state_sha256) for track in tracks)):
            raise ValueError("ambiguous original mesh, target geometry, shared anchor or clock")
        return self


def anchor_frame(packet, fj, i):
    if type(i) is not int or not 0 <= i < len(packet.state_sha256):
        raise ValueError("saved anchor frame index is out of range")
    row = packet.objects[fj]
    track = packet.tracks[row.anchor_body]
    matrix = np.asarray(track.body_to_world_m[i]) @ row.source_mm_to_anchor_m @ METRES_TO_MM
    return {"state_index": i, "state_sha256": packet.state_sha256[i], "source_m_to_world_m": matrix.tolist()}


def mesh_extras(row):
    return row.model_dump(mode="json", exclude={
        "node", "layer", "source_mm_to_anchor_m", "source_mm_to_neutral_world_m",
    })


def verify_anchors(whole, scene, packet, bound_fj):
    if (whole.catalog is None or str(packet.run_id) != scene["run_id"]
            or packet.catalog_sha256 != whole.atlas_sha or packet.model_sha256 != scene["model"]["asset_sha256"]
            or packet.trajectory_sha256 != scene["trajectory_sha256"]
            or packet.source_motion_sha256 != scene.get("anchor_parent_sha256")
            or packet.state_sha256 != [frame["state_sha256"] for frame in scene["frames"]]
            or list(range(len(packet.state_sha256))) != [frame["state_index"] for frame in scene["frames"]]
            or scene["coordinates"]["world_to_glb"] != B4.tolist()
            or packet.objects.keys() & set(bound_fj)):
        raise ValueError("anchor identity, saved layout, coordinate frame or legacy FJ inventory differs")
    for layer in {DISPLAY_LAYERS[row.layer] for row in packet.objects.values()}:
        if scene["layers"][layer]["mode"] != "RIGID_FOLLOW_ILLUSTRATIVE" or not scene["layers"][layer]["available"]:
            raise ValueError("anchor motion layer is missing or mislabelled")

    with whole.open_artifact(DECISIONS, scene) as (stream, meta):
        if meta["sha256"] != packet.decisions_sha256:
            raise ValueError("anchor decisions SHA-256 differs")
        decisions = json.loads(stream.read(LIMIT))
    accepted = {fj for fj, row in decisions["rows"].items() if row["status"] == "ACCEPTED_ILLUSTRATIVE"}
    if (decisions["format"] != "hmm.anatomy.anchor-decisions/1" or accepted != packet.objects.keys()
            or decisions["catalog_sha256"] != packet.catalog_sha256
            or decisions["trajectory_sha256"] != packet.trajectory_sha256
            or decisions["source_motion_sha256"] != packet.source_motion_sha256):
        raise ValueError("anchor decisions do not describe the installed replay and accepted originals")

    raw = read_bounded(whole.catalog, MAX_CATALOG_BYTES)
    if digest(raw) != packet.catalog_sha256:
        raise ValueError("anchor catalog digest differs")
    catalog = {row["fj_id"]: row for row in json.loads(raw)["meshes"]}
    run_dir = whole.run_root / scene["run_id"]
    run, model, data, _, _, states, times, qpos, spec, _ = load_saved_run(run_dir)
    neutral = neutral_pose(model)
    if (run["model"] != scene["model"] or run["scientific"]["acceptance"] != scene["acceptance"]
            or packet.model_recipe_sha256 != run["artifacts"]["model_recipe.json"]["sha256"]
            or digest(read_bounded(run_dir / "model_recipe.json", 4 << 20)) != packet.model_recipe_sha256
            or digest(neutral.qpos.astype("<f8").tobytes()) != packet.neutral_qpos_sha256
            or [digest(state.tobytes()) for state in states] != packet.state_sha256
            or list(times) != [frame["frame_time"] for frame in scene["frames"]]):
        raise ValueError("anchor compiled model recipe, neutral pose, saved clock or acceptance differs")

    with whole.open_artifact("motion.glb", scene) as (stream, meta):
        doc, blob = unpack(stream.read(meta["bytes"]))
    if (any(track.node >= len(doc["nodes"]) or track.body_id >= model.nbody for track in packet.tracks.values())
            or any(row.node >= len(doc["nodes"]) or row.anchor_geom_id >= model.ngeom
                   for row in packet.objects.values())):
        raise ValueError("anchor object or track index is unavailable in the compiled model or GLB")
    anim, = doc["animations"]
    roots = set(doc["scenes"][doc["scene"]]["nodes"])
    parents, targets, children = defaultdict(list), defaultdict(list), defaultdict(list)
    for i, node in enumerate(doc["nodes"]):
        for child in node.get("children", ()):
            parents[child].append(i)
    for channel in anim["channels"]:
        target = channel["target"]
        targets[target["node"]].append((target["path"], anim["samplers"][channel["sampler"]]))
    for row in packet.objects.values():
        children[row.anchor_body].append(row.node)

    exact_tracks = body_tracks(model, data, states, times, qpos, spec, [t.body_id for t in packet.tracks.values()])
    for name, track in packet.tracks.items():
        node = doc["nodes"][track.node]
        if (model.body(name).id != track.body_id or not same(track.body_to_world_m, exact_tracks[track.body_id])
                or track.node not in roots or parents[track.node] or {"mesh", "matrix", "skin"} & node.keys()
                or node["extras"].get("anatomy_track_id") != name
                or sorted(node["children"]) != sorted(children[name])):
            raise ValueError("anchor track disagrees with saved compiled body or GLB hierarchy")
        verify_track(doc, blob, targets, times, track, exact_tracks[track.body_id])

    world_midline = neutral.xpos[model.body("pelvis").id, 1]
    for fj, row in packet.objects.items():
        track = packet.tracks[row.anchor_body]
        geom = model.geom(row.anchor_geom).id
        v, f = geometry(model, geom)
        native = pose(neutral.geom_xmat[geom], neutral.geom_xpos[geom])
        if (row.anchor_geom_id != geom or model.geom_bodyid[geom] != track.body_id
                or digest(v.tobytes() + f.tobytes()) != row.anchor_geometry_sha256
                or bone_correspondence(row.label, row.side, row.anchor_geom) != row.region
                or decisions["rows"][fj]["object"] != row.model_dump(mode="json", exclude={"node"})):
            raise ValueError("anchor geometry, anatomical correspondence or decision evidence differs")
        neutral_body = pose(neutral.xmat[track.body_id], neutral.xpos[track.body_id])
        verify_rest(neutral_body, row.source_mm_to_neutral_world_m, row.source_mm_to_anchor_m)
        points, triangles = geometry_source(row, catalog[fj], whole.catalog.parent / "meshes")
        verify_side(row.side, points, v @ native[:3, :3].T + native[:3, 3], world_midline)
        node = doc["nodes"][row.node]
        primitive, = doc["meshes"][node["mesh"]]["primitives"]
        expected = {"layer": DISPLAY_LAYERS[row.layer], **mesh_extras(row)}
        if (node["name"] != fj or row.node in roots or parents[row.node] != [track.node] or targets[row.node]
                or {"translation", "rotation", "scale", "children", "skin"} & node.keys()
                or node["extras"] != expected
                or not same(np.asarray(node["matrix"]).reshape(4, 4).T, np.asarray(row.source_mm_to_anchor_m) @ METRES_TO_MM)
                or not np.array_equal(points, array(doc, blob, primitive["attributes"]["POSITION"]))
                or not np.array_equal(triangles.ravel(), array(doc, blob, primitive["indices"]))):
            raise ValueError("anchor GLB geometry or node provenance differs")
    installed = {i for i, node in enumerate(doc["nodes"]) if "mesh" in node
                 and node.get("extras", {}).get("layer") in DISPLAY_LAYERS.values()}
    if installed != {row.node for row in packet.objects.values()}:
        raise ValueError("anchor GLB contains unaccounted original moving objects")
    return decisions
