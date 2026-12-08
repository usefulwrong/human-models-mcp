"""Verified, paged object-level coverage shared by the local atlas clients."""

from collections import Counter, defaultdict
import json
import re
from typing import Literal

from pydantic import Field, TypeAdapter

from anatomy_lab import Contract, DisplayLayer, Fj, MotionMode, Sha, Side, digest, read_bounded
from organ_bindings import Bp, Fma, Matrix

FORMAT = "hmm.anatomy.source-coverage/1"
MAX_LEDGER_BYTES = 32 << 20
SOURCE_COUNT = 3210
MOVING = frozenset(("RIGID_FOLLOW_ILLUSTRATIVE", "MULTI_ANCHOR_DEFORM_ILLUSTRATIVE",
                    "EXISTING_LEGACY_SKINNING", "SKINNING_PREVIEW"))


class AnchorReceipt(Contract):
    body: str
    body_id: int | None = None
    geom: str | None = None
    geom_id: int | None = None
    geometry_sha256: Sha | None = None


class BindingReceipt(Contract):
    format: Literal["hmm.anatomy.binding/1", "hmm.anatomy.binding/2",
                    "hmm.anatomy.binding/3", "hmm.anatomy.binding/4", "hmm.anatomy.binding/5"]
    sha256: Sha
    node: int = Field(ge=0)
    source_mm_to_anchor_m: Matrix | None
    source_frame: Literal["bp3d_4_3_native_mm"]
    anchor_frame: Literal["mujoco_body_local_m", "donor_rest_glb_m"]
    world_frame: Literal["mujoco_world_m_z_up"]
    motion_sha256: Sha
    trajectory_sha256: Sha
    scientific_status: Literal["EXPERIMENTAL_UNVERIFIED"]


class IdentityClaim(Contract):
    source_id: str
    version: str
    fma_id: Fma | None = None
    bp_id: Bp | None = None
    row: int | None = None
    row_sha256: Sha | None = None
    label: str | None = None
    patient_side: Side | None = None
    source_path: str | None = None


class IdentityDecision(Contract):
    format: Literal["hmm.anatomy.identity/1"]
    classification: Literal["EXACT", "CONCEPT_DISAGREEMENT", "DISTINCT_BP_FOR_SAME_FMA",
                            "LABEL_OR_SIDE_DISAGREEMENT", "UNRESOLVED"]
    obj_fields: dict[str, str]
    obj_fields_sha256: dict[str, Sha]
    original_repr_confirmed_by_filename: bool
    alias_authorized: Literal[False]


class Availability(Contract):
    browser_search: bool
    mcp: bool
    blender: bool
    full_static_atlas: bool


class CoverageRow(Contract):
    fj_id: Fj
    source_id: Literal["bp3d_43_meshes"]
    source_version: Literal["4.3"]
    source_sha256: Sha
    source_bytes: int = Field(ge=1)
    layer: DisplayLayer | None
    side: Side
    label: str = Field(max_length=1000)
    region: str = Field(max_length=80)
    region_evidence: dict
    geometry_state: Literal["listed", "verified", "degraded", "absent"]
    geometry_checks: dict
    renderable: bool
    identity_status: Literal["EXACT_SOURCE_MATCH", "DISPUTED", "UNKNOWN"]
    identity_reasons: list[str]
    identities: list[IdentityClaim] = Field(max_length=3)
    identity_decision: IdentityDecision | None = None
    membership_refs: list[str] = Field(max_length=1000)
    duplicate_concept_fj: list[Fj] = Field(max_length=500)
    coalesced_geometry_fj: list[Fj] = Field(max_length=500)
    motion_mode: MotionMode
    motion_reason: str
    decision_origin: str
    anchor_candidates: list[AnchorReceipt] = Field(max_length=32)
    binding: BindingReceipt | None
    independent_validation: Literal[False]
    selected_in_animated_glb: bool
    motion_evidence: dict | None = None
    availability: Availability


ROWS = TypeAdapter(list[CoverageRow])


def composite_motion(rows):
    """Count original members with observed motion, retaining legacy ledger support."""
    moving = sorted(
        row["fj_id"] for row in rows if motion_is_time_varying(row)
    )
    return {"recorded_fj_count": len(rows), "animated_fj": moving,
            "coverage": "FULL_ANIMATED" if moving and len(moving) == len(rows) else
            "PARTIAL" if moving else "STATIC_REFERENCE"}


def motion_is_time_varying(row):
    evidence = row.get("motion_evidence")
    if evidence is None:
        return row["selected_in_animated_glb"]
    return evidence["time_varying_relative_to_native_pelvis"]


def summarize(rows):
    def counts(subset):
        mode = Counter(row["motion_mode"] for row in subset)
        identity = Counter(row["identity_decision"]["classification"] for row in subset if row.get("identity_decision"))
        rigged = sum(mode[key] for key in MOVING)
        measured = all(row.get("motion_evidence") for row in subset)
        moving = sum(motion_is_time_varying(row) for row in subset) if measured else rigged
        return {"source_fj": len(subset), "animated_fj": moving,
                "motion_mode": dict(sorted(mode.items())),
                "geometry_state": dict(sorted(Counter(row["geometry_state"] for row in subset).items())),
                "identity_status": dict(sorted(Counter(row["identity_status"] for row in subset).items())),
                **({"identity_classification": dict(sorted(identity.items()))} if identity else {}),
                **({"rigged_fj": rigged, "rendered_dynamic_fj": rigged, "time_varying_fj": moving,
                    "human_validated_fj": 0} if measured else {})}

    buckets = defaultdict(list)
    for row in rows:
        for key in (("by_layer", row["layer"] or "unknown"), ("by_region", row["region"]),
                    ("by_region_layer", row["region"] + "/" + (row["layer"] or "unknown"))):
            buckets[key].append(row)
    result = counts(rows)
    for (field, name), subset in sorted(buckets.items()):
        result.setdefault(field, {})[name] = counts(subset)
    return result


