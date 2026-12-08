"""Assemble the deterministic original-FJ ledger from pinned source and scene receipts."""

import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import re

import numpy as np

from anatomy_lab import MAX_MESH_BYTES, Registry, canonical, digest, read_bounded
from batch_validation import METRES_TO_MM
from moving.glb import BASIS, rigid_node_tracks, unpack
from normalize_catalog import obj2fma, side
from regional_census import TABLES, TARGETS, obj_identity, pinned_sources
from source_coverage import FORMAT, MAX_LEDGER_BYTES, ROWS, SOURCE_COUNT, composite_motion, summarize

# Membership is a navigation cue. Narrow regions take precedence over their containers.
REGIONS = {
    7154: "head", 7155: "neck", 9576: "thorax", 9577: "abdomen", 9578: "pelvis",
    24138: "cervical_spine", 9140: "thoracic_spine", 16203: "lumbar_spine",
    33642: "shoulder", 7185: "upper_limb", 7186: "upper_limb", 9713: "hand", 9714: "hand",
    7187: "lower_limb", 7188: "lower_limb", 11343: "foot", 11344: "foot",
}
PARENTS = {"cervical_spine": {"neck"}, "thoracic_spine": {"thorax"}, "lumbar_spine": {"abdomen"},
           "hand": {"upper_limb"}, "shoulder": {"upper_limb"}, "foot": {"lower_limb"}}
STATIC_REASONS = {
    "skin": "No evaluated whole-surface attachment weights or seam validation.",
    "artery": "No source-supported moving network partition and branch-junction transfer.",
    "vein": "No source-supported moving network partition and branch-junction transfer.",
    "nervous": "No verified moving segment correspondence or continuity at branch junctions.",
    "muscle": "Original FJ correspondence and attachments are unverified; native actuator paths are separate geometry.",
    "organ": "No approved surface-to-anchor fit across the saved states; open fragments do not establish whole-organ motion.",
    "bone": "No approved source-specific rigid alignment across the saved states.",
    "ligament": "No verified single-bone attachment or tested deformation across anchors.",
    "cartilage": "No verified single-bone attachment or tested deformation across anchors.",
    "fascia": "No verified single-bone attachment or tested deformation across anchors.",
}
# Catalog concepts for inspection. The regional binding plan controls promotion independently.
REVIEW_CONCEPTS = {
    50801, 7394, 12514, 12515, 13368, 13369, 13889, 49178,
    7096, 7097, 7098, 7101, 7234, 7235, 7236, 7246, 13295,
    7131, 7148, 7196, 7197, 7198, 7200, 7201, 7202, 14544,
    7203, 7204, 7205, 15900, 9600, 7210, 7163,
}


def original_membership(upstream, atlas_rows, pins):
    refs, concepts, observed = defaultdict(list), {}, Counter()
    for source, (file, version) in TABLES.items():
        path = upstream / f"original-FMA2Obj-{file}.txt"
        for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line or line.startswith("#"):
                continue
            fma, predicate, elements = line.split("\t")
            fjs = elements.split("+")
            if not set(fjs) <= pins.keys() or len(fjs) != len(set(fjs)):
                raise ValueError(f"invalid original membership row: {file}/{index}")
            key = f"{version}:{index}"
            concepts[key] = {"fma_id": fma, "mapping": predicate, "row_sha256": digest(line.encode())}
            observed.update((source, int(fma[3:]), predicate, fj) for fj in fjs)
            for fj in fjs:
                refs[fj].append(key)
    if (set(refs) != pins.keys() or observed != Counter(
            (row["source_id"], row["fma_id"], row["mapping"], row["fj_id"])
            for row in atlas_rows if row["source_id"] in TABLES)):
        raise ValueError("original memberships differ from the pinned atlas catalog")
    return refs, concepts


