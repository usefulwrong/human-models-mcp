"""Check additive anatomy, pinned offline attachments and real MCP/HTTP parity."""

import argparse
import asyncio
import os
from pathlib import Path
import sys
from urllib.request import urlopen

from mcp import Client, StdioServerParameters

from moving.glb import unpack
from transports import canonical, exchange
from visceral import read, sha, write


GROUPS = {"FMA7088": ["FJ2421", "FJ2433", "FJ2439"], "FMA7309": ["FJ2453", "FJ2454", "FJ2458"],
          "FMA7310": ["FJ2443", "FJ2444", "FJ2447"]}


def attach(args):
    before, after = (read(folder / "motion.json") for folder in (args.previous, args.current))
    old_sha, new_sha = (sha((folder / "motion.json").read_bytes()) for folder in (args.previous, args.current))
    assert after["regional_batch_parent_sha256"] == old_sha
    assert before == {**{k: v for k, v in after.items() if k != "regional_batch_parent_sha256"},
                      "artifacts": before["artifacts"]}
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
    for name in before["artifacts"].keys() - {"motion.glb", "coverage.json"}:
        assert after["artifacts"][name] == before["artifacts"][name]
        assert (args.current / name).read_bytes() == (args.previous / name).read_bytes()
    assert sha(args.crosswalk.read_bytes()) == args.crosswalk_sha
    assert sha(args.ledger.read_bytes()) == args.ledger_sha
    ledger, crosswalk = read(args.ledger), read(args.crosswalk)
    assert ledger["native_muscle_crosswalk_sha256"] == args.crosswalk_sha
    assert crosswalk["motion_sha256"] == ledger["motion_sha256"] == old_sha
    assert crosswalk["anatomy_revision"] == ledger["catalog_sha256"] == after["catalog_sha256"]
    assert crosswalk["trajectory_sha256"] == ledger["trajectory_sha256"] == after["trajectory_sha256"]
    assert crosswalk["source_model_sha256"] == ledger["model_sha256"] == after["model"]["asset_sha256"]
    assert crosswalk["source_result_sha256"] == after["source_manifest_sha256"] and len(crosswalk["rows"]) == 700
    binding = read(args.current / "anatomy-batch.json")
    parts = {row["fj_id"]: row for group in binding["groups"] for row in group["organs"]}
    for row in ledger["rows"]:
        if part := parts.get(row["fj_id"]):
            assert row["source_sha256"] == part["source_sha256"] and row["motion_display"] == "NOT_ANIMATED"
            row.update(binding_node=part["node"], geometric_screen="GEOMETRIC_SCREEN_PASS", reason_codes=[],
                       motion_binding="EXPERIMENTAL_UNVERIFIED", motion_display=part["display_status"],
                       regional_binding_sha256=after["artifacts"]["anatomy-batch.json"]["sha256"])
    args.output.mkdir()
    crosswalk["motion_sha256"] = new_sha
    write(args.output / "crosswalk.json", crosswalk)
    ledger.update(motion_sha256=new_sha, native_muscle_crosswalk_sha256=sha(
        (args.output / "crosswalk.json").read_bytes()))
    write(args.output / "readiness.json", ledger)
    write(args.output / "ADDITIVE_REPLAY_IDENTITY.json", {
        "v2_motion_sha256": old_sha, "v3_motion_sha256": new_sha, "unchanged_glb_prefix_bytes": len(old_bin),
        "unchanged_glb_prefix_sha256": sha(old_bin), "prior_nodes": len(old["nodes"]),
        "prior_channels": len(old["animations"][0]["channels"]), "native_muscle_rows": len(crosswalk["rows"]),
        "trajectory_sha256": after["trajectory_sha256"], "source_manifest_sha256": after["source_manifest_sha256"],
        "native_muscle_rows_sha256": sha(canonical(crosswalk["rows"])),
        "frames": after["frames"], "acceptance": after["acceptance"]})


