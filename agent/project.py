"""One JSON request and reply per line. The Rust engine owns every verdict."""
from collections import Counter, OrderedDict, namedtuple
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from copy import copy
import hashlib
from itertools import chain, count, pairwise
import json
import os
from pathlib import Path
from queue import SimpleQueue
import re
import select
import signal
import stat
import struct
import subprocess
import sys
from threading import Event, Lock, Thread, current_thread, main_thread
import time

from . import plugins
from .engines import FILES, MODULES, PRODUCTS
from .folders import FOLDER, Run, behind, remove
from .hook_sources import JSON_ONLY, ONE_FORM, plan as hook_plan
from .manifest import (MAX_ROWS, QUOTED, call_mode, call_plan, domain_size, json_only, language, load,
                       parent_target, parse, path, paths, proof_size, require, sequence, string, typed)
from .steps import FILES as STEP_FILES, beside, machine, refused

MAX_HOSTS = 4
HTTP_DRIVER = Path(__file__).resolve().with_name("http_steps.py")
CLOCK_DRIVER = HTTP_DRIVER.with_name("clock.py")
# Every module a scenario or clock can load. Each one invalidates earlier proofs when it changes.
DRIVERS = (*(str(HTTP_DRIVER.with_name(name + ".py")) for name in (
    "http_steps", "client", "clock", "manifest", "observe", "outside", "services", "watch", "databases", "engines", *MODULES,
    "folders", "together", "callers", "steps", "plugins", "plugged", "step_plugin")), *map(str, PRODUCTS),
           *(str(HTTP_DRIVER.parent / name) for name in STEP_FILES))
# The driver bounds every step itself, so this only stops a batch that never ends.
SCENARIO_TIMEOUT = 3_600_000
PREFETCH_MIN = 1024
BESIDE = 20_000  # A longer flow gets every core to itself instead.
BESIDE_MOST = max(1, min(8, (os.cpu_count() or 1) * 3 // 4))
BUILD_TIMEOUT = 120
TIMEOUT = 15_000  # Milliseconds that the engine waits for one batch.
EXPLORE_TIMEOUT = 1_800_000  # For one row of two callers, up to 400,000 schedules. A caller that waits for nothing says so itself.
SAMPLED = re.compile(r"(?m)^[^\S\n]*in[^\S\n]+\w+[^\S\n]+any\b")  # An input that cannot be listed.
ERRORS = (OSError, ValueError, RecursionError)


def pure(flow):
    """Only a plain exported function can run in several processes without being asked."""
    if "hook" in flow:
        target = flow["hook"]["target"]
        member = target.partition(":")[2]
        return "." in member if flow["hook"]["source"].endswith(".csproj") else ":" not in member
    return "call" in flow and not flow["call"].keys() & {"init", "new"}


def driven(flow):
    """Whether one of Proof Harness's drivers stands between the engine and the application, with folders of its own."""
    return "scenario" in flow or "clock" in flow


def call_driver(flow):
    return HTTP_DRIVER.parent / language(flow["worker"][-1]).driver  # That of a plugin is a whole path.


def call_files(flow):
    """What a caller loads itself."""
    spoken = language(flow["worker"][-1])
    if spoken.plugin:
        return list(map(str, spoken.plugin.files.values()))
    return [str(call_driver(flow).with_name(name)) for name in (*spoken.loads, *(spoken.threads or ()), *(spoken.keeps or ()), *(spoken.branches or ()))]


def keeps(flow):
    """Whether the caller of this flow says what the application kept in its global data."""
    return "call" in flow and language(flow["worker"][-1]).keeps is not None


def largest(flow):
    """The largest number that the language of a direct call holds exactly, or None if it holds 64 bits."""
    return language(flow["worker"][-1]).most if "call" in flow else None


def reports_branches(flow, threads):
    """Whether the caller of this flow can say which branches its rows take."""
    return "call" in flow and "clock" not in flow and not threads and language(flow["worker"][-1]).branches is not None


# Not every language can move its own streams, so for a plugin the shell passes the protocol as descriptors 3 and 4.
# macOS takes the preload library away from its own shell, so the shell gives it back to the caller.
STREAMS = "/bin/sh", "-c", ('[ -z "$PROOF_HARNESS_LIBRARY" ] || export DYLD_INSERT_LIBRARIES="$PROOF_HARNESS_LIBRARY"; '
                            'exec "$0" "$@" 3>&1 1>&2 4<&0 0</dev/null')


def clock_library(engine):
    """The preload library built beside the engine."""
    for name in ("clock", "libproof_harness_clock.dylib", "libproof_harness_clock.so", "proof_harness_clock.dll"):
        file = os.path.join(os.path.dirname(engine), name)
        if os.path.isfile(file):
            return os.path.realpath(file)
    raise ValueError("the clock library is missing beside the engine")


# Only CLI entry points opt in. Direct Project users keep their own signal policy.
_children = None
_guard = Lock()
_runs = []  # The private folder of this run, and any that has to be on another disk.
_folders = count()
_CAN_PEEK = hasattr(os, "waitid") and hasattr(os, "WNOWAIT")


def private():
    """A new folder inside the private one of this run."""
    with _guard:
        folder = _started().path / str(next(_folders))
        folder.mkdir()
    return folder


def _started():
    if not _runs:
        _runs.append(Run())
    return _runs[0]


@contextmanager
def scratch():
    folder = private()
    try:
        yield folder
    finally:
        remove(folder)


@contextmanager
def nearby(file):
    """A private folder on the disk of a file, so that copies of the file need no space."""
    with _guard:
        _started()
        _runs.append(run := Run(Path(file).with_name(".rf")))
    try:
        yield run.path
    finally:
        with _guard:
            _runs.remove(run)
            run.remove()


def _kill_build(proc):
    # Only called for a private group whose leader we have not reaped.
    if proc.returncode is not None or proc.pid <= 1:
        return
    try:
        if _CAN_PEEK:
            os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        os.killpg(proc.pid, signal.SIGKILL)
    except (ChildProcessError, ProcessLookupError):
        pass
    except PermissionError:
        # Darwin reports EPERM if only the exited group leader remains.
        if sys.platform != "darwin" or proc.poll() is None:
            raise


def _cancel(events):
    sig = events.get()
    if sig is None:
        return
    # Serialise signalling with spawn and waitpid, including MCP tool threads.
    # Hold the lock through exit so a new child cannot appear during cleanup.
    with _guard:
        for proc in _children:
            with suppress(OSError):
                if proc.build:
                    _kill_build(proc)
                else:
                    proc.send_signal(sig)  # Rust owns the separate worker group.
        # Allow Rust its one-second cleanup window. All hosts share each deadline.
        for grace, force in ((1.5, False), (0.5, True)):
            if force:
                for proc in _children:
                    if proc.returncode is None:
                        with suppress(OSError):
                            proc.kill()
            end = time.monotonic() + grace
            for proc in _children:
                if proc.returncode is None:
                    with suppress(OSError, subprocess.TimeoutExpired):
                        # We already hold the lock used by _Child.wait().
                        subprocess.Popen.wait(proc, timeout=max(0, end - time.monotonic()))
        for run in _runs:  # _exit bypasses every context manager.
            with suppress(OSError):
                run.remove()
        os._exit(128 + sig)


@contextmanager
def cancellation():
    global _children
    if os.name != "posix" or _children is not None or current_thread() is not main_thread():
        yield
        return
    events = SimpleQueue()
    listener = Thread(target=_cancel, args=(events,), daemon=True)
    listener.start()
    _children = set()
    previous = {}
    try:
        # An inherited SIG_IGN would let the OS recycle a PID before waitpid.
        if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
            previous[signal.SIGCHLD] = signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda number, frame: events.put(number))
        yield
        with _guard:
            while _runs:
                _runs.pop().remove()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        events.put(None)
        listener.join()
        _children = None


class _Child(subprocess.Popen):
    """Serialise child creation and reaping with cancellation."""

    def __init__(self, *args, build=False, **kwargs):
        self.build = build
        self.folder = None  # Where its drivers put everything, and say what their result does not cover.
        self._watch = None
        if build and os.name == "posix":
            require(kwargs.get("start_new_session"), "build requires a private process group")
            require(signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL, "build requires waitable children")
            require(_CAN_PEEK or hasattr(select, "kqueue"), "cannot observe exit before reaping")
            self._drained = Event()
            self._error = None
            self._watch = Thread(target=self._finish_build, daemon=True)
        with _guard:
            if not build:  # While an engine or a driver lives, so does the folder of its run.
                kwargs["pass_fds"] = [lock for run in _runs for lock in run.locks]
            super().__init__(*args, **kwargs)
            if self._watch:
                try:
                    self._watch.start()
                except RuntimeError as exc:
                    _kill_build(self)
                    super().wait()
                    if self.stdout:
                        self.stdout.close()
                    raise OSError("cannot start build supervisor") from exc
            if _children is not None:
                _children.add(self)

    def _finish_build(self):
        # Observe exit independently of communicate(): a helper can keep stdout open.
        try:
            if _CAN_PEEK:
                os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)
            else:
                # Older Darwin Python has kqueue but no waitid. ESRCH means already exited.
                event = select.kevent(self.pid, filter=select.KQ_FILTER_PROC, fflags=select.KQ_NOTE_EXIT)
                with closing(select.kqueue()) as queue, suppress(ProcessLookupError):
                    queue.control([event], 0)
                    queue.control(None, 1)
            if self.stdout:
                self._drained.wait(0.05)  # Bound the final pipe drain if another writer survives.
        except ChildProcessError as exc:
            self._error = exc
            return  # No longer our child. Never signal an unpinned PID.
        except OSError as exc:
            self._error = exc
        with _guard:
            try:
                _kill_build(self)
            except OSError as exc:
                self._error = exc

    def wait(self, timeout=None):
        if self._watch:
            self._drained.set()
            self._watch.join(timeout)
            if self._watch.is_alive():
                raise subprocess.TimeoutExpired(self.args, timeout)
            with _guard:
                code = super().wait()
                if _children is not None:
                    _children.discard(self)
            if self._error:
                raise self._error
            return code
        if _children is None:
            return super().wait(timeout)
        # Keep a blocking wait off the lock. WNOWAIT leaves the PID pinned
        # until poll() below, so cancellation cannot target a recycled PID.
        if self.returncode is None and timeout is None and _CAN_PEEK:
            with suppress(ChildProcessError):
                os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)
        deadline = None if timeout is None else time.monotonic() + timeout
        delay = 0.001
        while True:
            with _guard:
                code = self.poll()
                if code is not None:
                    _children.discard(self)
                    return code
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(self.args, timeout)
                delay = min(delay, remaining)
            time.sleep(delay)
            delay = min(delay * 2, 0.05)


