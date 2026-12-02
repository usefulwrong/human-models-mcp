"""Typed local provenance for an optional illustrative MotionScene binding."""

from typing import Annotated, Literal
from uuid import UUID

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator


Fj = Annotated[str, Field(pattern=r"^FJ[1-9][0-9]{0,7}M?$")]
Fma = Annotated[str, Field(pattern=r"^FMA[1-9][0-9]{0,8}$")]
Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Row = tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]
Matrix = tuple[Row, Row, Row, Row]
Index = Annotated[int, Field(strict=True, ge=0, le=400)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class BoundOrgan(Contract):
    fj_id: Fj
    fma_id: Fma
    composite_fma: Fma
    source_sha256: Sha
    label: str = Field(min_length=1, max_length=150)
    side: Literal["left", "right", "unpaired", "midline", "unknown"]
    node: int = Field(strict=True, ge=0, le=8191)
    existing_source_overlap_fj: list[Fj] | None = Field(default=None, max_length=16)


class RestRegistration(Contract):
    method: str = Field(min_length=1, max_length=160)
    source_mm_to_neutral_world_m: Matrix
    anchor_neutral_to_world_m: Matrix
    source_mm_to_anchor_m: Matrix
    reference_source_sha256: dict[Fj, Sha] = Field(min_length=1, max_length=20)
    native_skull_geometry_sha256: Sha
    fit_metrics_m: dict[str, FiniteFloat]


class BindingFrame(Contract):
    state_index: Index
    state_sha256: Sha
    source_m_to_world_m: Matrix


def check_rigid_registration(rest, frames):
    scale = np.diag([1000., 1000., 1000., 1.])
    anchor = np.asarray(rest.anchor_neutral_to_world_m)
    registered = np.asarray(rest.source_mm_to_neutral_world_m) @ scale
    local = np.asarray(rest.source_mm_to_anchor_m) @ scale
    matrices = np.array([anchor, registered, local, *(frame.source_m_to_world_m for frame in frames)])
    rotations = matrices[:, :3, :3]
    if (not np.allclose(matrices[:, 3, :], [0, 0, 0, 1], atol=1e-9, rtol=0)
            or not np.allclose(rotations.transpose(0, 2, 1) @ rotations, np.eye(3), atol=1e-9, rtol=0)
            or not np.allclose(np.linalg.det(rotations), 1, atol=1e-9, rtol=0)
            or not np.allclose(anchor @ local, registered, atol=1e-9, rtol=0)):
        raise ValueError("improper rigid matrices or inconsistent neutral rest alignment")


class BindingRegistry(Contract):
    format: Literal["hmm.anatomy.binding/1"] = "hmm.anatomy.binding/1"
    source_dataset: Literal["BodyParts3D"] = "BodyParts3D"
    source_version: Literal["4.3"] = "4.3"
    catalog_sha256: Sha
    model_sha256: Sha
    model_recipe_sha256: Sha
    run_id: UUID
    trajectory_sha256: Sha
    source_motion_sha256: Sha
    anchor_body: str = Field(min_length=1, max_length=100)
    anchor_body_id: int = Field(strict=True, gt=0, le=4096)
    skeletal_geometry: str = Field(min_length=1, max_length=100)
    skeletal_geometry_id: int = Field(strict=True, ge=0, le=4096)
    neutral_qpos_sha256: Sha
    display_status: Literal["RIGID_FOLLOW_ILLUSTRATIVE"] = "RIGID_FOLLOW_ILLUSTRATIVE"
    scientific_status: Literal["EXPERIMENTAL_UNVERIFIED"] = "EXPERIMENTAL_UNVERIFIED"
    human_validation: Literal["NOT_VALIDATED"] = "NOT_VALIDATED"
    limitations: list[str] = Field(min_length=1, max_length=16)
    geometric_screen_sha256: Sha | None = None
    rest_registration: RestRegistration
    organs: list[BoundOrgan] = Field(min_length=1, max_length=16)
    frames: list[BindingFrame] = Field(min_length=3, max_length=401)

    @model_validator(mode="after")
    def check_inventory(self):
        if (len({row.fj_id for row in self.organs}) != len(self.organs)
                or len({row.node for row in self.organs}) != len(self.organs)
                or [frame.state_index for frame in self.frames] != list(range(len(self.frames)))):
            raise ValueError("duplicate binding or noncontiguous saved state indices")
        pairs = {(row.fj_id, peer) for row in self.organs for peer in row.existing_source_overlap_fj or []}
        if any(a == b or (b, a) not in pairs for a, b in pairs):
            raise ValueError("asymmetric or invalid pre-existing source overlaps")
        check_rigid_registration(self.rest_registration, self.frames)
        return self


Bp = Annotated[str, Field(pattern=r"^BP[1-9][0-9]{0,8}$")]
Name = Annotated[str, Field(min_length=1, max_length=150)]


class RegionalObject(BoundOrgan):
    bp_id: Bp
    source_id: Name
    source_geometry: Literal["original_bp3d_obj"] = "original_bp3d_obj"
    membership_source: Literal["bp3d_43_components", "bp3d_43i_components"]
    mapping_method: Literal["RIGID_NEUTRAL_TO_SAVED_BODY"] = "RIGID_NEUTRAL_TO_SAVED_BODY"
    display_status: Literal["RIGID_FOLLOW_ILLUSTRATIVE"] = "RIGID_FOLLOW_ILLUSTRATIVE"


class RegionalRest(Contract):
    method: Name
    source_mm_to_neutral_world_m: Matrix
    anchor_neutral_to_world_m: Matrix
    source_mm_to_anchor_m: Matrix
    reference_source_sha256: dict[Fj, Sha] = Field(min_length=1, max_length=64)
    neutral_qpos_sha256: Sha
    fit_metrics_m: dict[str, FiniteFloat]


class RegionalBinding(Contract):
    region: Name
    anchor_body: Name
    anchor_body_id: int = Field(strict=True, gt=0, le=4096)
    anchor_geom: Name
    anchor_geom_id: int = Field(strict=True, ge=0, le=4096)
    anchor_geometry_sha256: Sha
    composite_fma: Fma
    composite_label: Name
    coverage: Literal["PARTIAL", "FULL_INTENDED_REPRESENTATION"]
    recorded_fj_count: int = Field(strict=True, ge=1, le=4096)
    scientific_status: Literal["EXPERIMENTAL_UNVERIFIED"] = "EXPERIMENTAL_UNVERIFIED"
    human_validation: Literal["NOT_VALIDATED"] = "NOT_VALIDATED"
    limitations: list[Name] = Field(min_length=1, max_length=16)
    rest_registration: RegionalRest
    organs: list[RegionalObject] = Field(min_length=1, max_length=32)
    frames: list[BindingFrame] = Field(min_length=3, max_length=401)

    @model_validator(mode="after")
    def check_region(self):
        if ([frame.state_index for frame in self.frames] != list(range(len(self.frames)))
                or any(row.composite_fma != self.composite_fma for row in self.organs)
                or (self.coverage == "PARTIAL" and len(self.organs) >= self.recorded_fj_count)
                or (self.coverage == "FULL_INTENDED_REPRESENTATION" and len(self.organs) != self.recorded_fj_count)):
            raise ValueError("inconsistent regional membership, coverage or saved state indices")
        pairs = {(row.fj_id, fj) for row in self.organs for fj in row.existing_source_overlap_fj or ()}
        if any(a == b or (b, a) not in pairs for a, b in pairs):
            raise ValueError("asymmetric or invalid regional source overlap")
        check_rigid_registration(self.rest_registration, self.frames)
        return self


class RegionalRegistry(Contract):
    format: Literal["hmm.anatomy.binding/2"] = "hmm.anatomy.binding/2"
    source_dataset: Literal["BodyParts3D"] = "BodyParts3D"
    source_version: Literal["4.3"] = "4.3"
    source_frame: Literal["bp3d_native_mm"] = "bp3d_native_mm"
    vertex_frame: Literal["bp3d_native_m"] = "bp3d_native_m"
    world_frame: Literal["mujoco_world_m_z_up"] = "mujoco_world_m_z_up"
    blender_frame: Literal["blender_world_m_z_up"] = "blender_world_m_z_up"
    gltf_frame: Literal["gltf_world_m_y_up"] = "gltf_world_m_y_up"
    catalog_sha256: Sha
    model_sha256: Sha
    model_recipe_sha256: Sha
    run_id: UUID
    trajectory_sha256: Sha
    source_motion_sha256: Sha
    geometry_screen_sha256: Sha
    coverage_sha256: Sha
    regions: list[RegionalBinding] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def check_inventory(self):
        organs = [organ for region in self.regions for organ in region.organs]
        if (len({r.composite_fma for r in self.regions}) != len(self.regions)
                or len({o.fj_id for o in organs}) != len(organs)
                or len({o.node for o in organs}) != len(organs)):
            raise ValueError("ambiguous regional composite, source mesh or scene node")
        return self


class BatchTrack(Contract):
    body_id: int = Field(strict=True, gt=0)
    geom: Name
    geom_id: int = Field(strict=True, ge=0)
    geometry_sha256: Sha
    node: int = Field(strict=True, ge=0)
    body_to_world_m: list[Matrix] = Field(min_length=3, max_length=401)

    @model_validator(mode="after")
    def check_matrices(self):
        matrices = np.asarray(self.body_to_world_m)
        r = matrices[:, :3, :3]
        if (not np.allclose(matrices[:, 3], [0, 0, 0, 1], atol=1e-9, rtol=0)
                or not np.allclose(r.transpose(0, 2, 1) @ r, np.eye(3), atol=1e-9, rtol=0)
                or not np.allclose(np.linalg.det(r), 1, atol=1e-9, rtol=0)):
            raise ValueError("batch track must be a proper rigid pose")
        return self


class BatchObject(RegionalObject):
    node: int = Field(strict=True, ge=0)


class BatchGroup(Contract):
    region: Name
    composite_fma: Fma
    composite_label: Name
    coverage: Literal["PARTIAL"]
    track_id: Name
    screen_candidate: Name
    source_membership_basis: str = Field(min_length=1, max_length=600)
    recorded_fj_count: int = Field(strict=True, ge=2)
    rest_registration: RegionalRest
    inherited_fj: list[Fj]
    organs: list[BatchObject] = Field(min_length=1)

    @model_validator(mode="after")
    def check_group(self):
        count = len(self.organs) + len(self.inherited_fj)
        if not 2 <= count < self.recorded_fj_count or any(row.composite_fma != self.composite_fma for row in self.organs):
            raise ValueError("inconsistent batch organ coverage or membership")
        check_rigid_registration(self.rest_registration, [])
        return self


class BatchRegistry(Contract):
    format: Literal["hmm.anatomy.binding/3"] = "hmm.anatomy.binding/3"
    source_dataset: Literal["BodyParts3D"] = "BodyParts3D"
    source_version: Literal["4.3"] = "4.3"
    source_frame: Literal["bp3d_native_mm"] = "bp3d_native_mm"
    vertex_frame: Literal["bp3d_native_m"] = "bp3d_native_m"
    world_frame: Literal["mujoco_world_m_z_up"] = "mujoco_world_m_z_up"
    blender_frame: Literal["blender_world_m_z_up"] = "blender_world_m_z_up"
    gltf_frame: Literal["gltf_world_m_y_up"] = "gltf_world_m_y_up"
    display_status: Literal["RIGID_FOLLOW_ILLUSTRATIVE"] = "RIGID_FOLLOW_ILLUSTRATIVE"
    scientific_status: Literal["EXPERIMENTAL_UNVERIFIED"] = "EXPERIMENTAL_UNVERIFIED"
    human_validation: Literal["NOT_VALIDATED"] = "NOT_VALIDATED"
    catalog_sha256: Sha
    model_sha256: Sha
    model_recipe_sha256: Sha
    run_id: UUID
    trajectory_sha256: Sha
    source_motion_sha256: Sha
    geometry_screen_sha256: Sha
    overlap_sha256: Sha
    boundary_sha256: Sha
    coverage_sha256: Sha
    state_sha256: list[Sha] = Field(min_length=3, max_length=401)
    tracks: dict[Name, BatchTrack] = Field(min_length=1)
    groups: list[BatchGroup] = Field(min_length=1)
    limitations: list[Name] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def check_inventory(self):
        parts = [row for group in self.groups for row in group.organs]
        fj = [row.fj_id for row in parts] + [fj for group in self.groups for fj in group.inherited_fj]
        nodes = [row.node for row in parts] + [row.node for row in self.tracks.values()]
        if (len(set(fj)) != len(fj) or len(set(nodes)) != len(nodes)
                or len({group.composite_fma for group in self.groups}) != len(self.groups)
                or {group.track_id for group in self.groups} != self.tracks.keys()
                or len({track.body_id for track in self.tracks.values()}) != len(self.tracks)
                or any(len(track.body_to_world_m) != len(self.state_sha256) for track in self.tracks.values())):
            raise ValueError("duplicate batch organ, node or body, or inconsistent shared track")
        return self
