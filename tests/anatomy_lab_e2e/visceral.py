"""Verify additive publication, refresh two local pins, and exercise real MCP stdio."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import sys
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import urlopen

from mcp import Client, StdioServerParameters

from moving.glb import unpack
from transports import canonical, exchange


def read(path):
    return json.loads(path.read_bytes())


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def write(path, value):
    with path.open("xb") as stream:
        stream.write(canonical(value) + b"\n")


def attach(args):
    before, after = (read(folder / "motion.json") for folder in (args.previous, args.current))
    old_sha, new_sha = (sha((folder / "motion.json").read_bytes()) for folder in (args.previous, args.current))
    assert after["parent_motion_sha256"] == old_sha
    assert before == {k: v for k, v in {**after, "artifacts": before["artifacts"]}.items() if k != "parent_motion_sha256"}
    (old, old_bin), (new, new_bin) = (unpack((folder / "motion.glb").read_bytes())
                                      for folder in (args.previous, args.current))
    assert new_bin.startswith(old_bin)
    for key in ("nodes", "meshes", "materials", "accessors", "bufferViews"):
        assert new[key][:len(old[key])] == old[key], key
    for key in ("channels", "samplers"):
        rows = old["animations"][0][key]
        assert new["animations"][0][key][:len(rows)] == rows, key
    assert new["scenes"][0]["nodes"][:len(old["scenes"][0]["nodes"])] == old["scenes"][0]["nodes"]
    assert old["skins"] == new["skins"]
    assert (args.previous / "bindings.json").read_bytes() == (args.current / "bindings.json").read_bytes()
    binding = read(args.current / "anatomy-regions.json")
    region, = binding["regions"]
    organ, = region["organs"]
    assert (organ["fj_id"], organ["fma_id"], organ["bp_id"]) == ("FJ2439", "FMA9457", "BP21422")
    assert sha(args.crosswalk.read_bytes()) == args.crosswalk_sha
    assert sha(args.ledger.read_bytes()) == args.ledger_sha
    mapping, ledger = read(args.crosswalk), read(args.ledger)
    assert ledger["native_muscle_crosswalk_sha256"] == args.crosswalk_sha
    assert mapping["motion_sha256"] == ledger["motion_sha256"] == old_sha
    assert mapping["anatomy_revision"] == ledger["catalog_sha256"] == after["catalog_sha256"]
    assert mapping["trajectory_sha256"] == ledger["trajectory_sha256"] == after["trajectory_sha256"]
    assert mapping["source_model_sha256"] == ledger["model_sha256"] == after["model"]["asset_sha256"]
    assert mapping["source_result_sha256"] == after["source_manifest_sha256"]
    row, = (r for r in ledger["rows"] if r["fj_id"] == organ["fj_id"])
    assert row["motion_display"] == "NOT_ANIMATED" and row["source_sha256"] == organ["source_sha256"]
    row.update(binding_node=organ["node"], geometric_screen="GEOMETRIC_SCREEN_PASS", reason_codes=[],
               motion_binding="EXPERIMENTAL_UNVERIFIED", motion_display=organ["display_status"],
               regional_binding_sha256=after["artifacts"]["anatomy-regions.json"]["sha256"])
    args.output.mkdir()
    mapping["motion_sha256"] = new_sha
    write(args.output / "crosswalk.json", mapping)
    ledger.update(motion_sha256=new_sha, native_muscle_crosswalk_sha256=sha(
        (args.output / "crosswalk.json").read_bytes()))
    write(args.output / "readiness.json", ledger)
    write(args.output / "addon-identity.json", {"source_motion_sha256": old_sha, "motion_sha256": new_sha,
          "legacy_glb_binary_prefix_bytes": len(old_bin), "unchanged_source_frames": before["frames"],
          "acceptance": before["acceptance"], "native_muscle_rows": len(mapping["rows"]),
          "crosswalk_sha256": sha((args.output / "crosswalk.json").read_bytes()),
          "readiness_sha256": sha((args.output / "readiness.json").read_bytes())})


def faults(args):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/anatomy_lab"))
    from moving_transport import WholeMotion

    motion = read(args.clip / "motion.json")
    legacy = read(args.clip / "bindings.json")
    cases = {
        "wrong_model": "differs from MotionScene",
        "wrong_parent": "differs from MotionScene",
        "wrong_compiled_body": "compiled body, geometry or neutral frame differs",
        "mirror": "improper rigid matrices",
        "duplicate": "conflicts with legacy bindings",
        "wrong_state": "state fingerprints differ",
        "stale_coverage": "artifact size or SHA-256 differs",
        "contradictory_proper_matrix": "contradicts the exact saved body pose",
    }
    results = {}
    for name, expected in cases.items():
        with TemporaryDirectory(prefix="binding-fault-") as temporary:
            path = Path(temporary)
            scene = {**motion, "artifacts": dict(motion["artifacts"])}
            for asset in scene["artifacts"]:
                shutil.copyfile(args.clip / asset, path / asset)
            packet = read(path / "anatomy-regions.json")
            screen = read(path / "region-screen.json")
            region = packet["regions"][0]
            frame = region["frames"][0]

            def replace(asset, payload):
                (path / asset).write_bytes(payload)
                scene["artifacts"][asset] = {"sha256": sha(payload), "bytes": len(payload)}
                return sha(payload)

            if name == "wrong_model":
                packet["model_sha256"] = "0" * 64
            elif name == "wrong_parent":
                packet["source_motion_sha256"] = "0" * 64
            elif name == "wrong_compiled_body":
                region["anchor_body_id"] += 1
            elif name == "mirror":
                for row in frame["source_m_to_world_m"][:3]:
                    row[0] *= -1
            elif name == "duplicate":
                region["organs"][0]["fj_id"] = legacy["organs"][0]["fj_id"]
            elif name == "wrong_state":
                frame["state_sha256"] = "0" * 64
            elif name == "stale_coverage":
                with (path / "organ-coverage.json").open("ab") as stream:
                    stream.write(b" ")
            elif name == "contradictory_proper_matrix":
                frame["source_m_to_world_m"][0][3] += .01
                glb = bytearray((path / "motion.glb").read_bytes())
                doc, _ = unpack(glb)
                anim = doc["animations"][0]
                channel, = (c for c in anim["channels"] if c["target"] == {
                    "node": region["organs"][0]["node"], "path": "translation"})
                accessor = doc["accessors"][anim["samplers"][channel["sampler"]]["output"]]
                view = doc["bufferViews"][accessor["bufferView"]]
                offset = 28 + struct.unpack_from("<I", glb, 12)[0] + view["byteOffset"]
                struct.pack_into("<f", glb, offset, frame["source_m_to_world_m"][0][3])
                replace("motion.glb", glb)
            screen["accepted"]["FMA7088"]["frames_sha256"] = sha(canonical(region["frames"]))
            packet["geometry_screen_sha256"] = replace("region-screen.json", canonical(screen))
            replace("anatomy-regions.json", canonical(packet))
            write(path / "motion.json", scene)
            installed = WholeMotion(path / "motion.json", sha((path / "motion.json").read_bytes()), args.run_root,
                                    motion["catalog_sha256"], catalog=args.atlas / "catalog.json")
            try:
                verified = installed.verified()
                installed.regional_registry(verified, installed.binding_registry(verified))
            except ValueError as error:
                assert expected in str(error), (name, str(error))
                results[name] = str(error)
            else:
                raise AssertionError(f"invalid regional receipt accepted: {name}")
    write(args.output, results)
    print(f"{len(results)} contradictory or stale installations rejected")


async def mcp(args):
    results = {}
    server = StdioServerParameters(command=sys.executable, args=["-m", "lab_mcp"], env=dict(os.environ))
    async with Client(server, read_timeout_seconds=80) as client:
        async def query(op, label=None, expected="ok", **fields):
            request = {"operation": op, **fields}
            reply = await client.call_tool("anatomy_lab", {"request": request})
            assert not reply.is_error, reply.content
            status, http = exchange(args.origin, request)
            assert status == 200 and canonical(http) == canonical(reply.structured_content), (request, http, reply)
            assert http["status"] == expected, (request, http)
            results[label or op] = {"request": request, "status": expected, "response_sha256": sha(canonical(http))}
            return http

        found = (await query("whole.discover"))["runs"][0]
        run = found["run_id"]
        opened = await query("whole.open", run_id=run)
        scene, binding = opened["motion"], opened["regional_bindings"]
        assert len(found["moving_source_fj"]) == 11 and found["assessed_source_fj"] == 3210
        assert len(opened["organ_binding"]["organs"]) == 10 and len(scene["frames"]) == 111
        assert len(binding["regions"]) == 1 and opened["muscle_analytics"] is not None
        assert scene["acceptance"]["four_supports"] == scene["acceptance"]["full_pushup"] == "FAIL"
        for state in (0, 27, 55, 83, 110):
            by_id = [await query("whole.binding", f"{anatomy_id}/{state}", run_id=run,
                                 anatomy_id=anatomy_id, state_index=state)
                     for anatomy_id in ("FMA7088", "FMA9457", "FJ2439")]
            assert by_id[0] == by_id[1] == by_id[2]
            reply = by_id[0]
            assert reply["coverage"] == "PARTIAL" and reply["human_validation"] == "NOT_VALIDATED"
            assert reply["frame"]["state_sha256"] == scene["frames"][state]["state_sha256"]
            assert [row["bp_id"] for row in reply["organs"]] == ["BP21422"]
            results[f"matrix/{state}"] = reply["frame"]
        for fj in ("FJ2438", "FJ3164", "FJ3162", "FMA7309", "FMA7310"):
            reply = await query("whole.binding", f"not_animated/{fj}", run_id=run, anatomy_id=fj, state_index=55)
            assert reply["display_status"] == "NOT_ANIMATED"
        cranial = await query("whole.binding", "legacy-binding", run_id=run, anatomy_id="FJ1759", state_index=55)
        assert cranial["format"] == "hmm.anatomy.binding/1"
        atlas = await query("anatomy.identify", "atlas-source", mesh="FJ2439", representation={
            "dataset": "BodyParts3D", "mesh_version": "4.3", "membership_version": "4.3"})
        assert atlas["geometry"]["display_available"] and atlas["mesh"]["bp_id"] == "BP21422"
        assert atlas["motion_readiness"]["motion_display"] == "RIGID_FOLLOW_ILLUSTRATIVE"
        view = read(args.view)
        assert await query("whole.set_view", run_id=run, view=view)
        for name, bad in (("state", {"state_index": 111}), ("digest", {"motion_sha256": "0" * 64}),
                          ("contradictory_ids", {"selected_fma": "FMA50801"})):
            await query("whole.set_view", f"invalid-view/{name}", expected="integrity_error", run_id=run,
                        view={**view, **bad})
        await query("whole.open", "wrong-run", expected="unsupported", run_id="12345678-1234-1234-1234-123456789012")
        await query("whole.binding", "wrong-state", expected="integrity_error", run_id=run, anatomy_id="FJ2439", state_index=111)
        for name in ("motion.glb", "coverage.json", "scene.blend", "bindings.json", "anatomy-regions.json",
                     "organ-coverage.json", "region-screen.json"):
            artifact = await query("whole.artifact", name, run_id=run, artifact_id=name)
            with urlopen(args.origin + artifact["url"], timeout=30) as response:
                assert response.headers["X-HMM-SHA256"] == artifact["sha256"]
                raw = response.read(artifact["bytes"] + 1)
                assert len(raw) == artifact["bytes"] and sha(raw) == artifact["sha256"]
            results[name].update(bytes=artifact["bytes"], sha256=artifact["sha256"])
            if name == "anatomy-regions.json":
                installed_frame = json.loads(raw)["regions"][0]["frames"][55]
                assert installed_frame == results["matrix/55"]
        try:
            urlopen(args.origin + "/api/whole/motion.glb/" + "0" * 64, timeout=5)
        except HTTPError as exc:
            assert exc.code == 404
            results["wrong-http-digest"] = {"http": exc.code}
        else:
            raise AssertionError("incorrect artifact digest served")
        contact = await query("whole.contact", run_id=run, part="hand_r", sample=55)
        assert contact["state_sha256"] == scene["frames"][55]["state_sha256"]
        assert contact["scientific_quantity"]["acceptance"] == scene["acceptance"]
        muscle = await query("muscle.search", run_id=run, limit=1)
        assert muscle["count"] == 700
        signal = await query("muscle.timeseries", run_id=run, actuator_ids=[0], metric="activation")
        assert len(signal["state_indices"]) == 111
    write(args.output, results)
    print(f"{len(results)} verified MCP/HTTP entries")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    attach_parser = sub.add_parser("attach")
    for name in ("previous", "current", "crosswalk", "ledger", "output"):
        attach_parser.add_argument(name, type=Path)
    attach_parser.add_argument("--crosswalk-sha", required=True)
    attach_parser.add_argument("--ledger-sha", required=True)
    mcp_parser = sub.add_parser("mcp")
    mcp_parser.add_argument("origin")
    mcp_parser.add_argument("view", type=Path)
    mcp_parser.add_argument("output", type=Path)
    fault_parser = sub.add_parser("faults")
    for name in ("clip", "atlas", "run_root", "output"):
        fault_parser.add_argument(name, type=Path)
    args = parser.parse_args()
    if args.operation == "attach":
        attach(args)
    elif args.operation == "faults":
        faults(args)
    else:
        asyncio.run(mcp(args))