def _run_engine(argv, cwd=None, data=None, env=None):
    with _Child(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                stdout=subprocess.PIPE) as proc:
        out, _ = proc.communicate(data)
        return subprocess.CompletedProcess(argv, proc.returncode, out)


_FILE_ID = struct.Struct("<QQQqq")


def stamp(file):
    # Track renames and in-place rewrites, including writes that restore mtime.
    link = os.lstat(file)
    target = os.stat(file) if stat.S_ISLNK(link.st_mode) else link
    if not stat.S_ISREG(target.st_mode):
        raise ValueError(f"expected a regular file: {file}")
    precise = os.name == "posix" and target.st_ino and target.st_ctime_ns % 1_000_000
    if precise and link is target:
        try:
            return _FILE_ID.pack(target.st_dev, target.st_ino, target.st_size,
                                 target.st_mtime_ns, target.st_ctime_ns)
        except struct.error:
            pass  # Preserve unusual device IDs and timestamps without narrowing them.
    identity = (target.st_dev, target.st_ino, target.st_size, target.st_mtime_ns, target.st_ctime_ns)
    if link is not target:
        identity += (link.st_dev, link.st_ino, link.st_ctime_ns)
    if precise:
        return identity
    # Coarse timestamps can hide same-size changes. Windows ctime can be creation time.
    with open(file, "rb") as source:
        return identity, hashlib.file_digest(source, "sha256").digest()


@contextmanager
def build_inputs(files):
    # Keep long lists out of argv and the environment's size limit. The child owns no request stream.
    with scratch() as folder:
        path = folder.absolute() / "inputs.json"
        path.write_bytes(json.dumps(sorted(files)).encode())
        yield dict(os.environ, PROOF_HARNESS_BUILD_INPUTS=str(path))


