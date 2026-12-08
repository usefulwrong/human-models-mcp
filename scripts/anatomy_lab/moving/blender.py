"""Import, save, reopen and render the same MotionScene using Blender's glTF importer."""

import hashlib
import json
from pathlib import Path
import sys

import bpy
from mathutils import Vector
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from glb import array, unpack


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def camera(scene, collection, name, view, basis):
    data = bpy.data.cameras.new(name)
    data.lens_unit = "FOV"
    data.sensor_fit = "VERTICAL"
    data.angle = np.deg2rad(view["fov"])
    data.clip_start = .015
    obj = bpy.data.objects.new(name, data)
    collection.objects.link(obj)
    obj.location = basis.T @ np.array(view["position"])
    target = Vector(basis.T @ np.array(view["target"]))
    obj.rotation_euler = (target - obj.location).to_track_quat("-Z", "Y").to_euler()
    return obj


def contact_receipt(motion, record):
    evidence = record["scientific_quantity"]
    sample = record["sample"]
    frame = motion["frames"][sample]
    if (record["status"] != "ok" or record["run_id"] != motion["run_id"]
            or frame["state_index"] != sample or frame["state_sha256"] != record["state_sha256"]
            or frame["frame_time"] != record["time_s"] or evidence["acceptance"] != motion["acceptance"]
            or evidence["sources_sha256"]["contact_manifest.json"] != motion["contact"]["manifest_sha256"]
            or evidence["sources_sha256"]["trajectory.npz"] != motion["trajectory_sha256"]):
        raise ValueError("contact receipt differs from the motion or exact saved state")
    return sample


def binding_receipt(folder, motion, name, limit, schema):
    metadata = motion["artifacts"].get(name)
    if metadata is None:
        return None
    path = folder / name
    if path.is_symlink() or not 0 < metadata["bytes"] <= limit:
        raise ValueError("invalid organ binding path or size")
    with path.open("rb") as stream:
        data = stream.read(metadata["bytes"] + 1)
    if len(data) != metadata["bytes"] or hashlib.sha256(data).hexdigest() != metadata["sha256"]:
        raise ValueError("organ binding bytes differ from MotionScene")
    binding = json.loads(data)
    if (binding["format"] != schema or binding["run_id"] != motion["run_id"]
            or binding["trajectory_sha256"] != motion["trajectory_sha256"]
            or binding["catalog_sha256"] != motion["catalog_sha256"]
            or binding["model_sha256"] != motion["model"]["asset_sha256"]):
        raise ValueError("organ binding identity differs from MotionScene")
    return binding


def organ_receipts(folder, motion):
    legacy = binding_receipt(folder, motion, "bindings.json", 512 << 10, "hmm.anatomy.binding/1")
    regional = binding_receipt(folder, motion, "anatomy-regions.json", 2 << 20, "hmm.anatomy.binding/2")
    bindings = [("bindings.json", legacy)] if legacy else []
    if regional:
        if (regional["source_motion_sha256"] != motion["parent_motion_sha256"]
                or regional["geometry_screen_sha256"] != motion["artifacts"]["region-screen.json"]["sha256"]
                or regional["coverage_sha256"] != motion["artifacts"]["organ-coverage.json"]["sha256"]):
            raise ValueError("regional registration or screen differs from MotionScene")
        bindings.extend(("anatomy-regions.json", region) for region in regional["regions"])
    batch = binding_receipt(folder, motion, "anatomy-batch.json", 4 << 20, "hmm.anatomy.binding/3")
    if batch:
        if (batch["source_motion_sha256"] != motion["regional_batch_parent_sha256"]
                or batch["state_sha256"] != [f["state_sha256"] for f in motion["frames"]]):
            raise ValueError("batch source scene or exact saved states differ")
        for group in batch["groups"]:
            track = batch["tracks"][group["track_id"]]
            local = np.asarray(group["rest_registration"]["source_mm_to_anchor_m"]) @ np.diag([1000.] * 3 + [1.])
            frames = [{"state_index": i, "state_sha256": sha, "source_m_to_world_m": x.tolist()}
                      for i, (sha, x) in enumerate(zip(batch["state_sha256"],
                                                      np.asarray(track["body_to_world_m"]) @ local, strict=True))]
            bindings.append(("anatomy-batch.json", {**group, "anchor_body": group["track_id"], "frames": frames}))
    seen = set()
    for _, binding in bindings:
        if ([(f["state_index"], f["state_sha256"]) for f in binding["frames"]]
                != [(f["state_index"], f["state_sha256"]) for f in motion["frames"]]):
            raise ValueError("organ binding saved state fingerprint differs")
        for organ in binding["organs"]:
            if organ["fj_id"] in seen:
                raise ValueError("duplicate organ binding")
            seen.add(organ["fj_id"])
    return bindings


