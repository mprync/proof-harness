"""Measure real dev builds of the same price rule and challenge each with a synthetic defect."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
from unittest.mock import patch

from agent.checkpoint import TIMED
from agent.manifest import require
from .checkpoints import session

PRICE = Path(__file__).resolve().parents[1] / "examples/price"
# The first file in each group implements the fee. These are the complete compiler inputs for this fixture.
SOURCES = {"net": ("native/Program.cs", "native/Shop.csproj"), "go": ("native/shop.go", "native/go.mod"),
           "java": ("native/Shop.java",), "rust": ("main.rs",)}
# What Proof Harness compiles into each application, so a receipt covers it.
TEMPLATES = dict(net=("hook.cs.in", "threads.cs.in", "points.cs.in"), go=("hook.go.in", "threads.go.in", "points.go.in"),
                 java=("hook.java.in", "threads.java.in", "points-9.java.in", "points-24.java.in"),
                 rust=("hook.rs.in", "threads.rs.in", "threads.c.in"))
TOOLS = ("dotnet", "go", "javac", "java", "rustc")
FIRST = dict(index=0, field="total", input=[0], expected=[7], actual=[8])


def examples():
    yield PRICE / "hooks.json"
    yield PRICE / "price.rf"
    for paths in SOURCES.values():
        for path in paths:
            yield PRICE / path


def toolchains():
    versions = {}
    for tool in TOOLS:
        cmd = [tool, "version" if tool == "go" else "--version"]
        output = subprocess.check_output(cmd, stderr=subprocess.STDOUT, timeout=20)
        versions[tool] = output.decode().splitlines()[0]
    return versions


def schedule(rounds):
    yield "initial", None, dict(op="prove")
    for _ in range(rounds):
        yield "warm", None, dict(op="prove", summary=True)
    yield "restart", None, dict(op="prove", summary=True)
    for _ in range(rounds):
        for lang, files in SOURCES.items():
            yield lang, lang, dict(op="prove", paths=[files[0]], summary=True)
    for lang, files in SOURCES.items():
        yield lang+"_changed", lang, dict(op="prove", paths=[files[0]])
        yield lang+"_replay", lang, dict(op="replay", id="price."+lang)
        yield lang+"_repaired", lang, dict(op="prove", paths=[files[0]])
    for _ in range(rounds):
        yield "rule_changed", None, dict(op="prove", paths=["price.rf"])
        yield "rule_repaired", None, dict(op="prove", paths=["price.rf"])
    yield "forced", None, dict(op="prove", fresh=True)


def measure(kit, folder, rounds):
    tools = toolchains()
    cli = shutil.copytree(kit, folder / "runtime") / "ph"
    root = folder / "project"
    (root / "native").mkdir(parents=True)
    for file in examples():
        shutil.copyfile(file, root / file.relative_to(PRICE))
    trials = []
    cargo = folder / "cargo"  # A receipt covers this machine's own Cargo settings, which a report cannot repeat.
    cargo.mkdir()
    for restart in (False, True):
        with patch.dict(os.environ, CARGO_HOME=str(cargo)), session(cli, root, "hooks.json") as trial:
            for phase, lang, request in schedule(rounds):
                if (phase in ("initial", "warm")) == restart:
                    continue
                if phase.endswith(("_changed", "_repaired")):
                    name = SOURCES[lang][0] if lang else "price.rf"
                    path, original = root / name, (PRICE / name).read_bytes()
                    require(original.count(b"7") == 1, "expected a single fee literal")
                    before = path.stat()
                    path.write_bytes(original.replace(b"7", b"8") if phase.endswith("_changed") else original)
                    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                    after = path.stat()
                    require((before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns),
                            "hook edit did not retain size and timestamp")
                trials.append(trial("hook_"+phase, request))
    require(tools == toolchains(), "compiler version changed during benchmark")
    ledger, = (root / ".proof-harness").glob("*.sqlite3")
    return dict(trials=trials, tools=tools, bytes=ledger.stat().st_size)


def trace(fee):
    return sha256(b"".join(struct.pack("<Qq", i, i+fee) for i in range(1001))).hexdigest()


def receipt(runtime, workers, selected, contract, inputs, observations):
    prefix = b"proof-harness/exhaustive/v2\0" + sha256((PRICE / "hooks.json").read_bytes()).digest()
    state = sha256(prefix + bytes.fromhex(runtime["engine/proof-harness"]) +
                   (b"full" if len(selected) == 4 else b"partial"))
    sources = {str(Path(name)): sha256((PRICE / name).read_bytes()).digest()
               for lang in selected for name in SOURCES[lang]}
    for name in ("hooks.py", "hook_sources.py", *(name for k in selected for name in TEMPLATES[k])):
        sources[str(Path("../runtime/agent") / name)] = bytes.fromhex(runtime["agent/"+name])
    state.update(len(sources).to_bytes(8, "little"))
    for name in sorted(sources):
        state.update(name.encode() + b"\0" + sources[name])
    for lang in selected:
        state.update((f"price.{lang}\0" + contract + workers[lang] + inputs + observations).encode())
    return state.hexdigest()


def audit(project, rounds, runtime):
    require(set(project) == {"trials", "tools", "bytes"} and type(project["bytes"]) is int and project["bytes"] > 0
            and set(project["tools"]) == set(TOOLS) and all(isinstance(v, str) and v for v in project["tools"].values()),
            "invalid hook inventory")
    trials = project["trials"]
    first = trials[0]["reply"]["reports"]
    workers = {k: first["price."+k]["worker"] for k in SOURCES}
    require(len(set(workers.values())) == 4 and all(re.fullmatch("[a-f0-9]{64}", v) for v in workers.values()),
            "expected four distinct hook workers")
    inputs, right, wrong = map(trace, (0, 7, 8))
    rule = (PRICE / "price.rf").read_bytes()
    contract = sha256(rule).hexdigest()
    changed_contract = sha256(rule.replace(b"+ 7", b"+ 8")).hexdigest()
    receipts = {k: receipt(runtime, workers, [k] if k else SOURCES, contract, inputs, right)
                for k in [None, *SOURCES]}
    for (phase, lang, request), record in zip(schedule(rounds), trials, strict=True):
        require(type(record["ns"]) is int and record["ns"] > 0, "invalid hook timing")
        if request["op"] == "replay":
            reply = dict(status="fail", id="price."+lang, final=False, **FIRST)
        else:
            failed = phase.endswith("_changed")
            rule_changed = phase == "rule_changed"
            app_changed = failed and not rule_changed
            live = "summary" not in request
            reason = "changed" if failed else "forced" if phase == "forced" else "new" if live else "unchanged"
            selected = [lang] if lang else SOURCES
            n = len(selected)
            ran = n if live else 0
            cp = dict(executed=ran, reused=n-ran, executed_rows=ran*1001, executed_checks=ran*1001,
                      reasons={reason: n})
            reply = dict(status="fail" if failed else "partial" if lang else "pass",
                         full=not lang, fallback=False, final=True, coverage="exhaustive", fresh=live,
                         flows=n, rows=1001*n, checks=1001*n, checkpoint=cp, reports={})
            if not failed:
                reply.update(proof_sha256=receipts[lang], pairs={"sampled": n}, kept={"unknown": n})
                if notes := {"price."+k: [TIMED] for k in selected if k != "rust"}:
                    reply["notes"] = notes  # See docs/proofs.md: these languages ask for the time of day themselves.
            if live:
                for k in selected:
                    key = "price."+k
                    row = record["reply"]["reports"][key]
                    pid, worker = row["pid"], row["worker"]
                    require(type(pid) is int and 0 < pid < 2**32 and re.fullmatch("[a-f0-9]{64}", worker)
                            and (worker not in workers.values() if app_changed else worker == workers[k]),
                            f"wrong process or build at {phase}")
                    first = dict(FIRST, expected=[8], actual=[7]) if rule_changed else FIRST
                    reply["reports"][key] = dict(
                        status="fail" if failed else "pass", flow="price", final=True, pid=pid, worker=worker,
                        executed=1001, checks=1001, failed=1001 if failed else 0, first=first if failed else None,
                        contract=changed_contract if rule_changed else contract, inputs=inputs,
                        observations=wrong if app_changed else right, checkpoint=reason,
                        request=dict(count=1001, seed=0, offset=0, batch=512, input=None, exhaustive=True))
                    if not failed:
                        reply["reports"][key].update(repeated=64 + 1001//64, pairs="sampled")
        expected = dict(phase="hook_"+phase, ns=record["ns"], request=request, reply=reply)
        require(json.dumps(record, sort_keys=True) == json.dumps(expected, sort_keys=True),
                f"wrong hook trace, scope or receipt at {phase}")
