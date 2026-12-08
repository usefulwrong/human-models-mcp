"""Verified original muscle visualization bindings for MotionScene /1."""

import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from uuid import UUID

import numpy as np
from pydantic import Field

from anatomy_lab import MAX_MESH_BYTES, Contract, Fj, Sha, canonical, digest, read_bounded
from audit_static import source_geometry
from moving.glb import BASIS, Clip, array, skin_geometry, skin_points, skin_tracks, unpack
from organ_bindings import Matrix

ARTIFACT = "anatomy-skinning.json"
LAYER = "BP3D_MUSCLES"
FORMAT = "hmm.anatomy.binding/5"
LIMIT = 8 << 20
ATOL_M = 1e-6


class SkinAnchor(Contract):
    body: str
    geom: str
    joint: int = Field(ge=0)
    donor_rest_glb_to_joint_m: Matrix


class SkinObject(Contract):
    fj_id: Fj
    source_sha256: Sha
    donor_mesh_sha256: Sha
    node: int = Field(ge=0)
    donor_node: int = Field(ge=0)
    source_m_to_donor_rest_glb_m: Matrix
    weights_sha256: Sha
    anchors: list[SkinAnchor] = Field(min_length=1, max_length=32)
    indices: list[Annotated[int, Field(ge=0)]] = Field(min_length=1, max_length=7)
    world_m: list[list[tuple[float, float, float]]] = Field(min_length=3, max_length=401)
    display_status: Literal["SKINNING_PREVIEW"] = "SKINNING_PREVIEW"
    visualization_mode: Literal["VISUAL_APPROXIMATION"] = "VISUAL_APPROXIMATION"
    human_validation: Literal["NOT_VALIDATED"] = "NOT_VALIDATED"


class SkinBindings(Contract):
    format: Literal["hmm.anatomy.binding/5"] = FORMAT
    source_motion_sha256: Sha
    catalog_sha256: Sha
    run_id: UUID
    model_sha256: Sha
    trajectory_sha256: Sha
    source_screen_sha256: Sha
    collision_screen_sha256: Sha
    donor_glb_sha256: Sha
    state_sha256: list[Sha] = Field(min_length=3, max_length=401)
    objects: dict[Fj, SkinObject] = Field(min_length=1, max_length=430)


def verified_json(path, expected, limit):
    raw = read_bounded(path, limit)
    if digest(raw) != expected:
        raise ValueError(f"source skinning receipt differs: {path.name}")
    return json.loads(raw)


