"""Compare fresh stock runs and measure checkpoint reuse in one packaged release."""
import argparse
from collections import defaultdict
from fnmatch import fnmatch
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import platform
import re
from runpy import run_path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns as clock

from agent import bundle
from agent.manifest import parse, require
from agent.project import worker_program
from . import checkpoints, hooks

ROOT = bundle.ROOT
STOCK = ROOT / "examples/stock"
LAUNCHER = run_path(str(ROOT / "ph"))
ENGINE = "engine/proof-harness"
# The compiled files of a release. Every other file is a copy of its source.
BUILT = {ENGINE, "engine/clock"}
# Pinned Cartesian input and observation traces, also checked by the independent loop.
TRACES = dict(rows=31209, checks=374508,
              inputs="b2422163e56b46bdc68ca9e2d90cb1842e9c95d1d0729327fc507b76bd0151ca",
              observations="c2cc5fb6d7311743e3ea3928e4bed574ddd8395dfae4745a7b2a674402e4a43a")


def digest(data):
    return sha256(data).hexdigest()


def sources(with_hooks=False):
    files = [Path(__file__), Path(checkpoints.__file__), Path(__file__).with_name("stock.py"),
             STOCK / "service.py", STOCK / "stock.rf", STOCK / "proof.json",
             Path(bundle.__file__), ROOT / "Cargo.toml", ROOT / "Cargo.lock",
             *ROOT.glob("engine/*/Cargo.toml"), *ROOT.glob("engine/*/src/**/*.rs")]
    if with_hooks:
        files.extend([Path(hooks.__file__), *hooks.examples()])
    return {str(p.relative_to(ROOT)): digest(p.read_bytes()) for p in files}


def host_info(root, pytest):
    exe = Path(sys.executable)
    for cwd in (ROOT, STOCK, root):
        require(exe.samefile(worker_program(cwd, "python3")), "use the same python3 for every runner")
    host = dict(system=platform.platform(), python=platform.python_version(), python_sha256=digest(exe.read_bytes()))
    if pytest:
        from importlib.metadata import version
        host["pytest"] = version("pytest")
    return host


def stored(files):
    """The bytecode in a release: one file for each module of Proof Harness's agent, all from one Python version."""
    names = {name for name in files if Path(name).parent.name == "__pycache__"}
    tags = {name.split(".")[1] for name in names if name.count(".") == 2}
    require(len(tags) == 1 and names == {f"{Path(name).parent}/__pycache__/{Path(name).stem}.{tag}.pyc" for tag in tags
                                         for name in LAUNCHER["RUNTIME"] if fnmatch(name, "agent/*.py")},
            "invalid release bytecode")
    return names


def runtime(kit):
    index = (kit / "bundle.json").read_bytes()
    require(index == LAUNCHER["bundle_index"](kit), "runtime inventory changed")
    files = parse(index)["files"]
    return dict(files=files, bytes=len(index) + sum((kit / name).stat().st_size for name in files),
                engine_bytes=sum((kit / name).stat().st_size for name in BUILT),
                bytecode_bytes=sum((kit / name).stat().st_size for name in stored(files)))


def verify_runtime(info):
    files = info["files"]
    built = BUILT | stored(files)
    require(set(info) == {"files", "bytes", "engine_bytes", "bytecode_bytes"}
            and all(type(info[k]) is int and info[k] > 0 for k in ("bytes", "engine_bytes", "bytecode_bytes"))
            and files.keys() - built == set(LAUNCHER["RUNTIME"]) - BUILT
            and all(re.fullmatch("[0-9a-f]{64}", files.get(name, "")) for name in built),
            "invalid release inventory")
    size = len((json.dumps({"files": files}, sort_keys=True, indent=2) + "\n").encode())
    for name in files.keys() - built:
        data = (ROOT / name).read_bytes()
        if name == "ph":
            data = data.replace(b"PACKAGED = False", b"PACKAGED = True")
        require(files[name] == digest(data), f"runtime file changed: {name}")
        size += len(data)
    require(info["bytes"] == size + info["engine_bytes"] + info["bytecode_bytes"], "incorrect release size")


