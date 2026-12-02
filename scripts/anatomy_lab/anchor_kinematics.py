"""Anatomical bone correspondence and the saved-state rigid frame graph."""

import mujoco as mj
import numpy as np

from batch_validation import METRES_TO_MM
from human_models_mcp.scene_export import restore_state
from regional_validation import pose


ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth",
            "ninth", "tenth", "eleventh", "twelfth")


def bone_labels():
    """Use exact named anatomical level and side. Aggregate foot meshes are excluded."""
    names = {"atlas": ("cerv1", None), "axis": ("cerv2", None),
             "sacrum": ("sacrum", None), "mandible": ("jaw", None)}
    for level, ordinal in enumerate(ORDINALS, 1):
        names[f"{ordinal} thoracic vertebra"] = (f"thoracic{level}", None)
        if level <= 5:
            names[f"{ordinal} lumbar vertebra"] = (f"lumbar{level}", None)
        if 3 <= level <= 7:
            names[f"{ordinal} cervical vertebra"] = (
                "rotatedcerv7" if level == 7 else f"cerv{level}", None)
    wrists = {"lunate": "lunate", "scaphoid": "sdfastSCAPHOIDw", "pisiform": "sdfastPISIFORMw",
              "triquetral": "sdfastTRIQUETRALw"}
    for side in ("left", "right"):
        short = side[0]
        mirror = "_mirror" if side == "left" else ""
        for bone in ("femur", "tibia", "fibula", "talus", "patella"):
            names[f"{side} {bone}"] = (f"{short}_{bone}", side)
        names[f"{side} hip bone"] = (f"{short}_pelvis", side)
        for bone in ("clavicle", "scapula", "humerus", "ulna", "radius"):
            names[f"{side} {bone}"] = (bone + mirror, side)
        for label, geom in wrists.items():
            names[f"{side} {label}"] = (geom + mirror, side)
        for bone in ("capitate", "trapezium", "trapezoid", "hamate"):
            names[f"{side} {bone}"] = (f"hand_detail_{short}_{bone}", side)
        for level, ordinal in enumerate(ORDINALS, 1):
            names[f"{side} {ordinal} rib"] = (f"Rib{level}{short.upper()}", side)
        for digit, token in enumerate(("thumb", "index finger", "middle finger", "ring finger",
                                       "little finger"), 1):
            suffix = "_new" if digit >= 4 else ""
            names[f"{side} {ORDINALS[digit - 1]} metacarpal bone"] = (
                f"hand_detail_{short}_{digit}mc{suffix}", side)
            for part, prefix in (("proximal", "prox"), ("middle", "mid"), ("distal", "dist")):
                if digit == 1 and part == "middle":
                    continue
                native = f"thumb{prefix}" if digit == 1 else f"{digit}{prefix}ph{suffix}"
                names[f"{part} phalanx of {side} {token}"] = (f"hand_detail_{short}_{native}", side)
    return names


RIGID_ATOL = 1e-9


def proper_poses(value):
    matrices = np.asarray(value, dtype=float)
    if matrices.shape[-2:] != (4, 4) or not np.isfinite(matrices).all():
        raise ValueError("expected finite 4x4 rigid poses")
    rotation = matrices[..., :3, :3]
    if (not np.allclose(matrices[..., 3, :], [0, 0, 0, 1], atol=RIGID_ATOL, rtol=0)
            or not np.allclose(np.swapaxes(rotation, -1, -2) @ rotation, np.eye(3), atol=RIGID_ATOL, rtol=0)
            or not np.allclose(np.linalg.det(rotation), 1, atol=RIGID_ATOL, rtol=0)):
        raise ValueError("rigid poses must use metre scale and proper right-handed rotations")
    return matrices


def rest_to_segment(neutral_to_world, source_mm_to_neutral_world_m):
    neutral = proper_poses(neutral_to_world)
    spatial = proper_poses(np.asarray(source_mm_to_neutral_world_m) @ METRES_TO_MM)
    return np.linalg.solve(neutral, spatial) @ np.diag([.001, .001, .001, 1.])


def verify_rest(neutral_to_world, source_mm_to_neutral_world_m, source_mm_to_anchor_m):
    expected = rest_to_segment(neutral_to_world, source_mm_to_neutral_world_m)
    proper_poses(np.asarray(source_mm_to_anchor_m) @ METRES_TO_MM)
    if not np.allclose(expected, source_mm_to_anchor_m, atol=RIGID_ATOL, rtol=0):
        raise ValueError("anatomy rest transform disagrees with the registered neutral pose")


def bone_correspondence(label, side, geom):
    target = bone_labels().get(label.casefold())
    if target is None or target[0] != geom or (target[1] is not None and target[1] != side):
        raise ValueError("missing or wrong-sided bone correspondence")
    if geom.startswith(("cerv", "rotatedcerv")) or geom == "jaw":
        return "head_neck" if geom == "jaw" else "cervical_spine"
    if geom.startswith("thoracic"):
        return "thoracic_spine"
    if geom.startswith("lumbar"):
        return "lumbar_spine"
    if geom.startswith("Rib"):
        return "thorax"
    if geom.endswith("pelvis") or geom == "sacrum":
        return "pelvis"
    if geom.startswith("hand_detail_") or geom.startswith(("lunate", "sdfast")):
        return "hand"
    if geom.startswith(("clavicle", "scapula")):
        return "shoulder"
    if geom.startswith(("radius", "ulna", "humerus")):
        return "upper_limb"
    return "foot" if geom.endswith("talus") else "lower_limb"


def verify_side(side, source_points, neutral_target, world_midline_y):
    side_sign = {"right": -1, "left": 1}.get(side)
    if side_sign is not None and (
            side_sign * np.median(source_points[:, 0]) <= 0
            or side_sign * (np.median(neutral_target[:, 1]) - world_midline_y) <= 0):
        raise ValueError("source or neutral target points disagree with documented patient side")


def neutral_pose(model):
    neutral = mj.MjData(model)
    mj.mj_forward(model, neutral)
    return neutral


def body_tracks(model, data, states, times, qpos, spec, body_ids):
    tracks = {body: [] for body in body_ids}
    for i, (state, time) in enumerate(zip(states, times, strict=True)):
        restore_state(model, data, state, spec, qpos[i], time)
        for body, values in tracks.items():
            values.append(pose(data.xmat[body], data.xpos[body]))
    return {body: proper_poses(values) for body, values in tracks.items()}