def verify_packet(packet, scene, catalog, mesh_dir, doc, blob, coverage):
    if (packet.source_motion_sha256 != scene.get("source_skinning_parent_sha256")
            or packet.catalog_sha256 != scene["catalog_sha256"] or str(packet.run_id) != scene["run_id"]
            or packet.model_sha256 != scene["model"]["asset_sha256"]
            or packet.trajectory_sha256 != scene["trajectory_sha256"]
            or packet.state_sha256 != [frame["state_sha256"] for frame in scene["frames"]]
            or scene["layers"][LAYER]["mode"] != "SKINNING_PREVIEW"):
        raise ValueError("source skinning does not describe the saved source replay")
    clock = np.array([f["frame_time"] for f in scene["frames"]])
    deltas = skin_tracks(doc, blob, (clock - clock[0]).astype("<f4"))
    original = {row["fj_id"]: row for row in catalog["meshes"]}
    donors = {row["node"]: row for row in coverage["source_surfaces"] if row.get("node") is not None}
    authority = {row["joint"]: row["target"] for row in coverage["bind_correspondences"]}
    roots = set(doc["scenes"][doc["scene"]]["nodes"])
    vertices_skin, *other_skins = doc["skins"]
    if other_skins:
        raise ValueError("source preview expects the existing authored donor skin")
    inverse = array(doc, blob, vertices_skin["inverseBindMatrices"]).reshape(-1, 4, 4).transpose(0, 2, 1)
    used_nodes = set()
    for fj, row in packet.objects.items():
        raw = read_bounded(mesh_dir / f"{fj}.obj", MAX_MESH_BYTES)
        source = original[fj]
        donor = donors[row.donor_node]
        node = doc["nodes"][row.node]
        if (fj != row.fj_id or row.source_sha256 != source["sha256"] or digest(raw) != source["sha256"]
                or len(raw) != source["bytes"] or node["name"] != fj or node.get("skin") != 0
                or row.node not in roots or row.donor_node in roots or row.node in used_nodes
                or node["extras"].get("fj_id") != fj or node["extras"].get("source_sha256") != row.source_sha256
                or node["extras"].get("layer") != LAYER or donor["fj_id"] != fj
                or row.donor_mesh_sha256 != donor["source_mesh_sha256"]):
            raise ValueError(f"mismatched original source, donor or visible GLB node: {fj}")
        used_nodes.add(row.node)
        p, j, w, faces = skin_geometry(doc, blob, row.node)
        dp, dj, dw, df = skin_geometry(doc, blob, row.donor_node)
        orig, expected_faces, qa = source_geometry(raw)
        transform = np.asarray(row.source_m_to_donor_rest_glb_m)
        expected = orig.astype(float) @ transform[:3, :3].T / 1000 + transform[:3, 3]
        declared = {anchor.joint: anchor for anchor in row.anchors}
        if (qa["bad_face_records"] or qa["zero_area_triangles"] or not np.array_equal(faces, expected_faces)
                or not np.allclose(expected, p, atol=ATOL_M, rtol=0)
                or not np.array_equal(transform[3], [0, 0, 0, 1])
                or not np.allclose(np.linalg.det(transform[:3, :3]), 1, atol=ATOL_M, rtol=0)
                or not np.allclose(transform[:3, :3].T @ transform[:3, :3], np.eye(3), atol=ATOL_M, rtol=0)
                or digest(j.tobytes() + w.tobytes()) != row.weights_sha256 or not np.isfinite(w).all()
                or not np.allclose(w.sum(1), 1., atol=ATOL_M, rtol=0) or np.any(w < 0)
                or np.any(j >= len(inverse)) or set(j[w > 0]) != declared.keys()
                or digest(dp.tobytes() + df.tobytes() + dj.tobytes() + dw.tobytes()) != row.donor_mesh_sha256):
            raise ValueError(f"mismatched source skin geometry or sparse weights: {fj}")
        for joint, anchor in declared.items():
            native = authority[joint]
            if (native is None or (anchor.body, anchor.geom) != (native["body"], native["geom"])
                    or not np.array_equal(anchor.donor_rest_glb_to_joint_m, inverse[joint])):
                raise ValueError(f"mismatched source skin native anchor: {fj}")
        indices = np.asarray(row.indices)
        if len(set(indices)) != len(indices) or indices.max() >= len(p):
            raise ValueError(f"source skinning sample index differs: {fj}")
        readback = np.array([skin_points(p[indices], j[indices], w[indices], delta) @ BASIS for delta in deltas])
        if readback.shape != np.asarray(row.world_m).shape or not np.allclose(readback, row.world_m, atol=ATOL_M, rtol=0):
            raise ValueError(f"source skin point positions do not replay from the GLB: {fj}")


