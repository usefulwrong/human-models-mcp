"""Read one typed Anatomy Lab request from stdin and write JSON to stdout."""

import sys

from pydantic import ValidationError

from anatomy_lab import REQUEST, canonical
from human_models_mcp.results import error
from lab_mcp import registry


if __name__ == "__main__":
    try:
        data = sys.stdin.buffer.read(65537)
        if len(data) > 65536:
            raise ValueError("request size exceeds lab limits")
        request = REQUEST.validate_json(data)
    except (ValidationError, ValueError):
        result = error("invalid_input", "invalid typed request")
    else:
        try:
            result = registry().call(request)
        except (KeyError, OSError, ValueError):
            result = error("not_installed", "local Anatomy Lab catalog or assets unavailable")
    sys.stdout.buffer.write(canonical(result) + b"\n")