def location(refs, concepts, fma):
    evidence = [key for key in refs if concepts[key]["mapping"] == "part_of"
                and int(concepts[key]["fma_id"][3:]) in REGIONS]
    regions = {REGIONS[int(concepts[key]["fma_id"][3:])] for key in evidence}
    if fma in REGIONS:
        regions.add(REGIONS[fma])
    for region, parents in PARENTS.items():
        if region in regions:
            regions -= parents
    name = next(iter(regions)) if len(regions) == 1 else "cross_region" if regions else "unknown"
    return name, {"basis": "pinned_visual_membership", "claims": sorted(regions),
                  "membership_refs": evidence, "primary_region_concept": f"FMA{fma}" if fma in REGIONS else None}


def make_binding(mode, receipt, part, scene, motion_sha, anchor):
    return {"format": mode, "sha256": scene["artifacts"][receipt]["sha256"], "node": part["node"],
            "source_mm_to_anchor_m": anchor, "source_frame": "bp3d_4_3_native_mm",
            "anchor_frame": "mujoco_body_local_m" if anchor else "donor_rest_glb_m",
            "world_frame": "mujoco_world_m_z_up",
            "motion_sha256": motion_sha, "trajectory_sha256": scene["trajectory_sha256"],
            "scientific_status": "EXPERIMENTAL_UNVERIFIED"}


def bound_parts(directory, scene, motion_sha):
    bound = {}
    files = scene["artifacts"]

    def load(name):
        obj = read_bounded(directory / name, 8 << 20)
        if len(obj) != files[name]["bytes"] or digest(obj) != files[name]["sha256"]:
            raise ValueError(f"binding receipt checksum differs: {name}")
        return json.loads(obj)

    def add(parts, group, artifact, binding_version, anchor, region, world):
        for part in parts:
            fj = part["fj_id"]
            if fj in bound:
                raise ValueError(f"duplicate accepted FJ binding: {fj}")
            mode = f"hmm.anatomy.binding/{binding_version}"
            binding = make_binding(mode, artifact, part, scene, motion_sha,
                                   group["rest_registration"]["source_mm_to_anchor_m"] if binding_version < 4
                                   else part["source_mm_to_anchor_m"])
            bound[fj] = (part["source_sha256"], binding, [anchor], region, world)

    if "bindings.json" in files:
        group = load("bindings.json")
        add(group["organs"], group, "bindings.json", 1, {
            "body": group["anchor_body"], "body_id": group["anchor_body_id"],
            "geom": group["skeletal_geometry"], "geom_id": group["skeletal_geometry_id"],
            "geometry_sha256": group["rest_registration"]["native_skull_geometry_sha256"],
        }, "head", np.asarray([f["source_m_to_world_m"] for f in group["frames"]]))
    if "anatomy-regions.json" in files:
        for group in load("anatomy-regions.json")["regions"]:
            add(group["organs"], group, "anatomy-regions.json", 2, {
                "body": group["anchor_body"], "body_id": group["anchor_body_id"],
                "geom": group["anchor_geom"], "geom_id": group["anchor_geom_id"],
                "geometry_sha256": group["anchor_geometry_sha256"],
            }, group["region"], np.asarray([f["source_m_to_world_m"] for f in group["frames"]]))
    if "anatomy-batch.json" in files:
        packet = load("anatomy-batch.json")
        for group in packet["groups"]:
            body = group["track_id"]
            track = packet["tracks"][body]
            add(group["organs"], group, "anatomy-batch.json", 3, {
                "body": body, "body_id": track["body_id"], "geom": track["geom"], "geom_id": track["geom_id"],
                "geometry_sha256": track["geometry_sha256"],
            }, group["region"], np.asarray(track["body_to_world_m"])
                @ group["rest_registration"]["source_mm_to_anchor_m"] @ METRES_TO_MM)
    if "anatomy-anchors.json" in files:
        packet = load("anatomy-anchors.json")
        for part in packet["objects"].values():
            body = part["anchor_body"]
            add([part], {}, "anatomy-anchors.json", 4, {
                "body": body, "body_id": packet["tracks"][body]["body_id"],
                "geom": part["anchor_geom"], "geom_id": part["anchor_geom_id"],
                "geometry_sha256": part["anchor_geometry_sha256"],
            }, part["region"], np.asarray(packet["tracks"][body]["body_to_world_m"])
                @ part["source_mm_to_anchor_m"] @ METRES_TO_MM)
    if "anatomy-skinning.json" in files:
        artifact = "anatomy-skinning.json"
        for fj, part in load(artifact)["objects"].items():
            if fj in bound:
                raise ValueError(f"duplicate accepted FJ binding: {fj}")
            binding = make_binding("hmm.anatomy.binding/5", artifact, part, scene, motion_sha, None)
            anchors = [{"body": r["body"], "geom": r["geom"]} for r in part["anchors"]]
            bound[fj] = (part["source_sha256"], binding, anchors, None, np.asarray(part["world_m"]))
    return bound