def attach(parent, parent_sha, atlas, screening, screen_sha, collision, collision_sha, output):
    from anatomy_lab import MAX_CATALOG_BYTES
    from moving_transport import ARTIFACTS

    scene = verified_json(parent / "motion.json", parent_sha, 1 << 20)
    catalog = verified_json(atlas / "catalog.json", scene["catalog_sha256"], MAX_CATALOG_BYTES)
    screen = verified_json(screening / "screen.json", screen_sha, 32 << 20)
    checked = verified_json(collision, collision_sha, 12 << 20)
    states = [f["state_sha256"] for f in scene["frames"]]
    if (scene["coordinates"]["world_to_glb"][:3] != np.c_[BASIS, np.zeros(3)].tolist()
            or checked["format"] != "hmm.anatomy.source-skinning-collision/1"
            or screen["format"] != "hmm.anatomy.source-skinning-screen/1"
            or checked["motion_sha256"] != screen["motion_sha256"] or checked["screen_sha256"] != screen_sha
            or any(doc["state_sha256"] != states or doc["catalog_sha256"] != scene["catalog_sha256"]
                   or doc["trajectory_sha256"] != scene["trajectory_sha256"] for doc in (screen, checked))):
        raise ValueError("candidate and collision evidence do not describe this exact trajectory")

    def artifact(name):
        info = scene["artifacts"][name]
        raw = read_bounded(parent / name, ARTIFACTS[name])
        if (len(raw), digest(raw)) != (info["bytes"], info["sha256"]):
            raise ValueError(f"source MotionScene artifact differs: {name}")
        return raw

    raw = artifact("motion.glb")
    doc, blob = unpack(raw)
    coverage = json.loads(artifact("coverage.json"))
    native = {row["joint"]: row["target"] for row in coverage["bind_correspondences"]}
    inventory = {row["fj_id"]: row for row in catalog["meshes"]}
    eligible = {fj for fj, row in screen["rows"].items() if row["status"] == "LOCAL_QA_PASS_COLLISION_PENDING"}
    if eligible != checked["rows"].keys():
        raise ValueError("collision receipts omit or add screened original FJs")
    times = np.array([f["frame_time"] for f in scene["frames"]])
    clock, = {s["input"] for s in doc["animations"][0]["samplers"]}
    clip = Clip(times)
    clip.doc, clip.blob, clip.clock = doc, bytearray(blob), clock
    roots = doc["scenes"][doc["scene"]]["nodes"]
    derived = list(roots)
    material = clip.material("BodyParts3D 4.3 · visual approximation", [.46, .115, .083])
    inverse = array(doc, blob, doc["skins"][0]["inverseBindMatrices"]).reshape(-1, 4, 4).transpose(0, 2, 1)
    objects = {}
    for fj, row in sorted(checked["rows"].items()):
        if row["status"] != "PASS_VISUAL_APPROXIMATION":
            continue
        if [x["index"] for x in row["states"]] != list(range(len(states))) or any(
                f["novel_self_pairs"] or f["novel_native_bones"] for f in row["states"]):
            raise ValueError(f"source skinning did not pass per-frame collisions: {fj}")
        fit = screen["rows"][fj]
        item = inventory[fj]
        path = screening / f"{fj}.npz"
        raw = read_bounded(path, 2 << 20)
        if digest(raw) != row["npz_sha256"] or fit["source_sha256"] != item["sha256"]:
            raise ValueError(f"source transfer geometry or identity differs: {fj}")
        with np.load(BytesIO(raw), allow_pickle=False) as mesh:
            p, f, j, w = (mesh[k] for k in ("positions", "faces", "joints", "weights"))
        donor_node = fit["donor_node"]
        roots.remove(donor_node)
        node, _ = clip.mesh(fj, LAYER, p, f, material, w, j,
                            fj_id=fj, fma_id=f"FMA{item['fma_id']}", bp_id=item["bp_id"],
                            source_sha256=item["sha256"], source_dataset="BodyParts3D",
                            display_status="SKINNING_PREVIEW", visualization_mode="VISUAL_APPROXIMATION",
                            human_validation="NOT_VALIDATED")
        objects[fj] = SkinObject(fj_id=fj, source_sha256=item["sha256"], node=node, donor_node=donor_node,
                                 donor_mesh_sha256=fit["donor_mesh_sha256"],
                                 weights_sha256=digest(j.tobytes() + w.tobytes()),
                                 source_m_to_donor_rest_glb_m=fit["source_m_to_donor_rest_glb_m"],
                                 anchors=[SkinAnchor(body=native[int(i)]["body"], geom=native[int(i)]["geom"],
                                                     joint=int(i), donor_rest_glb_to_joint_m=inverse[i].tolist())
                                          for i in np.unique(j[w > 0])],
                                 indices=fit["probes"]["source_indices"], world_m=fit["probes"]["world_m"])
    if not objects:
        raise ValueError("no original muscle passed visual and collision QA")
    doc["scenes"][0]["name"] = "Saved replay · original-source visual approximations"
    doc["scenes"].append({"name": "Saved replay · derived MyoSuite comparison", "nodes": derived})
    packet = SkinBindings(source_motion_sha256=parent_sha, catalog_sha256=scene["catalog_sha256"],
                          run_id=scene["run_id"],
                          model_sha256=scene["model"]["asset_sha256"], trajectory_sha256=scene["trajectory_sha256"],
                          source_screen_sha256=screen_sha, collision_screen_sha256=collision_sha,
                          donor_glb_sha256=screen["donor_glb_sha256"], state_sha256=states, objects=objects)
    scene["source_skinning_parent_sha256"] = parent_sha
    scene["layers"][LAYER] = {"mode": "SKINNING_PREVIEW", "available": True,
                              "description": "Original BodyParts3D · VISUAL_APPROXIMATION · NOT_VALIDATED"}
    scene["default_layers"].append(LAYER)
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    with TemporaryDirectory(prefix=".source-skinning-", dir=output.parent) as temp:
        target = Path(temp) / "clip"
        target.mkdir()
        for name in scene["artifacts"].keys() - {"motion.glb"}:
            (target / name).write_bytes(artifact(name))
        clip.finish(target / "motion.glb")
        (target / ARTIFACT).write_bytes(canonical(packet.model_dump(mode="json")) + b"\n")
        for name, max_size in (("motion.glb", ARTIFACTS["motion.glb"]), (ARTIFACT, LIMIT)):
            content = read_bounded(target / name, max_size)
            scene["artifacts"][name] = {"bytes": len(content), "sha256": digest(content)}
        (target / "motion.json").write_bytes(canonical(scene) + b"\n")
        d, b = unpack((target / "motion.glb").read_bytes())
        verify_packet(packet, scene, catalog, atlas / "meshes", d, b, coverage)
        target.rename(output)
    print(f"{len(objects)} original source muscles passed visual-only checks over {len(states)} states")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("parent", "atlas", "screening", "collision", "output"):
        parser.add_argument(name, type=Path)
    for name in ("parent-sha", "screen-sha", "collision-sha"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    attach(args.parent, args.parent_sha, args.atlas, args.screening, args.screen_sha,
           args.collision, args.collision_sha, args.output)
