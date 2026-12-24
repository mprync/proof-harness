"""Run the tests that a product already has, and learn what each one did."""
from collections import namedtuple
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time

from ..project import scratch
from . import runners
from .survey import SKIPPED

WATCH = Path(__file__).resolve().parent / "watch"
KNOWN = json.loads((WATCH / "private.json").read_text(encoding="utf-8"))
NAMES = re.compile(KNOWN["names"], re.I)
PRIVATE = [(why, re.compile(pattern)) for why, pattern in KNOWN["values"].items()]
OTHERS = SKIPPED - {"target", "dist", "build", "obj"}  # A program that the product built is its own.
WHOLE = "the whole command"  # The one test of a command that names none.

# `ok` is None for a test that was skipped. `lines` maps a source file to the lines that the test ran. `when` is its start and end.
# `drew` is a digest of the random values that it drew, with the first place that did, `random` that place if they differed between two runs, and `used` the programs that no watch can see into.
# `read` is a digest of the values of the moment that the product or the test asked for itself, such as the time, with the first place.
Test = namedtuple("Test", "name file ok why seconds lines direct calls left_out when drew used random read", defaults=((), (), None, ()))
# `outside` holds what ran before, between and after tests.
Run = namedtuple("Run", "tests outside code seconds output stopped")


def environment(folder, extra):
    env = {**os.environ, **extra, "PROOF_HARNESS_ADOPT": str(folder / "settings.json")}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(WATCH), env.get("PYTHONPATH")]))
    env["PYTEST_PLUGINS"] = ",".join(filter(None, [env.get("PYTEST_PLUGINS"), "proof_harness_watch"]))
    env["NODE_OPTIONS"] = " ".join(filter(None, [env.get("NODE_OPTIONS"), f"--require={json.dumps(str(WATCH / 'watch.cjs'))}"]))
    env["RUBYOPT"] = " ".join(filter(None, [env.get("RUBYOPT"), f"-r{WATCH / 'watch.rb'}"]))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def plain(command, root, limit=None, extra=None):
    """Run the command as the product's people do. Returns the exit code or None if it had to be stopped, the time and the output."""
    return execute(command, root, {**os.environ, **(extra or {})}, limit)


def execute(command, root, env, limit):
    began = time.monotonic()
    with tempfile.TemporaryFile() as out:
        child = subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                 start_new_session=True)
        # Reads to the end of a pipe that only this process holds, so it also notices a kill -9.
        guard = subprocess.Popen(["/bin/sh", "-c", f"read -r _; kill -9 -{child.pid}"], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        try:
            code = child.wait(limit)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)  # Whatever the tests left running, too.
            except (ProcessLookupError, PermissionError):
                pass
            guard.kill()
            child.wait()
            guard.communicate()
        took = time.monotonic() - began
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - 200_000))
        return code, took, out.read().decode("utf-8", "replace")


def watched(command, root, sources, tests, mode, select=None, limit=None, original=None, extra=None, calls=True, unseen=None):
    """Run the command under the watch. The modes are `record`, `cover` for lines alone, and `judge` for outcomes alone."""
    with scratch() as folder:
        folder = folder.resolve()
        (folder / "out").mkdir()
        (folder / "settings.json").write_text(json.dumps(dict(
            root=str(root), out=str(folder / "out"), mode=mode, sources=list(sources), tests=list(tests),
            select=None if select is None else sorted(select), calls=calls, unseen=unseen or {}, others=sorted(OTHERS), original=original and str(original))))
        runner = runners.runner(command)
        if runner:
            command = runner.command(command, select, folder)
        code, seconds, output = execute(command, root, environment(folder, extra or {}), limit)
        reports = [json.loads(line) for file in sorted((folder / "out").iterdir())
                   for line in file.read_bytes().splitlines(keepends=True) if line.endswith(b"\n")]
        told = runner.tests(output, folder, root) if runner else []
    named = [r for r in reports if r["test"] is not None and not r.get("unwanted")]
    began = {r["test"] for r in named}
    parts = {}  # What a program did that a test started counts as done by the test.
    for r in reports:
        if r["test"] is None and r.get("within") in began:
            parts.setdefault(r["within"], []).append(r)
    named = [{**r, **{k: v for k, v in whole([r, *parts[r["test"]]]).items() if k not in ("test", "file")}} if r["test"] in parts else r
             for r in named]
    outside = [r for r in reports if r["test"] is None and r.get("within") not in began]
    if not named and select != set():
        if runner:
            named = [dict(t, why=clean(t["why"][:300])) for t in told]
        if not named and not (runner and select):
            named, outside = [dict(whole(outside), ok=code == 0, seconds=round(seconds, 4), why=last(output) if code else "")], []
    tests = {}
    for r in named:
        test = Test(r["test"], r["file"], r["ok"], r.get("why") or "", r.get("seconds"), r.get("lines", {}), r.get("direct", []),
                    r.get("calls", []), r.get("left_out", {}), r.get("when"), r.get("drew") or [], r.get("used") or [], None, r.get("read") or [])
        if (before := tests.get(test.name)) and before.ok is not False:
            test = test._replace(ok=test.ok if before.ok else before.ok or test.ok)  # It ran twice. A failure stays one.
        tests[test.name] = test
    return Run(tests, whole(outside), code, seconds, output, code is None)


def whole(reports):
    """What several reports say together, as one."""
    lines, direct, calls, left_out, drew, used, read = {}, {}, [], {}, [], set(), []
    for r in reports:
        for name, ran in r["lines"].items():
            lines.setdefault(name, set()).update(ran)
        for file, line, count in r["direct"]:
            direct[file, line] = direct.get((file, line), 0) + count
        calls += r["calls"]
        drew += r.get("drew") or []
        read += r.get("read") or []
        used.update(r.get("used") or ())
        for why, count in r["left_out"].items():
            left_out[why] = left_out.get(why, 0) + count
    return dict(test=WHOLE, file=None, lines={n: sorted(v) for n, v in lines.items()}, direct=[[*k, n] for k, n in direct.items()],
                calls=calls, left_out=left_out, drew=sorted(drew), used=sorted(used), read=sorted(read))


def last(output):
    """The last line that says what went wrong, or the last at all."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    telling = [line for line in lines if re.search(r"\b\w*(?:Error|Exception|error|not found|cannot|panicked)\b", line)]
    return clean((telling or lines)[-1][:300]) if lines else ""


def clean(text):
    """What a test printed, without what looks secret."""
    for why, pattern in PRIVATE:
        text = pattern.sub(f"({why})", text)
    return text
