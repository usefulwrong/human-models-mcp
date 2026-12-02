"""Exercise batch source classification and fault rejection without modifying installed assets."""

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import sys

import pytest

LAB = Path(__file__).resolve().parents[1] / "scripts/anatomy_lab"


def test_census_distinguishes_source_identity_from_geometry_presence(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(LAB))
    from regional_census import inspect_mesh

    meshes = tmp_path / "meshes"
    meshes.mkdir()
    raw = (b"# Compatibility version : 4.3\n# File ID : FJ1\n# Concept ID : FMA2\n"
           b"# Representation ID : BP3\n# English name : Left example\n"
           b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    sha = hashlib.sha256(raw).hexdigest()
    meta = {"bytes": len(raw), "sha256": sha, "fma_id": 2, "bp_id": "BP3", "label": "Left example", "side": "left",
            "pinned_filename_fma_id": 2, "obj_concept_id": "FMA2", "obj_representation_id": "BP3",
            "identity_status": "MATCH"}
    pin = {"size": len(raw), "oid": sha, "source_primary_fma": "FMA2"}
    primary = {"art_id": "FJ1", "cdi_name": "FMA2", "rep_id": "BP3", "cdi_name_e": "Left example"}
    path = meshes / "FJ1.obj"
    assert inspect_mesh(tmp_path, "FJ1", meta, pin, primary)["identity_status"] == "SOURCE_MISSING"
    path.write_bytes(raw)
    exact = inspect_mesh(tmp_path, "FJ1", meta, pin, primary)
    assert exact["identity_status"] == "EXACT_SOURCE_MATCH"
    assert exact["evidence_class"] == "OUTSIDE_MOTION_SCOPE"
    conflict = inspect_mesh(tmp_path, "FJ1", meta, pin, {**primary, "rep_id": "BP4"})
    assert conflict["motion_status"] == "CONFLICT"
    assert conflict["obj_header"]["Representation ID"] == "BP3" and conflict["primary"]["rep_id"] == "BP4"
    path.write_bytes(raw.replace(b"BP3", b"BP4"))
    invalid = inspect_mesh(tmp_path, "FJ1", meta, pin, primary)
    assert invalid["identity_status"] == "INVALID_MESH" and invalid["observed_sha256"] != sha


@pytest.fixture(scope="module")
def installed_batch():
    names = ["HMM_TEST_BATCH_CLIP", "HMM_TEST_BATCH_ATLAS", "HMM_TEST_BATCH_RESULTS"]
    if not all(name in os.environ for name in names):
        pytest.skip("requires the verified local MotionScene, atlas and saved run")
    sys.path.insert(0, str(LAB))
    try:
        from anatomy_lab import digest
        from moving_transport import WholeMotion

        clip, atlas, results = (Path(os.environ[name]) for name in names)
        motion = clip / "motion.json"
        scene = json.loads(motion.read_bytes())
        installed = WholeMotion(motion, digest(motion.read_bytes()), results, scene["catalog_sha256"],
                                catalog=atlas / "catalog.json")
        legacy = installed.regional_registry(scene, installed.binding_registry(scene))
        return clip, atlas / "catalog.json", results, scene, legacy
    finally:
        sys.path.remove(str(LAB))


@pytest.mark.parametrize(("case", "message"), [
    ("unchanged", None),
    ("stale_sha", "artifact size or SHA"),
    ("missing_file", "invalid motion artifact"),
    ("old_source_version", "4.3"),
    ("wrong_model_sha", "identity, saved state"),
    ("wrong_state_sha", "identity, saved state"),
    ("wrong_fma", "source OBJ identity"),
    ("wrong_side", "source OBJ identity"),
    ("wrong_anchor", "exact compiled body"),
    ("mirror", "proper rigid pose"),
    ("shear", "proper rigid pose"),
    ("duplicate", "duplicate batch organ"),
    ("wrong_composite", "membership"),
    ("duplicate_legacy", "duplicates an existing object"),
    ("wrong_scene_node", "scene node index"),
    ("missing_coverage", "batch binding evidence is missing"),
    ("coordinated_off_track_pose", "exact saved compiled pose"),
])
def test_installed_batch_evidence(case, message, installed_batch, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(LAB))
    from anatomy_lab import canonical, digest
    from moving.glb import unpack
    from moving_transport import WholeMotion

    clip, catalog, runs, before, legacy = installed_batch
    scene = deepcopy(before)
    for name in scene["artifacts"]:
        shutil.copyfile(clip / name, tmp_path / name)
    packet = json.loads((tmp_path / "anatomy-batch.json").read_bytes())
    group = packet["groups"][0]
    track = packet["tracks"]["thoracic6"]
    organ = group["organs"][0]

    def replace(name, payload):
        (tmp_path / name).write_bytes(payload)
        scene["artifacts"][name] = {"bytes": len(payload), "sha256": digest(payload)}

    if case == "old_source_version":
        packet["source_version"] = "4.3i"
    elif case == "wrong_model_sha":
        packet["model_sha256"] = "0" * 64
    elif case == "wrong_state_sha":
        packet["state_sha256"][55] = "0" * 64
    elif case == "wrong_fma":
        organ["fma_id"] = "FMA7309"
    elif case == "wrong_side":
        organ["side"] = "left"
    elif case == "wrong_anchor":
        track["body_id"] += 1
    elif case == "mirror":
        track["body_to_world_m"][0][0][:3] = [-x for x in track["body_to_world_m"][0][0][:3]]
    elif case == "shear":
        track["body_to_world_m"][0][0][1] += .04
    elif case == "duplicate":
        group["organs"].append(deepcopy(organ))
    elif case == "wrong_composite":
        organ["composite_fma"] = "FMA7309"
    elif case == "duplicate_legacy":
        organ["node"] = legacy[0].organs[0].node
    elif case == "wrong_scene_node":
        organ["node"] = 100000
    elif case == "missing_coverage":
        del scene["artifacts"]["regional-census.json"]
    elif case == "coordinated_off_track_pose":
        # Matching GLB and receipt values still have to match the original MuJoCo body state.
        track["body_to_world_m"][0][0][3] += .013
        raw = bytearray((tmp_path / "motion.glb").read_bytes())
        doc, _ = unpack(raw)
        animation, = doc["animations"]
        channel, = (row for row in animation["channels"] if row["target"] ==
                    {"node": track["node"], "path": "translation"})
        accessor = doc["accessors"][animation["samplers"][channel["sampler"]]["output"]]
        view = doc["bufferViews"][accessor["bufferView"]]
        offset = 28 + struct.unpack_from("<I", raw, 12)[0] + view["byteOffset"]
        struct.pack_into("<f", raw, offset, track["body_to_world_m"][0][0][3])
        replace("motion.glb", raw)
    replace("anatomy-batch.json", canonical(packet))
    if case == "stale_sha":
        (tmp_path / "regional-overlap.json").write_bytes(b"changed")
    elif case == "missing_file":
        (tmp_path / "regional-overlap.json").unlink()
    raw = canonical(scene)
    motion = tmp_path / "motion.json"
    motion.write_bytes(raw)
    whole = WholeMotion(motion, digest(raw), runs, scene["catalog_sha256"], catalog=catalog)
    if message:
        with pytest.raises(ValueError, match=message):
            whole.batch_registry(whole.verified(), legacy)
    else:
        got, ledger = whole.batch_registry(whole.verified(), legacy)
        assert len(got.tracks) == 2 and len(got.groups) == 3 and len(got.state_sha256) == 111
        assert [row["accepted_fj"] for row in ledger["groups"].values()] == [
            ["FJ2421", "FJ2433", "FJ2439"], ["FJ2453", "FJ2454", "FJ2458"], ["FJ2443", "FJ2444", "FJ2447"]]