def pelvis_track(directory, scene):
    def load(name, limit):
        raw = read_bounded(directory / name, limit)
        pin = scene["artifacts"][name]
        if (len(raw), digest(raw)) != (pin["bytes"], pin["sha256"]):
            raise ValueError(f"motion proof input differs: {name}")
        return raw

    native = json.loads(load("coverage.json", 4 << 20))["native_bones"]
    root, = (row for row in native if row["body"] == "pelvis" and row["name"] == "r_pelvis")
    doc, blob = unpack(load("motion.glb", 32 << 20))
    time = np.array([frame["frame_time"] for frame in scene["frames"]])
    track = rigid_node_tracks(doc, blob, (time - time[0]).astype("<f4"), {root["node"]})[root["node"]]
    return track


def source_center(header):
    pattern = rb"^# Bounds\(mm\): \(([^)]+)\)-\(([^)]+)\)"
    if not (match := re.search(pattern, header, re.M)):
        return None
    bounds = np.array([[float(x) for x in side.split(b",")] for side in match.groups()])
    if bounds.shape != (2, 3) or not np.isfinite(bounds).all() or np.any(bounds[0] > bounds[1]):
        raise ValueError("invalid source OBJ bounds")
    return (bounds.mean(0) / 1000).tolist()


def motion_evidence(world, root, source_rest, binding, attempts):
    result = {"time_varying_relative_to_native_pelvis": False, "source_bounds_center_native_m": source_rest,
              "algorithms_attempted": attempts, "selected_policy": "STATIC_SOURCE", "position_precision_m": 1e-5}
    if world is None:
        return result
    if binding["format"] == "hmm.anatomy.binding/5":
        points, basis = world, "Recorded original-surface vertices"
    else:
        center = np.asarray(source_rest or [0., 0., 0.])
        # The reference frame samples detect both translation and rotation.
        controls = center + np.vstack([np.zeros(3), np.eye(3) * .01])
        points = controls @ world[:, :3, :3].transpose(0, 2, 1) + world[:, None, :3, 3]
        basis = "Rigid transform at source bounds centre and axes at 0.01 m"
    gltf = points @ BASIS.T
    isolated = (gltf - root[:, None, :3, 3]) @ root[:, :3, :3]
    displacement = float(np.linalg.norm(isolated - isolated[0], axis=2).max())
    return {**result, "selected_policy": "SKINNING_PREVIEW" if binding["format"] == "hmm.anatomy.binding/5" else
            "RIGID_FOLLOW_ILLUSTRATIVE", "control_definition": basis, "evaluated_states": len(world),
            "native_pelvis_relative_displacement_m": displacement,
            "time_varying_relative_to_native_pelvis": displacement > result["position_precision_m"]}


