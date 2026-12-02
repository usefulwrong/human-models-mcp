"""Synthetic unit, side and clock controls for original anatomy registration."""

import sys
from pathlib import Path

import mujoco as mj
import numpy as np
from pydantic import ValidationError
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "anatomy_lab"))
from anchor_bindings import AnchorTrack  # noqa: E402
from anchor_kinematics import (  # noqa: E402
    bone_correspondence, body_tracks, neutral_pose, proper_poses, rest_to_segment, verify_rest, verify_side,
)


@pytest.fixture
def saved_scene():
    model = mj.MjModel.from_xml_string("""
        <mujoco><worldbody><body name="fixture" pos="0 0 1">
          <joint type="slide" axis="1 0 0"/><joint type="hinge" axis="0 0 1"/>
          <geom type="box" size=".04 .02 .01"/>
        </body></worldbody></mujoco>
    """)
    data = neutral_pose(model)
    spec = mj.mjtState.mjSTATE_INTEGRATION
    qpos = np.array([[0, 0], [.25, np.pi / 2], [.5, np.pi]])
    times = [.0, .25, .50]
    states = np.zeros((len(qpos), mj.mj_stateSize(model, spec)))
    for state, q, time in zip(states, qpos, times, strict=True):
        data.qpos[:] = q
        data.time = time
        mj.mj_getState(model, data, state, spec)
    return model, data, states, times, qpos, spec


def test_saved_anchor_translation_rotation_and_units(saved_scene):
    tracks = body_tracks(*saved_scene, [1])
    registered = np.diag([.001, .001, .001, 1.])
    registered[2, 3] = 1.
    local = rest_to_segment(tracks[1][0], registered)
    expected = [[.1, 0, 1, 1], [.25, .1, 1, 1], [.4, 0, 1, 1]]
    np.testing.assert_allclose(tracks[1] @ local @ [100, 0, 0, 1], expected, atol=1e-10, rtol=0)
    verify_rest(tracks[1][0], registered, local)
    with pytest.raises(ValueError, match="neutral pose"):
        verify_rest(tracks[1][1], registered, local)
    with pytest.raises(ValueError, match="metre scale"):
        rest_to_segment(tracks[1][0], np.eye(4))


def test_patient_side_and_missing_native_target():
    assert bone_correspondence("Left radius", "left", "radius_mirror") == "upper_limb"
    with pytest.raises(ValueError, match="wrong-sided"):
        bone_correspondence("Left radius", "right", "radius_mirror")
    with pytest.raises(ValueError, match="missing"):
        bone_correspondence("Left radius", "left", "radius")
    with pytest.raises(ValueError, match="missing"):
        bone_correspondence("Unmapped bone", "left", "no_native_geom")
    source = [[.1, 0, 0], [.2, 0, 0]]
    neutral = [[0, .4, 0], [0, .2, 0]]
    verify_side("left", np.array(source), np.array(neutral), 0.)
    with pytest.raises(ValueError, match="patient side"):
        verify_side("left", np.array(source), -np.array(neutral), 0.)


@pytest.mark.parametrize("matrix", [
    np.zeros((3, 3)), np.diag([-1, 1, 1, 1]), np.diag([1, 1, np.inf, 1]), np.diag([1, 1, 1, .5]),
])
def test_malformed_pose_and_anchor_packet(matrix):
    with pytest.raises(ValueError, match="rigid poses"):
        proper_poses(matrix)
    with pytest.raises(ValidationError):
        AnchorTrack(body_id=1, node=4, body_to_world_m=[matrix.tolist()] * 3)
