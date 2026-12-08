"""Compare rigid organ assemblies at neutral and all exact saved states in Blender."""

from itertools import combinations, product
import json
from pathlib import Path
import sys

from mathutils import Vector
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cranial_screen import digest, source_mesh  # noqa: E402
from visceral_screen import cage_planes, canonical, transform, tree  # noqa: E402


def mesh_metrics(points, faces):
    _, inverse = np.unique(points, axis=0, return_inverse=True)
    welded = inverse[faces]
    edges = np.sort(np.concatenate([welded[:, [0, 1]], welded[:, [1, 2]], welded[:, [2, 0]]]), axis=1)
    _, counts = np.unique(edges, axis=0, return_counts=True)
    return welded, int(np.sum(counts == 1)), int(np.sum(counts > 2))


def edge_lengths(points, faces):
    triangles = points[faces]
    return np.linalg.norm(triangles - triangles[:, [1, 2, 0]], axis=2)


def centroid(points, faces):
    a, b, c = points[faces].transpose(1, 0, 2)
    weights = np.linalg.norm(np.cross(b - a, c - a), axis=1)
    return np.average((a + b + c) / 3, axis=0, weights=weights), weights.sum()


def signed_volume(points, faces):
    a, b, c = (points - points.mean(0))[faces].transpose(1, 0, 2)
    return float(np.einsum("ij,ij->", a, np.cross(b, c)) / 6)


def self_pairs(bvh, welded):
    return sum(1 for a, b in bvh.overlap(bvh) if a < b and
               not set(welded[a]).intersection(welded[b]))


def sampled_distance(vertices, other):
    return min(float(other.find_nearest(Vector(point))[3]) for point in vertices)


def closest(mesh_a, tree_a, mesh_b, tree_b):
    return min(sampled_distance(mesh_a, tree_b), sampled_distance(mesh_b, tree_a))


def write(path, data):
    with path.open("xb") as stream:
        stream.write(canonical(data) + b"\n")


