"""Control what surrounds the application: its files, environment, clock, programs and other services."""
from contextlib import ExitStack, closing
from importlib import import_module
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

if __package__:
    from .folders import FOLDER, place
    from .observe import LIMIT, Absent, Body, look, named, require, resolve, seconds, settle, text
    from .plugins import HOME
    from .steps import KINDS, kind, used
else:
    from folders import FOLDER, place
    from observe import LIMIT, Absent, Body, look, named, require, resolve, seconds, settle, text
    from plugins import HOME
    from steps import KINDS, kind, used

STEPS = {"run": {"stdin", "env", "files", "id", "error", "take", "within"},
         "service": {"on", "new", "take", "until", "within", "replies"},
         "clock": set()}
# Work that is due within this many seconds after the last answer is looked for, unless a scenario says otherwise.
LATE = 3600
# The engine gives up an answer from outside after so many seconds. See engine/time/src/advance.rs.
PATIENCE = 5
# The project names a file here for what a result must say, and the engine it runs. The application sees neither.
NOTES, ENGINE = "PROOF_HARNESS_NOTES", "PROOF_HARNESS_ENGINE"
# And here the log of what the application's programs read, for a pass that may be stored. See tracking.py.
LOG = "PROOF_HARNESS_LOG"


def note(message, stored=False, sampled=False, rule=None):
    """Say something in the result of the rule, or of every rule of its group. Its pass is only stored if that is `stored`
    too, because it is then said again. Anything else is something the proof could not do. `sampled` may hide a fault of the
    application. Both together are a fixed choice of cases, which another run would make again."""
    if path := os.environ.get(NOTES):
        value = ("chosen" if stored else "sampled") if sampled else stored
        with open(path, "a", encoding="utf-8") as file:
            file.write(json.dumps([message, value, *([rule] if rule else ())]) + "\n")


def tell(**what):
    """Tell who reads the log what this driver did itself."""
    if log := os.environ.get(LOG):
        with open(log + ".notes", "a", encoding="utf-8") as file:
            file.write(json.dumps(what) + "\n")


def looked(paths):
    """Tell what is at each of these paths, where this driver itself looked for a program to start."""
    if not os.environ.get(LOG):
        return
    for path in paths:
        if path in _looked:
            continue
        _looked.add(path)
        try:
            at = os.stat(path)
            info = at.st_dev & 2**64 - 1, at.st_ino, at.st_size, at.st_mtime_ns, at.st_ctime_ns, at.st_mode, 0
        except OSError as exc:
            info = 0, 0, 0, 0, 0, os.path.lexists(path) | os.path.lexists(os.path.realpath(path)) << 1, exc.errno
        tell(looked=[time.time_ns(), info, path, os.path.realpath(path)])


_looked = set()


def sibling(name):
    return import_module(f"{__package__}.{name}" if __package__ else name)


def flat(steps):
    """Every step, with those inside a together step."""
    for step in steps:
        if "together" in step:
            yield from (inner for group in step["together"] for inner in group)
        else:
            yield step


def isolated(start, cache=None):
    """Keep Python from loading stale bytecode. -E and -I ignore the prefix inherited from the bridge.

    A driver that starts many programs gives them its own empty cache, so only the first compiles."""
    argv = start["args"]
    if re.fullmatch(r"python[0-9.tw]*(?:\.exe)?", Path(argv[0]).name.lower()):
        options = ["-X", f"pycache_prefix={cache}"] if cache else ["-B", "-X", f"pycache_prefix={Path(__file__).resolve()}"]
        # The engine forbids bytecode in the environment, and an empty cache would then stay empty.
        env = {name: value for name, value in start["env"].items() if not cache or name != "PYTHONDONTWRITEBYTECODE"}
        return dict(start, args=[argv[0], *options, *argv[1:]], env=env)
    return start


def error_or_observations(source, step, failed):
    if "error" in step and failed:
        named(source, step["error"])
    return [look(source, key) for key in step.get("take", [])]


