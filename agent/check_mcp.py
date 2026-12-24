"""Exercise the real stdio server with isolated arithmetic flows and optional dev builds."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from .test_folders import SITE, Http
from .test_project import ROOT, RULE, WORKER, flow


def server(manifest, *options, **env):
    runtime = Path(os.environ.get("PROOF_HARNESS_CLI", ROOT / "ph")).resolve().parent
    return StdioServerParameters(
        command=sys.executable, args=["-B", "-m", "agent.mcp_server", str(manifest), *options],
        cwd=str(runtime), env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **env},
    )


async def check(folder):
    worker = """import atexit, sys
from pathlib import Path
atexit.register(Path(sys.argv[2] + ".stopped").touch)
"""
    (folder / "worker.py").write_text(worker + WORKER)
    for key in ("A", "B"):
        (folder / f"{key}.src").touch()
        (folder / f"{key}.rf").write_text(RULE)
        (folder / f"{key}.mode").write_text("good")
    manifest = folder / "project.json"
    manifest.write_text(json.dumps({"version": 1, "global": [], "shared": {"checkpoint": True},
                                    "flows": [flow("A"), flow("B")]}))
    async with stdio_client(server(manifest)) as streams, ClientSession(*streams) as client:
        await client.initialize()
        tools = (await client.list_tools()).tools
        assert {t.name for t in tools} == {"discover_rules", "get_observation", "recheck", "check_all",
                                          "prove", "replay_failure", "challenge"}

        async def call(name, **args):
            reply = await client.call_tool(name, args)
            assert not reply.is_error and reply.structured_content is not None, reply
            return reply.structured_content

        assert [f["id"] for f in (await call("discover_rules", path="A.src"))["flows"]] == ["A"]
        assert "total" in (await call("discover_rules", id="A"))["flows"][0]["observations"]
        view = await call("get_observation", id="A", observation="total")
        assert [d["name"] for d in view["definitions"]] == ["subtotal", "sum"]
        for name, args in [
            ("discover_rules", {"id": "A", "path": "A.src"}),
            ("discover_rules", {"path": None}),
            ("get_observation", {"id": "A", "observation": "subtotal"}),
            ("recheck", {"paths": []}),
            ("recheck", {"paths": ["A.rf"], "exhaustive": 1}),
            ("check_all", {"worker": ["unexpected"]}),
            ("prove", {"paths": []}),
            ("prove", {"count": 1}),
            ("prove", {"paths": None}),
            ("prove", {"summary": "true"}),
            ("prove", {"fresh": 1}),
            ("prove", {"fresh": None}),
            ("check_all", {"summary": 1}),
        ]:
            assert (await client.call_tool(name, args)).is_error, name
        result = await call("check_all")
        assert result["final"] and result["status"] == "pass" and set(result["reports"]) == {"A", "B"}
        assert result["coverage"] == "sampled", "a sample must not look like a proof"
        one = await call("prove", paths=["A.src"])
        assert one["status"] == "partial" and not one["full"] and one["rows"] == 200
        all_rows = await call("prove", summary=True)
        assert all_rows["status"] == "pass" and all_rows["coverage"] == "exhaustive"
        assert all_rows["rows"] == 400 and all_rows["checks"] == 1200 and not all_rows["reports"]
        assert all_rows["checkpoint"]["reused"] == 1 and not all_rows["fresh"]
        assert (await call("prove", summary=True))["checkpoint"]["executed"] == 0
        assert (await call("prove", fresh=True, summary=True))["checkpoint"]["executed"] == 2
        source = folder / "A.src"
        source.unlink()
        missing = await client.call_tool("check_all", {})
        assert missing.is_error and source.name in missing.content[0].text, missing
        source.touch()
        summary = await call("check_all", summary=True)
        assert summary["final"] and summary["status"] == "pass" and not summary.get("reports"), summary

        assert (await client.call_tool("replay_failure", {"id": "A"})).is_error
        mode = folder / "A.mode"
        mode.write_text("wrong")
        assert (await call("check_all", summary=True))["status"] == "fail"
        for args in ({"id": "B"}, {"id": "A", "budget": True}, {"id": "A", "budget": "1"},
                     {"id": "A", "budget": 0}, {"id": "A", "record": "untrusted"}):
            assert (await client.call_tool("replay_failure", args)).is_error, args
        replay = await call("replay_failure", id="A")
        assert replay["status"] == "fail" and replay["field"] == "total" and replay["final"] is False
        reduced = await call("replay_failure", id="A", budget=64)
        assert reduced["initial"] == replay["input"] and reduced["shrunk"] == [0, 0, 0]
        assert reduced["actual"] == [0, 2, 0] and reduced["expected"] == [0, 1, 0]
        mode.write_text("good")

        stopped = folder / "A.stopped"
        stopped.unlink()
        edit = await call("recheck", paths=["A.src"], summary=False)
        assert edit["coverage"] == "sampled" and edit["status"] == "partial" and not edit["final"] and list(edit["reports"]) == ["A"]
        exact = await call("recheck", paths=["A.src"], exhaustive=True, summary=True)
        assert exact["rows"] == 200 and exact["coverage"] == "exhaustive" and not exact["final"]
        assert "proof_sha256" not in exact
        brief = await call("recheck", paths=["A.src"], summary=True)
        assert brief["status"] == "partial" and not brief["final"] and not brief.get("reports"), brief
        assert (await client.call_tool("replay_failure", {"id": "A"})).is_error
        assert not stopped.exists()
    assert stopped.exists(), "closing stdio left the resident worker running"


async def check_challenge(folder):
    (folder / "shop.py").write_text("def total(n):\n    if n > 2:\n        return n + 7\n    return n\n")
    (folder / "shop.rf").write_text("flow shop\nin n 0..5\nout total = if(n > 2, n + 7, n)\n")
    manifest = folder / "project.json"
    item = dict(id="SHOP", contract="shop.rf", dependencies=[], watch=["shop.py"], worker=["python3", "shop.py"],
                 call={"name": "total"}, count=6, seed=1)
    manifest.write_text(json.dumps({"version": 1, "global": [], "flows": [item]}))
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    async with stdio_client(server(manifest)) as streams, ClientSession(*streams) as client:
        await client.initialize()
        for args in ({"limit": 0}, {"limit": True}, {"jobs": "2"}, {"limit": None}, {"source": ["/etc/hosts"]}):
            assert (await client.call_tool("challenge", args)).is_error, args
        strong = (await client.call_tool("challenge", {"jobs": 2})).structured_content
        assert strong["status"] == "pass" and strong["caught"] and not strong["survivors"], strong
        few = (await client.call_tool("challenge", {"limit": 2})).structured_content
        assert few["planted"] == 2 and few["coverage"] == "sampled", few
        assert before == {p.name: p.read_bytes() for p in folder.iterdir()}, "the challenge changed the project"
        (folder / "shop.py").write_text("def total(n):\n    return n\n")
        assert (await client.call_tool("challenge", {})).is_error, "a failing project was challenged"


async def check_adopt(folder):
    """An agent moves one test with nothing but the tools, and its name holds the piece."""
    (folder / "shop.py").write_text("def fee(n):\n    if n > 2:\n        return n + 7\n    return n\n")
    (folder / "test_shop.py").write_text("import unittest\nimport shop\n\n\nclass Shop(unittest.TestCase):\n    def test_fee(self):\n"
                                         "        self.assertEqual([shop.fee(n) for n in (2, 3)], [2, 10])\n")
    tests = [sys.executable, "-B", "-m", "unittest", "test_shop"]
    async with stdio_client(server(folder, "--adopt", "--tests", *tests)) as streams, ClientSession(*streams) as client:
        ready = await client.initialize()
        assert "adopt_check" in ready.instructions, ready
        assert {t.name for t in (await client.list_tools()).tools} == {
            "adopt_plan", "adopt_next", "adopt_check", "adopt_recheck", "adopt_question", "adopt_leave", "adopt_tests", "adopt_status"}

        async def call(name, **args):
            reply = await client.call_tool(name, args)
            assert not reply.is_error and reply.structured_content is not None, reply
            return reply.structured_content

        assert (await call("adopt_plan", jobs=1))["pieces"] == 1
        piece = await call("adopt_next", agent="one")
        assert piece["piece"] == "shop.py:fee", piece
        (folder / "proofs").mkdir(exist_ok=True)
        rule = folder / "proofs/fee.rf"
        rule.write_text("# source: test test_shop.py::Shop::test_fee\nflow fee\nin n 3..5\nout fee = n + 7\n")
        given = dict(piece="shop.py:fee", rule="proofs/fee.rf", call="shop.py:fee", jobs=1)
        for name, args in [("adopt_plan", {"tests": ["true"]}), ("adopt_plan", {"jobs": "1"}), ("adopt_next", {"agent": None}),
                           ("adopt_next", {"agent": "two", "piece": "shop.py:fee"}), ("adopt_check", {**given, "agent": "two"}),
                           ("adopt_check", {**given, "agent": "one", "hook": "shop.py:fee"})]:
            assert (await client.call_tool(name, args)).is_error, (name, args)
        weak = await call("adopt_check", agent="one", **given)
        assert weak["why"] == "weaker" and weak["missed"], weak
        rule.write_text(rule.read_text().replace("3..5", "0..5").replace("n + 7", "if(n > 2, n + 7, n)"))
        done = await call("adopt_check", agent="one", **given)
        assert done["accepted"] and done["noticed"] >= done["by_tests"] > 0, done
        gone = await call("adopt_tests", jobs=1)
        assert gone["tests_that_can_go"] == ["test_shop.py::Shop::test_fee"], gone
        assert (await call("adopt_status"))["pieces"]["done"] == 1


async def check_folders(folder):
    """A client that cancels a proof and leaves must not leave the databases of the proof behind."""
    temporary, busy = folder / "t", folder / "busy"
    temporary.mkdir()
    (folder / "app.py").write_text(SITE)
    (folder / "held.rf").write_text(Http.RULE)
    (folder / "steps.json").write_text(json.dumps(Http.PLAN))
    manifest = folder / "project.json"
    manifest.write_text(json.dumps({"version": 1, "global": [], "flows": [dict(
        id="HELD", contract="held.rf", seed=1, count=2, dependencies=[], watch=["app.py"], scenario="steps.json",
        worker=[sys.executable, "app.py", "site", "{db}"])]}))

    def databases():
        return [path for path in temporary.rglob("*") if path.is_file() and path.suffix != ".lock" and path.name != "lock"]

    async with stdio_client(server(manifest, TMPDIR=str(temporary), HOLD=str(busy))) as streams, ClientSession(*streams) as client:
        await client.initialize()
        proof = asyncio.create_task(client.call_tool("prove", {}))
        for _ in range(600):
            if busy.exists() or proof.done():
                break
            await asyncio.sleep(0.05)
        assert busy.exists() and databases(), proof.done() and proof.result()
        proof.cancel()
        await asyncio.wait([proof])
    left = [path for home in temporary.glob("rf*") for path in home.iterdir()]
    assert not left and not databases(), f"a cancelled proof left {left or databases()}"


async def check_hooks(folder):
    root = shutil.copytree(ROOT / "examples/price", folder / "price",
                           ignore=shutil.ignore_patterns("target", "bin", "obj", ".proof-harness"))
    async with stdio_client(server(root / "hooks.json")) as streams, ClientSession(*streams) as client:
        await client.initialize()

        async def call(name, **args):
            reply = await client.call_tool(name, args)
            assert not reply.is_error and reply.structured_content is not None, reply
            return reply.structured_content

        info, = (await call("discover_rules", id="price.net"))["flows"]
        assert info["hook"] == "native/Shop.csproj:Total" and info["domain_rows"] == 1001
        assert (await client.call_tool("prove", {"hook": "another.csproj:Other"})).is_error
        assert not (root / ".proof-harness").exists()
        first = await call("prove", summary=True)
        assert first["status"] == "pass" and first["checkpoint"]["executed_rows"] == 4004, first
        assert (await call("prove", summary=True))["checkpoint"]["reused"] == 4
        path = "native/Program.cs"
        program = root / path
        initial = program.read_text()
        stamp = program.stat()
        program.write_text(initial.replace("Pricing(7)", "Pricing(8)"))
        os.utime(program, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        failure = await call("prove", paths=[path])
        assert failure["status"] == "fail" and list(failure["reports"]) == ["price.net"], failure
        replay = await call("replay_failure", id="price.net")
        assert replay["actual"] == [8] and replay["expected"] == [7] and replay["input"] == [0], replay
        program.write_text(initial)
        fixed = await call("prove", paths=[path])
        assert fixed["status"] == "partial" and fixed["checkpoint"]["executed_rows"] == 1001, fixed
        complete = await call("prove", summary=True, fresh=True)
        assert complete["proof_sha256"] == first["proof_sha256"] and complete["fresh"], complete
        print("MCP hook checks passed. 4,004 live cases, four reused proofs and one replayed .NET fault.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hooks", action="store_true")
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        asyncio.run(check(Path(directory)))
    with TemporaryDirectory() as directory:
        asyncio.run(check_challenge(Path(directory)))
    with TemporaryDirectory() as directory:
        asyncio.run(check_adopt(Path(directory).resolve()))
    with TemporaryDirectory() as directory:
        asyncio.run(check_folders(Path(directory).resolve()))
    if args.hooks:
        with TemporaryDirectory() as directory:
            asyncio.run(check_hooks(Path(directory)))
    print("MCP stdio checks passed")