def screen(atlas, stage, census_path, plan_path, motion, output):
    plan = json.loads(plan_path.read_bytes())
    census = json.loads(census_path.read_bytes())
    candidates_path = stage / "candidates.json"
    candidates = json.loads(candidates_path.read_bytes())
    scene = json.loads(motion.read_bytes())
    atlas_sha = digest(atlas / "catalog.json")
    if (atlas_sha != census["catalog_sha256"] or atlas_sha != candidates["catalog_sha256"]
            or atlas_sha != scene["catalog_sha256"] or candidates["trajectory_sha256"] != scene["trajectory_sha256"]
            or candidates["source_motion_sha256"] != scene["parent_motion_sha256"]):
        raise ValueError("screen inputs describe different local atlases or replays")
    groups, limits = plan["groups"], plan["limits"]
    meshes = {row["fj_id"]: row for row in json.loads((atlas / "catalog.json").read_bytes())["meshes"]}
    parts = {fj: group for group, details in groups.items() for fj in details["parts"]}
    if len(parts) != sum(len(group["parts"]) for group in groups.values()):
        raise ValueError("duplicate screened FJ declaration")
    for fj, group in parts.items():
        row = census["groups"][group]["records"][fj]
        if row["identity_status"] != "EXACT_SOURCE_MATCH" or fj not in census["groups"][group][
                "membership_fj_by_version"]["4.3"]:
            raise ValueError(f"screened FJ lacks an exact identity or explicit 4.3 part_of record: {fj}")
    source = {fj: source_mesh(atlas, meshes[fj]) for fj in list(parts) + list(plan["vessel_references"])}
    stage_npz = stage / "screen-input.npz"
    with np.load(stage_npz, allow_pickle=False) as data:
        bones = {key.removeprefix("native_")[:-2]: (data[key], data[key[:-2] + "_f"], data[key[:-2] + "_pose"])
                 for key in data.files if key.startswith("native_") and key.endswith("_v")}
        atlas_bones = {key.removeprefix("atlas_")[:-2]: tree(data[key], data[key[:-2] + "_f"])
                       for key in data.files if key.startswith("atlas_") and key.endswith("_v")}
        references = {}
        for geom, fjs in candidates["references"].items():
            centers, weights = zip(*(centroid(data[f"atlas_{fj}_v"], data[f"atlas_{fj}_f"]) for fj in fjs), strict=True)
            p, f, poses = bones[geom]
            references[geom] = {"source_fj": fjs,
                                "source_centroid_m": np.average(centers, weights=weights, axis=0).tolist(),
                                "native_neutral_centroid_m": centroid(transform(poses[0], p), f)[0].tolist()}
    ids = {fj: tree(v, f) for fj, (v, f) in source.items()}
    structure, source_edges, source_closest, source_pairs = {}, {}, {}, {}
    for fj in parts:
        vertices, faces = source[fj]
        welded, open_edges, nonmanifold = mesh_metrics(vertices, faces)
        source_edges[fj] = edge_lengths(vertices, faces)
        native_side = {"left": 1, "right": -1}.get(meshes[fj]["side"])
        # Source names may record unknown side for valve leaflets. Their lateral coordinates are retained.
        structure[fj] = {
            "source_sha256": meshes[fj]["sha256"], "vertices": len(vertices), "triangles": len(faces),
            "source_left_axis_range_m": [float(vertices[:, 0].min()), float(vertices[:, 0].max())],
            "recorded_side": meshes[fj]["side"],
            "source_left_axis_centroid_m": float(vertices[:, 0].mean()),
            "patient_side_consistent": native_side is None or bool(native_side * vertices[:, 0].mean() > 0),
            "boundary_edges_after_position_weld": open_edges, "nonmanifold_edges_after_position_weld": nonmanifold,
            "enclosed_signed_volume_m3": signed_volume(vertices, faces) if not (open_edges or nonmanifold) else None,
            "source_nonadjacent_self_intersection_pairs": self_pairs(ids[fj], welded),
            "atlas_bone_triangle_pairs": {name: len(ids[fj].overlap(bvh)) for name, bvh in atlas_bones.items()},
        }
    for a, b in combinations(sorted(parts), 2):
        key = a + "/" + b
        source_pairs[key] = len(ids[a].overlap(ids[b]))
        source_closest[key] = closest(source[a][0], ids[a], source[b][0], ids[b])
    source_vessels = {f"{a}/{b}": len(ids[a].overlap(ids[b])) for a, b in product(parts, plan["vessel_references"])}
    # Require a connected adjacency graph within each named cohort.
    linked = {}
    for group, details in groups.items():
        selected = set(details["parts"])
        neighbors = [set(key.split("/")) for key, distance in source_closest.items()
                     if distance <= limits["source_adjacency_m_max"] and set(key.split("/")) <= selected]
        reached = {min(selected)}
        for _ in selected:
            reached.update(set().union(*(pair for pair in neighbors if pair & reached)))
        linked[group] = reached == selected and len(selected) >= 2
    alternatives = candidates["alternatives"]
    frames = {}
    state_ids = [(f["state_index"], f["state_sha256"]) for f in scene["frames"]]
    for name, binding in alternatives.items():
        if [(f["state_index"], f["state_sha256"]) for f in binding["frames"]] != state_ids:
            raise ValueError("screening matrices use different saved states")
        neutral = np.asarray(binding["rest_registration"]["source_mm_to_neutral_world_m"]) @ np.diag([1000.] * 3 + [1.])
        frames[name] = np.concatenate(([neutral], [frame["source_m_to_world_m"] for frame in binding["frames"]]))
    metrics = {name: [] for name in alternatives}
    pairs, vessel_rows, boundaries, relative = [], [], [], []
    for i in range(len(state_ids) + 1):
        frame_id = {"state_index": state_ids[i - 1][0], "state_sha256": state_ids[i - 1][1]} if i else {
            "state_index": None, "state_sha256": None}
        cage = {name: (transform(poses[i], points), faces) for name, (points, faces, poses) in bones.items()}
        planes = cage_planes(np.concatenate([p for p, _ in cage.values()]))
        bone_tree = {name: tree(v, f) for name, (v, f) in cage.items()}
        poses, trees = {}, {}
        for name, series in frames.items():
            x = series[i]
            r = x[:3, :3]
            determinant = float(np.linalg.det(r))
            error = float(np.max(np.abs(r.T @ r - np.eye(3))))
            if (abs(determinant - 1) > limits["rotation_matrix_abs_max"]
                    or error > limits["rotation_matrix_abs_max"]):
                raise ValueError("improper regional registration matrix")
            if r[1, 0] < 1 - limits["rotation_matrix_abs_max"] and i == 0:
                raise ValueError("neutral registration does not preserve the patient left axis")
            poses[name] = {fj: transform(x, vertices) for fj, (vertices, _) in source.items()}
            trees[name] = {fj: tree(vertices, source[fj][1]) for fj, vertices in poses[name].items()}
            part_metrics = {}
            for fj in parts:
                moved, f = poses[name][fj], source[fj][1]
                volume = structure[fj]["enclosed_signed_volume_m3"]
                crossings = {bone: len(trees[name][fj].overlap(other)) for bone, other in bone_tree.items()}
                outside = np.max(moved @ planes[:, :3].T + planes[:, 3], axis=1)
                part_metrics[fj] = {
                    "min_world_z_m": float(moved[:, 2].min()),
                    "centroid_world_m": moved.mean(0).tolist(),
                    "bone_triangle_pairs": {name: n for name, n in crossings.items() if n},
                    "convex_cage_fraction": float(np.mean(outside <= limits["cage_plane_distance_m"])),
                    "edge_length_error_m": float(np.max(np.abs(edge_lengths(moved, f) - source_edges[fj]))),
                    "enclosed_volume_relative_error": (abs(signed_volume(moved, f) / volume - 1)
                                                       if volume else None),
                }
            inverse = np.linalg.inv(x)
            metrics[name].append({**frame_id, "determinant": determinant, "orthogonality_error": error,
                                  "parts": part_metrics, "shared_cohort_relative_matrix_error":
                                  float(np.max(np.abs(inverse @ x - np.eye(4))))})
        cross = {}
        for first, second in product(frames, repeat=2):
            key = first + "/" + second
            cross[key] = {a + "/" + b: len(trees[first][a].overlap(trees[second][b]))
                          for a, b in combinations(sorted(parts), 2)}
        pairs.append({**frame_id, "organ_pairs": cross})
        relative.append({**frame_id, "registration_relative": {
            f"{a}/{b}": (np.linalg.inv(frames[a][i]) @ frames[b][i]).tolist() for a, b in combinations(frames, 2)}})
        for first, second in product(frames, repeat=2):
            trial = first + "/" + second
            crossings, distances = {}, {}
            for a, b in product(parts, plan["vessel_references"]):
                key = f"{a}/{b}"
                crossings[key] = len(trees[first][a].overlap(trees[second][b]))
                # Sampled interface distances from original vertices to opposite triangles.
                distances[key] = closest(poses[first][a], trees[first][a], poses[second][b], trees[second][b])
            vessel_rows.append({**frame_id, "trial": trial, "triangle_pairs": crossings})
            boundaries.append({**frame_id, "trial": trial, "sampled_interface_distance_m": distances})
    scored = {}
    for group, cohort in groups.items():
        scored[group] = {}
        for name, rows in metrics.items():
            fit = list(alternatives[name]["rest_registration"]["fit_metrics_m"].values())
            measured = [row["parts"][fj] for row in rows for fj in cohort["parts"]]
            intra = [k for k in source_pairs if set(k.split("/")) <= set(cohort["parts"])]
            accepted = {
                "source_adjacency": linked[group],
                "source_side": all(structure[fj]["patient_side_consistent"] for fj in cohort["parts"]),
                "centroid_proxy": max(fit) <= limits["centroid_residual_m_max"],
                "cage_proxy": min(r["convex_cage_fraction"] for r in measured) >= limits["convex_cage_fraction_min"],
                "bone_screen": all(not any(structure[fj]["atlas_bone_triangle_pairs"].values()) for fj in cohort["parts"])
                and max(sum(r["bone_triangle_pairs"].values()) for r in measured)
                <= limits["new_bone_intersection_pairs_max"],
                "organ_screen": all(all(source_pairs[k] > 0 or not row["organ_pairs"][f"{name}/{name}"][k]
                                        for k in intra) for row in pairs),
                "selected_vessel_screen": all(
                    count == 0 or source_vessels[key] > 0
                    for row in vessel_rows if row["trial"].startswith(name + "/")
                    for key, count in row["triangle_pairs"].items() if key.split("/")[0] in cohort["parts"]),
                "above_floor": min(r["min_world_z_m"] for r in measured) > 0,
                "rigid_geometry": max(r["edge_length_error_m"] for r in measured) <= limits["edge_length_error_m_max"]
                and max((r["enclosed_volume_relative_error"] or 0) for r in measured)
                <= limits["enclosed_volume_relative_error_max"]
                and max(r["shared_cohort_relative_matrix_error"] for r in rows) <= limits["relative_matrix_abs_max"],
            }
            scored[group][name] = {"pass": all(accepted.values()), "checks": accepted,
                                   "rms_centroid_residual_m": float(np.sqrt(np.mean(np.square(fit)))),
                                   "max_centroid_residual_m": max(fit),
                                   "min_cage_fraction": min(r["convex_cage_fraction"] for r in measured)}
    choices = {}
    for group, cohort in groups.items():
        passing = [name for name, row in scored[group].items() if row["pass"]]
        if cohort["existing"]:
            # The accepted legacy FJ must keep the exact previous trajectory.
            passing = [name for name in passing if name == cohort["preferred"]]
        if passing:
            choices[group] = cohort["preferred"] if cohort["preferred"] in passing else min(
                passing, key=lambda name: scored[group][name]["rms_centroid_residual_m"])
    cross_failures = []
    for key, count in source_pairs.items():
        a, b = key.split("/")
        if parts[a] in choices and parts[b] in choices:
            trial = f"{choices[parts[a]]}/{choices[parts[b]]}"
            new = [row["state_index"] for row in pairs if not count and row["organ_pairs"][trial][key]]
            if len(new) > limits["new_selected_organ_interface_pairs_max"]:
                cross_failures.append({"pair": key, "trial": trial, "states": new})
    if cross_failures:
        for failure in cross_failures:
            for fj in failure["pair"].split("/"):
                if not groups[parts[fj]]["existing"]:
                    choices.pop(parts[fj], None)
        if any(all(parts[fj] in choices for fj in row["pair"].split("/")) for row in cross_failures):
            choices.clear()
    output.mkdir()
    transforms = {"format": "hmm.anatomy.regional-screen/1", "catalog_sha256": atlas_sha,
                  "baseline_motion_sha256": digest(motion), "census_sha256": digest(census_path),
                  "trajectory_sha256": scene["trajectory_sha256"], "plan_sha256": digest(plan_path),
                  "candidates_sha256": digest(candidates_path), "geometry_input_sha256": digest(stage_npz),
                  "independent_homologous_landmarks": "UNAVAILABLE", "limits": limits, "structures": structure,
                  "registration": {name: row["rest_registration"] for name, row in alternatives.items()},
                  "centroid_proxies": references,
                  "frames": metrics, "group_scores": scored, "selected": choices, "cross_failures": cross_failures}
    write(output / "TRANSFORM_QA.json", transforms)
    write(output / "SOURCE_OVERLAP.json", {"source_organ_pair_triangle_counts": source_pairs,
          "source_min_sampled_organ_distance_m": source_closest, "frames": pairs, "vessels": plan["vessel_references"],
          "source_vessel_pair_triangle_counts": source_vessels, "registered_vessel_comparison": vessel_rows,
          "self_intersection": "Nonadjacent source triangle pairs are counted after coordinate weld. Proper rigid isometries preserve self intersections for every saved frame.",
          "meaning": "Triangle surface intersections, with pre-existing source pairs retained as evidence. This is an open-surface test and has no collision or tissue mechanics semantics."})
    write(output / "REGIONAL_BOUNDARY_QA.json", {"status": "UNKNOWN", "frames": boundaries,
          "relative_registration_by_state": relative,
          "near_interface_m": limits["boundary_near_reference_m"],
          "meaning": "Sampled organ-to-vessel distances for both co-follow and independent frame proxies. Vessels are source references only. True interfaces with unsupplied tissue and vessel motion are unknown."})
    print(json.dumps({"groups": scored, "selected": choices, "cross_failures": cross_failures}), flush=True)


if __name__ == "__main__":
    screen(*map(Path, sys.argv[sys.argv.index("--") + 1:]))
