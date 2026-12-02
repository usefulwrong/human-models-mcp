"""Census the pinned OBJ inventory against the installed Anatomy Explorer display."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from anatomy_lab import Registry
from fetch_mirror import pinned_inventory
from moving.glb import array, face_vectors, unpack
from provision import SOURCE, verify


def source_geometry(raw):
    vertices, normals, faces, normal_refs = [], [], [], []
    header_version = None
    bad_faces = 0
    for row in raw.splitlines():
        if row.startswith(b"# Compatibility version : "):
            header_version = row.split(b":", 1)[1].strip().decode("ascii")
        if row.startswith((b"v ", b"vn ", b"v\t", b"vn\t")):
            tag, *values = row.split()
            if len(values) != 3:
                raise ValueError("OBJ vector has the wrong dimension")
            (vertices if tag == b"v" else normals).append(values)
        if row.startswith((b"f ", b"f\t")):
            tokens = [word.split(b"/") for word in row.split()[1:]]
            idx = [int(word[0]) for word in tokens]
            if len(idx) != 3 or any(i == 0 or i < -len(vertices) or i > len(vertices) for i in idx):
                bad_faces += 1
                continue
            faces.append([i - 1 if i > 0 else len(vertices) + i for i in idx])
            for word in tokens:
                i = int(word[2]) if len(word) == 3 and word[2] else 0
                normal_refs.append(i - 1 if i > 0 else len(normals) + i if i < 0 else -1)
    points = np.asarray(vertices, dtype="<f4").reshape(-1, 3)
    triangles = np.asarray(faces, dtype="<i4").reshape(-1, 3)
    normals = np.asarray(normals, dtype="<f4").reshape(-1, 3)
    if not len(points) or not np.isfinite(points).all():
        raise ValueError("missing or nonfinite OBJ positions")
    degenerate = int(np.count_nonzero(~np.any(face_vectors(points.astype(float), triangles), axis=1)))
    duplicate_faces = len(triangles) - len(np.unique(np.sort(triangles, axis=1), axis=0))
    refs = np.asarray(normal_refs, dtype=int)
    metrics = {"obj_version": header_version, "vertices": len(points), "triangles": len(triangles),
               "bad_face_records": bad_faces, "zero_area_triangles": degenerate,
               "duplicate_faces": duplicate_faces, "source_normals": len(normals),
               "missing_normal_references": int(np.count_nonzero(refs == -1)),
               "invalid_normal_references": int(np.count_nonzero((refs < -1) | (refs >= len(normals)))),
               "zero_length_normals": int(np.count_nonzero(~np.any(normals, axis=1))),
               "nonfinite_normals": int(np.count_nonzero(~np.isfinite(normals).all(axis=1)))}
    return points, triangles, metrics


def audit(installation, upstream):
    pins = json.loads((SOURCE / "sources.lock.json").read_bytes())
    for name in ("mirror-fd527e6.zip", "mirror-FMA2Obj.txt"):
        verify(upstream / name, pins[name])
    atlas = Registry(installation / "catalog.json", installation / "meshes")
    data, metadata_sha, catalog = atlas.static_metadata
    source_sha, index_sha, pack_of, packs = atlas.display
    frame = data.get("frame")
    matrix = np.asarray(frame["matrix_row_major"]) if frame else None
    rows, by_pack, hashes = {}, defaultdict(list), defaultdict(list)
    states = ("LISTED", "FILE_PRESENT", "SHA_VERIFIED", "MESH_VALID", "CATALOGUED", "VIEWER_RENDERABLE",
              "BROWSER_SELECTABLE", "BLENDER_EXPORTABLE")
    expected = pinned_inventory(upstream)
    seen_files = {p.name for p in atlas.mesh_dir.glob("*.obj")}
    for pin in expected:
        fj, name = pin["fj_id"], pin["filename"]
        path = atlas.mesh_dir / name
        row = {"fj_id": fj, "source_sha256": pin["oid"], "source_bytes": pin["size"],
               "layer": data["parts"].get(fj, {}).get("layer"), "patient_side": "unknown",
               "status": dict.fromkeys(states, "NOT_RUN"), "reasons": []}
        rows[fj] = row
        status, reasons = row["status"], row["reasons"]
        status["LISTED"] = "PASS"
        status["FILE_PRESENT"] = "PASS" if path.is_file() and not path.is_symlink() else "FAIL"
        if status["FILE_PRESENT"] == "FAIL":
            reasons.append("source OBJ missing or not a regular file")
        if fj in catalog:
            record = catalog[fj]
            status["CATALOGUED"] = "PASS" if record["sha256"] == pin["oid"] else "FAIL"
            if status["CATALOGUED"] == "FAIL":
                reasons.append("catalog source digest differs from LFS pin")
            row["patient_side"] = record.get("side", "unknown")
            identities = {v for key in ("fma_id", "obj_concept_id", "pinned_filename_fma_id")
                          if (v := record.get(key)) is not None}
            candidates = sorted({f"FMA{v}" if isinstance(v, int) else v for v in identities})
            if len(candidates) != 1:
                row["conflicting_fma_claims"] = candidates
                reasons.append("distinct source FMA claims" if candidates else "no primary FMA identity")
            if record.get("bp_id") != record.get("obj_representation_id"):
                row["conflicting_bp_claims"] = [record.get("bp_id"), record.get("obj_representation_id")]
                reasons.append("master BP differs from OBJ header")
        else:
            status["CATALOGUED"] = "FAIL"
            reasons.append("FJ missing from installed catalog")
        if row["patient_side"] == "unknown":
            reasons.append("source label does not specify a single patient side")
        if fj in pack_of:
            by_pack[pack_of[fj]].append(fj)
        else:
            status["VIEWER_RENDERABLE"] = "FAIL"
            reasons.append("no installed display pack entry")

    max_error = 0
    mismatch = []
    for name in sorted(set(packs) | {None}, key=lambda key: key or ""):
        nodes = {}
        try:
            if name is not None:
                doc, blob = unpack(atlas.pack_bytes(name, packs[name]["sha256"]))
                nodes = {node["name"]: node for node in doc["nodes"]}
                if len(nodes) != len(doc["nodes"]) or nodes.keys() != set(by_pack[name]):
                    raise ValueError("pack FJ set differs from index")
        except (OSError, ValueError) as exc:
            for fj in by_pack[name]:
                rows[fj]["status"]["VIEWER_RENDERABLE"] = "FAIL"
                rows[fj]["reasons"].append(str(exc))
            nodes = {}
        for fj in by_pack[name] if name is not None else sorted(rows.keys() - pack_of.keys()):
            row = rows[fj]
            status, reasons = row["status"], row["reasons"]
            if status["FILE_PRESENT"] == "FAIL":
                continue
            path = atlas.mesh_dir / (fj + ".obj")
            if path.stat().st_size != row["source_bytes"]:
                status["SHA_VERIFIED"] = "FAIL"
                reasons.append("OBJ length differs from LFS pin")
                continue
            raw = path.read_bytes()
            if sha256(raw).hexdigest() != row["source_sha256"]:
                status["SHA_VERIFIED"] = "FAIL"
                reasons.append("OBJ SHA-256 differs from LFS pin")
                continue
            status["SHA_VERIFIED"] = "PASS"
            try:
                points, faces, metrics = source_geometry(raw)
            except (ValueError, UnicodeError):
                status["MESH_VALID"] = "FAIL"
                reasons.append("invalid OBJ numeric geometry")
                continue
            row["geometry"] = metrics
            for key in ("zero_area_triangles", "duplicate_faces", "missing_normal_references",
                        "invalid_normal_references", "zero_length_normals", "nonfinite_normals"):
                if metrics[key]:
                    reasons.append(f"{key}: {metrics[key]}")
            if metrics["bad_face_records"] or metrics["triangles"] <= metrics["zero_area_triangles"]:
                status["MESH_VALID"] = "FAIL"
                reasons.append("OBJ contains malformed faces or no usable triangles")
            else:
                status["MESH_VALID"] = "PARTIAL" if any(metrics[key] for key in (
                    "zero_area_triangles", "duplicate_faces", "invalid_normal_references", "nonfinite_normals")) else "PASS"
            if metrics["obj_version"] != "4.3":
                reasons.append("unverified OBJ compatibility version")
            hashes[sha256(points.tobytes() + faces.tobytes()).hexdigest()].append(fj)
            if fj not in nodes:
                continue
            try:
                node = nodes[fj]
                primitive, = doc["meshes"][node["mesh"]]["primitives"]
                vertex = array(doc, blob, primitive["attributes"]["POSITION"])
                normal = array(doc, blob, primitive["attributes"]["NORMAL"])
                rendered = array(doc, blob, primitive["indices"]).reshape(-1, 3)
                if (not len(vertex) or not len(rendered) or rendered.max() >= len(vertex)
                        or not np.isfinite(vertex).all() or not np.isfinite(normal).all()
                        or len(normal) != len(vertex) or not np.allclose(np.linalg.norm(normal, axis=1), 1, atol=1e-5)):
                    raise ValueError("display primitive contains invalid geometry")
                row["display_vertices"], row["display_triangles"] = len(vertex), len(rendered)
                status["VIEWER_RENDERABLE"] = "PASS"
                if len(faces):
                    low, high = int(faces.min()), int(faces.max()) + 1
                    row["winding_and_faces_match"] = bool(np.array_equal(rendered, faces - low))
                    row["unreferenced_source_vertices_trimmed"] = len(points) - (high - low)
                    if matrix is not None and len(vertex) == high - low:
                        desired = points[low:high] @ matrix[:3, :3].T + matrix[:3, 3]
                        residual = float(np.max(np.abs(vertex - desired)))
                        row["transform_max_abs_error_m"] = residual
                        row["frame_compatible"] = metrics["obj_version"] == "4.3" and residual <= 3e-6
                        max_error = max(max_error, residual)
                    if not row["winding_and_faces_match"] or row.get("frame_compatible") is False:
                        reasons.append("display indices, winding or transform differs from source")
                        mismatch.append(fj)
                    box = [*vertex.min(axis=0), *vertex.max(axis=0)]
                    if np.max(np.abs(np.array(box) - data["parts"][fj]["bbox"])) > .000051:
                        row["bounds_differ"] = True
                        reasons.append("packed retained-vertex bounds differ from indexed source bounds")
            except (KeyError, TypeError, ValueError, IndexError):
                status["VIEWER_RENDERABLE"] = "FAIL"
                reasons.append("display primitive is invalid or unavailable")

    duplicates = [sorted(ids) for ids in hashes.values() if len(ids) > 1]
    for ids in duplicates:
        for fj in ids:
            rows[fj]["reasons"].append("identical ordered OBJ positions and triangles: " + ", ".join(ids))
    ordered = [rows[fj] for fj in sorted(rows)]
    left, right = data["parts"]["FJ3262"], data["parts"]["FJ3368"]
    return {"format": "hmm.anatomy.static-census/1", "expected_fj": len(ordered), "catalog_sha256": atlas.atlas_sha256,
            "display_index_sha256": index_sha, "display_metadata_sha256": metadata_sha, "source_sha256": source_sha,
            "display_bbox_m": data["bbox"], "frame": frame, "max_observed_transform_error_m": max_error,
            "patient_side_anchors": {"left": left["fj"], "right": right["fj"],
                                     "left_min_x_m": left["bbox"][0], "right_max_x_m": right["bbox"][3]},
            "display_geometry_mismatches": mismatch, "duplicate_ordered_source_geometry": duplicates,
            "unlisted_obj_files": sorted(seen_files - {p["filename"] for p in expected}), "rows": ordered}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path)
    parser.add_argument("upstream_cache", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = audit(args.installation, args.upstream_cache)
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(result, out, ensure_ascii=False, separators=(",", ":"))
        out.write("\n")
    for key in result["rows"][0]["status"]:
        print(key, Counter(row["status"][key] for row in result["rows"]))
    print("OBJ/GLB coordinate residual, m", result["max_observed_transform_error_m"])


if __name__ == "__main__":
    main()