class Folder:
    """A private folder. Reads never follow a link out of it."""

    def __init__(self, path):
        self.path = Path(path).resolve()

    def locate(self, name):
        parts = Path(name).parts
        require(parts and not os.path.isabs(name) and ".." not in parts, f"expected a file in the private folder: {name}")
        file = self.path.joinpath(*parts)
        require(file.parent.resolve().is_relative_to(self.path), f"{name} leaves the private folder")
        return file

    def clear(self):
        for entry in os.scandir(self.path):
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)

    def write(self, name, content):
        file = self.locate(name)
        require(not file.is_symlink(), f"{name} is a link")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode())

    def read(self, name):
        file = self.locate(name)
        try:
            info = file.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        require(stat.S_ISREG(info.st_mode) and info.st_size <= LIMIT, f"{name} is not a regular file of up to 1 MiB")
        return file.read_bytes()

    def names(self):
        return sorted(Path(folder, name).relative_to(self.path).as_posix()
                      for folder, _, files in os.walk(self.path) for name in files)

    def observe(self, key):
        """PATH gives text, or null if the file is absent. PATH#POINTER reads JSON."""
        name, mark, rest = key.partition("#")
        return File(self, name).observe(rest if mark else "text")


class File:
    def __init__(self, folder, name):
        self.name, self.raw = name, folder.read(name)

    def observe(self, key):
        if self.raw is not None:
            return Body(self.raw).observe(key)
        if key in ("text", "raw"):
            return None
        raise Absent(f"{self.name} is absent")


class Ran:
    """A program that has finished."""
    headers = None

    def __init__(self, code, out, err, folder):
        self.code, self.out, self.err, self.folder = code, Body(out), Body(err), folder

    def observe(self, key):
        if key == "exit":
            return self.code
        if key == "files":
            return self.folder.names()
        if key.startswith("file:"):
            return self.folder.observe(key.removeprefix("file:"))
        return {"stdout": self.out, "stderr": self.err}[key].observe("text") if key in ("stdout", "stderr") \
            else self.out.observe(key)

    def problem(self):
        return self.err.raw[-2000:].decode(errors="replace")


