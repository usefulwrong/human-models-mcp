"""Prepare an editable full-atlas and saved MotionScene Blender export."""

import argparse
import json
import os
from pathlib import Path

from anatomy_lab import REQUEST, canonical, digest, read_bounded
from lab_mcp import registry
from static_export import recipe


def full_recipe(atlas, ledger_path, ledger_sha):
    raw = read_bounded(ledger_path, 24 << 20)
    if digest(raw) != ledger_sha:
        raise ValueError("source coverage ledger SHA-256 differs")
    ledger = json.loads(raw)
    motion = atlas.whole.verified()
    result = atlas.call(REQUEST.validate_python({"operation": "scene.create", "static_view": {}}))
    if result["status"] != "ok" or result["static_selection"]["missing_count"]:
        raise ValueError("full Blender export requires the installed and complete static atlas")
    plan = recipe(atlas, result)
    rows = {row["fj_id"]: row for row in ledger["rows"]}
    if (ledger["catalog_sha256"] != plan["atlas_sha256"]
            or ledger["motion_sha256"] != atlas.whole.sha
            or ledger["source_mesh_inventory_sha256"] != plan["source_mesh_inventory_sha256"]
            or len(rows) != len(ledger["rows"]) or rows.keys() != plan["parts"].keys()):
        raise ValueError("coverage ledger differs from the installed atlas or motion")
    for fj, part in plan["parts"].items():
        row = rows[fj]
        if not row["renderable"] or part["sha256"] != row["source_sha256"] or part["layer"] != row["layer"]:
            raise ValueError(f"coverage geometry differs from the installed atlas: {fj}")
        atlas.mesh(fj)
        part.update({key: row[key] for key in ("region", "motion_mode", "motion_reason", "identity_status")})
    return {**plan, "schema_version": "hmm.anatomy.full-blender-recipe/1", "motion_sha256": atlas.whole.sha,
            "source_coverage_sha256": ledger_sha, "run_id": motion["run_id"],
            "trajectory_sha256": motion["trajectory_sha256"], "acceptance": motion["acceptance"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recipe", type=Path)
    args = parser.parse_args()
    atlas = registry()
    if atlas.whole is None:
        parser.error("install HMM_LAB_WHOLE before preparing a full export")
    plan = full_recipe(atlas, Path(os.environ["HMM_LAB_COVERAGE"]), os.environ["HMM_LAB_COVERAGE_SHA"])
    with args.recipe.open("xb") as stream:
        stream.write(canonical(plan))


if __name__ == "__main__":
    main()