async def mcp(args):
    results = {}
    server = StdioServerParameters(command=sys.executable, args=["-m", "lab_mcp"], env=dict(os.environ))
    settings = {"batch": (19, 3), "v2": (11, 1), "v1": (10, 0)}
    count, count_organs = settings[args.variant]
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

        found, = (await query("whole.discover"))["runs"]
        run = found["run_id"]
        opened = await query("whole.open", run_id=run)
        scene = opened["motion"]
        assert len(found["moving_source_fj"]) == count and len(set(found["moving_source_fj"])) == count
        assert len(opened["organ_binding"]["organs"]) == 10 and len(scene["frames"]) == 111
        assert not scene["layers"]["SKIN"]["available"]
        assert all(scene["acceptance"][key] == "FAIL" for key in (
            "four_supports", "full_pushup", "numerical_bounds", "stationary_supports"))
        assert scene["acceptance"]["external_control"] == "USED"
        assert scene["acceptance"]["muscle_driven"] == "NOT_ACHIEVED"
        assert scene["acceptance"]["human_experimental_validation"] == "NOT_VALIDATED"
        assert await query("whole.binding", "cranial-v1", run_id=run, anatomy_id="FJ1759", state_index=55)
        if args.variant == "batch":
            assert found["assessed_source_fj"] == 3210
            assert opened["batch_bindings"]["format"] == "hmm.anatomy.binding/3"
            assert len(opened["batch_bindings"]["groups"]) == count_organs
            assert len(opened["batch_bindings"]["tracks"]) == 2
            for fma, fjs in GROUPS.items():
                for index in (0, 27, 55, 83, 110):
                    row = await query("whole.binding", f"{fma}/{index}", run_id=run, anatomy_id=fma, state_index=index)
                    assert row["coverage"] == "PARTIAL" and row["human_validation"] == "NOT_VALIDATED"
                    assert row["accepted_fj"] == fjs == [part["fj_id"] for part in row["organs"]]
                    assert row["frame"]["state_sha256"] == scene["frames"][index]["state_sha256"]
                    assert row["frame"]["frame_time"] == scene["frames"][index]["frame_time"]
                    assert row["display_status"] == "RIGID_FOLLOW_ILLUSTRATIVE"
                    assert len(row["parts"]) == row["recorded_fj_count"]
                    results[f"{fma}/{index}"]["source_m_to_world_m"] = row["frame"]["source_m_to_world_m"]
                for fj in fjs:
                    part = await query("whole.binding", fj, run_id=run, anatomy_id=fj, state_index=55)
                    assert part["accepted_fj"] == fjs and [o["fj_id"] for o in part["organs"]] == [fj]
            for fj, expected in (("FJ2438", "CONFLICT"), ("FJ2655", "NOT_ANIMATED"),
                                 ("FJ3164", "NOT_ANIMATED"), ("FJ3162", "NOT_ANIMATED")):
                answer = await query("whole.binding", fj, run_id=run, anatomy_id=fj, state_index=55)
                assert answer["display_status"] == expected and "source_m_to_world_m" not in answer.get("frame", {})
            static = await query("scene.create", "all-static", static_view={})
            assert len(static["static_selection"]["visible_fj_ids"]) == 3210
            for fma, fj in (("FMA7088", "FJ2421"), ("FMA7309", "FJ2454"), ("FMA7310", "FJ2447")):
                identified = await query("anatomy.identify", fj + "-source", mesh=fj,
                                         representation={"dataset": "BodyParts3D", "mesh_version": "4.3",
                                                         "membership_version": "4.3"})
                assert identified["motion_readiness"]["motion_display"] == "RIGID_FOLLOW_ILLUSTRATIVE"
                assert fj in GROUPS[fma]
        else:
            assert "batch_bindings" not in opened
            row = await query("whole.binding", "old-heart", run_id=run, anatomy_id="FMA7088", state_index=55)
            assert row["display_status"] == ("RIGID_FOLLOW_ILLUSTRATIVE" if count_organs else "NOT_ANIMATED")
            if count_organs:
                assert [o["fj_id"] for o in row["organs"]] == ["FJ2439"]
        if args.view:
            view = read(args.view)
            assert (await query("whole.set_view", run_id=run, view=view))["view"] == view
            await query("whole.set_view", "mismatched-view", expected="integrity_error", run_id=run,
                        view={**view, "motion_sha256": "0" * 64})
            await query("whole.set_view", "invalid-skin-view", expected="integrity_error", run_id=run,
                        view={**view, "layers": ["SKIN"]})
        await query("whole.binding", "unavailable-state", expected="integrity_error", run_id=run,
                    anatomy_id="FMA7088", state_index=111)
        files = ["motion.glb", "coverage.json", "bindings.json"]
        if args.variant == "batch":
            files.extend(["anatomy-batch.json", "regional-census.json", "regional-transform-qa.json",
                          "regional-overlap.json", "regional-boundary-qa.json", "scene.blend"])
        if args.variant != "v1":
            files.extend(["anatomy-regions.json", "organ-coverage.json", "region-screen.json"])
        for name in files:
            artifact = await query("whole.artifact", name, run_id=run, artifact_id=name)
            with urlopen(args.origin + artifact["url"], timeout=30) as response:
                assert response.headers["X-HMM-SHA256"] == artifact["sha256"]
                raw = response.read(artifact["bytes"] + 1)
                assert len(raw) == artifact["bytes"] and sha(raw) == artifact["sha256"]
            results[name].update(bytes=artifact["bytes"], sha256=artifact["sha256"])
        contact = await query("whole.contact", run_id=run, part="hand_r", sample=55)
        assert contact["state_sha256"] == scene["frames"][55]["state_sha256"]
        assert contact["scientific_quantity"]["acceptance"] == scene["acceptance"]
        if "muscle_analytics" in opened:
            muscle = await query("muscle.search", run_id=run, limit=1)
            assert muscle["count"] == 700
            for start in range(0, 700, 8):
                ids = list(range(start, min(700, start + 8))) if args.variant == "batch" else [0]
                signal = await query("muscle.timeseries", f"muscles/{start}", run_id=run, actuator_ids=ids,
                                     metric="activation")
                assert len(signal["state_indices"]) == 111
                if args.variant != "batch":
                    break
    write(args.output, results)
    print(f"{args.variant}: {len(results)} matching MCP/HTTP queries")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    attach_parser = sub.add_parser("attach")
    for flag in ("previous", "current", "crosswalk", "ledger", "output"):
        attach_parser.add_argument(flag, type=Path)
    attach_parser.add_argument("--crosswalk-sha", required=True)
    attach_parser.add_argument("--ledger-sha", required=True)
    mcp_parser = sub.add_parser("mcp")
    mcp_parser.add_argument("origin")
    mcp_parser.add_argument("variant", choices=("batch", "v2", "v1"))
    mcp_parser.add_argument("output", type=Path)
    mcp_parser.add_argument("--view", type=Path)
    args = parser.parse_args()
    if args.operation == "attach":
        attach(args)
    else:
        asyncio.run(mcp(args))
