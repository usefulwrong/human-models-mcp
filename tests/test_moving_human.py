"""Small self-contained fixture for typed replay identity and bounded artifacts."""

import hashlib
import json
from pathlib import Path
import sys

import numpy as np
from pydantic import ValidationError
import pytest

LAB = Path(__file__).resolve().parents[1] / "scripts/anatomy_lab"


FIXTURE = Path(__file__).with_name("fixtures") / "motion-view-synthetic.json"


def test_view_and_corrupted_local_assets(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "path", [*sys.path, str(LAB)])
    from anatomy_lab import REQUEST
    from moving_transport import WholeMotion

    view = json.loads(FIXTURE.read_text())
    run_id = view["run_id"]
    run = tmp_path / "results" / run_id
    run.mkdir(parents=True)
    files = {"manifest.json": b"synthetic manifest", "trajectory.npz": b"synthetic trajectory",
             "motion.glb": b"synthetic transport bytes"}

    def digest(name):
        return hashlib.sha256(files[name]).hexdigest()

    for name, data in files.items():
        (run / name if name.endswith((".json", ".npz")) else tmp_path / name).write_bytes(data)
    atlas_hash = "2" * 64
    motion = {"schema_version": "hmm.anatomy.motion/1", "catalog_sha256": atlas_hash, "run_id": run_id,
              "trajectory_sha256": digest("trajectory.npz"), "source_manifest_sha256": digest("manifest.json"),
              "layers": {"MUSCLES": {"available": True}, "SKIN": {"available": False}},
              "frames": [{"state_index": 0}],
              "artifacts": {"motion.glb": {"sha256": digest("motion.glb"), "bytes": len(files["motion.glb"])}}}
    path = tmp_path / "motion.json"
    path.write_text(json.dumps(motion))
    scene_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    installed = WholeMotion(path, scene_sha, run.parent, atlas_hash)
    view["motion_sha256"] = scene_sha
    fields = {"operation": "whole.set_view", "run_id": run_id, "view": view}

    assert installed.call(REQUEST.validate_python(fields))["view"] == view
    query = {"operation": "whole.binding", "run_id": run_id, "anatomy_id": "FJ1", "state_index": 0}
    assert installed.call(REQUEST.validate_python(query))["display_status"] == "NOT_ANIMATED"
    for invalid in ({"state_index": -1}, {"anatomy_id": "FJ-1"}, {"anatomy_id": "FMA-1"}):
        with pytest.raises(ValidationError):
            REQUEST.validate_python({**query, **invalid})
    readiness = tmp_path / "readiness.json"
    evidence = {"fj_id": "FJ1", "motion_binding": "UNMAPPED", "motion_display": "NOT_ANIMATED"}
    ledger = {"format": "hmm.anatomy.motion-readiness/1", "catalog_sha256": atlas_hash,
              "motion_sha256": scene_sha, "run_id": run_id, "trajectory_sha256": motion["trajectory_sha256"],
              "source_fj_count": 1, "rows": [evidence]}
    readiness.write_text(json.dumps(ledger))
    with pytest.raises(ValueError, match="motion-readiness SHA"):
        installed.install_readiness(readiness, "0" * 64)
    installed.install_readiness(readiness, hashlib.sha256(readiness.read_bytes()).hexdigest())
    assert installed.readiness == {"FJ1": evidence}
    assert installed.call(REQUEST.validate_python(fields))["view"] == view
    with pytest.raises(ValueError, match="state is unavailable"):
        installed.call(REQUEST.validate_python({**fields, "view": {**view, "state_index": 1}}))
    with pytest.raises(ValueError, match="moving layers"):
        installed.call(REQUEST.validate_python({**fields, "view": {**view, "layers": ["SKIN"]}}))
    with pytest.raises(ValueError, match="catalog SHA"):
        WholeMotion(path, scene_sha, run.parent, "3" * 64).verified()
    with installed.open_artifact("motion.glb") as (stream, _):
        assert stream.read() == files["motion.glb"]
    (tmp_path / "motion.glb").write_bytes(b"x" * len(files["motion.glb"]))
    with pytest.raises(ValueError, match="artifact size or SHA"):
        with installed.open_artifact("motion.glb"):
            pytest.fail("corrupted motion GLB opened")
    (run / "trajectory.npz").write_bytes(b"changed")
    with pytest.raises(ValueError, match="trajectory SHA"):
        installed.verified()