def source_anchor_receipt(folder, motion):
    receipt = binding_receipt(folder, motion, "anatomy-anchors.json", 8 << 20, "hmm.anatomy.binding/4")
    if receipt and receipt["state_sha256"] != [f["state_sha256"] for f in motion["frames"]]:
        raise ValueError("anatomy shared tracks differ from exact saved states")
    return receipt


def source_skinning_receipt(folder, motion):
    receipt = binding_receipt(folder, motion, "anatomy-skinning.json", 8 << 20, "hmm.anatomy.binding/5")
    if receipt and receipt["state_sha256"] != [f["state_sha256"] for f in motion["frames"]]:
        raise ValueError("original muscle states differ from saved motion")
    return receipt


def build(folder, motion, basis, *, save=True, contact=None):
    bindings = organ_receipts(folder, motion)
    anchors = source_anchor_receipt(folder, motion)
    skinned = source_skinning_receipt(folder, motion)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.fps = 25
    scene.unit_settings.system = "METRIC"
    scene.unit_settings.length_unit = "METERS"
    bpy.ops.import_scene.gltf(filepath=str(folder / "motion.glb"), import_pack_images=False, merge_vertices=False)
    collections = {name: bpy.data.collections.new(name) for name in motion["layers"]}
    for collection in collections.values():
        scene.collection.children.link(collection)
    comparison, donors = None, set()
    if skinned:
        doc, _ = unpack((folder / "motion.glb").read_bytes())
        donors = {doc["nodes"][row["donor_node"]]["name"] for row in skinned["objects"].values()}
        comparison = bpy.data.collections.new("MyoSuite replacements · comparison")
        scene.collection.children.link(comparison)
        comparison.hide_render = True
        bpy.context.view_layer.layer_collection.children[comparison.name].hide_viewport = True
    for obj in list(scene.objects):
        # Blender's glTF importer creates a bone-shape helper in a hidden collection.
        if any(c.name == "glTF_not_exported" for c in obj.users_collection):
            obj.hide_render = True
            continue
        layer = obj.get("layer") or (obj.parent.get("layer") if obj.parent else None)
        target = comparison if obj.name in donors else collections[layer or "MUSCLES"]
        for parent in list(obj.users_collection):
            parent.objects.unlink(obj)
        target.objects.link(obj)
    for name, layer in motion["layers"].items():
        collections[name]["mode"] = layer["mode"]
        collections[name]["available"] = layer["available"]
        collections[name]["description"] = layer["description"]
        shown = name in motion["default_layers"] or (name == "ORGANS" and bool(bindings))
        collections[name].hide_render = not shown
        bpy.context.view_layer.layer_collection.children[name].hide_viewport = not shown
    scene.world = bpy.data.worlds.new("Studio world")
    scene.world.use_nodes = True
    scene.world.node_tree.nodes["Background"].inputs[0].default_value = (.20, .25, .33, 1)
    scene.world.node_tree.nodes["Background"].inputs[1].default_value = .43
    studio = bpy.data.collections.new("STUDIO")
    scene.collection.children.link(studio)
    for name, pos, power, size in [
        ("Soft key", (.67, -1.45, 2.45), 150, 2.1),
        ("Warm rim", (.89, .95, 1.43), 110, 1.37),
        ("Fill", (2.4, -.2, 1.15), 40, 1.2),
    ]:
        lamp = bpy.data.lights.new(name, "AREA")
        lamp.energy, lamp.size = power, size
        obj = bpy.data.objects.new(name, lamp)
        studio.objects.link(obj)
        obj.location = pos
        obj.rotation_euler = (Vector((.8, 0, .25)) - obj.location).to_track_quat("-Z", "Y").to_euler()
    scene.camera = camera(scene, studio, "Research side", motion["cameras"]["side"], basis)
    camera(scene, studio, "Cinematic oblique", motion["cameras"]["oblique"], basis)
    camera(scene, studio, "Research torso", motion["cameras"]["torso"], basis)
    scene.render.engine = "CYCLES"
    scene.cycles.samples = 12
    scene.cycles.use_denoising = True
    scene.render.resolution_x, scene.render.resolution_y = 800, 560
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.view_settings.view_transform = "AgX"
    scene.frame_start = 0
    scene.frame_end = len(motion["frames"]) - 1
    for frame in motion["frames"]:
        if frame["phase"] != "motion":
            scene.timeline_markers.new(frame["phase"], frame=frame["state_index"])
    scene.frame_set(0)
    notes = bpy.data.texts.new("MotionScene evidence and attribution")
    notes.write(f"{motion['scenario_id']} · full_pushup={motion['acceptance']['full_pushup']}. "
                "Editable saved-state replay with illustrative anatomy.\n"
                "MyoSuite / BodyParts3D © DBCLS, CC BY 4.0. Z-Anatomy rectus © Gauthier Kervyn, based on "
                "BodyParts3D © DBCLS, CC BY-SA 4.0. MS-Human-700 Apache-2.0.\n")
    notes.write(json.dumps({k: motion[k] for k in ("run_id", "scenario_id", "control", "frames", "acceptance",
                                                "assets", "excluded_display_surfaces") if k in motion},
                           indent=2))
    scene["motion_sha256"] = digest(folder / "motion.json")
    scene["trajectory_sha256"] = motion["trajectory_sha256"]
    keys = {"bindings.json": "organ_binding_sha256", "anatomy-regions.json": "regional_binding_sha256",
            "anatomy-batch.json": "batch_binding_sha256"}
    region_collections = {}
    for name, binding in bindings:
        status_key = keys[name]
        text = binding if name != "anatomy-batch.json" else {k: v for k, v in binding.items() if k != "frames"}
        tag = binding.get("composite_fma", binding["anchor_body"])
        title = (f"Illustrative anatomy · {tag} · NOT_VALIDATED" if name == "anatomy-batch.json" else
                 f"Illustrative organ · {binding['anchor_body']} · NOT_VALIDATED")
        bpy.data.texts.new(title).write(json.dumps(text, indent=2))
        scene[status_key] = motion["artifacts"][name]["sha256"]
        for row in binding["organs"]:
            obj = scene.objects[row["fj_id"]]
            if (obj["source_sha256"] != row["source_sha256"] or obj["fma_id"] != row["fma_id"]
                    or "bp_id" in row and obj.get("bp_id") != row["bp_id"]):
                raise ValueError("rendered organ source differs from binding")
            obj["binding_sha256"] = scene[status_key]
            obj["anchor_body"] = binding["anchor_body"]
            obj["source_mm_to_anchor_m_row_major"] = np.asarray(
                binding["rest_registration"]["source_mm_to_anchor_m"]).ravel().tolist()
        if name == "anatomy-batch.json":
            region = binding["region"]
            if region not in region_collections:
                region_collections[region] = parent = bpy.data.collections.new("Anatomy · " + region)
                collections["ORGANS"].children.link(parent)
            organ_group = bpy.data.collections.new(f"{tag} · {binding['composite_label']}")
            region_collections[region].children.link(organ_group)
            organ_group["coverage"] = "PARTIAL"
            organ_group["human_validation"] = "NOT_VALIDATED"
            for fj in [*binding["inherited_fj"], *(row["fj_id"] for row in binding["organs"])]:
                obj = scene.objects[fj]
                organ_group.objects.link(obj)
                collections["ORGANS"].objects.unlink(obj)
    if region_collections:
        batch_path = folder / "anatomy-batch.json"
        bpy.data.texts.new("Shared body tracks · binding/3").write(batch_path.read_text(encoding="utf-8"))
        notes.write("\nOriginal BodyParts3D 4.3 OBJ geometry © DBCLS, adapted as rigid glTF/Blender objects. "
                    "CC BY-SA 2.1 Japan · https://creativecommons.org/licenses/by-sa/2.1/jp/\n")
    if anchors:
        layer = collections["BP3D_BONES"]
        regions = {}
        scene["anchor_binding_sha256"] = motion["artifacts"]["anatomy-anchors.json"]["sha256"]
        for fj, row in anchors["objects"].items():
            obj = scene.objects[fj]
            if (obj.get("source_sha256") != row["source_sha256"] or obj.get("fj_id") != fj
                    or obj.parent is None or obj.parent.get("anatomy_track_id") != row["anchor_body"]):
                raise ValueError(f"Rendered bone source or track differs: {fj}")
            name = row["region"]
            if name not in regions:
                regions[name] = bpy.data.collections.new(f"BodyParts3D bones · {name}")
                layer.children.link(regions[name])
            regions[name].objects.link(obj)
            layer.objects.unlink(obj)
            obj["motion_mode"] = row["display_status"]
            obj["source_mm_to_anchor_m_row_major"] = np.asarray(row["source_mm_to_anchor_m"]).ravel().tolist()
        bpy.data.texts.new("Shared body tracks · binding/4").write(json.dumps(anchors, indent=2))
        notes.write("\nBodyParts3D 4.3 bone registration · illustrative · NOT_VALIDATED.\n")
    if skinned:
        scene["skinning_binding_sha256"] = motion["artifacts"]["anatomy-skinning.json"]["sha256"]
        bpy.data.texts.new("Original source muscles · visual approximation · binding/5").write(json.dumps(skinned))
        for fj, row in skinned["objects"].items():
            obj = scene.objects[fj]
            if obj.get("source_sha256") != row["source_sha256"] or obj.get("layer") != "BP3D_MUSCLES":
                raise ValueError(f"Rendered source muscle differs from its binding: {fj}")
            obj["binding_sha256"] = scene["skinning_binding_sha256"]
            obj["weights_sha256"] = row["weights_sha256"]
            obj["anchor_names"] = " · ".join(sorted({anchor["body"] for anchor in row["anchors"]}))
    for obj in scene.objects:
        if obj.get("fj_id") and obj.get("source_sha256"):
            obj["motion_mode"] = obj.get("motion_mode", obj.get("display_status", "RIGID_FOLLOW_ILLUSTRATIVE"))
            obj["display_role"] = "ANIMATED_ILLUSTRATION"
        elif obj.get("fj_id"):
            obj["motion_mode"] = "EXISTING_LEGACY_SKINNING"
            obj["display_role"] = "DERIVED_MYO_SUITE_GEOMETRY"
    for key, status in motion["acceptance"].items():
        scene[key] = status
    if contact is not None:
        sample = contact_receipt(motion, contact)
        bpy.data.texts.new("Saved contact scientific quantities").write(json.dumps(contact, indent=2))
        scene.timeline_markers.new(f"Contact evidence · {contact['measurement_status']}", frame=sample)
        scene.frame_set(sample)
    bpy.context.preferences.filepaths.save_version = 0
    if save:
        bpy.ops.wm.save_as_mainfile(filepath=str(folder / "render/scene.blend"), compress=True)


