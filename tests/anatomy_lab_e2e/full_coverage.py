"""Exercise full coverage with an independent MCP stdio SDK and loopback HTTP client."""

import argparse
import asyncio
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mcp import Client, StdioServerParameters
import numpy as np

from human_models_mcp.scene_export import load_saved_run
from moving.glb import array, unpack
from transports import canonical, exchange


def digest(raw):
    return sha256(raw).hexdigest()


async def exercise(args):
    ledger = json.loads(args.ledger.read_bytes())
    clip = json.loads((args.clip / "motion.json").read_bytes())
    scene, blob = unpack((args.clip / "motion.glb").read_bytes())
    blender = json.loads((args.clip / "render/full-atlas-parity.json").read_bytes())
    assert blender["motion_sha256"] == ledger["motion_sha256"] and blender["tolerance_m"] == 1e-4
    atlas = Path(os.environ["HMM_LAB_CATALOG"]).parent
    static_data = json.loads((atlas / "site/full/site/packs/manifest.json").read_bytes())
    samples = {}
    static_points = []
    for probe in blender["static_probes"]:
        layer, fj = probe["layer"], probe["fj_id"]
        name = next(name for name, pack in static_data["packs"].items() if fj in pack["parts"])
        packed = (atlas / "site/full/site/packs" / name).read_bytes()
        assert digest(packed) == static_data["packs"][name]["sha256"]
        bench, raw = unpack(packed)
        node = next(node for node in bench["nodes"] if node["name"] == fj)
        points = array(bench, raw, bench["meshes"][node["mesh"]]["primitives"][0]["attributes"]["POSITION"])
        assert len(points) > 0 and np.isfinite(points).all()
        samples[layer] = {"fj_id": fj, "point_m": points[0].tolist(),
                          "pack_sha256": static_data["packs"][name]["sha256"]}
        # Upright reference offset and glTF Y-up conversion in the editable scene.
        source = points[probe["indices"]].astype(float)
        static_points.append(np.c_[source[:, 0] - .55, -source[:, 2], source[:, 1]])
    native = load_saved_run(Path(os.environ["HMM_LAB_WHOLE_RESULTS"]) / clip["run_id"])
    assert native[1].nu == 700
    assert [digest(state.tobytes()) for state in native[5]] == [f["state_sha256"] for f in clip["frames"]]
    assert list(native[6]) == [row["frame_time"] for row in clip["frames"]]
    result = {"run_id": clip["run_id"], "source_motion_sha256": ledger["motion_sha256"],
              "source_ledger_sha256": digest(args.ledger.read_bytes()), "queries": 0, "negative_cases": {},
              "static_mesh_samples": samples, "fjs_per_layer": {}, "first_motion_vertex_by_fj": {}}

    server = StdioServerParameters(command=sys.executable, args=["-m", "lab_mcp"], env=dict(os.environ))
    async with Client(server, read_timeout_seconds=120) as client:
        async def call(operation, expected="ok", http=True, **flags):
            request = {"operation": operation, **flags}
            reply = await client.call_tool("anatomy_lab", {"request": request})
            assert not reply.is_error, (operation, reply.content)
            answer = reply.structured_content
            assert answer["status"] == expected, (request, answer.get("error"))
            if http:
                status, web = exchange(args.origin, request)
                assert status == 200 and canonical(answer) == canonical(web), request
            result["queries"] += 1
            return answer

        run, = (await call("whole.discover"))["runs"]
        moving = {row["fj_id"]: row for row in ledger["rows"] if row["selected_in_animated_glb"]}
        assert set(run["moving_source_fj"]) == moving.keys()
        opened = await call("whole.open", run_id=clip["run_id"])
        assert opened["source_coverage"]["counts"] == ledger["counts"] and opened["motion"] == clip
        anchors = {fj for fj, row in moving.items() if row["binding"]["format"] == "hmm.anatomy.binding/4"}
        assert set(opened.get("anchor_bindings", {}).get("objects", {})) == anchors
        skinned = opened.get("skinning_bindings", {}).get("objects", {})
        assert opened["muscle_analytics"]
        expected_gate = {"pushup_flat_palm": "FAIL", "pushup_palms": "PASS"}[clip["scenario_id"]]
        assert all(clip["acceptance"][key] == expected_gate for key in (
            "full_pushup", "four_supports", "stationary_supports", "numerical_bounds"))
        assert clip["acceptance"]["external_control"] == "USED"
        assert clip["acceptance"]["muscle_driven"] == "NOT_ACHIEVED"
        assert clip["acceptance"]["human_experimental_validation"] == "NOT_VALIDATED"
        paged = []
        offset = 0
        while offset is not None:
            rows = await call("whole.coverage", run_id=clip["run_id"], offset=offset, limit=50)
            paged.extend(row["fj_id"] for row in rows["rows"])
            offset = rows["next_offset"]
        assert sorted(paged) == sorted(row["fj_id"] for row in ledger["rows"]) and len(paged) == 3210
        static = await call("scene.create", static_view={})
        assert sorted(static["static_selection"]["visible_fj_ids"]) == sorted(paged)
        for layer, sample in samples.items():
            found = await call("whole.coverage", run_id=clip["run_id"], limit=1, layer=layer)
            assert found["total"] == ledger["counts"]["by_layer"][layer]["source_fj"]
            result["fjs_per_layer"][layer] = found["total"]
            identified = await call("anatomy.identify", mesh=sample["fj_id"], representation={
                "dataset": "BodyParts3D", "mesh_version": "4.3", "membership_version": "4.3+4.3i"})
            assert identified["source_coverage"]["layer"] == layer and identified["geometry"]["display_available"]
        for fma, expected in ledger["composites"].items():
            entry = (await call("whole.coverage", run_id=clip["run_id"], query=fma))["concept"]
            assert entry["recorded_fj_count"] == len(expected["members"])
            assert sorted(entry["animated_fj"]) == expected["moving"]
        dynamic_probes = {}
        for probe in blender["probes"]:
            fj = probe["fj_id"]
            row = moving[fj]
            node = scene["nodes"][row["binding"]["node"]]
            assert node["name"] == fj and probe["node"] == row["binding"]["node"]
            primitive = scene["meshes"][node["mesh"]]["primitives"][0]
            points = array(scene, blob, primitive["attributes"]["POSITION"])[probe["indices"]]
            result["first_motion_vertex_by_fj"][fj] = {"source_m": points[0].tolist(), "frames": []}
            dynamic_probes[fj] = points
        assert dynamic_probes.keys() == moving.keys()
        dynamic_error = static_error = 0.0

        for index, saved in enumerate(clip["frames"]):
            frame = await call("whole.frame", run_id=clip["run_id"], state_index=index)
            assert frame["frame"] == saved and frame["acceptance"] == clip["acceptance"]
            reopened = blender["frames"][index]
            assert (reopened["state_index"], reopened["state_sha256"]) == (index, saved["state_sha256"])
            static_error = max(static_error, float(np.linalg.norm(static_points - np.asarray(
                reopened["static"]), axis=-1).max()))
            for sample in samples.values():
                row = await call("whole.binding", run_id=clip["run_id"], anatomy_id=sample["fj_id"],
                                 state_index=index, http=index in (0, 27, 55, 83, 110))
                assert row.get("static_reference") and not row.get("frame", {}).get("source_m_to_world_m")
            for probe_index, (fj, points) in enumerate(dynamic_probes.items()):
                row = await call("whole.binding", run_id=clip["run_id"], anatomy_id=fj, state_index=index,
                                 http=index in (0, 27, 55, 83, 110))
                phase = row.get("frame") or row["bindings"][0]["frame"]
                assert phase["state_sha256"] == saved["state_sha256"]
                if fj in skinned:
                    assert row["display_status"] == "SKINNING_PREVIEW"
                    assert row["scientific_quantities"]["status"] == "UNAVAILABLE"
                    position = row["moving_position"]
                    assert position["source_vertex_indices"] == skinned[fj]["indices"]
                    world = np.asarray(position["values_m"])
                else:
                    matrix = np.array(phase["source_m_to_world_m"])
                    r = matrix[:3, :3]
                    assert np.isfinite(matrix).all()
                    assert np.allclose(r.T @ r, np.eye(3), atol=1e-9, rtol=0)
                    assert abs(np.linalg.det(r) - 1) <= 1e-9
                    world = points @ matrix[:3, :3].T + matrix[:3, 3]
                output = result["first_motion_vertex_by_fj"][fj]
                output["frames"].append(world[0].tolist())
                dynamic_error = max(dynamic_error, float(np.linalg.norm(
                    world - reopened["dynamic"][probe_index], axis=-1).max()))
        assert max(dynamic_error, static_error) < blender["tolerance_m"]
        result["mcp_blender_parity"] = {"frames": len(clip["frames"]), "tolerance_m": blender["tolerance_m"],
                                         "moving_fj": len(dynamic_probes), "static_layers": len(static_points),
                                         "moving_max_m": dynamic_error, "static_max_m": static_error}
        result["frames"] = len(clip["frames"])
        result["activation_receipts"] = []
        for start in range(0, 700, 8):
            ids = list(range(start, min(700, start + 8)))
            signal = await call("muscle.timeseries", actuator_ids=ids, metric="activation", run_id=clip["run_id"],
                                http=start == 0)
            assert signal["state_indices"] == list(range(111)) and signal["scientific_quantity"]["acceptance"] == clip["acceptance"]
            result["activation_receipts"].append({"ids": ids, "sha256": digest(canonical(signal))})
        if "contact" in clip:
            contact = await call("whole.contact", run_id=clip["run_id"], part="hand_r", sample=55)
            assert contact["state_sha256"] == clip["frames"][55]["state_sha256"]
            assert contact["scientific_quantity"]["acceptance"] == clip["acceptance"]
        else:
            await call("whole.contact", expected="unsupported", run_id=clip["run_id"], part="hand_r", sample=55)
        negatives = [
            ("out_of_range", "whole.frame", {"state_index": 111}),
            ("stale_view", "whole.set_view", {"view": {
                "run_id": clip["run_id"], "motion_sha256": "0" * 64, "layers": ["SKELETON"], "state_index": 55,
                "camera": {"position": [1, 2, 1], "target": [0, 0, 1], "fov": 40}}}),
        ]
        if "contact" in clip:
            negatives.append(("contact_out_of_range", "whole.contact", {"sample": 111, "part": "hand_r"}))
        for tag, operation, fields in negatives:
            answer = await call(operation, expected="integrity_error", run_id=clip["run_id"], **fields)
            result["negative_cases"][tag] = answer["error"]
        conflict = next(row["fj_id"] for row in ledger["rows"] if row["identity_status"] == "DISPUTED")
        refused = await call("whole.binding", run_id=clip["run_id"], anatomy_id=conflict, state_index=55)
        assert refused["display_status"] == "CONFLICT" and not refused["frame"].get("source_m_to_world_m")
        result["negative_cases"]["source_dispute"] = conflict
        result["exports"] = {}
        for name in ("motion.glb", "scene.blend", "full-atlas.blend"):
            artifact = await call("whole.artifact", run_id=clip["run_id"], artifact_id=name)
            with urlopen(args.origin + artifact["url"], timeout=40) as response:
                assert int(response.headers["Content-Length"]) == artifact["bytes"]
                assert file_digest(response, "sha256").hexdigest() == artifact["sha256"]
            result["exports"][name] = {k: artifact[k] for k in ("bytes", "sha256")}
        for tag, path, payload, expected in (
            ("large_request", "/api/query", b" " * 65537, 400),
            ("excessive_page", "/api/query", canonical({"operation": "whole.coverage", "run_id": clip["run_id"],
                                                       "limit": 51}), 400),
            ("unknown_artifact", "/api/whole/unknown.bin/" + "0" * 64, None, 404),
            ("artifact_digest", "/api/whole/motion.glb/" + "0" * 64, None, 404),
            ("parent_path", "/api/whole/%2e%2e/motion.glb", None, 404),
        ):
            try:
                with urlopen(Request(args.origin + path, data=payload,
                                     headers={"Content-Type": "application/json"}), timeout=20) as response:
                    status = response.status
            except HTTPError as exc:
                status = exc.code
            assert status == expected, (tag, status)
            result["negative_cases"][tag] = status
    result["acceptance"] = clip["acceptance"]
    result["status"] = "PASS"
    args.output.write_bytes(canonical(result) + b"\n")
    print(f"{result['queries']} real stdio MCP replies across {result['frames']} saved states; 3210 static FJs")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin")
    for name in ("clip", "ledger", "output"):
        parser.add_argument(name, type=Path)
    asyncio.run(exercise(parser.parse_args()))
