"""Original identities and numeric checks for source-follow visuals."""

import sys
from pathlib import Path

import numpy as np
import pytest

LAB = Path(__file__).resolve().parents[1] / "scripts" / "anatomy_lab"
sys.path.insert(0, str(LAB))
from build_coverage import motion_evidence, source_center, source_identity  # noqa: E402
from moving.anchor_assembly import choose_representations  # noqa: E402
from moving.glb import BASIS, skin_points  # noqa: E402
from moving.source_skinning import transfer_weights  # noqa: E402
from source_coverage import composite_motion  # noqa: E402
from source_topology import topology  # noqa: E402


@pytest.mark.parametrize(("version", "fma", "bp", "label", "expected"), [
    ("4.3", "FMA123", "BP123", "Left Radius", "EXACT"),
    ("4.3", "FMA123", "BP105", "Left Radius", "DISTINCT_BP_FOR_SAME_FMA"),
    ("4.3", "FMA999", "BP123", "Left Radius", "CONCEPT_DISAGREEMENT"),
    ("4.3", "FMA123", "BP123", "Right Radius", "LABEL_OR_SIDE_DISAGREEMENT"),
    ("4.3i", "FMA123", "BP123", "Left Radius", "UNRESOLVED"),
    ("4.3", "FMA123", "BP123", "Left \ufffd", "UNRESOLVED"),
])
def test_original_claims_never_authorize_an_alias(version, fma, bp, label, expected):
    original = f"""# Compatibility version : {version}
# File ID : FJ123
# Concept ID : {fma}
# Representation ID : {bp}
# English name : {label}
# Bounds(mm): (-2.5,-3,2)-(2.5,3,8)
""".encode()
    pin = {"source_primary_fma": "FMA123", "source_representation_bp": "BP123", "upstream_path": "meshes/x.obj"}
    primary = {"cdi_name": "FMA123", "rep_id": "BP123", "cdi_name_e": "Left Radius", "source_row": 8,
               "source_row_sha256": "0" * 64}
    identity, _, claims, decision = source_identity("FJ123", pin, {"side": "left"}, primary, original)
    assert (identity == "EXACT_SOURCE_MATCH") == (expected == "EXACT")
    assert decision["classification"] == expected and not decision["alias_authorized"]
    assert claims[0]["label"] == label
    assert source_center(original) == [0., 0., .005]


def test_root_rigid_transport_is_counted_only_with_relative_motion():
    root = np.tile(np.eye(4), (3, 1, 1))
    root[:, 0, 3] = [0., .4, .8]
    world = root.copy()
    world[:, :3, :3] = BASIS.T
    world[:, :3, 3] = root[:, :3, 3] @ BASIS
    rigid = {"format": "hmm.anatomy.binding/4"}
    assert not motion_evidence(world, root, [0, 0, 0], rigid, [])["time_varying_relative_to_native_pelvis"]
    world[1, 2, 3] += .021
    assert motion_evidence(world, root, [0, 0, 0], rigid, [])["time_varying_relative_to_native_pelvis"]


def test_composite_coverage_uses_observed_motion_and_supports_legacy_ledgers():
    carried = {"fj_id": "FJ1", "selected_in_animated_glb": True,
               "motion_evidence": {"time_varying_relative_to_native_pelvis": False}}
    legacy = {"fj_id": "FJ2", "selected_in_animated_glb": True}
    assert composite_motion([carried, legacy]) == {
        "recorded_fj_count": 2, "animated_fj": ["FJ2"], "coverage": "PARTIAL",
    }
    assert composite_motion([])["coverage"] == "STATIC_REFERENCE"


def test_duplicate_concept_screen_picks_just_one_representative():
    rows = {fj: {"object": {"anchor_geom": "radius_mirror", "fma_id": "FMA1"}, "reasons": reasons}
            for fj, reasons in (("FJ10", ["NOVEL_SURFACE_INTERSECTIONS"]), ("FJ20", []))}
    choose_representations(rows, {"FMA1": {"FJ10", "FJ20"}})
    assert rows["FJ20"]["representation_selection"]["passing_source_fj"] == ["FJ20"]
    assert rows["FJ20"]["reasons"] == [] and rows["FJ10"]["reasons"]
    choose_representations(rows, {"FMA1": {"FJ10", "FJ20", "FJ40"}})
    assert rows["FJ20"]["reasons"]


def test_authored_weight_transfer_retains_sparse_slots_and_seams():
    donor = np.eye(3)
    points = np.array([donor[0], donor[0], [.2, .3, .4]])
    donor_joints = np.array([[0, 1, 2, 3], [0, 1, 2, 4], [0, 1, 2, 5]], dtype="u1")
    donor_weights = np.full((3, 4), .25)
    ids, weights, discarded = transfer_weights(points, donor, donor_joints, donor_weights)
    assert discarded > 0 and ids.shape == weights.shape == (3, 4)
    np.testing.assert_array_equal(ids[0], ids[1])
    np.testing.assert_array_equal(weights[0], weights[1])
    np.testing.assert_allclose(weights.sum(1), np.ones(3))
    transforms = np.broadcast_to(np.eye(4), (6, 4, 4)).copy()
    transforms[:, 2, 3] = .07
    np.testing.assert_allclose(skin_points(points, ids, weights, transforms), points + [0, 0, .07], atol=1e-7)


def test_shared_source_vertices_do_not_create_false_boundary():
    vertices = np.array([(0., 0., 0.), (1., 0., 0.), (0., 1., 0.), (0., 0., 1.), (0., 0., 0.)])
    faces = np.array([(0, 2, 1), (4, 1, 3), (0, 3, 2), (1, 2, 3)])
    boundary, result = topology(vertices, faces)
    assert len(boundary) == result["welded_boundary_edges"] == 0
    boundary, result = topology(vertices, faces[1:])
    assert len(boundary) == result["welded_boundary_edges"] == 3
    assert result["boundary_degree_other_than_two"] == 0