class World:
    def __init__(self, plan, argv, library=None, home="."):
        self.plan, self.argv, self.library, self.home = plan, argv, library, Path(home)
        steps = list(flat([*plan.get("steps", ()), *(s for steps in plan.get("actions", {}).values() for s in steps)]))
        self.kinds = {name: kind(name) for name in used(steps)}
        self.clients = []  # Those of this case.
        self.http = any("http" in step for step in steps) or any(kind.serves for kind in self.kinds.values())
        # A scenario that only runs programs starts nothing else.
        self.serves = self.http or not (any("run" in step for step in steps) or any(kind.app for kind in self.kinds.values()))
        self.timed = "clock" in plan or any("clock" in step for step in steps)
        self.services, self.clock, self.port, self.begun = {}, None, None, False
        self.late, self.every = sibling("watch").period(plan.get("late", LATE if self.serves else 0))
        if self.every is None:
            # What a case leaves behind would otherwise come while a clock step of the next one passes.
            self.every = bool(plan.get("reuse")) and any(isinstance(step.get("clock"), dict) for step in steps)
        self.pid = self.unwatched = None
        require(self.serves or not self.late, "late needs an application that keeps running")
        self.places = {"{project}": os.getcwd()}
        self.database, self.hidden = {}, set()  # The address of the case's database and the variables behind it.
        self.files_seen, self.rule, self.cases, self.owed = {}, None, None, False
        self.proves({"rule": None, "count": 1, "widths": [], "repeats": 0})
        self.inputs = ()
        self.log, self.provided = os.environ.get(LOG), set()
        observed = {step["service"] for step in steps if "service" in step}
        missing = plan.get("services", {}).keys() - observed
        require(not missing, f"no step observes service {', '.join(sorted(missing))}")

    note = staticmethod(note)

    def __enter__(self):
        with ExitStack() as stack:
            stack.callback(self.answered, False)
            root = Path(stack.enter_context(TemporaryDirectory(prefix="", dir=place()))).resolve()
            (root / "dir").mkdir()
            self.folder = Folder(root / "dir")
            self.cache = root / "bytecode"
            self.places["{dir}"] = str(self.folder.path)
            if "services" in self.plan:
                self.services = sibling("services").start(self.plan["services"], lambda s: stack.enter_context(closing(s)))
                for service in self.services.values():
                    if found := re.search(r"\b127\.0\.0\.1:(\d+)", service.url):
                        self.provide("127.0.0.1", int(found[1]))
            if self.timed or self.late:
                try:
                    self.clock = stack.enter_context(sibling("clock").Clock(self.library, root))
                except ValueError as exc:
                    require(not self.timed, str(exc))
                    self.miss(str(exc))
            self.kinds = {name: stack.enter_context(closing(kind(self.plan.get(name, {}), self)))
                          for name, kind in self.kinds.items()}
            self.stack = stack.pop_all()
        return self

    def __exit__(self, kind, exc, trace):
        with self.stack:
            try:
                self.settled()
                if self.timed and kind is None and not any(part.clocked for part in self.kinds.values()):
                    self.clock.used()
                for part in self.kinds.values() if kind is None else ():
                    part.conclude()
            except ValueError as reason:
                # An unexpected call explains the failure that followed it.
                if exc is None or any(service.faults for service in self.services.values()):
                    raise reason from exc

    def expand(self, value):
        return re.sub(r"\{\w+\}", lambda match: self.places.get(match[0], match[0]), value)

    def expect(self, rows):
        for part in self.kinds.values():
            part.expect(rows)

    def begin(self, inputs):
        """Start a case from the declared state, once the previous case has nothing left unobserved."""
        self.settled()
        self.inputs, self.begun = inputs, True
        self.folder.clear()
        self.recompile()
        self.write(self.plan.get("files", {}), inputs, {})
        for service in self.services.values():
            service.begin(inputs)
        if "clock" in self.plan:
            self.clock.set(self.plan["clock"], inputs, {})
        elif self.clock:
            self.clock.release()

    def settled(self):
        if not self.begun:
            return
        for service in self.services.values():
            service.check()
        for (name, key), value in self.files_seen.items():
            require(File(self.folder, name).observe(key) == value, f"{name} changed after the last observation")
        for kind in self.kinds.values():
            kind.settled()
        if self.timed:
            self.clock.check()

    def abandon(self):
        """The application was stopped in the middle of a case, so nothing about that case can be checked, nor what earlier
        ones may still have begun."""
        self.begun = self.owed = False
        self.stopped()
        for service in self.services.values():
            service.abandon()

    def acts(self, reads=False):
        """The application is about to change state, so earlier readings of it are out of date."""
        self.files_seen.clear()
        for kind in self.kinds.values():
            kind.forget(reads)

    def write(self, files, inputs, replies):
        for name, content in files.items():
            self.folder.write(name, text(content, inputs, replies))

    def provide(self, host, port):
        """The application is given this address."""
        if self.log and (host, port) not in self.provided:
            self.provided.add((host, port))
            tell(host=host)
            for *_, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
                tell(place=address[:2])

    def environment(self, extra=None, inputs=(), replies=()):
        env = dict(os.environ)
        for name in (*self.hidden, NOTES, ENGINE, HOME, LOG, FOLDER):
            env.pop(name, None)
        env.update(self.database, **{service.env: service.url for service in self.services.values()})
        if self.clock:
            env.update(self.clock.environment(env))
        if self.log:
            env.update(sibling("clock").preload(self.library, env), PROOF_HARNESS_FILES=self.log)
        if self.timed:
            # The same rule must not change its answer with the machine's own time zone.
            env["TZ"] = "UTC"
        for scope in (self.plan.get("env", {}), extra or {}):
            for name, value in scope.items():
                if value is None:
                    env.pop(name, None)
                else:
                    env[name] = text(value, inputs, replies, self.expand)
        return env

    def server(self):
        """The environment of a long-running application. A reused one must not depend on a single case."""
        return self.environment(inputs=() if self.plan.get("reuse") else self.inputs)

    def start(self, argv, env, folder=os.curdir):
        """How to start a program of the application."""
        followed = self.clock or self.log
        start = isolated(sibling("clock").start(self.library, argv, env, folder) if followed else dict(args=argv, env=env), self.cache)
        return self.clock.follow(start) if self.clock else start

    def started(self, pid, program):
        tell(pid=pid, program=program)
        if self.timed:
            self.clock.loaded(pid)

    def serving(self, pid, port):
        """The application answers now. It has loaded everything that it starts with."""
        self.started(pid, self.argv[0])
        self.provide("127.0.0.1", port)
        self.pid, self.port = pid, port
        if self.late and not self.unwatched and not self.clock.follows(pid):
            self.miss("the application did not load Proof Harness's clock")

    def stopped(self):
        self.pid = None

    def miss(self, reason):
        """Late work cannot be found. That is an error if the scenario asks for it, and part of the result otherwise."""
        require("late" not in self.plan, f"late work cannot be watched: {reason}")
        self.unwatched = reason
        note(f"work after the last answer was watched for a moment only, because {reason}", sampled=True)

    def proves(self, rule):
        """The next cases belong to this rule, which says how many there are."""
        self.report()
        self.rule = rule["rule"]
        self.cases = sibling("watch").Late(rule["count"], rule["widths"], rule["repeats"], self.every, bool(self.plan.get("reuse")))

    def finish(self, again=False):
        """The case is over, so let everything happen that the application does within the hour, if this case is one of
        those that are watched. False if it cannot be watched at all."""
        for kind in self.kinds.values():
            kind.finish(again)
        if self.late and not self.unwatched:
            # What a case began that is not watched may still come after a later one, or after the last.
            self.owed = not self.cases.takes()
            if not self.owed:
                self.watch()
        for kind in self.kinds.values():
            kind.last(again)
        return bool(self.late) and not self.unwatched

    def watch(self):
        reason, silent, left, steps, trips = self.clock.move(self.pid, int(self.late * 10**9))
        if reason:
            self.miss(reason)
        self.unheard(silent)
        self.cases.spent(not reason and not left, steps, trips)

    def unheard(self, silent):
        if silent:
            self.unproved(f"{silent} did not answer the application within {PATIENCE} seconds, "
                          "so what the application does after that answer was not looked for")

    def unproved(self, reason):
        self.note(f"late work is not proved: {reason}", sampled=True)

    def conclude(self):
        """The last case is over. What it began, and the cases before it, may still come."""
        if self.owed and self.pid is not None and not self.cases.long:
            self.watch()
        self.report()

    def report(self):
        """Say for which cases of this rule late work was not watched."""
        if self.cases and self.late and not self.unwatched:
            for message, value in self.cases.notes(sibling("clock").TIMERS):
                note(message, stored=value != "sampled", sampled=value is not True, rule=self.rule)

    def answered(self, check=True):
        """The case is over, so every byte that the application sent must belong to an answer."""
        while self.clients:
            self.clients.pop().end(check)

    def changes(self, step):
        """Whether a step of its own kind can change what the application holds."""
        return any(self.kinds[name].changes(step) for name in self.kinds.keys() & step.keys())

    def time(self):
        """The case's time in whole milliseconds, or None without a declared clock."""
        now = self.clock.now() if self.timed else None
        return None if now is None else now // 10**6

    def step(self, step, inputs, replies):
        kinds = step.keys() & {*STEPS, *KINDS}
        require(len(kinds) == 1, f"unknown scenario step {sorted(step)}")
        kind = kinds.pop()
        if kind in self.kinds:
            return self.kinds[kind].step(step, inputs, replies)
        require(step.keys() <= {kind, *STEPS[kind]}, f"unknown field in {kind} step")
        return getattr(self, "do_" + kind)(step, inputs, replies)

    def recompile(self):
        """Forget modules compiled from the private folder. Two of them can share one name, size and second."""
        shutil.rmtree(self.cache / self.folder.path.relative_to("/"), ignore_errors=True)

    def app(self):
        """The program under test, whose relative files stay valid in the private folder."""
        return [os.path.abspath(part) if os.path.isfile(part) else part for part in map(self.expand, self.argv)]

    def do_run(self, step, inputs, replies):
        require(isinstance(step["run"], list) and step["run"], "run needs a list of arguments")
        require(step.get("take") or "id" in step, "run step needs observations")
        self.acts()
        self.write(step.get("files", {}), inputs, replies)
        argv = []
        for part in step["run"]:
            argv.extend(self.app() if part == "{app}" else [text(part, inputs, replies, self.expand)])
        within = seconds(step.get("within", 10))
        self.recompile()
        start = self.start(argv, self.environment(step.get("env"), inputs, replies), self.folder.path)
        with subprocess.Popen(**start, cwd=self.folder.path,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as app:
            try:
                out, err = app.communicate(text(step.get("stdin", ""), inputs, replies).encode(), within)
            except subprocess.TimeoutExpired:
                app.kill()
                raise ValueError(f"{argv[0]} did not finish within {within:g} seconds") from None
        self.started(app.pid, argv[0])
        ran = Ran(app.returncode, out, err, self.folder)
        take = step.get("take", [])
        if err and "stderr" not in (*take, step.get("error")):
            sys.stderr.buffer.write(err)
            sys.stderr.flush()
        if "exit" not in take and "error" not in step:
            require(app.returncode == 0, f"{argv[0]} ended with exit {app.returncode}")
        if "id" in step:
            replies[step["id"]] = ran
        result = error_or_observations(ran, step, app.returncode != 0)
        for key in take:
            if key.removeprefix("?").startswith("file:"):
                self.remember(key.removeprefix("?").removeprefix("file:").partition("#")[0], "raw")
        return result

    def remember(self, name, key):
        self.files_seen[name, key] = File(self.folder, name).observe(key)

    def do_service(self, step, inputs, replies):
        require(step["service"] in self.services, f"unknown service {step['service']!r}")
        service = self.services[step["service"]]
        if "replies" in step:
            require(step.keys() == {"service", "replies"}, "a step either sets replies or observes requests")
            service.prepare(step["replies"], inputs, replies)
            return []
        require(step.get("take"), "service step needs observations")

        def sample():
            return service.arrived(step, inputs, replies)

        source = settle(step, inputs, replies, sample) if "until" in step else sample()
        result = [look(source, key) for key in step["take"]]
        for request in source:
            request.selected = True
        return result

    def do_clock(self, step, inputs, replies):
        value = step["clock"]
        self.acts()
        ahead = isinstance(value, dict)
        if ahead:
            require(value.keys() == {"plus"}, "expected a time or {plus: SECONDS}")
            nanos = self.clock.span(resolve(value["plus"], inputs, replies))
            if nanos < 0 or self.pid is None:
                self.clock.turn(nanos)
            else:
                reason, silent, left, *_ = self.clock.move(self.pid, nanos, whole=True)
                require(not reason, f"the timers due in this time cannot be fired: {reason}")
                self.unheard(silent)
                if left:
                    note(f"the time that a clock step passes is not proved: the application sets more timers than the "
                         f"{sibling('clock').TIMERS:,} that are run for one proof, so those that repeat fired less often", sampled=True)
        else:
            self.clock.set(value, inputs, replies)
        for kind in self.kinds.values():
            kind.moved(ahead)
        return []
