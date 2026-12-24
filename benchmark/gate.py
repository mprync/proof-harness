"""The one command to run after every change: every case, every suite and every speed limit."""
import argparse
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
from runpy import run_path
import shlex
import shutil
import signal
import subprocess
import sys
from tempfile import mkdtemp
from threading import Lock
from time import monotonic

from . import coverage, linux, needs, report, schedule, speed, suites
from .inputs import Passes, Snapshot, place, stub
from .keeper import PREFIX, Keeper, group, run_program

ROOT = Path(__file__).resolve().parents[1]
HOME = ROOT / ".out/gate"
CARGO = """#!/bin/sh
# The gate has already built this engine from the same sources.
if [ "$*" = "build --release --locked -p proof-harness -p proof-harness-clock --message-format=json-render-diagnostics" ] && [ -x target/release/proof-harness ]; then
    printf '{"reason":"compiler-artifact","target":{"name":"proof-harness"},"executable":"%%s/target/release/proof-harness"}\\n' "$(pwd -P)"
    exit
fi
exec %s "$@"
"""


class Place:
    """One part's private folder: the declared files, a release of Proof Harness and the way to run programs."""

    def __init__(self, gate, job, folder):
        self.gate, self.tree, self.server = gate, gate.snapshot.folder, None
        self.folder, self.project, self.temporary = folder, folder / "project", folder / "tmp"
        self.temporary.mkdir()
        self.used = folder / "undeclared"
        if "cargo" in job.holds:
            return
        self.project.mkdir()
        # A container sees the part's folder under its own name for it.
        place(gate.snapshot, job.files, self.project, linux.PART / self.used.name if job.kind == "linux" else self.used)
        if job.kind == "linux":
            return
        if job.kind != "suite":
            self.launcher = self.release(job.files)
        else:
            built = self.project / "target/release"
            built.mkdir(parents=True)
            self.engine = built / "proof-harness"
            shutil.copy(gate.bundle / "engine/proof-harness", self.engine)
            self.clock = built / ("libproof_harness_clock." + ("dylib" if sys.platform == "darwin" else "so"))
            shutil.copy(gate.bundle / "engine/clock", self.clock)
            self.shim = f"{gate.bin}{os.pathsep}{needs.environment()['PATH']}"

    def release(self, files):
        """The packaged release, in which every agent file that the case does not declare reports its use."""
        target = self.folder / "release"
        shutil.copytree(self.gate.bundle, target)
        for name in self.gate.runtime["RUNTIME"]:
            if name.startswith("agent/") and name not in files:
                stub(target / name, name, self.used)
                for old in (target / name).parent.glob(f"__pycache__/{Path(name).stem}.*"):
                    old.unlink()
        for folder in (target / "plugins").iterdir():
            if f"plugins/{folder.name}/plugin.json" not in files:
                shutil.rmtree(folder)  # Whoever uses it is told that there is no such engine, step, service or language.
        if not any((target / "plugins").iterdir()):
            (target / "plugins").rmdir()
        (target / "bundle.json").write_bytes(run_path(str(target / "ph"))["bundle_index"](target))
        return target / "ph"

    def group(self, command, env=(), **options):
        """One program in its own process group, which always ends here."""
        return group(self.gate.keeper, command, needs.environment() | dict(TMPDIR=str(self.temporary)) | dict(env), **options)

    def run(self, command, cwd, within, env=(), input=""):
        code, *texts = run_program(command, cwd, within, self.gate.keeper, needs.environment() | dict(env), input)
        return code, *(text.replace(self.server, "***") if self.server else text for text in texts)


