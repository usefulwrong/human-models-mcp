"""Audit local source identities and versioned membership for an organ assembly."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from anatomy_lab import MAX_CATALOG_BYTES, MAX_MESH_BYTES, canonical, digest, read_bounded
from audit_static import source_geometry
from fetch_mirror import pinned_inventory
from normalize_catalog import obj2fma, side
from provision import SOURCE, verify

TARGETS = {7088: "thorax", 7309: "thorax", 7310: "thorax"}
TABLES = {"bp3d_43_components": ("43", "4.3"), "bp3d_43i_components": ("43i", "4.3i")}
FORMAT = "hmm.anatomy.regional-census/1"


def pinned_sources(upstream):
    lock = json.loads((SOURCE / "sources.lock.json").read_bytes())
    for file in ("mirror-fd527e6.zip", "mirror-LICENSE", "mirror-obj2FMA.html"):
        verify(upstream / file, lock[file])
    for short, _ in TABLES.values():
        stem = f"original-FMA2Obj-{short}"
        verify(upstream / f"{stem}.txt", lock[f"{stem}.zip"]["membership"])
    return pinned_inventory(upstream)


def memberships(upstream, fma_ids):
    groups = defaultdict(lambda: defaultdict(list))
    for source, (short, version) in TABLES.items():
        file = f"original-FMA2Obj-{short}.txt"
        for number, line in enumerate((upstream / file).read_text(encoding="utf-8").splitlines(), 1):
            if not line or line.startswith("#"):
                continue
            concept, predicate, elements = line.split("\t")
            if concept not in fma_ids:
                continue
            fjs = elements.split("+")
            if len(fjs) != len(set(fjs)):
                raise ValueError("duplicate FJ in original composite membership row")
            for fj in fjs:
                groups[concept][fj].append({"source_id": source, "version": version, "line": number,
                                            "row_sha256": digest(line.encode()), "mapping": predicate})
    return groups


def obj_identity(raw):
    keys = ("Compatibility version", "File ID", "Concept ID", "Representation ID", "English name")
    rows = {}
    for line in raw[:1024].decode("utf-8", errors="replace").splitlines():
        key, separator, value = line.removeprefix("# ").partition(" : ")
        if separator and key in keys:
            if key in rows:
                raise ValueError("duplicate identity field in OBJ header")
            rows[key] = value
    return rows


def inspect_mesh(atlas, fj, source, pin, primary):
    row = {"fj_id": fj, "source_id": "bp3d_43_meshes", "source_version": "4.3",
           "identity_status": "SOURCE_MISSING", "motion_status": "NOT_ANIMATED",
           "evidence_class": "OUTSIDE_MOTION_SCOPE", "confidence": "UNAVAILABLE",
           "motion_reason": "No screened motion mapping assigned."}
    if pin:
        row.update(source_sha256=pin["oid"], source_bytes=pin["size"],
                   pinned_filename_fma=pin["source_primary_fma"])
    if source:
        row["catalog"] = {key: source[key] for key in ("fma_id", "bp_id", "label", "side", "identity_status",
                                                       "obj_concept_id", "obj_representation_id")}
    if primary:
        row["primary"] = {key: primary[key] for key in ("art_id", "cdi_name", "rep_id", "cdi_name_e")}
        row["primary_source_id"] = "bp3d_43_primary"
    path = atlas / "meshes" / f"{fj}.obj"
    if not path.exists():
        return {**row, "reason": "Pinned OBJ is unavailable locally."}
    try:
        raw = read_bounded(path, MAX_MESH_BYTES)
        row["observed_sha256"] = digest(raw)
        if not pin or (len(raw), row["observed_sha256"]) != (pin["size"], pin["oid"]):
            raise ValueError("OBJ size or SHA differs from pinned LFS geometry")
        if not source or (source["bytes"], source["sha256"]) != (pin["size"], pin["oid"]):
            raise ValueError("Installed catalog object digest differs from pinned LFS geometry")
        row["obj_header"] = header = obj_identity(raw)
        points, faces, qa = source_geometry(raw)
        row["geometry"] = {**qa, "sha256": digest(points.tobytes() + faces.tobytes())}
        if (not len(faces) or qa["obj_version"] != "4.3" or qa["bad_face_records"]
                or qa["zero_area_triangles"] or header.get("File ID") != fj):
            raise ValueError("OBJ version, identifier or triangle geometry is invalid")
    except (OSError, UnicodeError, ValueError, OverflowError) as exc:
        return {**row, "identity_status": "INVALID_MESH", "reason": str(exc)}
    expected = (f"FMA{source['fma_id']}", source["bp_id"], source["label"].casefold(), source["side"])
    claims = [(header.get("Concept ID"), header.get("Representation ID"),
               header.get("English name", "").casefold(), side(header.get("English name", "")))]
    if primary:
        claims.append((primary["cdi_name"], primary["rep_id"], primary["cdi_name_e"].casefold(),
                       side(primary["cdi_name_e"])))
    exact = (primary and all(claim == expected for claim in claims)
             and expected[:2] == (source["obj_concept_id"], source["obj_representation_id"])
             and pin["source_primary_fma"] == expected[0] == f"FMA{source['pinned_filename_fma_id']}"
             and source["identity_status"] == "MATCH")
    if not exact:
        return {**row, "identity_status": "IDENTITY_CONFLICT", "motion_status": "CONFLICT",
                "confidence": "DISPUTED", "reason": "The recorded source identity claims differ."}
    return {**row, "identity_status": "EXACT_SOURCE_MATCH", "confidence": "PINNED_SOURCE_IDENTITY"}


def summarize(census):
    by_region = defaultdict(dict)
    for group in census["groups"].values():
        records = group["records"]
        group["accepted_fj"] = [fj for fj, row in records.items()
                                if row["evidence_class"] == "ACCEPTED_ILLUSTRATIVE_BINDING"]
        group["coverage"] = "PARTIAL" if group["accepted_fj"] else "NOT_ANIMATED"
        group["counts"] = counts(records)
        by_region[group["region"]].update(records)
    census["regions"] = {region: counts(records) for region, records in by_region.items()}


def counts(records):
    return {"distinct_fj": len(records),
            **{key: dict(Counter(row[key] for row in records.values())) for key in (
                "source_id", "identity_status", "motion_status", "evidence_class", "confidence")},
            "geometry_relationship": dict(Counter(row.get("geometry_relationship", "NO_DUPLICATE_CONCEPT_RECORDED")
                                                   for row in records.values()))}


def census(atlas, upstream, catalog_sha, targets=TARGETS):
    raw = read_bounded(atlas / "catalog.json", MAX_CATALOG_BYTES)
    if digest(raw) != catalog_sha:
        raise ValueError("installed census catalog SHA-256 differs")
    catalog = json.loads(raw)
    sources = {row["fj_id"]: row for row in catalog["meshes"]}
    pins = {row["fj_id"]: row for row in pinned_sources(upstream)}
    if (sources.keys() != pins.keys() or len(sources) != len(catalog["meshes"])
            or catalog["manifest"]["version"] != "4.3"):
        raise ValueError("installed census inventory differs from pinned BodyParts3D 4.3")
    primary = obj2fma(upstream, list(pins.values()))
    links = memberships(upstream, {f"FMA{key}" for key in targets})
    concepts = {row["fma_id"]: row for row in catalog["concepts"]}
    groups, inspected = {}, {}
    for fma, region in sorted(targets.items()):
        concept = f"FMA{fma}"
        group_links = links[concept]
        expected = {(fj, row["mapping"], row["source_id"]) for fj, rows in group_links.items() for row in rows}
        installed = [(row["fj_id"], row["mapping"], row["source_id"]) for row in catalog["components"]
                     if row["fma_id"] == fma and row["source_id"] in TABLES]
        if sorted(expected) != sorted(installed):
            raise ValueError(f"installed membership differs from pinned original tables: {concept}")
        for fj, source in sources.items():
            if source["fma_id"] == fma:
                group_links[fj].append({"source_id": "bp3d_43_primary", "version": "4.3-filtered-master",
                                        "mapping": "primary"})
        records, same_concept = {}, defaultdict(list)
        for fj, membership in sorted(group_links.items()):
            if fj not in inspected:
                inspected[fj] = inspect_mesh(atlas, fj, sources.get(fj), pins.get(fj), primary.get(fj))
            row = records[fj] = {**inspected[fj], "membership": membership}
            if "geometry" in row:
                header = row["obj_header"]
                same_concept[header.get("Concept ID"), header.get("Representation ID")].append(fj)
        for peers in same_concept.values():
            for fj in peers:
                if len(peers) > 1:
                    row = records[fj]
                    row["different_geometry_fj"] = [peer for peer in peers if
                                                     records[peer]["geometry"]["sha256"] != row["geometry"]["sha256"]]
                    row["same_geometry_fj"] = [peer for peer in peers if peer != fj and
                                                records[peer]["geometry"]["sha256"] == row["geometry"]["sha256"]]
                    row["geometry_relationship"] = ("DUPLICATE_CONCEPT_DIFFERENT_GEOMETRY"
                                                     if row["different_geometry_fj"] else "SAME_GEOMETRY")
        members = {version: sorted(fj for fj, rows in group_links.items() if any(
            row["source_id"] == source and row["mapping"] == "part_of" for row in rows))
                   for source, (_, version) in TABLES.items()}
        groups[concept] = {"region": region, "concept": concepts[fma], "records": records,
                           "membership_fj_by_version": members,
                           "membership_only_in": {v: sorted(set(members[v]) - set(members[other]))
                                                  for v, other in (("4.3", "4.3i"), ("4.3i", "4.3"))},
                           "primary_composite_fj": [fj for fj, rows in group_links.items() if
                                                    any(row["mapping"] == "primary" for row in rows)]}
    result = {"format": FORMAT, "catalog_sha256": catalog_sha, "pinned_atlas_fj": len(pins),
              "source_frame": catalog["manifest"]["coordinate_frame"],
              "sources": [row for row in catalog["sources"] if row["id"] in
                          {*TABLES, "bp3d_43_primary", "bp3d_43_meshes"}],
              "groups": groups, "membership_implies_physical_connectivity": False}
    summarize(result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("atlas", type=Path)
    parser.add_argument("upstream", type=Path)
    parser.add_argument("catalog_sha")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with args.output.open("xb") as stream:
        stream.write(canonical(census(args.atlas, args.upstream, args.catalog_sha)) + b"\n")