def test_organ_binding_rest_and_frame_identity(monkeypatch):
    monkeypatch.setattr(sys, "path", [*sys.path, str(LAB)])
    from organ_bindings import BindingRegistry

    digest = "a" * 64
    anchor = np.eye(4)
    anchor[:3, 3] = [1, 2, 3]
    source_mm = np.diag([.001, .001, .001, 1.])
    source_mm[:3, 3] = [4, 5, 6]
    local = np.linalg.inv(anchor) @ source_mm
    rest = {"method": "test", "source_mm_to_neutral_world_m": source_mm.tolist(),
            "anchor_neutral_to_world_m": anchor.tolist(), "source_mm_to_anchor_m": local.tolist(),
            "reference_source_sha256": {"FJ2": digest}, "native_skull_geometry_sha256": digest,
            "fit_metrics_m": {"synthetic": 0}}
    frames = [{"state_index": i, "state_sha256": digest,
               "source_m_to_world_m": (source_mm @ np.diag([1000., 1000., 1000., 1.])).tolist()}
              for i in range(3)]
    organ = {"fj_id": "FJ1", "fma_id": "FMA2", "composite_fma": "FMA3", "source_sha256": digest,
             "side": "left", "label": "Fixture organ", "node": 6}
    packet = dict.fromkeys(("catalog_sha256", "model_sha256", "model_recipe_sha256", "trajectory_sha256",
                            "source_motion_sha256", "neutral_qpos_sha256"), digest)
    packet.update(run_id="12345678-1234-1234-1234-123456789012", anchor_body="fixture", anchor_body_id=1,
                  skeletal_geometry="fixture", skeletal_geometry_id=0, frames=frames, organs=[organ],
                  limitations=["test"], rest_registration=rest)
    assert BindingRegistry.model_validate(packet).human_validation == "NOT_VALIDATED"
    for bad in ({"organs": [organ, organ]}, {"frames": [frames[0], frames[2], frames[2]]},
                {"anchor_body_id": 0}, {"catalog_sha256": "bad"}, {"anchor_body": None},
                {"rest_registration": {**rest, "source_mm_to_anchor_m": source_mm.tolist()}}):
        with pytest.raises(ValidationError):
            BindingRegistry.model_validate({**packet, **bad})
    for component in (-1., 0., float("nan")):
        broken = np.eye(4)
        broken[0, 0] = component
        with pytest.raises(ValidationError):
            BindingRegistry.model_validate({**packet, "frames": [
                {**frames[0], "source_m_to_world_m": broken.tolist()}, *frames[1:]]})


def test_exact_skeletal_candidates_and_proper_surface_fit(monkeypatch):
    monkeypatch.syspath_prepend(str(LAB / "moving"))
    monkeypatch.syspath_prepend(str(LAB.parent))
    monkeypatch.syspath_prepend(str(LAB))
    from atlas_motion_mapping import bone_labels, fit_groups, split

    aliases = bone_labels()
    assert aliases["left tenth rib"] == ("Rib10L", "left")
    assert aliases["distal phalanx of right little finger"] == ("hand_detail_r_5distph_new", "right")
    assert "left foot" not in aliases and "intervertebral disk of axis" not in aliases
    cloud = np.random.default_rng(17).normal(size=(77, 3))
    train, held = split(cloud, 30)
    assert not ({tuple(point) for point in train} & {tuple(point) for point in held})
    shift = np.array([1., -2., .3])
    fitted, translation = fit_groups([(train, train + shift)])
    np.testing.assert_allclose(fitted, np.eye(3), atol=1e-12)
    np.testing.assert_allclose(translation, shift, atol=1e-12)


def test_regional_bindings_allow_independent_anchors_and_reject_conflicts(monkeypatch):
    monkeypatch.syspath_prepend(str(LAB))
    from organ_bindings import RegionalRegistry

    sha = "a" * 64
    rigid = np.eye(4).tolist()
    millimetres = np.diag([.001, .001, .001, 1.]).tolist()
    frames = [{"state_index": i, "state_sha256": sha, "source_m_to_world_m": rigid} for i in range(3)]
    rest = {"method": "fixture", "source_mm_to_neutral_world_m": millimetres,
            "anchor_neutral_to_world_m": rigid, "source_mm_to_anchor_m": millimetres,
            "reference_source_sha256": {"FJ3": sha}, "neutral_qpos_sha256": sha, "fit_metrics_m": {}}
    part = {"fj_id": "FJ1", "bp_id": "BP1", "fma_id": "FMA1", "composite_fma": "FMA3",
            "source_id": "bp3d_43_meshes", "source_sha256": sha, "label": "fixture", "side": "right",
            "node": 17, "membership_source": "bp3d_43_components"}
    region = {"region": "thorax", "anchor_body": "sternum", "anchor_body_id": 4, "anchor_geom": "Sternum",
              "anchor_geom_id": 5, "anchor_geometry_sha256": sha, "composite_fma": "FMA3",
              "composite_label": "fixture", "coverage": "PARTIAL", "recorded_fj_count": 2,
              "limitations": ["fixture"], "rest_registration": rest, "organs": [part], "frames": frames}
    other = {**region, "anchor_body": "thoracic6", "anchor_body_id": 9, "anchor_geom": "thoracic6",
             "anchor_geom_id": 8, "composite_fma": "FMA4",
             "organs": [{**part, "fj_id": "FJ2", "composite_fma": "FMA4", "node": 18}]}
    packet = dict.fromkeys(("catalog_sha256", "model_sha256", "model_recipe_sha256", "trajectory_sha256",
                            "source_motion_sha256", "geometry_screen_sha256", "coverage_sha256"), sha)
    packet.update(run_id="12345678-1234-1234-1234-123456789012", regions=[region, other])
    assert len(RegionalRegistry.model_validate(packet).regions) == 2
    for changes in ({"recorded_fj_count": 1}, {"frames": frames[::-1]},
                    {"frames": [{**frames[0], "source_m_to_world_m": np.diag([-1., 1., 1., 1.]).tolist()}, *frames[1:]]},
                    {"organs": [{**part, "composite_fma": "FMA4"}]},
                    {"organs": [{**part, "node": 18}]},
                    {"organs": [{**part, "fj_id": "FJ2"}]}):
        with pytest.raises(ValidationError):
            RegionalRegistry.model_validate({**packet, "regions": [{**region, **changes}, other]})