def build_worker(cwd, argv, inputs=(), *, verify_inputs=False):
    # A compiler may start a linker. Keep both off the request stream.
    if verify_inputs:
        argv = (*argv, "--verify-inputs")
    with build_inputs(inputs) as env, _Child(
        argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=2, env=env,
        build=True, start_new_session=os.name == "posix",
    ) as proc:
        try:
            code = proc.wait(timeout=BUILD_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            if os.name == "posix":
                with _guard:
                    _kill_build(proc)
            else:
                proc.kill()
            raise ValueError(f"build timed out after {BUILD_TIMEOUT}s: {argv[0]}") from exc
        if code:  # A hook writes down why it refused.
            error = Path(env["PROOF_HARNESS_BUILD_INPUTS"]).with_suffix(".error")
            if error.is_file() and not error.is_symlink():
                raise ValueError(error.read_text(encoding="utf-8"))
    require(code == 0, f"build failed ({code}): {argv[0]}")


def executable(program):
    if os.name == "nt":
        import shutil
        return shutil.which(program)
    return program if os.access(program, os.X_OK) and os.path.isfile(program) else None


def worker_program(cwd, name, selections=None):
    if os.path.dirname(name):
        return str(cwd / name)
    # Only bare names depend on PATH. Cache within one build or snapshot,
    # never across builds or when launching a worker.
    key = cwd, name
    if selections is not None and key in selections:
        return selections[key]
    names = (name,)
    if os.name == "nt" and sys.version_info < (3, 12):
        # Python 3.11's which() skips PATHEXT for a path with a directory.
        extensions = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
        if not name.lower().endswith(tuple(ext.lower() for ext in extensions if ext)):
            names = tuple(name + ext for ext in extensions if ext)
    # Qualify each entry before lookup. Relative and empty PATH entries
    # belong to the worker's directory, which can differ from the launcher's.
    for directory in os.get_exec_path():
        for candidate in names:
            program = executable(str(cwd / directory / candidate))
            if program is not None:
                program = behind(program)
                if selections is not None:
                    selections[key] = program
                return program
    raise FileNotFoundError(f"worker executable not found: {name}")


def check_program(cwd, name, expected):
    program = worker_program(cwd, name)
    if expected and expected.get((cwd, name), program) != program:
        raise ValueError(f"worker executable changed during check: {name} in {cwd}")
    return program


def snapshot(files):
    result = dict.fromkeys(files)
    for file in result:
        result[file] = stamp(file)
    return result


def unchanged(expected):
    for file, identity in expected.items():
        if stamp(file) != identity:
            raise ValueError(f"file changed during check: {file}")


def observation(info, name):
    schema = info["schema"]
    field = next((f for f in schema["fields"] if f["name"] == name and f["output"]), None)
    require(field, f"unknown observation {name!r}")
    # The compiler forbids forward references. A single reverse walk finds the closure.
    # An expected error replaces every other observation.
    used = {name, *(f["name"] for f in schema["fields"] if f["output"] and f["name"] == "error" and '"' in f["expression"])}
    definitions = []
    for f in reversed(schema["fields"]):
        if f["name"] in used:
            if f is not field:
                definitions.append(f)
            expression = re.sub(QUOTED, "", f["expression"])
            for token, call in re.findall(r"([A-Za-z_][A-Za-z_0-9]*)(\s*\()?", expression):
                if not call:
                    used.add(token)
    return {"contract": info["contract"], "observation": field,
            "inputs": [d for d in schema["inputs"] if d["name"] in used],
            "definitions": definitions[::-1]}


def close(host):
    tail, _ = host.communicate()
    if host.folder:
        remove(host.folder)
    require(host.returncode == 0 and not tail, f"engine exit {host.returncode}: {tail[:500]}")


def ask(host, **message):
    print(json.dumps(message), file=host.stdin, flush=True)
    line = host.stdout.readline()
    require(line, "engine closed without a reply")
    reply = parse(line.encode())
    require(reply.get("status") != "error", reply.get("reason", "engine error"))
    return reply


REPORT_KEYS = set("flow contract request worker pid inputs observations executed checks "
                  "failed first status final".split())
FAILURE_KEYS = {"index", "field", "input", "expected", "actual"}
class Layout(namedtuple("Layout", "name inputs outputs steps", defaults=[None])):
    __slots__ = ()

    @property
    def threads(self):
        return self.steps is not None and self.steps.switches is not None


Scenario = namedtuple("Scenario", "files server fresh together measured plugins")


def shape(source):
    # Read only the wire widths and labels. The engine compiles rules and checks pin coverage.
    fields = re.findall(r"(?m)^[^\S\n]*(flow|in|out|see|check)[^\S\n]+([A-Za-z_]\w*)", source)
    require(fields and fields[0][0] == "flow", "missing flow declaration")
    inputs = sum(kind == "in" for kind, _ in fields)
    if steps := sequence(source):
        # The sequence of each caller comes after the other inputs.
        inputs, outputs = inputs + len(steps.sizes()), steps.outputs
    else:
        outputs = [name for kind, name in fields[1:] if kind != "in"]
        if re.search(r"(?m)^[^\S\n]*fails\b", source):
            outputs.insert(0, "error")
    require(1 <= inputs <= 256 and 1 <= len(outputs) <= 256, "invalid flow shape")
    return Layout(fields[0][1], inputs, outputs, steps)


# Every process of a passing proof answers at least this many calls, unless the flow says otherwise.
CALLS = 1000
SCENARIO_CALLS = 100  # One case of a scenario costs as much as thousands of direct calls.


def repeats(flow):
    """The rows a passing proof sends again, and whether every row then directly followed every other one."""
    count, calls = flow["count"], flow.get("calls")
    if not flow.get("exhaustive") or flow.get("fresh"):
        return 0, None
    if count <= 64 if calls is None else count * count + 1 + count <= calls:
        return count * count + 1, "every"
    return max(2, count) if count <= 64 else min(4096, 64 + count // 64), "sampled"


def settled(flow, threads):
    """Each row of two callers already runs under many schedules, so it repeats about once."""
    return {"calls": 1, **flow} if threads and not flow.get("fresh") else flow


def verify(report, flow, digest, layout, final, alone=False):
    require(isinstance(report, dict) and report.get("final") is final,
            "missing or mismatched engine finality")
    require(report.keys() - {"repeated", "pairs", "orders", "schedules", "kept"} == REPORT_KEYS, "invalid engine report")
    name, _, outputs, steps = layout
    threads = layout.threads
    require(report["contract"] == digest and report["flow"] == name, "wrong contract or flow")
    rows = flow.get("rows")
    count = flow["count"] + len(rows or ())
    request = dict(count=count, seed=flow["seed"], offset=0, batch=1 if threads else 512, input=None)
    if rows:
        request["rows"] = rows
    if "most" in flow:
        request["most"] = flow["most"]
    if flow.get("exhaustive"):
        request["exhaustive"] = True
        if flow.get("fresh"):
            request["fresh"] = True
        if "calls" in flow:
            request["calls"] = flow["calls"]
    require(report["request"] == request and all(type(report["request"][k]) is type(v)
                                                 for k, v in request.items()), "wrong request")
    require(all(type(report[k]) is int for k in ("pid", "failed", "executed", "checks"))
            and 0 < report["pid"] < 2**32 and report["executed"] == count, "invalid pid or incomplete run")
    if threads:
        most = report["checks"]  # Each schedule compares every reply, and only the engine counts schedules.
        verify_schedules(report, steps)
    elif not steps:
        most = count * len(outputs)
    else:
        most = steps.checks(count) if flow.get("exhaustive") else count * steps.high * len(outputs)
    # An expected failure leaves nothing else to compare, and steps after a mismatch are not compared.
    fewer = any(name.rpartition(".")[2] == "error" for name in outputs) or steps and (
        report["failed"] or not flow.get("exhaustive"))
    require(count <= report["checks"] <= most and (fewer or report["checks"] == most), "invalid pid or incomplete run")
    for key in ("worker", "inputs", "observations"):
        require(isinstance(report[key], str) and re.fullmatch("[0-9a-f]{64}", report[key]),
                f"invalid {key} digest")
    failed, first = report["failed"], report["first"]
    require(0 <= failed <= count and report["status"] == ("fail" if failed else "pass"),
            "inconsistent engine verdict")
    # Only a proof that would pass is worth repeating.
    least, pairs = (0, None) if failed else repeats(flow)
    calls = flow.get("calls", CALLS) if pairs else 0
    again = report.get("repeated", 0)
    require(type(again) is int and max(least, calls - count if alone else 0) <= again <= least + calls
            and report.get("pairs") == pairs, "the engine did not repeat rows in another order")
    require(threads or "schedules" not in report, "unexpected schedules")
    orders = report.get("orders", 0)
    require(type(orders) is int and orders >= (count if flow.get("together") else 0), "missing request orders")
    # Nothing else may claim it, and a caller that can say it always does.
    require(verified_kept(report["kept"]) if "kept" in report else not final or not keeps(flow),
            "missing statement of what the application kept")
    require(keeps(flow) or "kept" not in report, "unexpected statement of what the application kept")
    if not failed:
        require(first is None, "unexpected failure on pass")
        return
    require(isinstance(first, dict) and FAILURE_KEYS <= first.keys()
            and type(first["index"]) is int and 0 <= first["index"] <= count - failed,
            "invalid first failure")
    verify_row(first["input"], layout.inputs)
    verify_failure(first, outputs, FAILURE_KEYS)
    require(("order" in first) <= bool(orders or "schedules" in report) and (not steps or "values" in first)
            and ("thread" in first) <= threads and (("action" in first) == ("step" in first) or threads)
            and ("step" in first) <= bool(steps) and first.get("step", 1) <= (steps.high if steps else 1),
            "inconsistent first failure")


def verified_kept(found):
    return isinstance(found, dict) and found.keys() == {"changed", "unread"} and all(
        isinstance(names, list) and all(map(string, names)) for names in found.values())


def verify_schedules(report, steps):
    """How many schedules ran, which only a failure to start can leave out, and whether they are all of them."""
    found = report.get("schedules")
    if found is None and report["failed"]:
        return
    tried = {"stops", "pairs", "starts"}  # How many of the possible ones a sample has.
    require(isinstance(found, dict) and found.keys() <= {"count", "switches", *(tried if "switches" not in found else ())}
            and all(isinstance(found[name], dict) and found[name].keys() == {"tried", "of"} and all(type(n) is int for n in found[name].values())
                    and 0 <= found[name]["tried"] <= found[name]["of"] for name in tried & found.keys()) and type(found.get("count")) is int
            and found["count"] >= report["executed"] - report["failed"]
            and found.get("switches", steps.switches) == steps.switches, "missing or incomplete schedules")


def verify_row(row, width):
    require(isinstance(row, list) and len(row) == width and
            all(type(v) is int and -(2**63) <= v < 2**63 for v in row), "invalid failure row")


def verify_values(row):
    values = row.get("values", {"input": {}, "expected": {}, "actual": {}})
    require(isinstance(values, dict) and values.keys() - {"returned"} == {"input", "expected", "actual"}
            and all(isinstance(v, dict) for v in values.values()), "invalid failure values")


def verify_failure(row, outputs, keys):
    """The first mismatch, as cells or as named values, and where it was seen."""
    verify_values(row)
    require(row.keys() - {"values", "step", "action", "thread", "order"} == keys, "invalid failure fields")
    if row["expected"] == [] == row["actual"]:
        values = row.get("values")
        # Python calls true and 1 equal, so compare what the engine wrote.
        require(values and row["field"] in outputs and json.dumps(values["expected"]) != json.dumps(values["actual"]),
                "inconsistent first failure")
    else:
        for name in ("expected", "actual"):
            verify_row(row[name], len(outputs))
        mismatch = next((field for field, a, b in zip(outputs, row["expected"], row["actual"]) if a != b), None)
        require(mismatch and row["field"] == mismatch, "inconsistent first failure")
    # A read after two callers has an action but no step.
    require(("thread" in row) <= ("step" in row) <= ("action" in row) and row.get("thread", "A") in ("A", "B"),
            "inconsistent failed step")
    if "action" in row:
        require(type(row.get("step", 1)) is int and row.get("step", 1) > 0 and string(row["action"])
                and row["field"].startswith(row["action"] + "."), "inconsistent failed step")
    require("order" not in row or string(row["order"]), "invalid request order")


def verify_shrink(reply, first, budget, outputs, threads=False):
    verify_failure(reply, outputs, {"status", "field", "initial", "shrunk", "attempted", "reason",
                                    "expected", "actual"})
    attempts = reply["attempted"]
    require(type(attempts) is int and 0 <= attempts <= budget and
            reply["reason"] == ("budget" if attempts == budget else "no_progress"), "invalid shrink budget")
    for name in ("initial", "shrunk"):
        verify_row(reply[name], len(first["input"]))
    # One race can show in several replies and schedules.
    require(reply["initial"] == first["input"] and (threads or reply.get("order") == first.get("order")
            and reply["field"] == first["field"]), "shrink target changed")
    require(all(b == a or abs(b) < abs(a) for a, b in zip(reply["initial"], reply["shrunk"])),
            "invalid shrink input")
    if reply["initial"] == reply["shrunk"]:
        require(all(reply[k] == first[k] for k in ("expected", "actual")), "failure changed")
    else:
        require(attempts > 0, "missing shrink attempts")


def batch_reports(process, expected, values=False):
    reply = parse(process.stdout)
    if process.returncode == 2:
        require(reply.get("status") == "error" and "reports" not in reply and
                string(reply.get("reason")), "invalid batch error")
        raise ValueError(reply["reason"])
    require(reply.keys() == {"status", "final", "reports"} and reply["final"] is True,
            "invalid batch envelope")
    reports = reply["reports"]
    require(isinstance(reports, list) and len(reports) == len(expected), "missing or extra reports")
    served = 0
    for report, (flow, digest, layout) in zip(reports, expected):
        framed = "scenario" not in flow and flow.get("protocol", "binary") == "binary" and not values
        verify(report, flow, digest, layout, True, alone=not framed)
        served += report["executed"] + (report.get("repeated") or repeats(flow)[0])
        require(report["worker"] == reports[0]["worker"] and (not framed or report["pid"] == reports[0]["pid"]),
                "inconsistent batch worker")
    # The members of a framed group share one process, so they share its calls too.
    calls = expected[0][0].get("calls", CALLS)
    require(served >= calls or not any(r.get("repeated") for r in reports), "the process answered too few calls")
    failed = any(r["failed"] for r in reports)
    require(reply["status"] == ("fail" if failed else "pass") and process.returncode == int(failed),
            "inconsistent batch exit or verdict")
    return reports


def shorten(names):
    return [*names[:20], *([f"{len(names) - 20} more"] if len(names) > 20 else ())]


def raises(reason):
    """True if a binary worker stopped, which an application error also causes."""
    return "worker read" in reason or "worker write" in reason or "worker exited" in reason


Build = namedtuple("Build", "inputs outputs choices width hook_identity")


class Project:
    def __init__(self, engine, manifest, *, inline=None, hook_dir=None, home=None):
        self.engine = os.path.abspath(engine)
        self.manifest = manifest.absolute()
        self.root = self.manifest.parent
        self.manifest_stamp = stamp(self.manifest)
        raw = self.manifest.read_bytes() if inline is None else inline
        self.manifest_hash = hashlib.sha256(raw).digest()
        self.parents = {}
        self.home = home or plugins.home(self.root)
        plugins.install(self.home)
        self.shared, self.flows = load(raw, self.root, self.parents, hook_dir)
        del raw
        self.guard_manifest()
        self.shared.add(self.manifest.name)
        self.global_names = sorted(self.shared)
        self.order = {key: i for i, key in enumerate(self.flows)}
        self.by_path = {}
        self.build_for = {}
        self.checkpoints = set()
        self.sources = {}
        self.built = {}
        self.actions = {}
        self.programs = {}  # Bare executables pinned by this check or its replay.
        for key, flow in self.flows.items():
            if flow.get("checkpoint"):
                self.checkpoints.add(key)
            if "build" in flow:
                task = flow["cwd"], tuple(flow["build"])
                self.build_for[key] = task
                self.sources.setdefault(task, set()).update(flow["sources"])
            for name in flow["dependencies"]:
                self.by_path.setdefault(name, []).append(key)
        self.trees = None
        if any(f.get("trees") or "hook" in f for f in self.flows.values()):
            from .trees import SourceTrees
            self.trees = SourceTrees(self.root, self.flows, self.build_for)
        self.hosts = OrderedDict()
        self.values = {}  # Whether the last run of each flow exchanged JSON values.
        self.plans = {}  # What a direct caller was told about each rule.
        self.timeout_ms = None  # A challenge gives a planted bug less time to answer,
        self.asked = None  # and needs to know when the engine began to wait for it.
        self.launches = None  # Follows what an answer comes from.
        self.noted = {}  # What the driver of each scenario said, and whether a stored pass may say it again. See `note` in outside.py.
        self.contracts = {}
        self.failed_check = None
        self.proof = None
        self.found = {}  # What this check added to the sample of each flow with an unlimited input.
        self.literals = None
        self.recent = None
        self.rule_plans = {}
        self.hashes = {}  # The content of large binaries and of files that a direct call reads.
        self.engine_hash = None

    def guard_manifest(self):
        require(stamp(self.manifest) == self.manifest_stamp, "manifest changed, restart project")
        for (root, prefix), target in self.parents.items():
            require(parent_target(root, prefix) == target, f"directory changed, restart project: {root / prefix}")

    def build_sources(self, task):
        return self.sources[task] | self.trees.inputs(task) if self.trees else self.sources[task]

    def affected(self, name):
        exact = self.by_path.get(name, ())
        if not self.trees:
            return exact
        return sorted(set(exact).union(self.trees.matches(name)), key=self.order.__getitem__)

    def worker_files(self, flow, selections=None):
        # The Rust bridge also watches the executable and any file arguments.
        cwd = self.root / flow["cwd"]
        program, *args = flow["worker"]
        yield worker_program(cwd, program, selections)
        if "hook" in flow:
            from .hooks import files
            yield from files(flow)
        if "call" in flow:
            yield str(call_driver(flow))
            yield from call_files(flow)
        if "scenario" in flow or "clock" in flow:
            yield from (sys.executable, *DRIVERS, clock_library(self.engine))
        if "scenario" in flow:
            yield from map(str, self.scenario(flow).files)
            for plugin in self.plugins(flow):
                yield from map(str, plugin.files.values())
        for arg in args:
            candidate = cwd / arg
            if candidate.is_file():
                yield str(candidate)
        for name in flow["watch"]:
            yield os.path.join(self.root, name)

    def timed(self, flow, command):
        """Run a direct call or JSON command under the clock its rows declare."""
        library = clock_library(self.engine)
        return [sys.executable, "-B", CLOCK_DRIVER, library, flow.get("protocol", "json-batch"),
                json.dumps(flow["clock"]), *command]

    def scenario(self, flow):
        """Schema files, the declaration of a database server if one is used and what each row starts from."""
        file = self.root / flow["scenario"]
        plan = parse(file.read_bytes())
        database = plan.get("database", {})
        require(isinstance(database, dict), "database must be an object")
        schema = database.get("schema", [])
        require(isinstance(schema, list), "invalid database schema")
        # Every worker prepares its own data, and here they would all share one place.
        require(not database.get("whole") or self.jobs(flow) == 1, 'a scenario that needs a "whole" server cannot use jobs')
        server = database if database and database.get("engine") != "sqlite" else None
        steps = plan.get("steps")
        actions = plan.get("actions")
        every = [step for part in (steps, *(actions.values() if isinstance(actions, dict) else ()))
                 if isinstance(part, list) for step in part if isinstance(step, dict)]
        kind = flow.get("checkpoint") and refused(every, "repeat")
        require(not kind, f"a scenario with a {kind} step cannot use checkpoint")
        measured = refused(every, "exact") is not None
        require(not measured or self.jobs(flow) == 1, "a scenario that measures needs this machine to itself and cannot use jobs")
        together = isinstance(steps, list) and any(isinstance(s, dict) and "together" in s for s in steps)
        fresh = plan.get("reuse") is not True
        require(not (fresh and "calls" in flow), 'calls needs a scenario with "reuse":true')
        home = file.resolve().parent
        # A run that approves pictures changes them, and can never pass.
        kept = [] if "PROOF_HARNESS_APPROVE" in os.environ else beside(every, home)
        return Scenario([*(home / s for s in schema if isinstance(s, str) and s.endswith(FILES)), *kept], server, fresh, together, measured,
                        plugins.used(plan, every))

    def plugins(self, flow):
        """The plugins that a flow needs, whichever part of them it uses."""
        if "call" in flow:
            spoken = language(flow["worker"][-1])
            return [spoken.plugin] if spoken.plugin else []
        return self.scenario(flow).plugins if "scenario" in flow else []

    def verified(self, keys):
        """What a result says about the plugins it rests on. One that differs from the lock file is an error."""
        found = {plugin.name: plugin for key in keys for plugin in self.plugins(self.flows[key])}
        return {name: plugin.verified() for name, plugin in sorted(found.items())}

    def release_paths(self, before_build, selections=None):
        root = str(self.root)
        yield str(Path(self.engine))
        for name in self.shared:
            yield os.path.join(root, name)
        if self.trees:
            for name in self.trees.files:
                yield os.path.join(root, name)
        scoped = self.proof is not None and len(self.proof) < len(self.flows)
        if not before_build and not scoped:
            for name in self.by_path:
                yield os.path.join(root, name)
        seen = set()
        flows = (self.flows[k] for k in self.proof) if scoped else self.flows.values()
        for flow in flows:
            if before_build or scoped:
                if "build" in flow:
                    yield os.path.join(root, flow["contract"])
                    sources = self.sources[self.build_for[flow["id"]]] if scoped else flow["sources"]
                    for name in sources:
                        yield os.path.join(root, name)
                    if before_build:
                        continue
                else:
                    for name in flow["dependencies"]:
                        yield os.path.join(root, name)
            if "group" in flow:
                if flow["group"] in seen:
                    continue
                seen.add(flow["group"])
            yield from self.worker_files(flow, selections)

    def release_files(self, before_build=False, *, expected=None):
        selections = {}
        files = self.release_paths(before_build, selections)
        if expected is None:
            stamps = snapshot(files)
            self.programs = selections
            return stamps

        # Re-enumerate file arguments and executables. Keep only references to
        # the original keys so replay can reuse the same unmodified snapshot.
        missing = set(expected)
        for file in files:
            if file not in expected:
                raise ValueError(f"file changed during check: {file}")
            missing.discard(file)
        if missing:
            raise ValueError(f"file changed during check: {next(iter(missing))}")
        require(selections == self.programs, "worker executable changed during check")
        if self.trees:
            self.trees.guard(stamp)
        unchanged(expected)
        return expected

    def prepare(self, selected, force, changed, ledger=None):
        tasks = {}
        seen = set()
        for key in selected:
            flow = self.flows[key]
            # Groups share the same build and products. Task inputs already
            # include every member's sources, even on a sparse recheck.
            if "group" in flow:
                if flow["group"] in seen:
                    continue
                seen.add(flow["group"])
            if key in self.build_for:
                tasks.setdefault(self.build_for[key], []).append(flow)
            elif not os.path.dirname(flow["worker"][0]):
                # Pin selected unbuilt workers before the first compiler runs.
                worker_program(self.root / flow["cwd"], flow["worker"][0], self.programs)
        waiting = []
        for task, flows in tasks.items():
            cwd, argv = task
            hook = flows[0].get("hook")
            if not hook:
                self.compile(waiting)  # A declared build may use or replace anything built before it.
            width = None
            if hook:
                if hook["source"].endswith(".csproj"):
                    # One .NET build serves many methods, so each worker is told its own rules' actions.
                    kind = ""
                    for flow in flows:
                        plan = self.hook_plan(hook, [flow])
                        if self.actions.get(flow["id"], plan) != plan and flow["id"] in self.hosts:
                            close(self.hosts.pop(flow["id"]))
                        self.actions[flow["id"]] = plan
                        kind = "threads" if '"threads"' in plan else kind
                    if '"do"' in plan and "." in hook["target"].partition(":")[2]:
                        kind = kind or "sequence"
                    if kind:
                        width, argv = kind, (*argv, kind)
                else:
                    width = self.hook_plan(hook, flows)
                    argv = (*argv, width)
            names = self.build_sources(task) | self.shared
            inputs = snapshot(os.path.join(self.root, name) for name in names)
            identity = ledger.hook_identity(task) if hook and ledger else None
            if ledger and (previous := ledger.restore_build(task)):
                outputs, choices = previous
                self.bind_workers(choices)
                self.built[task] = Build(inputs, outputs, choices, width, identity)
                continue
            cached = self.built.get(task)
            # A changed expectation still runs live. Only a verified, unchanged
            # hook can skip compilation on a final proof with a missing pass.
            if (cached and cached.width == width and cached.inputs == inputs and names.isdisjoint(changed)
                    and (not force or identity and not ledger.force and identity == cached.hook_identity)):
                try:
                    choices = {}
                    products = {file for flow in flows for file in self.worker_files(flow, choices)}
                    if (choices.items() <= cached.choices.items()
                            and all(stamp(p) == cached.outputs.get(p) for p in products.union(cached.outputs))):
                        self.bind_workers(choices)
                        continue
                except FileNotFoundError:
                    pass  # The build can recreate a deleted product.
            for key in list(self.hosts):
                if self.build_for.get(key) == task:
                    close(self.hosts.pop(key))
            verify_inputs = bool(hook and ledger and task in ledger.tools)
            waiting.append((task, flows, argv, inputs, verify_inputs, width, identity))
            if not hook:
                self.compile(waiting)
        self.compile(waiting)
        self.guard_manifest()
        return tasks.keys()

    def hook_plan(self, hook, flows):
        """Tell a compiled caller the input count, or the observations and actions it cannot discover."""
        groups = {flow["group"] for flow in flows if "group" in flow}
        keys = {flow["id"] for flow in flows}.union(k for k, f in self.flows.items() if f.get("group") in groups)
        return hook_plan(Path(hook["source"]).suffix, [self.read_rule(key)[0] for key in sorted(keys)])

    def compile(self, waiting):
        """Hooks build into private folders, so their compilers can run side by side."""
        def build(item):
            (cwd, _), _, argv, inputs, verify_inputs, *_ = item
            options = {"verify_inputs": True} if verify_inputs else {}
            build_worker(self.root / cwd, argv, inputs, **options)

        if len(waiting) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=4) as pool:
                for done in [pool.submit(build, item) for item in waiting]:
                    done.result()
        elif waiting:
            build(waiting[0])
        for task, flows, _, inputs, _, width, identity in waiting:
            unchanged(inputs)
            choices = {}
            outputs = snapshot(file for flow in flows for file in self.worker_files(flow, choices))
            self.bind_workers(choices)
            self.built[task] = Build(inputs, outputs, choices, width, identity)
        waiting.clear()

    def bind_workers(self, choices):
        # File stamps alone cannot tell which of two watched executables was selected.
        for key, path in choices.items():
            if self.programs.setdefault(key, path) != path:
                cwd, name = key
                raise ValueError(f"worker executable changed between builds: {name} in {cwd}")

    def inspect(self, key):
        # Metadata requests must work before the application has been built.
        result = _run_engine([self.engine, "inspect", self.root / self.flows[key]["contract"]])
        info = json.loads(result.stdout)
        require(result.returncode == 0, info.get("reason", "inspection failed"))
        return info

    def jobs(self, flow):
        """How many copies of its worker may run at once, or 0 to measure how many help."""
        if "jobs" in flow or not pure(flow):
            return flow.get("jobs", 1)
        # A sequence of calls has effects, which two copies could mix, such as in one file.
        return int(sequence(self.read_rule(flow["id"])[0]) is not None)

    def crowded(self, flow):
        """Whether its rule lets two callers use one object at once."""
        steps = sequence(self.read_rule(flow["id"])[0]) if "call" in flow or "hook" in flow else None
        return steps is not None and steps.switches is not None

    def command(self, flow, *args, values=False):
        argv = [self.engine, *args]
        if args[0] in ("serve", "batch"):
            if (jobs := self.jobs(flow)) != 1:
                argv.append(f"--jobs={jobs}")
            if timeout := self.timeout_ms or self.crowded(flow) and EXPLORE_TIMEOUT:
                argv.append(f"--timeout-ms={timeout}")
        if values and ("call" in flow or "hook" in flow):
            argv.append("--protocol=json-values")
        if "protocol" in flow:
            argv.extend(["--protocol", flow["protocol"]])
        for file in flow["watch"]:
            argv.extend(["--watch", self.root / file])
        program, *arguments = flow["worker"]
        program = check_program(self.root / flow["cwd"], program, self.programs)
        if "scenario" in flow or "clock" in flow:
            for file in DRIVERS:
                argv.extend(["--watch", file])
        if "hook" in flow:
            from .hooks import command, files
            for file in files(flow):
                argv.extend(["--watch", file])
            if '"do"' in self.actions.get(flow["id"], ""):
                arguments.append("--proof-harness-plan=" + self.actions[flow["id"]])
            target = command(flow, program, arguments)
        elif "call" in flow:
            for file in call_files(flow):
                argv.extend(["--watch", file])
            target = self.caller(flow, program, arguments)
        elif "scenario" in flow:
            scenario = self.scenario(flow)
            for file in (*scenario.files, *(file for plugin in self.plugins(flow) for file in plugin.files.values())):
                argv.extend(["--watch", file])
            argv += ["--protocol=json-values" if scenario.server else "--protocol=json-batch", "--numbered"]
            if not self.timeout_ms:
                argv.append(f"--timeout-ms={SCENARIO_TIMEOUT}")
            after = self.plans.get(flow["id"])  # The actions that show what two callers left, if the rule has two.
            return [*argv, "--", sys.executable, "-B", HTTP_DRIVER, *([f"--after={after}"] if after else ()), clock_library(self.engine),
                    self.root / flow["scenario"], program, *arguments]
        else:
            target = [program, *arguments]
        return [*argv, "--", *(self.timed(flow, target) if "clock" in flow else target)]

    def caller(self, flow, program, arguments, *options):
        call = flow["call"]
        mode = self.plans.get(flow["id"]) or call_mode(call, arguments[-1])
        init = [call["init"]] if "init" in call else []
        streams = STREAMS if language(arguments[-1]).plugin else ()
        return [*streams, program, *arguments[:-1], call_driver(flow), *options, arguments[-1], call["name"], mode, *init]

    def application(self, flow):
        """The application's own source files: declared, started or found beside a hook."""
        from .mutate import FAMILIES
        cwd = Path(flow["cwd"])
        names = [n for n in flow["dependencies"] if n not in (flow["contract"], flow.get("scenario"))]
        if "hook" not in flow:
            names += [os.path.normpath(cwd / a) for a in flow["worker"][1:] if (self.root / cwd / a).is_file()]
        if self.trees:
            names += [name for tree in self.trees.for_flow[flow["id"]] for name in self.trees.active[tree][0]]
        for name in dict.fromkeys(names):
            file = (self.root / name).resolve()
            if file.suffix in FAMILIES and file.is_file() and not (HTTP_DRIVER.parent in file.parents and "hook" in flow):
                yield os.path.normpath(name) if not os.path.isabs(name) else os.path.relpath(name, self.root)

    def unread(self):
        """Files with inputs that cannot be listed, in a language whose literals nobody can read."""
        from .mutate import FAMILIES
        called = {flow["worker"][-1] for key in self.found if "call" in (flow := self.flows[key])}
        return sorted(name for name in called if Path(name).suffix not in FAMILIES)

    def widen(self, flow, text, digest, layout, final):
        """Add rows to the engine's own sample of inputs that cannot be listed. Also returns what to ask of the engine."""
        key = flow["id"]
        if key not in self.found:  # A second attempt runs the same rows.
            if not SAMPLED.search(text):
                return flow, {}
            self.found[key] = self.choose(flow, text, digest, layout, final)
        rows, most = self.found[key].rows, largest(flow)
        more = {**({"rows": rows} if rows else {}), **({"most": most} if most else {})}
        return {**flow, **more}, {"count": flow["count"] + len(rows), **more}

    def choose(self, flow, text, digest, layout, final):
        from .inputs import MOST, ROWS, Literals, choose
        if self.literals is None:
            self.literals = Literals()
        count, seed = str(min(flow["count"], ROWS)), str(flow["seed"])
        drawn = _run_engine([self.engine, "draw", self.root / flow["contract"], "--count", count, "--seed", seed,
                              *(["--most", str(largest(flow))] if largest(flow) else ())])
        answer = parse(drawn.stdout)
        require(drawn.returncode == 0, answer.get("reason", "cannot draw rows"))
        require(answer["contract"] == digest, "contract changed while its inputs were chosen")

        def start():
            program, *arguments = flow["worker"]
            program = check_program(self.root / flow["cwd"], program, self.programs)
            return _Child(self.caller(flow, program, arguments, "--branches"), cwd=self.root / flow["cwd"],
                          env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

        files = [self.root / name for name in self.application(flow)]
        return choose(answer, f"{digest}:{seed}", flow["count"], files, text, self.literals,
                      start if final and reports_branches(flow, layout.threads) else None, (self.timeout_ms or TIMEOUT) / 1000,
                      largest(flow) or MOST)

    def tell(self, key, source):
        """Note what this rule asks of its caller. True if the caller needs JSON."""
        flow = self.flows[key]
        plan = call_plan(flow, source)
        if self.plans.get(key) != plan and key in self.hosts:
            close(self.hosts.pop(key))
        self.plans[key] = plan
        if "hook" in flow and flow["hook"]["source"].endswith(ONE_FORM):
            build = self.built.get(self.build_for.get(key))
            if build and not build.width.isdecimal():
                return True
        return (plan is not None or typed(source) or "call" in flow and json_only(flow["worker"][-1])
                or "hook" in flow and (flow["hook"]["source"].endswith(JSON_ONLY) or sequence(source) is not None))

    def outside(self, folder, env=None):
        """What a driver may use besides the application."""
        return dict(env or os.environ, PROOF_HARNESS_ENGINE=self.engine, PROOF_HARNESS_PLUGINS=str(self.home or ""),
                    PROOF_HARNESS_NOTES=str(folder / "notes"), **{FOLDER: str(folder)})

    def surroundings(self, flow, folder):
        """The environment of a worker that puts what its result does not cover in this folder, if there is one."""
        env = self.environment()
        if folder is None:
            return env
        return self.outside(folder, env) if driven(flow) else dict(env or os.environ, PROOF_HARNESS_NOTES=str(folder / "notes"))

    def note(self, keys, folder):
        if folder is None:
            return
        with open(folder / "notes", "a+", encoding="utf-8") as notes:
            notes.seek(0)
            # A driver says what a stored pass may say again. A caller only writes text, and no pass with that is stored.
            said = [json.loads(line) if line.startswith('["') else [line, False] for line in notes.read().splitlines()]
        for key in keys:
            # A note can name one rule of a group.
            name = self.contracts[key][2][0] if key in self.contracts else None
            self.noted[key] = {message: stored for message, stored, *rule in said if not name or rule in ([], [name])}

    def measured(self, keys):
        """The rules whose observations are measurements, so another run would give others."""
        return [key for key in keys if "scenario" in self.flows[key] and self.scenario(self.flows[key]).measured]

    def environment(self):
        """Give each launch its own log, if its answers are followed."""
        return self.launches(self.engine) if self.launches else None

    def server(self, flow):
        """The declaration of the database server that a flow uses, or None."""
        return self.scenario(flow).server if "scenario" in flow else None

    @contextmanager
    def following(self, keys, ledger):
        """Store a pass only with everything its answers came from."""
        stored = [k for k in keys if ledger and k in ledger.misses]
        if not stored:
            yield lambda outcomes: None
            return
        from .tracking import Driven, Launch, Launches

        def stop():
            # Only a new caller writes to a new log, and only a finished one asks nothing more.
            for key in stored:
                if key in self.hosts:
                    close(self.hosts.pop(key))

        def verify(outcomes):
            stop()
            ledger.follow([k for k in stored if outcomes[k]["status"] == "pass"], self.launches)

        stop()
        with scratch() as folder:
            self.launches = Launches(folder, Driven if "scenario" in self.flows[stored[0]] else Launch)
            try:
                yield verify
            finally:
                stop()
                self.launches = None

    def host(self, flow, values=False):
        key = flow["id"]
        if self.values.get(key, False) != values and key in self.hosts:
            close(self.hosts.pop(key))
        self.values[key] = values
        # Rust watches the chosen path. A newly preferred PATH entry needs a new host.
        if key not in self.hosts or not os.path.dirname(flow["worker"][0]):
            command = self.command(flow, "serve", self.root / flow["contract"], values=values)
            if key in self.hosts and self.hosts[key].args != command:
                close(self.hosts.pop(key))
            if key not in self.hosts:
                if len(self.hosts) == MAX_HOSTS:
                    close(self.hosts.popitem(last=False)[1])
                folder = private() if driven(flow) or self.crowded(flow) else None
                self.hosts[key] = _Child(
                    command, cwd=self.root / flow["cwd"], stdin=subprocess.PIPE,
                    env=self.surroundings(flow, folder),
                    stdout=subprocess.PIPE, text=True, encoding="utf-8",
                )
                self.hosts[key].folder = folder
        self.hosts.move_to_end(key)
        return self.hosts[key]

    def read_rule(self, key):
        with open(os.path.join(self.root, self.flows[key]["contract"]), "rb") as source:
            raw = source.read((1 << 20) + 1)
        require(len(raw) <= 1 << 20, f"{key}: contract exceeds 1 MiB")
        return raw.decode("utf-8"), hashlib.sha256(raw).hexdigest()

    def proof_plan(self, final, ledger=None):
        if ledger and ledger.inventory():
            return
        # Retain small grouped sources only inside the final file stability window.
        # Larger projects fall back to rereading and checking the preflight digest.
        budget = (16 << 20) if final else 0
        for key in self.proof:
            if ledger and ledger.restore_rule(key):
                continue
            text, digest = self.read_rule(key)
            try:
                count = proof_size(text)
            except ValueError as exc:
                raise ValueError(f"{key}: {exc}") from exc
            require(count is not None, f"{key}: exhaustive domain exceeds {MAX_ROWS} rows")
            if ledger:
                ledger.note_rule(key, text, digest, count)
            keep = "group" in self.flows[key] and sys.getsizeof(text) <= budget
            if keep:
                budget -= sys.getsizeof(text)
            self.proof[key] = digest, count, text if keep else None

    def proof_flow(self, flow, digest):
        expected, count, _ = self.proof[flow["id"]]
        require(digest == expected, "contract changed after proof preflight")
        return dict(flow, count=count, seed=0, exhaustive=True)

    def conditions(self, flow):
        """What a scenario promises about each row, which the engine and its report must reflect."""
        if "scenario" not in flow:
            return flow
        scenario = self.scenario(flow)
        found = dict(flow, fresh=scenario.fresh, together=scenario.together)
        # Rows that measure take long and are never the same twice, so they repeat about once.
        return found if scenario.fresh else {"calls": 1 if scenario.measured else SCENARIO_CALLS, **found}

    def proof_receipt(self, before):
        identity = before[str(Path(self.engine))]
        if self.engine_hash is None or self.engine_hash[0] != identity:
            with open(self.engine, "rb") as source:
                self.engine_hash = identity, hashlib.file_digest(source, "sha256").digest()
        scope = b"full" if len(self.proof) == len(self.flows) else b"partial"
        receipt = hashlib.sha256(b"proof-harness/exhaustive/v2\0" + self.manifest_hash + self.engine_hash[1] + scope)
        # The bridge binds the command and watches. Include sources that need not be
        # runtime files, including every input of a shared build used by this proof.
        names = self.shared - {self.manifest.name}
        if self.trees:
            names.update(self.trees.files)
        shared_builds = set()
        for key in self.proof:
            if key in self.build_for:
                shared_builds.add(self.build_for[key])
            else:
                names.update(self.flows[key].get("sources", ()))
        for task in shared_builds:
            names.update(self.sources[task])
        receipt.update(len(names).to_bytes(8, "little"))
        for name in sorted(names):
            receipt.update(name.encode() + b"\0")
            with (self.root / name).open("rb") as source:
                receipt.update(hashlib.file_digest(source, "sha256").digest())
        return receipt

    def run(self, key, final):
        try:
            report = self.attempt(key, final)
        except ValueError as exc:
            if copies := self.copies(key):
                raise ValueError(f"{exc} ({copies})") from exc
            raise
        if report["status"] == "fail" and (copies := self.copies(key)):
            self.noted.setdefault(key, {})[copies] = False
        return report

    def copies(self, key):
        """What may be behind an error or a failure of a sequence of calls, if the project asked for several workers."""
        if self.flows[key].get("jobs", 1) != 1 and sequence(self.read_rule(key)[0]) is not None:
            return "jobs lets several copies of the application run at once, and they share its files, ports and databases"
        return None

    def attempt(self, key, final):
        flow = self.flows[key]
        source = (self.root / flow["contract"]).read_bytes()
        digest = hashlib.sha256(source).hexdigest()
        text = source.decode("utf-8", "replace")  # The engine refuses invalid text.
        # The clock reads its time from JSON rows.
        values = self.tell(key, text) or "clock" in flow
        try:
            return self.exchange(flow, digest, final, values, text)
        except ValueError as exc:
            if driven(flow) and key in self.hosts:  # Its driver may have been stopped before it could clean up.
                with suppress(*ERRORS):
                    close(self.hosts.pop(key))
            if values or self.timeout_ms or not raises(str(exc)) or not ("call" in flow or "hook" in flow):
                raise
            # Binary rows cannot carry an application error. Name the input that raised it,
            # but never let a second attempt turn the first one into a pass.
            with suppress(*ERRORS):
                self.contracts.pop(key, None)
                report = self.exchange(flow, digest, final, True, text)
                if report["status"] == "fail":
                    return report
            raise

    def run_beside(self, key, ledger):
        """Run one flow while others run, with its own engine process and log."""
        own = copy(self)
        own.hosts, own.launches = OrderedDict(), None
        try:
            with own.following([key], ledger) as remember:
                outcomes = {key: own.run(key, True)}
                remember(outcomes)
        except ERRORS as exc:
            for host in own.hosts.values():
                try:
                    close(host)
                except ERRORS as stop:
                    raise ValueError(f"{exc} ({stop})") from exc
            raise
        for host in own.hosts.values():
            close(host)
        return outcomes

    def exchange(self, flow, digest, final, values, text):
        key = flow["id"]
        flow = self.conditions(flow)
        host = self.host(flow, values)
        if key not in self.contracts or self.contracts[key][0] != digest:
            info = ask(host, op="layout")
            require(info.keys() == {"contract", "name", "inputs", "outputs", "pins", "sampled"},
                    "invalid layout fields")
            require(info["contract"] == digest, "contract changed during layout")
            name, inputs, outputs, pins = info["name"], info["inputs"], info["outputs"], info["pins"]
            require(type(inputs) is int and 1 <= inputs <= 256 and type(pins) is int and pins >= 0,
                    "invalid layout counts")
            require(isinstance(outputs, list) and 1 <= len(outputs) <= 256
                    and all(isinstance(n, str) and n.isascii() and n.replace(".", "").isidentifier()
                            for n in [name, *outputs])
                    and len(set(outputs)) == len(outputs), "invalid layout names")
            layout = shape(text)
            require(layout[:3] == (name, inputs, outputs), "the engine read another rule shape")
            self.contracts[key] = digest, pins, layout
        self.asked = time.monotonic()
        if self.proof is None:
            require(self.contracts[key][1] <= flow["count"], "count does not cover all pins")
            flow, more = self.widen(flow, text, digest, self.contracts[key][2], final)
            report = ask(host, op="run", seed=flow["seed"], final=final, **{"count": flow["count"], **more})
        else:
            flow = settled(self.proof_flow(flow, digest), self.contracts[key][2].threads)
            asked = {name: flow[name] for name in ("fresh", "calls") if flow.get(name)}
            report = ask(host, op="run", count=flow["count"], seed=0, exhaustive=True, final=final, **asked)
        # Only a final run starts its own process. A preview can owe fewer calls.
        verify(report, flow, digest, self.contracts[key][2], final, alone=final)
        self.note([key], host.folder)
        return report

    def prepare_batch(self, keys, final):
        require(len(keys) <= 4096, "batch exceeds 4096 flows")
        body = bytearray(b"[")
        expected = []
        values = False
        for key in keys:
            flow = self.conditions(self.flows[key])
            if self.proof is not None and self.proof[key][2] is not None:
                digest, count, text = self.proof[key]
                self.proof[key] = digest, count, None
            else:
                text, digest = self.read_rule(key)
            layout = shape(text)
            values = self.tell(key, text) or values or "clock" in flow
            require(self.plans[key] == self.plans[keys[0]], f"{key}: group actions or named inputs differ")
            if expected:
                previous = expected[0][2]
                require(layout[1] == previous[1] and len(layout[2]) == len(previous[2]),
                        f"{key}: group input or output width differs")
                body.extend(b",")
            item = dict(source=text, count=flow["count"], seed=flow["seed"])
            if self.proof is None:
                flow, more = self.widen(flow, text, digest, layout, final)
                item.update(more)
            else:
                flow = settled(self.proof_flow(flow, digest), layout.threads)
                item.update(count=flow["count"], seed=0, exhaustive=True)
                item.update((name, flow[name]) for name in ("fresh", "calls") if flow.get(name))
            body.extend(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode())
            require(len(body) < 16 << 20, "batch exceeds 16 MiB")
            expected.append((flow, digest, layout))
        body.extend(b"]")
        return bytes(body), expected, values

    def batch(self, keys, final, prepared=None):
        body, expected, values = prepared if prepared is not None else self.prepare_batch(keys, final)
        if len(self.hosts) == MAX_HOSTS:
            close(self.hosts.popitem(last=False)[1])
        first = self.flows[keys[0]]
        builtin = "call" in first or "hook" in first
        values = builtin and values
        options = ("--pipeline",) if builtin and self.proof is not None else ()

        def attempt(values):
            command = self.command(first, "batch", *options, values=values)
            self.asked = time.monotonic()
            with scratch() if driven(first) or self.crowded(first) else nullcontext() as folder:
                process = _run_engine(command, self.root / first["cwd"], body, self.surroundings(first, folder))
                self.note(keys, folder)
            reports = batch_reports(process, expected, *([True] if values else []))
            self.values.update(dict.fromkeys(keys, values))
            return reports

        try:
            reports = attempt(values)
        except ValueError as exc:
            if values or not builtin or not raises(str(exc)):
                raise
            reports = None
            with suppress(*ERRORS):
                reports = attempt(True)
            if not reports or all(report["status"] == "pass" for report in reports):
                raise
        # A completed batch still supplies only provisional evidence on recheck.
        return {key: dict(report, final=final) for key, report in zip(keys, reports)}

    def check(self, selected, final, fallback, summary=False, changed=(), *, prove=False, fresh=False):
        recent, self.recent = self.recent, None
        if self.trees:
            edits = self.trees.scan(selected, stamp)
            if edits:
                recent = None
            for key in list(self.hosts):
                if not edits.isdisjoint(self.trees.for_flow[key]):
                    close(self.hosts.pop(key))
        if not self.checkpoints or self.checkpoints.isdisjoint(selected):
            return self._check(selected, final, fallback, summary, changed, prove)
        from .checkpoint import Checkpoint, ResidentPass, invalidate, location, open_ledger
        if prove and final:
            remember = (summary and os.name == "posix" and
                        len(self.checkpoints) == len(self.flows) == len(selected))
            with open_ledger(self.manifest) as db:
                reason = "forced" if fresh else "fallback" if fallback else None
                ledger = Checkpoint(db, self, selected, reason)
                try:
                    if recent and remember and not reason:
                        while self.hosts:
                            close(self.hosts.popitem()[1])
                        result = recent.reuse(ledger)
                        if result is not None:
                            self.recent = recent
                            if used := self.verified(selected):
                                result["plugins"] = used
                            return result
                    del recent
                    result = self._check(selected, final, fallback, summary, changed, prove, ledger)
                    ledger.finish(result)
                    if remember and result["status"] == "pass" and not ledger.unstored and not ledger.servers:
                        self.recent = ResidentPass(ledger, result)
                except ERRORS:
                    # Misses and forced refreshes are removed before launch.
                    # A preflight error cannot revoke unrelated proven inputs.
                    self.failed_check = None
                    self.proof = None
                    raise
                return result
        del recent
        result = self._check(selected, final, fallback, summary, changed, prove)
        if result["status"] in ("fail", "error") and location(self.manifest).exists():
            with open_ledger(self.manifest) as db:
                invalidate(db, (k for k, r in result["reports"].items() if r["status"] != "pass"))
        return result

    def _check(self, selected, final, fallback, summary, changed, prove, ledger=None):
        self.programs, self.noted, self.found = {}, {}, {}
        used = self.verified(selected)
        self.proof = dict.fromkeys(selected) if prove else None
        if final:
            # Build products can be absent until the compiler returns.
            before = self.release_files(before_build=bool(self.build_for))
            if ledger:
                ledger.stamps = before
        if prove:
            self.proof_plan(final, ledger)
        if final:
            if prove:
                receipt = self.proof_receipt(before)
            while self.hosts:
                close(self.hosts.popitem()[1])
        if ledger:
            ledger.start()
        if self.build_for:
            try:
                tasks = self.prepare(selected, final or fallback, changed, ledger)
                if final or len(tasks) > 1:
                    expected = before if final else {}
                    for task in tasks:
                        # Shared files must have the same identity after every selected build.
                        for file, identity in self.built[task].outputs.items():
                            require(expected.setdefault(file, identity) == identity,
                                    f"file changed between builds: {file}")
                    if final:
                        self.release_files(expected=expected)
                    else:
                        unchanged(expected)
                if not final and tasks:
                    for cwd, name in self.programs:
                        check_program(cwd, name, self.programs)
            except ERRORS:
                self.built.clear()
                raise
        if ledger:
            ledger.plan(selected)
        groups = {}
        for key in selected:
            groups.setdefault(self.flows[key].get("group", (key,)), []).append(key)
        reports = {}
        states = set()
        schedules = {}
        kept, named = Counter(), {}
        rows = checks = completed = 0

        def collect(outcomes, keys):
            nonlocal rows, checks, completed
            for key in keys:
                reused = ledger is not None and key in ledger.hits
                report = ledger.previous(key) if reused else outcomes[key]
                if reused:
                    self.noted[key] = report.pop("notes", {})
                state = report["status"]
                states.add(state)
                if key in self.found:
                    report["request"].pop("rows", None)  # They are only for a replay.
                if "schedules" in report:
                    schedules[key] = report["schedules"]
                if (found := report.get("kept")) is None:
                    kept["unknown"] += 1
                else:
                    kept["unread" if found["unread"] else "changed" if found["changed"] else "nothing"] += 1
                    named.update(dict.fromkeys(found["changed"] + found["unread"]))
                if prove:
                    if not reused:
                        require(report["request"].get("exhaustive") is True, "incomplete exhaustive request")
                        if ledger:
                            notes = self.noted.get(key, {})
                            if lost := [note for note, stored in notes.items() if stored not in (True, "chosen")]:
                                ledger.unstored[key] = lost[0]
                                ledger.misses.pop(key, None)
                            ledger.observe(key, report, notes)
                    if final:
                        receipt.update(key.encode() + b"\0")
                        for field in ("contract", "worker", "inputs", "observations"):
                            receipt.update(report[field].encode())
                    completed += 1
                if summary or prove:
                    rows += report["rows"] if reused else report.get("executed", 0)
                    checks += report.get("checks", 0)
                    if summary and state == "pass":
                        continue
                reports[key] = report

        pending = None
        beside = {}

        def check_group(keys, following=None):
            nonlocal pending
            requested = keys
            try:
                if ledger and ledger.hits:
                    require(len(keys) <= 4096, "batch exceeds 4096 flows")
                    require(self.flows[keys[0]].get("group") not in ledger.incompatible,
                            "group input or output width differs")
                    keys = [key for key in requested if key not in ledger.hits]
                if keys and keys[0] in beside:
                    collect(beside[keys[0]].result(), requested)
                    return
                with self.following(keys, ledger) as remember:
                    if pending is not None or following:
                        # Consume preparation errors at this group's turn, before scheduling more.
                        try:
                            prepared = pending.result() if pending else self.prepare_batch(keys, final)
                        finally:
                            pending = None
                        if following:
                            pending = pool.submit(self.prepare_batch, following, final)
                        outcomes = self.batch(keys, final, prepared)
                    elif len(keys) > 1:
                        outcomes = self.batch(keys, final)
                    elif keys:
                        key = keys[0]
                        outcomes = {key: self.run(key, final)}
                    else:
                        outcomes = {}
                    remember(outcomes)
                collect(outcomes, requested)
            except ERRORS as exc:
                states.add("error")
                for key in keys:
                    self.built.pop(self.build_for.get(key), None)
                    reports[key] = {"status": "error", "reason": str(exc)}
                    if key in self.hosts:
                        try:
                            close(self.hosts.pop(key))
                        except ERRORS as stop:
                            reports[key]["reason"] += f" ({stop})"

        if final and len(selected) >= 2 * PREFETCH_MIN and len(groups) > 1 and not (ledger and ledger.hits):
            pool = None
            with ExitStack() as stack:
                for keys, following in pairwise(chain(groups.values(), ((),))):
                    if PREFETCH_MIN <= len(keys) <= 4096 and PREFETCH_MIN <= len(following) <= 4096:
                        if pool is None:
                            from concurrent.futures import ThreadPoolExecutor
                            pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
                        check_group(keys, following)
                    else:
                        check_group(keys)
        else:
            small = [key for key, *others in groups.values() if final and not others and not (ledger and key in ledger.hits)
                     and self.jobs(self.flows[key]) != 1
                     and (self.proof[key][1] if prove else self.flows[key]["count"]) <= BESIDE]
            with ExitStack() as stack:
                if len(small) > 1:
                    from concurrent.futures import ThreadPoolExecutor
                    pool = stack.enter_context(ThreadPoolExecutor(min(len(small), BESIDE_MOST)))
                    stack.callback(pool.shutdown, cancel_futures=True)
                    beside.update((key, pool.submit(self.run_beside, key, ledger)) for key in small)
                for keys in groups.values():
                    check_group(keys)
        if final:
            self.release_files(expected=before)
            self.guard_manifest()
        elif self.trees:
            self.trees.guard(stamp)
        full = len(selected) == len(self.flows)
        asked = self.found or any("branches" in self.flows[key] for key in selected)
        branches = self.branches(reports, selected) if final and asked else None
        if branches and any(report["status"] == "error" for report in reports.values()):
            states.add("error")
        if states == {"pass"}:
            status = ("pass" if final else "preview") if full else "partial"
        else:
            status = "fail" if "fail" in states and "error" not in states else "error"
        result = {"status": status, "full": full, "final": final, "fallback": fallback}
        measured = self.measured(selected) if status != "error" else []
        if prove and status != "error":
            require(completed == len(selected) and rows == sum(n for _, n, _ in self.proof.values()),
                    "incomplete proof scope")
            # A race detector or a random delay cannot show that nothing else would have gone wrong, nor can an order of round
            # trips that hold more than one step.
            sampled = [key for key in selected if "switches" not in schedules.get(key, {"switches": 0})
                       or {"sampled", "chosen"} & {*self.noted.get(key, {}).values()}]
            result.update(coverage="sampled" if sampled else "exhaustive")
            if sampled:
                result["sampled"] = sampled
            if states == {"pass"}:
                # Passes are left out of a summary, so say here how each flow met state that stays between rows.
                asked = (settled(self.proof_flow(self.conditions(self.flows[key]), self.proof[key][0]), key in schedules)
                         for key in selected)
                result["pairs"] = dict(Counter(repeats(flow)[1] or "fresh" for flow in asked))
                if final and not sampled and not measured:
                    result["proof_sha256"] = receipt.hexdigest()
        elif status != "error":
            result["coverage"] = "sampled"
        if measured:
            result.update(coverage="measured", measured=measured, machine=machine())
        if final and states == {"pass"}:
            # What the application's global data still held after its last call. Only "nothing" is a claim.
            result["kept"] = {**kept, **({"names": list(named)} if named else {})}
        if schedules and status != "error":
            result["schedules"] = {"count": sum(found["count"] for found in schedules.values())}
            if known := [found["switches"] for found in schedules.values() if "switches" in found]:
                result["schedules"]["switches"] = min(known)
            for name in ("stops", "pairs", "starts"):
                if counts := [found[name] for found in schedules.values() if name in found]:
                    result["schedules"][name] = {part: sum(count[part] for count in counts) for part in ("tried", "of")}
        if self.found and status != "error":
            result["inputs"] = {name: sum(getattr(found, name) for found in self.found.values())
                                for name in ("literals", "left", "bred")}
            if held := [most for key in self.found if (most := largest(self.flows[key]))]:
                result["inputs"]["most"] = min(held)
            if unread := self.unread():
                result["inputs"]["unread"] = shorten(unread)
        if branches and self.found:
            result["branches"] = branches
        if summary or prove:
            result.update(flows=len(selected), rows=rows, checks=checks)
        result["reports"] = {k: reports[k] for k in selected if k in reports} if reports else {}
        if final and (full or prove) and status == "fail":
            # Detach evidence from the mutable reply and keep the engine's exact record format.
            self.failed_check = before, {
                key: json.dumps(self.record(key, r), sort_keys=True).encode()
                for key, r in reports.items() if r["status"] == "fail"
            }, self.programs
        if notes := {key: sorted(self.noted[key]) for key in selected if self.noted.get(key)}:
            result["notes"] = notes
        if used:
            result["plugins"] = used
        # Only a scoped replay needs the selection. Source text and per-request
        # plans can be released as soon as the verdict has been assembled.
        self.proof = dict.fromkeys(selected) if self.failed_check and not full else None
        return result

    def record(self, key, report):
        """A failure as the engine reported it."""
        kept = {name: value for name, value in report.items() if name != "final"}
        if key in self.found and (rows := self.found[key].rows):
            kept["request"] = {**kept["request"], "rows": rows}
        return kept

    def branches(self, reports, selected):
        """Name the branches that no flow reached. A flow that asks for all of them is an error if one is left."""
        from .inputs import missed
        left, untold, limits, unknown = missed(self.found, self.root)
        for key in selected:
            if reports.get(key, {"status": "pass"})["status"] != "pass":
                continue
            asked, found = "branches" in self.flows[key], self.found.get(key)
            mine, hidden = ([said for said, keys in items.items() if key in keys] for items in (left, untold))
            reason = None
            if found and isinstance(found.branches, str):
                reason = found.branches
            elif asked and not found:
                reason = "every input can be listed, so prove the rule instead of asking for all branches"
            elif asked and key in unknown:
                reason = "the caller cannot say which branches ran"
            elif asked and mine:
                reason = f"no input reached {'; '.join(shorten(mine))}"
            elif asked and hidden:
                reason = f"the language does not tell which branches ran: {'; '.join(shorten(hidden))}"
            if reason:
                reports[key] = {"status": "error", "reason": reason}
        return {"unreached": len(left), **({"names": shorten([*left])} if left else {}),
                **({"untold": shorten([*untold])} if untold else {}), **({"limits": limits} if limits else {}), "unknown": len(unknown)}

    def replay(self, key, budget):
        require(self.failed_check and string(key) and key in self.failed_check[1],
                "select a failed ID from the last full check or proof")
        files, records, self.programs = self.failed_check
        flow = self.flows[key]
        self.release_files(expected=files)
        with scratch() as folder:
            record = folder.absolute() / "record.json"
            record.write_bytes(records[key])
            args = ["shrink" if budget else "replay", self.root / flow["contract"], str(record)]
            if budget:
                args.extend(["--budget", str(budget)])
            command = self.command(flow, *args, values=self.values.get(key, False))
            process = _run_engine(command, self.root / flow["cwd"], env=self.outside(folder) if driven(flow) else None)
        self.release_files(expected=files)
        self.guard_manifest()
        reply = parse(process.stdout)
        if process.returncode == 2 and reply.get("status") == "error":
            raise ValueError(reply.get("reason", "replay failed"))
        require(process.returncode == 1 and reply.get("status") == "fail",
                f"expected a reproduced failure, got engine exit {process.returncode}")
        original = parse(records[key])
        text, digest = self.read_rule(key)
        require(digest == original["contract"], "contract changed during replay")
        if budget:
            layout = shape(text)
            verify_shrink(reply, original["first"], budget, layout.outputs, layout.threads)
            return {**reply, "id": key, "final": False}
        # A new process gets a new PID. Compare all other fields, including JSON types.
        pid = reply.get("pid")
        require(type(pid) is int and 0 < pid < 2**32, "invalid replay pid")
        reply["pid"] = original["pid"]
        again = parse(json.dumps(reply).encode())
        # What the application kept is not part of the failure, and may have other names every time.
        for report in (original, again):
            report.pop("kept", None)
        if "switches" not in original.get("schedules", {"switches": 0}) or self.measured([key]):
            # Neither a sampled schedule nor a measurement comes back. The engine ran the same rows until one failed.
            require(all(again[k] == original[k] for k in ("worker", "contract", "inputs", "request")),
                    "replay report changed")
            return {"status": "fail", "id": key, "final": False, **reply["first"]}
        if re.search(r"(?m)^[^\S\n]*see\b", text):
            # A generated value differs every time. The engine has compared everything else.
            for report in (original, again):
                del report["observations"], report["first"]["values"]
        require(json.dumps(again, sort_keys=True) == json.dumps(original, sort_keys=True), "replay report changed")
        return {"status": "fail", "id": key, "final": False, **reply["first"]}

    def dispatch(self, req):
        op = req.get("op")
        if op in ("check", "recheck", "prove"):
            self.failed_check = None
        self.guard_manifest()
        keys = set(req)
        if op == "replay" and keys - {"budget"} == {"op", "id"}:
            budget = req.get("budget")
            require("budget" not in req or type(budget) is int and 1 <= budget <= 4096,
                    "budget must be an integer from 1 to 4096")
            return self.replay(req["id"], budget)
        if op == "discover" and keys in ({"op"}, {"op", "id"}, {"op", "path"}):
            selected = self.flows
            if "id" in req:
                require(string(req["id"]) and req["id"] in self.flows, "unknown id")
                selected = [req["id"]]
            if "path" in req:
                name = path(req["path"], self.root, dependency=True)
                if name not in self.shared:
                    selected = self.affected(name)
            entries = [{k: self.flows[key][k] for k in ("id", "contract", "dependencies")}
                       for key in selected]
            if "id" in req:
                schema = self.inspect(req["id"])["schema"]
                fields = schema["fields"]
                entries[0]["domain_rows"] = domain_size((d["lo"], d["hi"]) for d in schema["inputs"])
                for name in ("trees", "checkpoint"):
                    if name in self.flows[req["id"]]:
                        entries[0][name] = self.flows[req["id"]][name]
                if "hook" in self.flows[req["id"]]:
                    entries[0]["hook"] = self.flows[req["id"]]["hook"]["target"]
                entries[0]["observations"] = [f["name"] for f in fields if f["output"]]
            return {"flows": entries, "global": self.global_names}
        if op == "get" and keys == {"op", "id", "observation"}:
            key = req["id"]
            require(string(key) and key in self.flows and string(req["observation"]), "invalid selector")
            info = self.inspect(key)
            found = observation(info, req["observation"])
            if "." in req["observation"]:
                # Every action can change what a step observes, so the whole rule defines it.
                found["definitions"], digest = self.read_rule(key)
                require(digest == info["contract"], "contract changed during inspection")
            return {"id": key, **found}
        summary = req.get("summary", False)
        require(type(summary) is bool, "summary must be a boolean")
        exhaustive = False
        options = {}
        if op == "prove" and "fresh" in keys:
            require(type(req["fresh"]) is bool, "fresh must be a boolean")
            options["fresh"] = req["fresh"]
            keys.remove("fresh")
        if op == "recheck" and "exhaustive" in keys:
            exhaustive = req["exhaustive"]
            require(type(exhaustive) is bool, "exhaustive must be a boolean")
            keys.remove("exhaustive")
        if op == "check" and keys - {"summary"} == {"op"}:
            return self.check(self.flows, True, False, summary)
        if op == "prove" and keys - {"summary"} == {"op"}:
            return self.check(self.flows, True, False, summary, prove=True, **options)
        if op in ("recheck", "prove") and keys - {"summary"} == {"op", "paths"}:
            changed = set(paths(req["paths"], self.root, dependency=True))
            require(changed, "supply at least one changed path")
            matches = {name:self.affected(name) for name in changed}
            fallback = any(name in self.shared or not ids for name, ids in matches.items())
            selected = self.flows if fallback else sorted(
                {key for ids in matches.values() for key in ids}, key=self.order.__getitem__)
            if op == "prove":
                return self.check(selected, True, fallback, summary, prove=True, **options)
            return self.check(selected, False, fallback, summary, changed, prove=exhaustive)
        raise ValueError("unsupported operation or request fields")


@cancellation()
def serve(engine, manifest):
    try:
        project = Project(engine, manifest)
    except ERRORS as exc:
        print(exc, file=sys.stderr)
        return 2
    code = 0
    try:
        for line in sys.stdin.buffer:
            try:
                result = project.dispatch(parse(line))
            except ERRORS as exc:
                result = {"status": "error", "reason": str(exc)}
            print(json.dumps(result, separators=(",", ":")), flush=True)
    finally:
        for host in project.hosts.values():
            try:
                close(host)
            except ERRORS as exc:
                print(exc, file=sys.stderr)
                code = 2
    return code