def order(rounds, baseline):
    for i in range(rounds):
        yield from ((baseline, "proof-harness") if i % 2 else ("proof-harness", baseline))


def stock(cli, runner):
    if runner == "proof-harness":
        cmd = [cli, "project", STOCK / "proof.json"]
        data = b'{"op":"prove"}\n'
    else:
        cmd = [sys.executable, "-B", "-m", runner]
        cmd += ["-s", "-q", "-p", "no:cacheprovider", "benchmark/stock.py"] if runner == "pytest" else ["benchmark.stock"]
        data = b""
    start = clock()
    result = subprocess.run(cmd, cwd=ROOT, input=data, capture_output=True, timeout=60,
                            env=dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"))
    elapsed = clock() - start
    require(result.returncode == 0, (result.stdout + result.stderr).decode(errors="replace"))
    if runner != "proof-harness":
        line, = (s for s in result.stdout.splitlines() if s.startswith(b"{"))
        return dict(runner=runner, ns=elapsed, traces=parse(line))
    reply = parse(result.stdout)
    row = reply["reports"]["STOCK-01"]
    require(reply["status"] == "pass" and reply["full"] is True and reply["final"] is True
            and reply["coverage"] == "exhaustive" and row["final"] is True and row["failed"] == 0
            and row["request"]["exhaustive"] is True and row["executed"] == reply["rows"]
            and "checkpoint" not in reply and row["checks"] == reply["checks"], "incomplete live proof")
    traces = dict(rows=row["executed"], checks=row["checks"], inputs=row["inputs"], observations=row["observations"])
    return dict(runner=runner, ns=elapsed, traces=traces, worker=row["worker"], receipt=reply["proof_sha256"])


def summary(report):
    groups = defaultdict(list)
    for record in report["stock"]:
        groups[record["runner"]].append(record["ns"])
    for record in report["project"]["trials"] + report.get("hooks", {}).get("trials", []):
        groups[record["phase"]].append(record["ns"])
    return {key: dict(n=len(ns), median_ns=median(ns), p95_ns=sorted(ns)[math.ceil(.95*len(ns))-1])
            for key, ns in groups.items()}


def audit(report):
    fields = {"schema", "host", "runtime", "sources", "flows", "rounds", "baseline", "stock", "project", "summary"}
    if report["schema"] == "proof-harness-bench-hooks-1":
        fields.add("hooks")
    require(set(report) == fields and report["schema"] in ("proof-harness-bench-1", "proof-harness-bench-hooks-1"),
            "unknown benchmark")
    size, rounds = report["flows"], report["rounds"]
    require(type(size) is int and 2 <= size <= 100_000 and type(rounds) is int and 1 <= rounds <= 1000
            and report["baseline"] in ("unittest", "pytest"), "invalid workload")
    require(report["sources"] == sources("hooks" in report), "use the source revision that generated this report")
    host = report["host"]
    keys = {"system", "python", "python_sha256"}
    if report["baseline"] == "pytest":
        keys.add("pytest")
    require(set(host) == keys and all(isinstance(v, str) and v for v in host.values())
            and re.fullmatch("[0-9a-f]{64}", host["python_sha256"]), "invalid benchmark host")
    verify_runtime(report["runtime"])
    engine = report["runtime"]["files"][ENGINE]
    prefix = b"proof-harness/exhaustive/v2\0" + sha256((STOCK / "proof.json").read_bytes()).digest()
    prefix += bytes.fromhex(engine) + b"full" + bytes(8) + b"STOCK-01\0"
    worker = report["stock"][0]["worker"]
    require(re.fullmatch("[0-9a-f]{64}", worker), "missing stock worker")
    entry = digest((STOCK / "stock.rf").read_bytes()) + worker + TRACES["inputs"] + TRACES["observations"]
    receipt = digest(prefix + entry.encode())
    for runner, trial in zip(order(rounds, report["baseline"]), report["stock"], strict=True):
        require(type(trial["ns"]) is int and trial["ns"] > 0, "invalid timing")
        expected = dict(runner=runner, ns=trial["ns"], traces=TRACES)
        if runner == "proof-harness":
            expected.update(worker=worker, receipt=receipt)
        require(json.dumps(trial, sort_keys=True) == json.dumps(expected, sort_keys=True), "wrong stock evidence")
    checkpoints.audit(report["project"], size, rounds, engine)
    if "hooks" in report:
        hooks.audit(report["hooks"], rounds, report["runtime"]["files"])
    require(json.dumps(report["summary"], sort_keys=True) == json.dumps(summary(report), sort_keys=True),
            "summary changed")


def read_report(path, pin):
    raw = path.read_bytes()
    require(digest(raw) == pin, "report digest mismatch")
    return parse(raw)


def measure(args, root):
    kit = args.bundle.resolve() if args.bundle else root / "runtime"
    if not args.bundle:
        bundle.create(kit)
    cli = kit / "ph"
    info = runtime(kit)
    verify_runtime(info)
    host = host_info(root, args.pytest)
    baseline = "pytest" if args.pytest else "unittest"
    schema = "proof-harness-bench-hooks-1" if args.hooks else "proof-harness-bench-1"
    report = dict(schema=schema, host=host, runtime=info, sources=sources(args.hooks),
                  flows=args.flows, rounds=args.rounds, baseline=baseline)
    report["stock"] = [stock(cli, runner) for runner in order(args.rounds, baseline)]
    report["project"] = checkpoints.measure(cli, root, args.flows, args.rounds)
    if args.hooks:
        report["hooks"] = hooks.measure(kit, root / "hooks", args.rounds)
    require(host_info(root, args.pytest) == host, "interpreter changed during measurement")
    require(runtime(kit) == info, "runtime changed during measurement")
    report["summary"] = summary(report)
    return report


def main(argv):
    parser = argparse.ArgumentParser(prog="ph bench", description=__doc__)
    parser.add_argument("--audit", nargs=2, metavar=("REPORT", "SHA256"), help="verify offline using an independent digest")
    parser.add_argument("--bundle", type=Path, help="use an existing release directory")
    parser.add_argument("--out", type=Path, help="write to a new file (default .out/bench-<digest>.json)")
    parser.add_argument("--rounds", type=int, default=11, help="matched pairs and scoped requests (default 11)")
    parser.add_argument("--flows", type=int, default=32, help="real rule files, 2 to 100000 (default 32)")
    parser.add_argument("--pytest", action="store_true", help="compare with pytest instead of unittest")
    parser.add_argument("--hooks", action="store_true", help="also exercise .NET, Go, Java and Rust dev builds")
    args = parser.parse_args(argv)
    try:
        if args.audit:
            require(len(argv) == 3, "use --audit REPORT SHA256 by itself")
            path, pin = args.audit
            report = read_report(Path(path), pin)
            audit(report)
        else:
            require(2 <= args.flows <= 100_000 and 1 <= args.rounds <= 1000, "invalid workload size")
            if args.out:
                require(not args.out.exists(), "choose a new report file")
            with TemporaryDirectory() as folder:
                report = measure(args, Path(folder).resolve())
            audit(report)
            raw = (json.dumps(report, sort_keys=True, indent=2) + "\n").encode()
            pin = digest(raw)
            path = args.out or Path(".out") / f"bench-{pin[:12]}.json"
            path.parent.mkdir(exist_ok=True, parents=True)
            with path.open("xb") as out:
                out.write(raw)
        result = dict(status="verified", report=str(path), sha256=pin, flows=report["flows"],
                      checkpoint_bytes=report["project"]["bytes"], bundle_bytes=report["runtime"]["bytes"],
                      summary=report["summary"])
        if "hooks" in report:
            result["hook_checkpoint_bytes"] = report["hooks"]["bytes"]
        print(json.dumps(result, sort_keys=True))
    except (ValueError, OSError, LookupError, TypeError, ImportError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
