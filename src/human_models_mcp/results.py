"""Bounded artifact access through identifiers, never user-supplied paths."""

import base64
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID
from datetime import datetime, timezone

from .registry import home
from .runtime.locking import file_lock
from .runtime.paths import flat_name, is_link, replace

MAX_ARTIFACT_BYTES = 2 * 1024 * 1024


def error(code: str, message: str) -> dict:
    return {"status": code, "error": {"code": code, "message": message}}


def store() -> Path:
    root = home() / "results"
    if os.name == "nt" and is_link(root):
        raise ValueError("results directory is a link or reparse point")
    return root


def run_dir(run_id: str, *, root: Path | None = None) -> Path:
    if str(UUID(run_id)) != run_id:
        raise ValueError("run_id must be a canonical UUID")
    folder = store() if root is None else root
    path = folder / run_id
    if is_link(path) or path.resolve().parent != folder.resolve():
        raise ValueError("invalid run location")
    return path


def get_run(run_id: str, *, root: Path | None = None) -> dict:
    try:
        p = run_dir(run_id, root=root) / "manifest.json"
        if is_link(p) or p.stat().st_size > MAX_ARTIFACT_BYTES:
            return error("invalid_input", "invalid manifest")
        manifest = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            return error("invalid_input", "invalid manifest shape")
        if root is None and manifest.get("status") == "running":
            with file_lock(store() / ".executor.lock", blocking=False) as acquired:
                if acquired:
                    # The executor may have published the final record since our read.
                    manifest = interrupt_run(p, json.loads(p.read_text(encoding="utf-8")))
        return manifest
    except (OSError, ValueError):
        return error("invalid_input", "unknown or invalid run_id")


def interrupt_run(path: Path, manifest: dict) -> dict:
    """Called only while holding the executor lock; retain all partial files."""
    if not isinstance(manifest, dict):
        raise ValueError("invalid manifest shape")
    if manifest.get("status") != "running":
        return manifest
    manifest["status"] = "failed"
    manifest.setdefault("execution", {})["result_status"] = "failed"
    manifest.setdefault("scientific", {})["validation_level"] = "unvalidated"
    manifest["error"] = {"code": "interrupted", "message": "No executor owns this running record; execution was interrupted. Partial files are retained."}
    manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(manifest, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n")
    replace(temporary, path)
    return manifest


def get_artifact(run_id: str, artifact_id: str, *, root: Path | None = None) -> dict:
    manifest = get_run(run_id, root=root)
    artifacts = manifest.get("artifacts", {})
    if not flat_name(artifact_id) or artifact_id not in artifacts:
        return error("invalid_input", "artifact_id is not present in this run manifest")
    folder = run_dir(run_id, root=root)
    p = folder / artifact_id
    if is_link(p) or p.resolve().parent != folder.resolve():
        return error("invalid_input", "invalid artifact location")
    if not p.is_file():
        return error("integrity_error", "manifest-listed artifact is missing")
    if p.stat().st_size > MAX_ARTIFACT_BYTES:
        return error("resource_limit", "artifact exceeds 2 MiB")
    data = p.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != artifacts[artifact_id]["sha256"]:
        return error("integrity_error", "artifact hash differs from manifest")
    binary = artifacts[artifact_id]["mime_type"] not in ("application/json", "text/csv", "text/plain")
    return {"status": "ok", "artifact_id": artifact_id, "sha256": digest,
            "mime_type": artifacts[artifact_id]["mime_type"], "encoding": "base64" if binary else "utf-8",
            "data": base64.b64encode(data).decode() if binary else data.decode()}
