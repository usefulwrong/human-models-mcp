"""Bounded read-only transport for an operator-installed whole-body MotionScene."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID

from anatomy_lab import FJ_ID, MAX_MEMBERS, canonical, digest, read_bounded
from human_models_mcp.runtime.paths import is_link

SCHEMA = "hmm.anatomy.motion/1"
ARTIFACTS = {"motion.glb": 32 << 20, "coverage.json": 4 << 20, "scene.blend": 256 << 20,
             "full-atlas.blend": 256 << 20,
             "assisted-pushup.mp4": 50 << 20, "bindings.json": 512 << 10, "cranial-screen.json": 512 << 10,
             "anatomy-regions.json": 2 << 20, "organ-coverage.json": 2 << 20, "region-screen.json": 2 << 20,
             "anatomy-batch.json": 4 << 20, "regional-census.json": 8 << 20, "regional-transform-qa.json": 4 << 20,
             "regional-overlap.json": 4 << 20, "regional-boundary-qa.json": 4 << 20,
             "anatomy-anchors.json": 8 << 20, "anchor-decisions.json": 8 << 20, "anatomy-skinning.json": 8 << 20}


def rigid_position(frame, point):
    matrix = frame.get("source_m_to_world_m")
    if point is None or matrix is None:
        return {"status": "UNAVAILABLE"}
    return {"status": "AVAILABLE", "frame_id": "mujoco_world_m_z_up", "definition": "Transformed source bounds centre",
            "value_m": [sum(a * b for a, b in zip(row, [*point, 1.], strict=True)) for row in matrix[:3]]}


def with_position(result, point, status, quantities):
    if point is not None:
        frame = result.get("frame") or result.get("bindings", [{}])[0].get("frame", {})
        result.update(status, moving_position=rigid_position(frame, point), scientific_quantities=quantities)
    return result


class WholeMotion:
    def __init__(self, scene_path, scene_sha, run_root, atlas_sha, render_sha=None, catalog=None):
        self.path = Path(scene_path)
        self.sha = scene_sha
        self.run_root = Path(run_root)
        self.atlas_sha = atlas_sha
        self.render_sha = render_sha
        self.catalog = Path(catalog) if catalog else None
        self._regions = None
        self._batch = None
        self._anchors = None
        self.readiness = {}
        self.readiness_sha = None
        self.coverage = None

    def install_coverage(self, path, expected, atlas):
        from source_coverage import SourceCoverage

        scene = self.verified()
        legacy, regions, batch, anchors = self.binding_inventory(scene)
        bound = {}

        def add(rows, artifact):
            for row in rows:
                if row.fj_id in bound:
                    raise ValueError("original FJ is assigned to multiple verified binding sets")
                bound[row.fj_id] = row.source_sha256, row.node, scene["artifacts"][artifact]["sha256"]

        for region in regions:
            add(region.organs, "bindings.json" if region is legacy else "anatomy-regions.json")
        if batch:
            for group in batch[0].groups:
                add(group.organs, "anatomy-batch.json")
        if anchors:
            add(anchors.objects.values(), "anatomy-anchors.json")
        if skinned := self.skinning_registry(scene):
            add(skinned.objects.values(), "anatomy-skinning.json")
        self.coverage = SourceCoverage(path, expected, atlas, scene, self.sha, bound)

    def install_readiness(self, path, expected):
        raw = read_bounded(path, 8 << 20)
        if digest(raw) != expected:
            raise ValueError("motion-readiness SHA-256 differs")
        ledger = json.loads(raw)
        scene = self.verified()
        rows = ledger["rows"]
        index = {FJ_ID.validate_python(row["fj_id"]): row for row in rows}
        if (ledger["format"] != "hmm.anatomy.motion-readiness/1" or ledger["catalog_sha256"] != self.atlas_sha
                or ledger["motion_sha256"] != self.sha or ledger["run_id"] != scene["run_id"]
                or ledger["trajectory_sha256"] != scene["trajectory_sha256"]
                or not 1 <= len(index) == len(rows) == ledger["source_fj_count"] <= MAX_MEMBERS):
            raise ValueError("motion-readiness inventory, catalog or run differs")
        if "model_sha256" in ledger:
            registry = self.binding_registry(scene)
            regions = self.regional_registry(scene, registry)
            bound = {row.fj_id: row.source_sha256 for binding in regions for row in binding.organs}
            if batch := self.batch_registry(scene, regions):
                bound.update({row.fj_id: row.source_sha256 for group in batch[0].groups for row in group.organs})
            enabled = {fj: row["source_sha256"] for fj, row in index.items()
                       if row["motion_display"] == "RIGID_FOLLOW_ILLUSTRATIVE"}
            if ledger["model_sha256"] != scene["model"]["asset_sha256"] or enabled != bound:
                raise ValueError("motion-readiness model or enabled source bindings differ")
        self.readiness = index
        self.readiness_sha = expected

    def verified(self):
        raw = read_bounded(self.path, 1 << 20)
        if digest(raw) != self.sha:
            raise ValueError("installed MotionScene SHA-256 differs")
        scene = json.loads(raw)
        run_id = scene["run_id"]
        if str(UUID(run_id)) != run_id:
            raise ValueError("invalid stored run identity")
        run = self.run_root / run_id
        if (is_link(run) or run.resolve().parent != self.run_root.resolve() or scene["schema_version"] != SCHEMA
                or scene["catalog_sha256"] != self.atlas_sha):
            raise ValueError("MotionScene schema, catalog SHA-256 or run location differs")
        manifest = read_bounded(run / "manifest.json", 1 << 20)
        trajectory = read_bounded(run / "trajectory.npz", 8 << 20)
        if (digest(manifest) != scene["source_manifest_sha256"]
                or digest(trajectory) != scene["trajectory_sha256"]):
            raise ValueError("saved source manifest or trajectory SHA-256 differs")
        return scene

    @contextmanager
    def open_artifact(self, name, scene=None):
        scene = scene or self.verified()
        if name not in ARTIFACTS:
            raise LookupError("unknown motion artifact")
        limit = ARTIFACTS[name]
        path = self.path.parent
        if name in scene["artifacts"]:
            metadata = scene["artifacts"][name]
        elif self.render_sha and name in {"scene.blend", "full-atlas.blend", "assisted-pushup.mp4"}:
            raw = read_bounded(path / "render" / "receipt.json", 32 << 10)
            receipt = json.loads(raw)
            if digest(raw) != self.render_sha or receipt["motion_sha256"] != self.sha:
                raise ValueError("renderer receipt SHA-256 or motion identity differs")
            path = path / "render"
            if is_link(path):
                raise ValueError("invalid render directory")
            if name not in receipt["artifacts"]:
                raise LookupError("render artifact is not installed")
            metadata = receipt["artifacts"][name]
        else:
            raise LookupError("artifact is not installed")
        target = path / name
        if is_link(target) or not target.is_file() or not 0 < metadata["bytes"] <= limit:
            raise ValueError("invalid motion artifact path or size")
        with target.open("rb") as stream:
            if (os.fstat(stream.fileno()).st_size != metadata["bytes"]
                    or hashlib.file_digest(stream, "sha256").hexdigest() != metadata["sha256"]):
                raise ValueError("motion artifact size or SHA-256 differs")
            stream.seek(0)
            yield stream, metadata

    def binding_registry(self, scene):
        from organ_bindings import BindingRegistry

        available = scene["layers"].get("ORGANS", {}).get("available", False)
        if available != bool({"bindings.json", "anatomy-regions.json"} & scene["artifacts"].keys()):
            raise ValueError("moving organ capability differs from binding manifest")
        if "bindings.json" not in scene["artifacts"]:
            return None
        with self.open_artifact("bindings.json", scene) as (stream, _):
            registry = BindingRegistry.model_validate_json(stream.read(ARTIFACTS["bindings.json"]))
        screen = scene["artifacts"].get("cranial-screen.json", {}).get("sha256")
        if (str(registry.run_id) != scene["run_id"] or registry.catalog_sha256 != self.atlas_sha
                or registry.model_sha256 != scene["model"]["asset_sha256"]
                or registry.anchor_body != "head_neck" or registry.skeletal_geometry != "skull"
                or registry.trajectory_sha256 != scene["trajectory_sha256"]
                or registry.geometric_screen_sha256 != screen
                or scene["layers"]["ORGANS"]["mode"] != registry.display_status
                or [(f.state_index, f.state_sha256) for f in registry.frames]
                != [(f["state_index"], f["state_sha256"]) for f in scene["frames"]]):
            raise ValueError("organ binding differs from the installed MotionScene")
        return registry

    def regional_registry(self, scene, legacy):
        if "anatomy-regions.json" not in scene["artifacts"]:
            if {"organ-coverage.json", "region-screen.json"} & scene["artifacts"].keys():
                raise ValueError("regional evidence requires a binding registry")
            return [legacy] if legacy else []
        if not {"organ-coverage.json", "region-screen.json"} <= scene["artifacts"].keys():
            raise ValueError("regional binding evidence is missing")
        from regional_validation import verify_regions
        from organ_bindings import RegionalRegistry

        with self.open_artifact("anatomy-regions.json", scene) as (stream, metadata):
            if self._regions is None:
                packet = RegionalRegistry.model_validate_json(stream.read(ARTIFACTS["anatomy-regions.json"]))
                verify_regions(self, scene, legacy, packet)
                self._regions = (metadata["sha256"], packet)
        if self._regions[0] != metadata["sha256"]:
            raise ValueError("regional registry changed")
        return ([legacy] if legacy else []) + self._regions[1].regions

    def batch_registry(self, scene, regions):
        names = {"anatomy-batch.json", "regional-census.json", "regional-transform-qa.json",
                 "regional-overlap.json", "regional-boundary-qa.json"}
        installed = names & scene["artifacts"].keys()
        if not installed:
            return None
        if installed != names:
            raise ValueError("required batch binding evidence is missing")
        from batch_validation import verify_batch
        from organ_bindings import BatchRegistry

        with self.open_artifact("anatomy-batch.json", scene) as (stream, metadata):
            if self._batch is None:
                packet = BatchRegistry.model_validate_json(stream.read(ARTIFACTS["anatomy-batch.json"]))
                self._batch = (metadata["sha256"], packet, verify_batch(self, scene, regions, packet))
        if self._batch[0] != metadata["sha256"]:
            raise ValueError("batch registry changed")
        return self._batch[1:]

    def binding_inventory(self, scene):
        legacy = self.binding_registry(scene)
        regions = self.regional_registry(scene, legacy)
        batch = self.batch_registry(scene, regions)
        names = {"anatomy-anchors.json", "anchor-decisions.json"}
        present = names & scene["artifacts"].keys()
        if not present:
            if scene["layers"].get("BP3D_BONES", {}).get("available"):
                raise ValueError("original bone display requires an anchor registry")
            return legacy, regions, batch, None
        if present != names:
            raise ValueError("required anchor binding evidence is missing")
        if self._anchors is None:
            from anchor_bindings import AnchorRegistry, verify_anchors

            bound = {row.fj_id for region in regions for row in region.organs}
            if batch:
                bound.update(row.fj_id for group in batch[0].groups for row in group.organs)
            with self.open_artifact("anatomy-anchors.json", scene) as (stream, meta):
                packet = AnchorRegistry.model_validate_json(stream.read(meta["bytes"]))
            verify_anchors(self, scene, packet, bound)
            self._anchors = packet
        return legacy, regions, batch, self._anchors

    def skinning_registry(self, scene):
        name = "anatomy-skinning.json"
        if (name in scene["artifacts"]) != bool(scene["layers"].get("BP3D_MUSCLES", {}).get("available")):
            raise ValueError("original muscle layer and binding receipt differ")
        if name not in scene["artifacts"]:
            return None
        if self.catalog is None:
            raise ValueError("original muscle preview requires a verified local atlas")
        if getattr(self, "_source_skinning", None) is None:
            from anatomy_lab import MAX_CATALOG_BYTES
            from moving.glb import unpack
            from source_skinning_bindings import SkinBindings, verified_json, verify_packet

            with self.open_artifact(name, scene) as (stream, meta):
                packet = SkinBindings.model_validate_json(stream.read(meta["bytes"]))
            with self.open_artifact("coverage.json", scene) as (stream, meta):
                coverage = json.loads(stream.read(meta["bytes"]))
            with self.open_artifact("motion.glb", scene) as (stream, meta):
                doc, blob = unpack(stream.read(meta["bytes"]))
            catalog = verified_json(self.catalog, self.atlas_sha, MAX_CATALOG_BYTES)
            verify_packet(packet, scene, catalog, self.catalog.parent / "meshes", doc, blob, coverage)
            self._source_skinning = packet
        return self._source_skinning

    def call(self, request):
        scene = self.verified()
        if request.operation in {"whole.discover", "whole.open", "whole.binding", "whole.artifact", "whole.set_view"}:
            legacy, regions, batch, anchors = self.binding_inventory(scene)
            skinned = self.skinning_registry(scene)
            parts = [row for region in regions for row in region.organs]
            if batch:
                parts.extend(row for group in batch[0].groups for row in group.organs)
        if request.operation == "whole.discover":
            run = {k: scene[k] for k in ("run_id", "scenario_id", "control")}
            if parts:
                run["moving_source_fj"] = [row.fj_id for row in parts]
            if anchors:
                run.setdefault("moving_source_fj", []).extend(sorted(anchors.objects))
            if skinned:
                run.setdefault("moving_source_fj", []).extend(sorted(skinned.objects))
            if self.readiness:
                run["assessed_source_fj"] = len(self.readiness)
            if self.coverage:
                run["assessed_source_fj"] = len(self.coverage.rows)
            return {"status": "ok", "runs": [run]}
        if str(request.run_id) != scene["run_id"]:
            raise LookupError("no whole-body animation for that run")
        if request.operation == "whole.coverage":
            if self.coverage is None:
                raise LookupError("source coverage ledger is not installed")
            return self.coverage.query(request)
        if request.operation == "whole.frame":
            return {"status": "ok", "motion_sha256": self.sha, "trajectory_sha256": scene["trajectory_sha256"],
                    "frame": self.frame(scene, request.state_index), "acceptance": scene["acceptance"]}
        if request.operation == "whole.open":
            opened = {"status": "ok", "motion_sha256": self.sha, "motion": scene}
            if legacy:
                opened["organ_binding"] = legacy.model_dump(mode="json", exclude={"frames"}, exclude_none=True)
            if self._regions:
                packet = self._regions[1]
                opened["regional_bindings"] = packet.model_dump(
                    mode="json", exclude={"regions": {"__all__": {"frames"}}}, exclude_none=True)
            if batch:
                from batch_queries import batch_summary

                opened["batch_bindings"] = batch_summary(*batch, regions)
            if anchors:
                opened["anchor_bindings"] = anchors.model_dump(mode="json", exclude={
                    "state_sha256": True, "tracks": {"__all__": {"body_to_world_m"}},
                })
            if skinned:
                opened["skinning_bindings"] = skinned.model_dump(mode="json", exclude={
                    "state_sha256": True, "objects": {"__all__": {"world_m"}},
                })
            if self.coverage:
                opened["source_coverage"] = self.coverage.summary
            return opened
        if request.operation == "whole.binding":
            frame = self.frame(scene, request.state_index)
            original = self.coverage.by_fj.get(request.anatomy_id) if self.coverage else None
            point = ((original.get("motion_evidence") or {}).get("source_bounds_center_native_m")
                     if original else None)
            status = ({"source_reference_position": {"status": "AVAILABLE", "frame_id": "bp3d_native_m",
                                                       "definition": "Original OBJ header bounds centre", "value_m": point}}
                      if point else {})
            quantities = {"status": "UNAVAILABLE", "scope": "Original source surface mechanics"}
            if original and original["identity_status"] == "DISPUTED":
                return {"status": "ok", "display_status": "CONFLICT", "anatomy_id": request.anatomy_id,
                        "static_reference": True, "frame": frame, "source_coverage": original, **status,
                        "moving_position": {"status": "UNAVAILABLE"}, "scientific_quantities": quantities}
            if skinned and request.anatomy_id in skinned.objects:
                row = skinned.objects[request.anatomy_id]
                return {"status": "ok", "anatomy_id": row.fj_id, "motion_sha256": self.sha, "format": skinned.format,
                        "display_status": row.display_status, "visualization_mode": row.visualization_mode,
                        "binding_sha256": scene["artifacts"]["anatomy-skinning.json"]["sha256"],
                        "object": row.model_dump(mode="json", exclude={"world_m"}), "frame": frame, **status,
                        "moving_position": {"status": "AVAILABLE", "frame_id": "mujoco_world_m_z_up",
                                            "source_vertex_indices": row.indices, "values_m": row.world_m[request.state_index]},
                        "scientific_quantities": quantities}
            if anchors and request.anatomy_id in anchors.objects:
                from anchor_bindings import anchor_frame

                row = anchors.objects[request.anatomy_id].model_dump(mode="json")
                pose = {**frame, **anchor_frame(anchors, request.anatomy_id, request.state_index)}
                return {"status": "ok", "anatomy_id": request.anatomy_id, "motion_sha256": self.sha,
                        "format": anchors.format, "display_status": row["display_status"],
                        "binding_sha256": scene["artifacts"]["anatomy-anchors.json"]["sha256"],
                        "object": row, "organs": [row], "frame": pose, **status,
                        "moving_position": rigid_position(pose, point), "scientific_quantities": quantities}
            if batch:
                from batch_queries import binding_query

                if result := binding_query(request, self.sha, scene, *batch, regions):
                    return with_position(result, point, status, quantities)
            matches = [(region, [row for row in region.organs
                                if request.anatomy_id in (row.fj_id, row.fma_id, row.composite_fma)])
                       for region in regions]
            matches = [(region, rows) for region, rows in matches if rows]
            if not matches:
                evidence = self.readiness.get(request.anatomy_id)
                return {"status": "ok", "display_status": "NOT_ANIMATED", "anatomy_id": request.anatomy_id,
                        "static_reference": True, "frame": frame,
                        **status, "moving_position": {"status": "UNAVAILABLE"}, "scientific_quantities": quantities,
                        **({"source_coverage": original} if original else {}),
                        **({"motion_readiness": evidence, "ledger_sha256": self.readiness_sha} if evidence else {})}
            evidence = []
            for region, organs in matches:
                name = "bindings.json" if region is legacy else "anatomy-regions.json"
                shared = ({} if region is legacy else
                          self._regions[1].model_dump(mode="json", exclude={"regions"}))
                evidence.append({"binding_sha256": scene["artifacts"][name]["sha256"], **shared,
                                 **region.model_dump(mode="json", exclude={"frames", "organs"}, exclude_none=True),
                                 "display_status": "RIGID_FOLLOW_ILLUSTRATIVE",
                                 "organs": [row.model_dump(mode="json", exclude_none=True) for row in organs],
                                 "frame": region.frames[request.state_index].model_dump(mode="json")})
            result = {"status": "ok", "motion_sha256": self.sha,
                    **(evidence[0] if len(evidence) == 1 else {
                        "display_status": "RIGID_FOLLOW_ILLUSTRATIVE", "bindings": evidence})}
            return with_position(result, point, status, quantities)
        if request.operation == "whole.contact":
            from human_models_mcp.contact_results import get_contact
            from human_models_mcp.results import error

            if "contact" not in scene:
                return error("unsupported", "no experimental contact evidence for this motion")
            frame = self.frame(scene, request.sample)
            result = get_contact(scene["run_id"], request.part, sample=request.sample, root=self.run_root)
            if result["status"] == "ok":
                if (result["state_sha256"] != frame["state_sha256"] or result["time_s"] != frame["frame_time"]
                        or result["scientific_quantity"]["sources_sha256"]["contact_manifest.json"]
                        != scene["contact"]["manifest_sha256"]):
                    raise ValueError("contact receipt differs from the installed MotionScene")
            return result
        if request.operation == "whole.artifact":
            with self.open_artifact(request.artifact_id, scene) as (_, identity):
                return {"status": "ok", **identity, "artifact_id": request.artifact_id,
                        "url": f"/api/whole/{request.artifact_id}/{identity['sha256']}"}
        chosen = request.view
        if chosen.motion_sha256 != self.sha:
            raise ValueError("saved view belongs to a different MotionScene")
        if chosen.state_index not in {f["state_index"] for f in scene["frames"]}:
            raise ValueError("exact source state is unavailable")
        if (len(set(chosen.layers)) != len(chosen.layers)
                or any(not scene["layers"].get(layer, {}).get("available") for layer in chosen.layers)
                or chosen.camera.position == chosen.camera.target):
            raise ValueError("invalid moving layers or camera")
        if "ORGANS" in chosen.layers or chosen.selected_fj or chosen.selected_fma:
            census_groups = batch[1]["groups"] if batch else {}
            group = census_groups.get(chosen.selected_fma)
            matching = any((chosen.selected_fj is None or row.fj_id == chosen.selected_fj)
                           and (chosen.selected_fma is None or chosen.selected_fma in (row.fma_id, row.composite_fma))
                           for row in parts)
            if (not parts or not (matching or group and (chosen.selected_fj is None
                                                        or chosen.selected_fj in group["records"]))):
                raise ValueError("saved organ selection is unavailable")
        if context := chosen.atlas_context:
            coverage = self.coverage
            if (coverage is None or context.source_mesh_inventory_sha256 !=
                    coverage.summary["source_mesh_inventory_sha256"]
                    or len(set(context.layers)) != len(context.layers)
                    or not set(context.layers) <= coverage.layers
                    or context.selected_fj is not None and context.selected_fj not in coverage.by_fj):
                raise ValueError("saved atlas context differs from the installed source inventory")
        view = chosen.model_dump(mode="json", exclude_none=True)
        return {"status": "ok", "view": view, "view_sha256": digest(canonical(view))}

    @staticmethod
    def frame(scene, index):
        if not 0 <= index < len(scene["frames"]) or scene["frames"][index]["state_index"] != index:
            raise ValueError("exact source state is unavailable")
        return scene["frames"][index]