def source_identity(fj, pin, catalog, primary, raw_header):
    header = obj_identity(raw_header)
    label = header.get("English name", "")
    concept_row = next(((index, line) for index, line in enumerate(raw_header.splitlines(), 1)
                        if line.startswith(b"# Concept ID : ")), None)
    reported = [
        {"source_id": "bp3d_43_meshes", "version": header.get("Compatibility version", "unknown"),
         "fma_id": header.get("Concept ID") if re.fullmatch(r"FMA\d+", header.get("Concept ID", "")) else None,
         "bp_id": header.get("Representation ID") if re.fullmatch(r"BP\d+", header.get("Representation ID", "")) else None,
         "label": label or None, "patient_side": side(label),
         **({"row": concept_row[0], "row_sha256": digest(concept_row[1])} if concept_row else {})},
        {"source_id": "bp3d_43_primary", "version": "4.3-filtered-master", "fma_id": primary["cdi_name"],
         "bp_id": primary["rep_id"], "row": primary["source_row"], "row_sha256": primary["source_row_sha256"],
         "label": primary["cdi_name_e"], "patient_side": side(primary["cdi_name_e"])},
        {"source_id": "bp3d_43_meshes", "version": "4.3/LFS filename", "fma_id": pin["source_primary_fma"],
         "bp_id": pin["source_representation_bp"], "source_path": pin["upstream_path"]},
    ]
    reasons = []
    incomplete = (header.get("File ID") != fj or header.get("Compatibility version") != "4.3"
                  or not all((reported[0]["fma_id"], reported[0]["bp_id"], label)) or "\ufffd" in label)
    if incomplete:
        reasons.append("Missing or invalid original OBJ identifier, version, concept, representation or label.")
    concept_differs = len({row["fma_id"] for row in reported if row["fma_id"]}) > 1
    if concept_differs:
        reasons.append("FMA differs between original OBJ, primary table and LFS filename.")
    bp_differs = len({row["bp_id"] for row in reported if row["bp_id"]}) > 1
    if bp_differs:
        reasons.append("Distinct BP claims are retained with their source versions. No alias is authorized.")
    label_differs = bool(label and (label.casefold() != primary["cdi_name_e"].casefold()
                                    or side(label) != catalog["side"]))
    if label_differs:
        reasons.append("English label or patient side differs between original OBJ and primary table.")
    classification = ("UNRESOLVED" if incomplete else "CONCEPT_DISAGREEMENT" if concept_differs else
                      "LABEL_OR_SIDE_DISAGREEMENT" if label_differs else
                      "DISTINCT_BP_FOR_SAME_FMA" if bp_differs else "EXACT")
    identity = ("EXACT_SOURCE_MATCH" if classification == "EXACT" else "UNKNOWN" if incomplete else "DISPUTED")
    field_hashes = {key.decode(): digest(line) for line in raw_header.splitlines()
                    if line.startswith(b"# ") and (key := line[2:].partition(b" : ")[0]).decode(
                        "utf-8", errors="replace") in header}
    return identity, reasons, reported, {
        "format": "hmm.anatomy.identity/1", "classification": classification, "obj_fields": header,
        "obj_fields_sha256": field_hashes, "alias_authorized": False,
        "original_repr_confirmed_by_filename": bool(not incomplete and all(
            reported[0][key] == reported[2][key] for key in ("fma_id", "bp_id"))),
    }


