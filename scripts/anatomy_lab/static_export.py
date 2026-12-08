"""Materialize a validated Anatomy Lab scene in the operator's local Blender store."""

from hashlib import file_digest
import json
from math import dist
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from anatomy_lab import canonical, digest, read_bounded, Scene
from human_models_mcp.results import error
from human_models_mcp.runtime.locking import file_lock
from human_models_mcp.runtime.paths import is_link


def file_sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def recipe(atlas, result):
    scene = Scene.model_validate(result["scene"])
    if scene.motion or not (scene.static_view or scene.composite):
        raise ValueError("Blender export requires a static atlas view or an FMA composite")
    data, metadata_sha, records = atlas.static_metadata
    source_sha, manifest_sha, pack_of, packs = atlas.display
    files = {}
    for fj, pack in pack_of.items():
        record = records[fj]
        part = data["parts"][fj]
        files[fj] = {key: part[key] for key in ("layer", "color", "triangles", "sha256")}
        files[fj].update(source_fma=record.get("obj_concept_id"), source_bp=record.get("obj_representation_id"),
                         patient_side=record.get("side", "unknown"), identity_status=record.get("identity_status"),
                         bbox=part["bbox"], pack=pack)
    coverage = result.get("static_selection")
    camera = scene.camera.model_dump(mode="json")
    selection = {}
    if scene.static_view:
        ids = coverage["visible_fj_ids"]
        interior = any(files[fj]["layer"] != "skin" for fj in ids)
        selection = {fj: scene.static_view.skin_opacity if interior and files[fj]["layer"] == "skin" else 1
                     for fj in ids}
        coverage = {key: value for key, value in coverage.items() if key != "visible_fj_ids"}
    else:
        members, _, coverage = atlas.composite(scene.selection[0], scene.composite.representation)
        ids = [member["fj_id"] for member in members if member["renderable"]]
        view = scene.composite_view
        hidden = set(view.hidden_layers or [])
        selection = {fj: 1 for fj in ids if files[fj]["layer"] not in hidden}
        if not view.isolated:
            selection.update({fj: view.context_opacity or 0.20 for fj in view.context_fj_ids
                              if files[fj]["layer"] not in hidden})
        coverage = {key: coverage[key] for key in ("coverage", "counts", "warnings", "source_membership_counts")}
        coverage["unavailable_fj_ids"] = [member["fj_id"] for member in members if not member["renderable"]]
        if scene.camera.frame != "packed_atlas_m":
            bounds = [files[fj]["bbox"] for fj in ids]
            lo, hi = [min(b[i] for b in bounds) for i in range(3)], [max(b[i] for b in bounds) for i in range(3, 6)]
            center = [(a + b) / 2 for a, b in zip(lo, hi, strict=True)]
            scale = max(.02, .56 * dist(lo, hi) / .33) / dist((.24, .12, 1), (0, 0, 0))
            camera = {"frame": "packed_atlas_m", "view_asset_sha256": source_sha, "up": [0, 1, 0],
                      "position": [x + scale * d for x, d in zip(center, (.24, .12, 1), strict=True)],
                      "target": center, "fov_axis": "vertical", "fov_degrees": 40}
    if camera["up"] != [0, 1, 0] or camera["fov_axis"] != "vertical" or not 5 <= camera["fov_degrees"] <= 100:
        raise ValueError("Blender export requires the vertical packed atlas camera used by Explorer")
    return {"schema_version": "hmm.anatomy.blender-recipe/1", "scene_sha256": result["scene_sha256"],
            "atlas_sha256": atlas.atlas_sha256, "asset_manifest_sha256": manifest_sha,
            "display_metadata_sha256": metadata_sha, "source_mesh_inventory_sha256": source_sha,
            "source_revision": data["source_pin"], "source_version": "4.3", "frame": data.get("frame"),
            "parts": files, "uncatalogued_display": sorted(records.keys() - files.keys()), "packs": packs,
            "visible": selection, "camera": camera, "selection": scene.selection, "coverage": coverage,
            "inspected_fj": scene.composite_view.inspected_fj if scene.composite else None,
            "scientific_status": "STATIC_REFERENCE", "human_experimental_validation": "NOT_VALIDATED"}


def export_blender(atlas, result, executable, root):
    plan = recipe(atlas, result)
    if not executable.is_absolute() or not executable.is_file() or not root.is_absolute() or is_link(root):
        return error("not_installed", "local Blender export configuration is unavailable")
    if any(root.resolve().is_relative_to(path.resolve()) for path in (atlas.pack_dir.parents[2], atlas.mesh_dir)):
        return error("invalid_input", "Blender export directory must be outside the served site and source meshes")
    root.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).with_name("static_blender.py").resolve()
    build_inputs = {"recipe": plan, "builder_sha256": file_sha(script)}
    target = root / digest(canonical(build_inputs))
    with file_lock(root / ".blender.lock", blocking=False) as locked:
        if not locked:
            return error("busy", "local Blender export is already running")
        # Reverify source bytes even when the corresponding Blender result is cached.
        for fj in plan["parts"]:
            atlas.mesh(fj)
        if is_link(target):
            raise ValueError("invalid Blender export location")
        if target.exists():
            for name, pin in plan["packs"].items():
                atlas.pack_bytes(name, pin["sha256"])
        else:
            try:
                with TemporaryDirectory(prefix=".atlas-", dir=root) as work:
                    stage = Path(work) / "export"
                    stage.mkdir()
                    (stage / "recipe.json").write_bytes(canonical(plan))
                    with (stage / "build.log").open("wb") as log:
                        subprocess.run([str(executable), "--factory-startup", "-b", "--disable-autoexec", "-t", "6",
                                        "--python-exit-code", "1", "--python", str(script), "--",
                                        str(stage / "recipe.json"), str(atlas.pack_dir.resolve())],
                                       cwd=stage, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=420)
                    (stage / "build.log").unlink()
                    stage.rename(target)
            except (OSError, subprocess.SubprocessError):
                return error("render_failed", "local Blender export failed")
        receipt = json.loads(read_bounded(target / "receipt.json", 1024 * 1024))
        blend = target / "atlas.blend"
        if (is_link(blend) or blend.stat().st_size != receipt["bytes"] or file_sha(blend) != receipt["sha256"]
                or receipt["scene_sha256"] != result["scene_sha256"]
                or digest(read_bounded(target / "recipe.json", 64 * 1024 * 1024)) != digest(canonical(plan))):
            raise ValueError("cached Blender export differs from its scene or checksum")
        return {"status": "ok", "scene_sha256": result["scene_sha256"], "artifact": receipt,
                "relative_path": target.name + "/atlas.blend", "receipt_path": target.name + "/receipt.json"}