class SourceCoverage:
    def __init__(self, path, expected, atlas, scene, motion_sha, bound):
        raw = read_bounded(path, MAX_LEDGER_BYTES)
        if digest(raw) != expected:
            raise ValueError("source coverage SHA-256 differs")
        ledger = json.loads(raw)
        source_sha, index_sha, pack_of, _ = atlas.display
        data, metadata_sha, records = atlas.static_metadata
        if (ledger["format"] != FORMAT or ledger["catalog_sha256"] != atlas.atlas_sha256
                or ledger["source_mesh_inventory_sha256"] != source_sha
                or ledger["display_index_sha256"] != index_sha or ledger["display_metadata_sha256"] != metadata_sha
                or ledger["motion_sha256"] != motion_sha or ledger["run_id"] != scene["run_id"]
                or ledger["trajectory_sha256"] != scene["trajectory_sha256"]
                or ledger["model_sha256"] != scene["model"]["asset_sha256"]):
            raise ValueError("source coverage catalog, display, model or run differs")
        rows = ledger["rows"]
        if not isinstance(rows, list) or len(rows) != SOURCE_COUNT:
            raise ValueError("source coverage requires exactly 3,210 rows")
        ROWS.validate_python(rows)
        self.rows = rows
        self.by_fj = {row["fj_id"]: row for row in rows}
        if len(self.by_fj) != len(rows) or set(self.by_fj) != records.keys():
            raise ValueError("source coverage FJ inventory differs from the catalog")
        enabled = {}
        for fj, row in self.by_fj.items():
            source = records[fj]
            if ((row["source_sha256"], row["source_bytes"], row["side"]) !=
                    (source["sha256"], source["bytes"], source["side"])
                    or row["layer"] != data["parts"].get(fj, {}).get("layer")
                    or (row["renderable"] and fj not in pack_of)
                    or not row["availability"]["mcp"]):
                raise ValueError(f"source coverage row disagrees with installed atlas: {fj}")
            animated = row["motion_mode"] in MOVING
            binding = row["binding"]
            if (animated != row["selected_in_animated_glb"] or animated != bool(binding)
                    or (motion_is_time_varying(row) and not animated)
                    or animated and (row["identity_status"] != "EXACT_SOURCE_MATCH"
                                     or binding["motion_sha256"] != motion_sha
                                     or binding["trajectory_sha256"] != scene["trajectory_sha256"])):
                raise ValueError(f"invalid source coverage motion assignment: {fj}")
            if animated and ((binding["format"] == "hmm.anatomy.binding/5") != (binding["source_mm_to_anchor_m"] is None)):
                raise ValueError(f"source coverage transform does not match binding version: {fj}")
            if animated:
                enabled[fj] = row["source_sha256"], binding["node"], binding["sha256"]
        if enabled != bound:
            raise ValueError("source coverage motion assignments differ from verified GLB bindings")
        counts = summarize(rows)
        if counts != ledger["counts"]:
            raise ValueError("source coverage totals differ from object inventory")
        self.summary = {"format": FORMAT, "ledger_sha256": expected, "source_mesh_inventory_sha256": source_sha,
                        "counts": counts, "concept_denominators": ledger["concept_denominators"]}
        self.membership_receipts = ledger["membership_row_receipts"]
        self.members = defaultdict(set)
        for row in atlas.catalog["components"]:
            self.members[f"FMA{row['fma_id']}"].add(row["fj_id"])
        self.layers = {row["layer"] for row in rows}
        self.search_terms = {row["fj_id"]: set(re.findall(r"[^\W_]+", row["label"].casefold())) for row in rows}

    def inspect(self, fj):
        row = self.by_fj[fj]
        return {**row, "ledger_sha256": self.summary["ledger_sha256"],
                "membership_row_receipts": {ref: self.membership_receipts[ref] for ref in row["membership_refs"]}}

    def query(self, request):
        text = (request.query or "").strip()
        ident = text.upper().replace("FMA:", "FMA")
        tokens = set(re.findall(r"[^\W_]+", text.casefold()))

        def matches(row):
            if any(wanted is not None and row[key] != wanted for key, wanted in (
                ("layer", request.layer), ("side", request.side), ("region", request.region),
                ("motion_mode", request.motion_mode),
            )):
                return False
            fj = row["fj_id"]
            if ident.startswith(("FJ", "BP", "FMA")) and re.fullmatch(r"(?:FJ\d+M?|BP\d+|FMA\d+)", ident):
                return (fj == ident or fj in self.members.get(ident, ())
                        or any(ident in (claim.get("bp_id"), claim.get("fma_id")) for claim in row["identities"]))
            return not text or bool(tokens) and all(
                any(term.startswith(token) for term in self.search_terms[fj]) for token in tokens)

        found = [row for row in self.rows if matches(row)]
        page = found[request.offset:request.offset + request.limit]
        next_offset = request.offset + len(page)
        # Row-level original table references are returned on object inspection.
        concept = None
        if ident in self.members:
            members = [self.by_fj[fj] for fj in sorted(self.members[ident])]
            concept = {"fma_id": ident, **composite_motion(members)}
        return {"status": "ok", **self.summary, "total": len(found), "offset": request.offset,
                "next_offset": next_offset if next_offset < len(found) else None,
                **({"concept": concept} if concept else {}),
                "rows": [{key: value for key, value in row.items() if key != "membership_refs"} for row in page]}