def assemble(atlas_dir, upstream, census_path, motion_path, candidate_evidence=None, skinning_screen=None,
             skinning_collision=None, readiness_path=None, skin_preflight=None):
    atlas = Registry(atlas_dir / "catalog.json", atlas_dir / "meshes")
    assessment = read_bounded(census_path, 12 << 20)
    audit = json.loads(assessment)
    display = atlas.display
    meta, metadata_sha, catalog = atlas.static_metadata
    raw = read_bounded(motion_path, 1 << 20)
    motion_sha, scene = digest(raw), json.loads(raw)
    pins = {row["fj_id"]: row for row in pinned_sources(upstream)}
    audited = {row["fj_id"]: row for row in audit["rows"]}
    if (len(pins) != SOURCE_COUNT or catalog.keys() != pins.keys() or audited.keys() != pins.keys()
            or len(audit["rows"]) != SOURCE_COUNT or audit["catalog_sha256"] != atlas.atlas_sha256
            or audit["display_index_sha256"] != display[1] or audit["display_metadata_sha256"] != metadata_sha
            or audit["source_sha256"] != display[0] or scene["catalog_sha256"] != atlas.atlas_sha256):
        raise ValueError("object census, display, source pins and MotionScene must share one catalog")

    primary = obj2fma(upstream, list(pins.values()), references=True)
    refs, concepts = original_membership(upstream, atlas.catalog["components"], pins)
    accepted = bound_parts(motion_path.parent, scene, motion_sha)
    root = pelvis_track(motion_path.parent, scene)
    decisions = (json.loads(read_bounded(candidate_evidence, 12 << 20)).get("rows", {})
                 if candidate_evidence else {})
    if isinstance(decisions, list):
        decisions = {row["fj_id"]: row for row in decisions if "fj_id" in row}
    screening = {}
    for path, key in ((skinning_screen, "muscle"), (skinning_collision, "collision"), (skin_preflight, "skin")):
        if path:
            payload = read_bounded(path, 32 << 20)
            packet = json.loads(payload)
            if packet["catalog_sha256"] != atlas.atlas_sha256 or packet["trajectory_sha256"] != scene["trajectory_sha256"]:
                raise ValueError(f"candidate evidence describes another atlas/replay: {key}")
            screening[key] = (digest(payload), packet["rows"])
    if "anatomy-skinning.json" in scene["artifacts"]:
        packet = json.loads(read_bounded(motion_path.parent / "anatomy-skinning.json", 8 << 20))
        if any(key not in screening or screening[key][0] != packet[field] for key, field in (
                ("muscle", "source_screen_sha256"), ("collision", "collision_screen_sha256"))):
            raise ValueError("coverage needs exact candidate and collision evidence for original muscle skins")
    readiness = {}
    if readiness_path:
        raw = read_bounded(readiness_path, 8 << 20)
        assessment_rows = json.loads(raw)
        if (assessment_rows["catalog_sha256"] != atlas.atlas_sha256
                or assessment_rows["trajectory_sha256"] != scene["trajectory_sha256"]):
            raise ValueError("candidate readiness describes another atlas/replay")
        readiness = {r["fj_id"]: r for r in assessment_rows["rows"]}

    fellow, same = defaultdict(list), {}
    for fj, row in catalog.items():
        fellow[row["fma_id"]].append(fj)
    for group in audit["duplicate_ordered_source_geometry"]:
        for fj in group:
            same[fj] = [peer for peer in group if peer != fj]
    rows = []
    for fj, pin in sorted(pins.items()):
        source, checked = catalog[fj], audited[fj]
        status = checked["status"]
        if checked["source_sha256"] != pin["oid"] or source["sha256"] != pin["oid"]:
            raise ValueError(f"object checksum receipts disagree: {fj}")
        header = b""
        if status["SHA_VERIFIED"] == "PASS":
            original = read_bounded(atlas.mesh_dir / source["filename"], MAX_MESH_BYTES)
            if len(original) != pin["size"] or digest(original) != pin["oid"]:
                raise ValueError(f"original OBJ changed after static census: {fj}")
            header = original[:1024]
        identity, reasons, claims, identity_decision = source_identity(fj, pin, source, primary[fj], header)
        region, region_evidence = location(refs[fj], concepts, source["fma_id"])
        layer = checked["layer"]
        renderable = (status["VIEWER_RENDERABLE"] == "PASS" and checked.get("frame_compatible", False)
                      and checked.get("winding_and_faces_match", False))
        geometry = ("absent" if status["FILE_PRESENT"] != "PASS" else
                    "listed" if status["SHA_VERIFIED"] != "PASS" else
                    "verified" if status["MESH_VALID"] == "PASS" and renderable else "degraded")
        binding, candidates, world = None, [], None
        attempts = []
        if decision := decisions.get(fj):
            attempts.append({"method": decision["method"], "status": decision["status"], "checks": decision["reasons"]})
        for kind, (evidence_sha, group) in screening.items():
            if finding := group.get(fj):
                if "source_sha256" in finding and finding["source_sha256"] != pin["oid"]:
                    raise ValueError(f"candidate evidence differs from pinned OBJ: {fj}")
                attempts.append({"method": finding.get("method", kind), "status": finding["status"],
                                 "reason": finding.get("reason"), "evidence_sha256": evidence_sha})
        if candidate := readiness.get(fj, {}).get("native_geometry_candidate"):
            candidates = [{key: candidate[key] for key in ("body", "geom", "geom_id")}]
        origin = "source-class motion policy"
        if fj in accepted:
            expected, binding, candidates, anchor_region, world = accepted[fj]
            if identity != "EXACT_SOURCE_MATCH" or not renderable or expected != pin["oid"]:
                raise ValueError(f"animated source FJ fails exact identity or geometry audit: {fj}")
            mode, reason = "RIGID_FOLLOW_ILLUSTRATIVE", "Recorded rigid alignment follows the saved body pose."
            origin = binding["format"]
            if origin == "hmm.anatomy.binding/5":
                mode, reason = "SKINNING_PREVIEW", "Original source surface with screened visual weight transfer."
            region = anchor_region or region
            region_evidence.update(binding_region=region, binding_receipt_sha256=binding["sha256"])
        elif not renderable:
            mode, reason = "NOT_AVAILABLE", "No independently audited display primitive for this original FJ."
        elif identity != "EXACT_SOURCE_MATCH":
            mode, reason = "IDENTITY_CONFLICT", "Competing original source identity claims require resolution."
        else:
            mode = "UNRESOLVED_ANCHOR" if layer in ("bone", "cartilage", "ligament", "fascia") else "STATIC_REFERENCE"
            reason = STATIC_REASONS.get(layer, "No approved registration or suitable deformation evidence.")
            if decision := decisions.get(fj):
                origin = "anatomical anchor screening"
                reason = "; ".join(decision.get("reasons", [])) or decision["status"]
                if anchor := decision.get("object"):
                    candidates = [{"body": anchor["anchor_body"], "body_id": anchor.get("anchor_body_id"),
                                   "geom": anchor["anchor_geom"], "geom_id": anchor["anchor_geom_id"],
                                   "geometry_sha256": anchor["anchor_geometry_sha256"]}]
            if finding := screening.get("muscle", ("", {}))[1].get(fj):
                origin = "original muscle weight-transfer screening"
                reason = screening.get("collision", ("", {}))[1].get(fj, {}).get("status", finding["reason"])
                candidates = [{key: r[key] for key in ("body", "geom")} for r in finding.get("anchors", ())]
        if not attempts:
            attempts.append({"method": "SOURCE_IDENTITY_AND_LAYER_ELIGIBILITY", "status": mode, "reason": reason})
        rows.append({
            "fj_id": fj, "source_id": "bp3d_43_meshes", "source_version": "4.3",
            "source_sha256": pin["oid"], "source_bytes": pin["size"],
            "layer": layer, "side": source["side"], "label": source["label"],
            "region": region, "region_evidence": region_evidence,
            "geometry_state": geometry, "geometry_checks": {key: checked[key] for key in (
                "status", "geometry", "frame_compatible", "winding_and_faces_match", "transform_max_abs_error_m")
                if key in checked}, "renderable": renderable,
            "identity_status": identity, "identity_reasons": reasons, "identities": claims,
            "identity_decision": identity_decision, "membership_refs": refs[fj],
            "duplicate_concept_fj": sorted(set(fellow[source["fma_id"]]) - {fj} - set(same.get(fj, ()))),
            "coalesced_geometry_fj": same.get(fj, []),
            "motion_mode": mode, "motion_reason": reason, "decision_origin": origin,
            "anchor_candidates": candidates, "binding": binding, "independent_validation": False,
            "motion_evidence": motion_evidence(world, root, source_center(header), binding, attempts),
            "selected_in_animated_glb": binding is not None, "availability": {
                "browser_search": status["CATALOGUED"] == "PASS", "mcp": status["CATALOGUED"] == "PASS",
                "blender": renderable, "full_static_atlas": renderable,
            },
        })
    if set(accepted) - pins.keys():
        raise ValueError("animated source inventory includes unpinned objects")
    ROWS.validate_python(rows)
    by_concept, membership_versions = defaultdict(set), defaultdict(lambda: defaultdict(set))
    for link in atlas.catalog["components"]:
        fma, fj, source = link["fma_id"], link["fj_id"], link["source_id"]
        by_concept[fma].add(fj)
        if source in TABLES:
            membership_versions[fma][TABLES[source][1]].add(fj)
    by_fj = {row["fj_id"]: row for row in rows}
    composites = {}
    for fma in sorted(REVIEW_CONCEPTS | TARGETS.keys()):
        members = sorted(by_concept[fma])
        if not members:
            continue
        observed = composite_motion([by_fj[fj] for fj in members])
        composites[f"FMA{fma}"] = {"members": members, "moving": observed["animated_fj"],
                                  "members_by_source_version": {version: sorted(fjs) for version, fjs in
                                                                sorted(membership_versions[fma].items())},
                                  "coverage": observed["coverage"]}
    return {"format": FORMAT, "catalog_sha256": atlas.atlas_sha256, "source_mesh_inventory_sha256": display[0],
            "display_index_sha256": display[1], "display_metadata_sha256": metadata_sha,
            "motion_sha256": motion_sha, "trajectory_sha256": scene["trajectory_sha256"], "run_id": scene["run_id"],
            "model_sha256": scene["model"]["asset_sha256"], "static_census_sha256": digest(assessment),
            "source_version": "4.3", "source_frame": audit["frame"], "sources": atlas.catalog["sources"],
            "membership_row_receipts": concepts, "composites": composites,
            "concept_denominators": {"catalog_concepts": len(atlas.catalog["concepts"]),
                                     "primary_source_concepts": len({row["fma_id"] for row in catalog.values()}),
                                     "concepts_with_representations": len(by_concept),
                                     "compound_concepts": sum(len(fjs) > 1 for fjs in by_concept.values())},
            "counts": summarize(rows), "rows": rows}


