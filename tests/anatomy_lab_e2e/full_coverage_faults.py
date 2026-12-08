"""Reject malformed original-motion artifacts in disposable copies of the actual scene."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from anatomy_lab import REQUEST, Registry, canonical, digest
from moving_transport import WholeMotion


def main():
    p = Path(os.environ["HMM_LAB_WHOLE"])
    catalog = Path(os.environ["HMM_LAB_CATALOG"])
    parent = json.loads(p.read_bytes())
    run_root = Path(os.environ["HMM_LAB_WHOLE_RESULTS"])
    assets = {name: (p.parent / name).read_bytes() for name in parent["artifacts"]}
    assert all(digest(raw) == parent["artifacts"][name]["sha256"] for name, raw in assets.items())
    atlas = Registry(catalog, catalog.parent / "meshes")
    request = REQUEST.validate_python({"operation": "whole.open", "run_id": parent["run_id"]})
    # One case per isolated scene. The experiment and original atlas are read-only inputs.
    results = {}
    cases = [
        ("missing_decisions", "required anchor binding"),
        ("stale_registry", "artifact size or SHA"),
        ("invalid_rest", "greater than or equal"),
        ("wrong_model", "anchor identity"),
        ("wrong_source", "decision evidence"),
        ("corrupted_glb", "GLB"),
    ]
    if "anatomy-skinning.json" in assets:
        cases.extend([
            ("missing_skinning", "muscle layer and binding receipt"),
            ("wrong_skinning_clock", "saved source replay"),
            ("wrong_skinning_weights", "geometry or sparse weights"),
            ("wrong_skinning_joint", "native anchor"),
            ("wrong_skinning_sample", "point positions"),
            ("bad_skinning_vertex", "sample index"),
        ])
    for case, expected in cases:
        scene = json.loads(p.read_bytes())
        with TemporaryDirectory(prefix="hmm-anchor-fault-") as work:
            path = Path(work) / p.name
            packet = json.loads(assets["anatomy-anchors.json"])
            original = next(iter(packet["objects"].values()))
            for file, raw in assets.items():
                (path.parent / file).write_bytes(raw)

            def replace(name, data, update_pin=True):
                (path.parent / name).write_bytes(data)
                if update_pin:
                    scene["artifacts"][name] = {"bytes": len(data), "sha256": digest(data)}

            if case == "missing_decisions":
                del scene["artifacts"]["anchor-decisions.json"]
            elif case == "stale_registry":
                replace("anatomy-anchors.json", b"{}", update_pin=False)
            elif case == "invalid_rest":
                original["anchor_geom_id"] = -1
            elif case == "wrong_model":
                packet["model_sha256"] = "0" * 64
            elif case == "wrong_source":
                original["source_sha256"] = "0" * 64
            elif case == "corrupted_glb":
                raw = assets["motion.glb"]
                replace("motion.glb", b"blah" + raw[4:])
            elif case == "missing_skinning":
                del scene["artifacts"]["anatomy-skinning.json"]
            elif "skinning" in case:
                skin = json.loads(assets["anatomy-skinning.json"])
                obj = next(iter(skin["objects"].values()))
                if case == "wrong_skinning_clock":
                    skin["state_sha256"][0] = "0" * 64
                elif case == "wrong_skinning_weights":
                    obj["weights_sha256"] = "0" * 64
                elif case == "wrong_skinning_joint":
                    obj["anchors"][0]["body"] = "wrong-skeleton-body"
                elif case == "wrong_skinning_sample":
                    obj["world_m"][55][0][0] += .01
                elif case == "bad_skinning_vertex":
                    obj["indices"][0] = 1_000_000
                replace("anatomy-skinning.json", canonical(skin))
            if case in {"invalid_rest", "wrong_model", "wrong_source"}:
                replace("anatomy-anchors.json", canonical(packet))
            path.write_bytes(canonical(scene))
            atlas.whole = WholeMotion(path, digest(path.read_bytes()), run_root, atlas.atlas_sha256, catalog=catalog)
            response = atlas.call(request)
            assert response["status"] == "integrity_error", (case, response["status"])
            error = response["error"]["message"]
            assert expected.casefold() in error.casefold(), (case, error)
            results[case] = response
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