def verify_organs(folder, motion, basis, bindings):
    scene = bpy.context.scene
    if (scene["motion_sha256"] != digest(folder / "motion.json")
            or scene.unit_settings.scale_length != 1):
        raise ValueError("reopened scene provenance or unit scale differs")
    doc, blob = unpack((folder / "motion.glb").read_bytes())
    parts = {}
    rows = [(name, binding, row) for name, binding in bindings for row in binding["organs"]]
    for name, binding, row in rows:
        obj = scene.objects[row["fj_id"]]
        node = doc["nodes"][row["node"]]
        animated = obj.parent if name == "anatomy-batch.json" else obj
        if (obj.type != "MESH" or animated is None or animated.animation_data is None
                or animated.animation_data.action is None
                or obj["source_sha256"] != row["source_sha256"] or obj["fma_id"] != row["fma_id"]
                or obj["human_validation"] != "NOT_VALIDATED" or obj not in list(bpy.data.collections["ORGANS"].all_objects)
                or (name == "anatomy-batch.json" and (obj.animation_data is not None or obj.get("bp_id") != row["bp_id"]
                                                     or animated.get("regional_track_id") != binding["anchor_body"]))
                or node["extras"]["source_sha256"] != row["source_sha256"]
                or obj["binding_sha256"] != motion["artifacts"][name]["sha256"]
                or obj["anchor_body"] != binding["anchor_body"]):
            raise ValueError("reopened organ mesh, animation, status or identity differs")
        primitive, = doc["meshes"][node["mesh"]]["primitives"]
        source = array(doc, blob, primitive["attributes"]["POSITION"])
        used = np.unique(array(doc, blob, primitive["indices"]))
        if len(obj.data.vertices) != len(used):
            raise ValueError("reopened organ topology differs")
        ix = np.linspace(0, len(used) - 1, 7, dtype=int)
        parts[row["fj_id"]] = obj, ix, source[used[ix]], binding["frames"]
    results = []
    axes = np.eye(4)
    axes[:3, :3] = basis
    for frame in motion["frames"]:
        index = frame["state_index"]
        scene.frame_set(index)
        matrices, points, residuals = {}, {}, []
        for fj, (obj, ix, original, frames) in parts.items():
            transform = np.asarray(frames[index]["source_m_to_world_m"])
            world = np.asarray(obj.matrix_world)
            placed = np.asarray([obj.data.vertices[j].co for j in ix]) @ world[:3, :3].T + world[:3, 3]
            expected = original @ transform[:3, :3].T + transform[:3, 3]
            residuals.append(float(np.max(np.linalg.norm(placed - expected, axis=1))))
            matrices[fj] = (world @ axes.T).tolist()
            points[fj] = placed.tolist()
        results.append({"state_index": index, "state_sha256": frame["state_sha256"], "world_matrices": matrices,
                        "world_points_m": points, "point_max_m": max(residuals)})
    maximum = max(row["point_max_m"] for row in results)
    if maximum > .0001:
        raise ValueError("reopened organ keyframe parity exceeded 0.1 mm")
    evidence = {"point_max_m": maximum, "frames": results}
    (folder / "render/organ-reopen.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    print("Reopened organ control point maximum residual, metres:", maximum)


def verify(folder, motion, basis):
    scene = bpy.context.scene
    assert scene["motion_sha256"] == digest(folder / "motion.json")
    assert scene["trajectory_sha256"] == motion["trajectory_sha256"]
    contact = bpy.data.texts.get("Saved contact scientific quantities")
    if contact:
        contact = json.loads(contact.as_string())
        assert scene.frame_current == contact_receipt(motion, contact)
    if bindings := organ_receipts(folder, motion):
        verify_organs(folder, motion, basis, bindings)
        if not (folder / "samples.json").is_file():
            return
    samples = json.loads((folder / "samples.json").read_text(encoding="utf-8"))
    coverage = json.loads((folder / "coverage.json").read_text(encoding="utf-8"))
    assert all(bpy.data.collections.get(name) is not None for name in motion["layers"])
    print("action ranges", sorted({tuple(a.frame_range) for a in bpy.data.actions}))
    native = {row["name"]: row for row in coverage["native_bones"]}
    sample_objs = [scene.objects[s["name"]] for s in samples["points"]]
    doc, blob = unpack((folder / "motion.glb").read_bytes())
    proxies = {n["name"]: n["extras"]["geom"] for n in doc["nodes"]
               if n.get("extras", {}).get("layer") == "OVERLAYS" and "geom" in n["extras"]}
    if proxies:
        assert bpy.data.collections["OVERLAYS"].hide_render
        bpy.context.view_layer.layer_collection.children["OVERLAYS"].hide_viewport = False
    mapped_samples = []
    for row, obj in zip(samples["points"], sample_objs, strict=True):
        mesh_id = doc["nodes"][row["node"]]["mesh"]
        primitive, = doc["meshes"][mesh_id]["primitives"]
        used = np.unique(array(doc, blob, primitive["indices"]))
        if len(used) != len(obj.data.vertices):
            raise ValueError(f"Blender importer topology differs from source for {obj.name}")
        verified = []
        for i, vertex in enumerate(row["vertices"]):
            at = int(np.searchsorted(used, vertex))
            if at < len(used) and used[at] == vertex:
                verified.append((at, i))
        if not verified:
            raise ValueError(f"no used sample vertices remain for {obj.name}")
        remap, keep = zip(*verified, strict=True)
        mapped_samples.append((remap, np.asarray(row["world_glb_m"])[:, keep, :] @ basis))
    poses = {int(g): np.asarray(p) for g, p in samples["geom_pose_world_m"].items()}
    errors, skin_errors, frame_rows = [], [], []
    proxy_error = 0.
    for i, frame in enumerate(motion["frames"]):
        scene.frame_set(i)
        depsgraph = bpy.context.evaluated_depsgraph_get()
        error = 0.
        for name, geom_id in proxies.items():
            transform = np.asarray(scene.objects[name].evaluated_get(depsgraph).matrix_world)
            proxy_error = max(proxy_error, float(np.max(np.abs(transform - poses[geom_id][i]))))
        for obj, (remap, exp) in zip(sample_objs, mapped_samples, strict=True):
            evaluated = obj.evaluated_get(depsgraph)
            transform = np.asarray(evaluated.matrix_world)
            xyz = np.array([evaluated.data.vertices[j].co for j in remap])
            xyz = xyz @ transform[:3, :3].T + transform[:3, 3]
            values = np.linalg.norm(xyz - exp[i], axis=1)
            errors.extend(values)
            if obj.name in native:
                g = native[obj.name]["geom_id"]
                error = max(error, float(np.max(np.abs(transform - poses[g][i]))))
            else:
                skin_errors.extend(values)
        frame_rows.append({"source_index": i, "state_sha256": frame["state_sha256"],
                           "native_transform_sha256": frame["native_transform_sha256"],
                           "max_native_matrix_component_error": error})
    result = {"frames": frame_rows, "points_per_frame": sum(len(remap) for remap, _ in mapped_samples),
              "point_max_m": float(max(errors)), "point_rms_m": float(np.sqrt(np.mean(np.square(errors)))),
              "skin_max_m": float(max(skin_errors)), "skin_rms_m": float(np.sqrt(np.mean(np.square(skin_errors)))),
              "maximum_native_matrix_component_error": max(row["max_native_matrix_component_error"] for row in frame_rows),
              "action_count": len(bpy.data.actions), "armatures": [o.name for o in scene.objects if o.type == "ARMATURE"],
              "collections": {c: len(bpy.data.collections[c].objects) for c in motion["layers"]}}
    if proxies:
        result.update(contact_proxy_count=len(proxies), contact_proxy_matrix_max_error=proxy_error)
        if proxy_error > .0001:
            raise ValueError("reopened proxy transform differs from the native state")
    if contact:
        result["contact_receipt"] = contact
    result["blender_vertex_samples"] = {row["name"]: list(remap) for row, (remap, _) in
                                         zip(samples["points"], mapped_samples, strict=True)}
    (folder / "render/reopen.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    print({k: v for k, v in result.items() if k not in {"frames", "blender_vertex_samples"}}, flush=True)
    if result["point_max_m"] > .0001 or result["maximum_native_matrix_component_error"] > .0001:
        raise ValueError("Blender keyframe/geometry parity exceeded 0.1 mm/matrix component bound")


def render(folder, motion):
    scene = bpy.context.scene
    preferences = bpy.context.preferences.addons["cycles"].preferences
    preferences.compute_device_type = "CUDA"
    preferences.refresh_devices()
    devices = [device for device in preferences.devices if device.type == "CUDA"]
    if not devices:
        raise RuntimeError("CUDA render requested without CUDA device")
    for device in preferences.devices:
        device.use = device.type == "CUDA"
    print("CYCLES CUDA", [(d.name, d.type, d.use) for d in preferences.devices], flush=True)
    scene.cycles.device = "GPU"
    indices = [f["state_index"] for f in motion["frames"] if f["phase"] != "motion"]
    sequence = sorted(set(range(0, scene.frame_end + 1, 5)) | set(indices))
    for i, frame in enumerate(sequence):
        scene.frame_set(frame)
        scene.render.filepath = str(folder / f"render/video-{i:03d}.png")
        bpy.ops.render.render(write_still=True)
    scene.camera = bpy.data.objects["Cinematic oblique"]
    scene.frame_set(indices[1])
    scene.render.filepath = str(folder / "render/oblique-bottom.png")
    bpy.ops.render.render(write_still=True)
    scene.camera = bpy.data.objects["Research torso"]
    scene.render.filepath = str(folder / "render/torso-bottom.png")
    bpy.ops.render.render(write_still=True)


def main():
    folder, operation, *extra = sys.argv[sys.argv.index("--") + 1:]
    folder = Path(folder)
    motion = json.loads((folder / "motion.json").read_text(encoding="utf-8"))
    basis = np.asarray(motion["coordinates"]["world_to_glb"])[:3, :3]
    if digest(folder / "motion.glb") != motion["artifacts"]["motion.glb"]["sha256"]:
        raise ValueError("motion GLB digest differs")
    if operation == "build":
        contact = json.loads(Path(extra[0]).read_bytes()) if extra else None
        build(folder, motion, basis, contact=contact)
    elif operation == "verify":
        verify(folder, motion, basis)
    elif operation == "render":
        render(folder, motion)
    elif operation == "full-build":
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from full_blender import build_full

        plan_path, pack_dir = map(Path, extra)
        build_full(folder, motion, basis, plan_path, pack_dir)
    else:
        raise ValueError("unknown operation")


if __name__ == "__main__":
    main()