def write_ledger(ledger, output, csv_path=None):
    payload = canonical(ledger) + b"\n"
    if len(payload) > MAX_LEDGER_BYTES:
        raise ValueError("source coverage exceeds the install-size budget")
    with output.open("xb") as stream:
        stream.write(payload)
    if csv_path:
        with csv_path.open("x", encoding="utf-8", newline="") as stream:
            fieldnames = list(ledger["rows"][0])
            writer = csv.DictWriter(stream, fieldnames)
            writer.writeheader()
            for row in ledger["rows"]:
                writer.writerow({key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list))
                                 else value for key, value in row.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("atlas", "upstream", "static_census", "motion", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--candidate-evidence", type=Path)
    parser.add_argument("--skinning-screen", type=Path)
    parser.add_argument("--skinning-collision", type=Path)
    parser.add_argument("--readiness", type=Path)
    parser.add_argument("--skin-preflight", type=Path)
    args = parser.parse_args()
    ledger = assemble(args.atlas, args.upstream, args.static_census, args.motion, args.candidate_evidence,
                      args.skinning_screen, args.skinning_collision, args.readiness, args.skin_preflight)
    write_ledger(ledger, args.output, args.csv)
    print(json.dumps({key: value for key, value in ledger["counts"].items() if not key.startswith("by_")}))