class Gate:
    def __init__(self, cleanup, record=False):
        self.record, self.busy = record, False
        self.keeper = Keeper()
        cleanup.callback(self.keeper.close)
        self.work = Path(mkdtemp(prefix=PREFIX)).resolve()
        self.keeper.hold("folder", str(self.work))
        self.snapshot = Snapshot(ROOT, HOME / "tree")
        self.passes = Passes(HOME / "passes.json")
        self.bundle, self.bin = self.work / "bundle", self.work / "bin"
        self.bin.mkdir()
        (self.bin / "cargo").write_text(CARGO % shlex.quote(shutil.which("cargo") or "cargo"))
        (self.bin / "cargo").chmod(0o755)
        self.shared, self.sharing = {}, Lock()

    def once(self, name, make):
        """What several parts use, made by the first of them. If that fails, it fails for all of them."""
        with self.sharing:
            first = name not in self.shared
            made = self.shared.setdefault(name, Future())
        if first:
            try:
                made.set_result(make())
            except Exception as exc:
                made.set_exception(exc)
        return made.result()

    def build(self):
        """Build the engine once, from the snapshot, and package it."""
        self.runtime = run_path(str(self.snapshot.folder / "ph"))
        env = needs.environment()
        with self.compiled("release") as same:
            if same:
                env = env | dict(PATH=f"{self.bin}{os.pathsep}{env['PATH']}")
            done = subprocess.run([sys.executable, "-B", "-m", "agent.bundle", self.bundle], cwd=self.snapshot.folder,
                                  env=env, capture_output=True, text=True)
            if done.returncode:
                raise ValueError(f"the engine does not build:\n{done.stderr.strip()}")

    @contextmanager
    def compiled(self, folder, *settings):
        """Whether this folder of Cargo's holds an engine from the same sources, tools and settings. Cargo would need its
        intermediate files to know that, and they may have been removed to save space."""
        sources = {name: digest for name, digest in self.snapshot.files.items() if name.startswith(("engine/", ".cargo/", "Cargo."))}
        key = json.dumps([sources, self.machine.identity, settings], sort_keys=True)
        mark, engine = (self.snapshot.folder / "target" / folder / name for name in ("made-from.json", "proof-harness"))
        if engine.is_file() and mark.is_file() and mark.read_text() == key:
            yield True
            return
        mark.unlink(missing_ok=True)
        yield False
        mark.write_text(key)

    def execute(self, job):
        started = monotonic()
        folder = Path(mkdtemp(dir=self.work))
        try:
            with ExitStack() as cleanup:
                here = Place(self, job, folder)
                if job.server:
                    self.machine.fetch(job.server[0])
                    cleanup.enter_context(needs.alone(job.server[2]))
                    here.server = cleanup.enter_context(needs.server(*job.server, self.keeper, self.snapshot.folder))
                result = job.work(here)
            if here.used.exists():
                names = ", ".join(sorted(set(here.used.read_text().split())))
                result = dict(status="error", reason=f"it uses {names}, which its inputs do not name")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result = dict(status="error", reason=str(exc))
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        result["seconds"] = round(monotonic() - started, 2)
        return result


def skipped(results, whole=True):
    """A skipped test is missing unless another part ran it: here, or on Linux if it needs Linux or was skipped there.

    A test for another server belongs to that server's part, which may not be among the chosen ones. That is only noted.
    """
    ran = {}
    for result in results.values():
        ran.setdefault(result.get("system", "here"), set()).update(result.get("ran", ()))
    here, there = ran.get("here", set()), ran.get("linux", set())
    for name, result in results.items():
        lost = {reason for test, reason in result.get("skipped", {}).items()
                if test not in here and not (test in there and ("Linux" in reason or result.get("system") == "linux"))}
        if not whole and (elsewhere := sorted(reason for reason in lost if "PROOF_HARNESS_" in reason)):
            results[name] = result = dict(result, counts=", ".join([result.get("counts", ""), *elsewhere]))
            lost -= set(elsewhere)
        if lost and result["status"] == "pass":
            results[name] = dict(result, status="missing", reason="skipped: " + "; ".join(sorted(lost)))


def lock(cleanup):
    import fcntl
    HOME.mkdir(parents=True, exist_ok=True)
    file = cleanup.enter_context((HOME / "lock").open("w"))
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise ValueError("another gate is running in this checkout") from None


