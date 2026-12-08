"""Launch a prepared Anatomy Lab browser or MCP stdio session from one local receipt."""

import argparse
import json
import os
from pathlib import Path
import sys

MANDATORY = {
    "catalog": ("HMM_LAB_CATALOG", None),
    "motion": ("HMM_LAB_WHOLE", "HMM_LAB_WHOLE_SHA"),
    "coverage": ("HMM_LAB_COVERAGE", "HMM_LAB_COVERAGE_SHA"),
    "results": ("HMM_LAB_WHOLE_RESULTS", None),
    "site": ("HMM_LAB_SITE", None),
}
OPTIONAL = {"crosswalk": ("HMM_LAB_MUSCLE_CROSSWALK", "HMM_LAB_MUSCLE_CROSSWALK_SHA")}


def configure(path):
    import re

    with path.open("rb") as stream:
        raw = stream.read(16_385)
    if len(raw) > 16_384:
        raise ValueError("preview receipt exceeds size budget")
    config = json.loads(raw)
    if config.get("format") != "hmm.anatomy.preview/1" or not MANDATORY.keys() <= config.keys():
        raise ValueError("invalid preview receipt schema")
    values = {}
    for key, (name, hash_name) in (MANDATORY | OPTIONAL).items():
        item = config.get(key)
        if item is None and key in OPTIONAL:
            continue
        values[name] = str((path.parent / item["path"]).resolve(strict=True))
        if hash_name:
            if not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
                raise ValueError("preview receipt requires a pinned SHA-256: " + key)
            values[hash_name] = item["sha256"]
    if render := config.get("render_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", render):
            raise ValueError("preview receipt requires the pinned render SHA-256")
        values["HMM_LAB_WHOLE_RENDER_SHA"] = render
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("browser", "mcp"))
    parser.add_argument("receipt", type=Path)
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    try:
        settings = configure(args.receipt.resolve())
    except (KeyError, TypeError, ValueError, OSError) as err:
        parser.error(str(err))
    for name, sha in OPTIONAL.values():
        os.environ.pop(name, None)
        os.environ.pop(sha, None)
    for name in ("HMM_LAB_WHOLE_RENDER_SHA", "HMM_LAB_MOTION_READINESS", "HMM_LAB_MOTION_READINESS_SHA"):
        os.environ.pop(name, None)
    os.environ.update(settings)
    os.environ["HMM_LAB_DEFAULT_MOTION"] = "1"
    root = Path(__file__).resolve().parents[2]
    os.environ.setdefault("HUMAN_MODELS_HOME", str(root))
    sys.path[:0] = [str(Path(settings["HMM_LAB_SITE"]).parent), str(root / "src")]
    if args.mode == "browser":
        from lab_web import main as serve

        sys.argv[1:] = ["--port", str(args.port)]
        serve()
    else:
        import lab_mcp  # noqa: F401
        from human_models_mcp.__main__ import main as serve

        sys.argv[1:] = []
        serve()


if __name__ == "__main__":
    main()