def run(args, cleanup):
    started = monotonic()
    lock(cleanup)
    gate = Gate(cleanup, args.record)
    jobs = suites.every(gate.snapshot)
    if args.record:
        args.only = args.only or ["speed *"]
    whole = not args.only
    if args.only:
        for pattern in args.only:
            if not any(fnmatchcase(job.name, pattern) for job in jobs):
                raise ValueError(f"no part is called {pattern}. See --list")
        jobs = [job for job in jobs if any(fnmatchcase(job.name, pattern) for pattern in args.only)]
    images = sorted({need.removeprefix("docker:") for job in jobs for need in job.needs if need.startswith("docker:")})
    machine = gate.machine = needs.Machine(images)
    results, reused, todo, inputs = {}, set(), [], {}
    for job in jobs:
        inputs[job.name] = job.inputs(gate.snapshot) | machine.inputs(job.needs)
        absent = machine.missing(job.needs)
        kept, why = gate.passes.find(job.name, inputs[job.name])
        if absent:
            results[job.name] = dict(status="missing", seconds=0, reason="needs " + ", ".join(absent))
        elif kept and not (args.fresh or args.record):
            results[job.name] = kept
            reused.add(job.name)
        else:
            job.why = "forced" if kept else why
            todo.append(job)
    if args.list:
        for job in jobs:
            state = "unchanged" if job.name in reused else results.get(job.name, {}).get("reason") or f"runs: {job.why}"
            print(f"{job.name}  {state}")
        return 0
    if todo:
        if why := schedule.unfit():
            raise ValueError(why)
        if any(job.kind != "linux" and "cargo" not in job.holds for job in todo):
            gate.build()
    limits = dict(cores=args.jobs or schedule.processors(), memory=schedule.memory(), docker=max(1, machine.memory // 2))
    for job in todo:
        job.size = dict.fromkeys(limits, 0) | job.size
    todo.sort(key=lambda job: -(gate.passes.seconds(job.name) or 30))
    done = 0

    def finished(job, result):
        nonlocal done
        done += 1
        result["why"] = job.why
        results[job.name] = result
        if result["status"] == "pass" and not args.record:
            # An image that this part had to fetch first has its identity only now.
            fetched = {need: machine.image(need.removeprefix("docker:")) for need in job.needs if need.startswith("docker:")}
            gate.passes.keep(job.name, inputs[job.name] | fetched, result)
        else:
            gate.passes.forget(job.name)
        if job.server and job.server[0] not in {other.server[0] for other in todo if other.server and other.name not in results}:
            machine.tidy(job.server[0])
        print(f"[{done}/{len(todo)}] {job.name}  {report.WORDS[result['status']]}  {result['seconds']:.1f} s"
              + (f"  {result['reason']}" if result.get("reason") else ""), file=sys.stderr, flush=True)

    # The speed is measured last, when no other part uses the machine.
    for jobs in ([job for job in todo if job.kind != "speed"], [job for job in todo if job.kind == "speed"]):
        schedule.run(jobs, gate.execute, limits, finished, gate.keeper.close)
    skipped(results, whole)
    if args.record:
        speed.record(ROOT / speed.FILE, results.values())
    if whole:
        results |= coverage.check(gate.snapshot, results)
    status = report.status(results, whole, args.allow_missing)
    print(report.table(results, reused))
    absent = sorted(name for name, result in results.items() if result["status"] == "missing")
    path, digest = report.write(HOME, dict(
        status=status, date=datetime.now(timezone.utc).isoformat(), whole=whole, fresh=args.fresh, limits=limits,
        seconds=round(monotonic() - started, 2), missing=absent, reused=sorted(reused), results=results,
        machine=machine.identity, images=machine.images, files=gate.snapshot.files))
    line = dict(status=status, parts=len(results), reused=len(reused), seconds=round(monotonic() - started, 1),
                report=path, sha256=digest)
    if absent:
        line["missing"] = absent
    print(json.dumps(line, separators=(",", ":")))
    return {"pass": 0, "partial": 0, "fail": 1, "error": 2}[status]


def main(argv):
    parser = argparse.ArgumentParser(prog="ph gate", description=__doc__)
    parser.add_argument("--fresh", action="store_true", help="run everything, also what has not changed")
    parser.add_argument("--only", action="append", metavar="NAME", help="run one part, or every part that matches a pattern such as 'cargo *'")
    parser.add_argument("--allow-missing", action="store_true", help="accept missing tools, browsers and servers, and name them")
    parser.add_argument("--record", action="store_true", help="measure the speed of this machine and store it as the new limits")
    parser.add_argument("--jobs", type=int, metavar="N", help="use N processor cores")
    parser.add_argument("--list", action="store_true", help="show every part and why it would run")
    args = parser.parse_args(argv)
    if args.jobs is not None and args.jobs < 1:
        parser.error("--jobs must be at least 1")

    def stop(number, _):
        raise SystemExit(128 + number)
    signal.signal(signal.SIGTERM, stop)
    try:
        with ExitStack() as cleanup:
            return run(args, cleanup)
    except ValueError as exc:
        print(json.dumps(dict(status="error", reason=str(exc))))
        return 2
    except KeyboardInterrupt:
        return 130
