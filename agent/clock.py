"""Control the clocks and timers of an application, and refuse a program that did not take them."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from importlib import import_module
import json
import mmap
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time

if __package__:
    from .folders import JAVAS, behind, place
    from .observe import Number, require, resolve, text
else:
    from folders import JAVAS, behind, place
    from observe import Number, require, resolve, text

RECORDS, TEXT = 1 << 15, 1008
SIZE = 1024 * (RECORDS + 1) + (1 << 19)
LOADED, STARTED = 1, 2
# How many timers of the application are fired in one move, and in all clock steps of a proof together. A clock step
# beyond that still gets a few.
TIMERS, FEW = 3_000_000, 300
# Where the shared file keeps each value. See engine/time/src/page.rs.
NANOS, READS, NEXT, LIVE, DOUBTS = 8, 16, 24, 40, 44
# What engine/clock/src/direct.rs fills: a path, two lists of words, then the paths it looked at.
PATH, WORDS, ROOM = 1024, 4096, 1 << 18
SEEN = PATH + 2 * 8 * WORDS
WHY = ("it has more threads, programs or connections than Proof Harness follows", "it uses a timer that cannot be fired early",
       "one of its threads did not wake", "it never rests",
       "it started a program that Proof Harness cannot follow, such as one that macOS protects",
       "one of its threads waits for something that Proof Harness does not know, so it may still work",
       "a service of the system has not answered its question")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def nanoseconds(value):
    """A number is seconds since 1970. Text is ISO 8601, in UTC unless it says otherwise."""
    if isinstance(value, str):
        require(not re.search(r"[.,]\d{7}", value), f"{value!r} is finer than a microsecond")
        at = datetime.fromisoformat(value)
        at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at
        result = (at - EPOCH) // timedelta(microseconds=1) * 1000
    else:
        require(type(value) in (int, float, Number, Decimal), "expected a time as seconds or ISO 8601 text")
        exact = Decimal(str(value)) * 10**9
        result = int(exact)
        require(result == exact, f"{value} is finer than a nanosecond")
    require(0 <= result < 2**63, f"the clock cannot show {value!r}")
    return result


class Tracer:
    """The process that follows an application on Linux. It holds every timer that the application waits for."""

    def __init__(self, engine, path):
        self.command = engine, "trace", path
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        ready = self.process.stdout.readline()
        # Why Proof Harness cannot follow a program here, or None.
        self.missing = None if ready == "ready\n" else json.loads(ready or '{"reason": "the engine stopped"}')["reason"]

    def move(self, pid, nanos, whole, most):
        print(pid, nanos, int(whole), most, file=self.process.stdin, flush=True)
        *numbers, silent = self.process.stdout.readline().rstrip("\n").split(" ", 5)
        return *map(int, numbers), silent

    def close(self):
        """What it still follows ends with it."""
        self.process.stdin.close()
        self.process.stdout.close()
        self.process.wait()


def preload(library, env):
    """The variables that load the library into a program and into everything it starts."""
    name, library = "DYLD_INSERT_LIBRARIES" if sys.platform == "darwin" else "LD_PRELOAD", os.path.abspath(library)
    others = [part for part in env.get(name, "").split(":") if part not in ("", library)]
    libraries = ":".join([library, *others])
    return {name: libraries, "PROOF_HARNESS_LIBRARY": libraries}


def search(name, env, folder):
    """Where the system finds a program, and every place it looks at on the way."""
    looked = []
    for part in [""] if os.sep in name else os.get_exec_path(env):
        looked.append(os.path.join(os.path.abspath(folder), part, name))
        if os.path.isfile(looked[-1]) and os.access(looked[-1], os.X_OK):
            return looked[-1], looked
    return None, looked


def start(library, argv, env, folder=os.curdir):
    """What to start for a command, with its arguments and environment, as subprocess takes them.

    macOS takes the library away from its own programs. One that only starts another is left out."""
    name, looked = search(argv[0], env, folder)
    how = dict(args=argv, env=env)
    if sys.platform == "darwin" and name:
        how, more = instead(library, name, argv, env, folder)
        looked += more
    if os.environ.get("PROOF_HARNESS_LOG"):
        # A program that is put into one of these places would run instead.
        import_module(f"{__package__}.outside" if __package__ else "outside").looked(looked)
    return how


def instead(library, name, argv, env, folder):
    if (real := behind(name)) != name:
        return dict(args=[real, *argv[1:]], env=env), [real, JAVAS]
    import ctypes

    # The answer refers to the words it was given, so all of them stay here until it is read.
    room, name = ctypes.create_string_buffer(ROOM), os.fsencode(name)
    lists = [(ctypes.c_char_p * (len(words) + 1))(*map(os.fsencode, words))
             for words in (argv, [f"{key}={value}" for key, value in env.items()])]
    within = os.open(folder, os.O_RDONLY)
    try:
        found = ctypes.CDLL(os.path.abspath(library)).proof_harness_direct(
            room, ctypes.c_size_t(ROOM), within, name, *lists)
    finally:
        os.close(within)
    require(found >= 0, "the clock library is of another version. Rebuild Proof Harness")
    looked = [os.fsdecode(path) for path in room.raw[SEEN:].split(b"\0\0", 1)[0].split(b"\0") if path]
    if not found:
        return dict(args=argv, env=env), looked
    args, env = ([os.fsdecode(word) for word in iter(iter((ctypes.c_char_p * WORDS).from_buffer(room, at)).__next__, None)]
                 for at in (PATH, PATH + 8 * WORDS))
    return dict(args=args, env=dict(word.split("=", 1) for word in env), executable=os.fsdecode(room.value)), looked


class Clock:
    """One file holds the time and a log of every program the application ran. See engine/clock."""

    def __init__(self, library, folder):
        require(sys.platform in ("darwin", "linux"), "a clock needs macOS or Linux")
        require(library and os.path.isfile(library), "the clock library is missing. Rebuild Proof Harness")
        self.library, self.path = os.path.abspath(library), str(Path(folder) / "clock")
        with open(self.path, "xb+") as file:
            file.truncate(SIZE)
            file.write(b"RFCLOCK2")
            file.flush()
            self.page = mmap.mmap(file.fileno(), SIZE)
        self.at, self.loads, self.waiting, self.checked = 0, {}, {}, set()
        self.mover = self.tracer = None
        self.left = TIMERS
        self.release()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.tracer:
            self.tracer.close()
        self.page.close()

    def missing(self):
        """Why Proof Harness can only control the clock of a program that loads its library, or None."""
        if sys.platform != "linux":
            return None
        if self.tracer is None:
            self.tracer = Tracer(os.path.join(os.path.dirname(self.library), "proof-harness"), self.path)
        return self.tracer.missing

    def environment(self, env):
        return dict(preload(self.library, env), PROOF_HARNESS_CLOCK=self.path)

    def follow(self, start):
        """Start this command under the tracer of Linux, if it can be started at all."""
        name = start["args"][0]
        if sys.platform != "linux" or self.missing() or os.sep not in name and not search(name, start["env"], os.curdir)[0]:
            return start
        return dict(start, args=[*self.tracer.command, "--", *start["args"]])

    def set(self, value, inputs=(), replies=()):
        """Show a declared time. A list is joined as text, so a case can give part of a date."""
        self.write(nanoseconds((text if isinstance(value, list) else resolve)(value, inputs, replies)))

    def span(self, value):
        """Nanoseconds from a number of seconds, if the clock can still show that time."""
        require(type(value) in (int, float, Number, Decimal), "expected a number of seconds")
        nanos = int(Decimal(str(value)) * 10**9)
        require(0 <= self.shown() + nanos < 2**63, "the clock cannot show this time")
        return nanos

    def shown(self):
        return time.time_ns() if self.now() is None else self.now()

    def now(self):
        """The declared time in nanoseconds, or None while the real time is shown."""
        live, = struct.unpack_from("<I", self.page, LIVE)
        return None if live else struct.unpack_from("<q", self.page, NANOS)[0]

    def write(self, nanos):
        struct.pack_into("<I", self.page, LIVE, 0)
        struct.pack_into("<q", self.page, NANOS, nanos)

    def release(self):
        """Show the real time of day again."""
        struct.pack_into("<q", self.page, NANOS, 0)
        struct.pack_into("<I", self.page, LIVE, 1)

    def turn(self, nanos):
        """Move only the time of day."""
        struct.pack_into("<q", self.page, NANOS, struct.unpack_from("<q", self.page, NANOS)[0] + nanos)

    def move(self, pid, nanos, whole=False):
        """Fire every timer of the application that is due within this time.

        The reason if that cannot be known, who never answered, whether there were too many timers, how many were fired
        and how many questions the application sent to a database or service. Without `whole` the clocks stop with the
        last timer."""
        if self.missing():
            return self.missing(), "", False, 0, 0
        end, steps, left, trips, moved, silent = (self.tracer.move if self.tracer else self.shift)(
            pid, nanos, whole, max(self.left, FEW) if whole else TIMERS)
        if whole:
            self.left -= steps
        doubts, = struct.unpack_from("<I", self.page, DOUBTS)
        struct.pack_into("<I", self.page, DOUBTS, 0)
        require(end != 1, f"the application stopped {round(moved / 10**9, 1):g} seconds after the last observation")
        return "; ".join(why for bit, why in enumerate(WHY) if doubts >> bit & 1) if end == 2 else None, silent, bool(left), steps, trips

    def shift(self, pid, nanos, whole, most):
        """The library itself moves the timers on macOS."""
        import ctypes

        if self.mover is None:
            self.mover = ctypes.CDLL(self.library).proof_harness_move
            self.mover.argtypes = ctypes.c_void_p, ctypes.c_int, ctypes.c_int64, ctypes.c_bool, ctypes.c_uint32, ctypes.c_void_p
            self.base = ctypes.addressof(ctypes.c_char.from_buffer(self.page))
        report = ctypes.create_string_buffer(128)
        end = self.mover(self.base, pid, nanos, whole, most, report)
        steps, left, trips, moved = struct.unpack_from("<III4xq", report)
        return end, steps, left, trips, moved, report.raw[24:].split(b"\0", 1)[0].decode(errors="replace")

    def record(self, index):
        kind, pid, since = struct.unpack_from("<IiQ", self.page, 1024 * (index + 1))
        start = 1024 * (index + 1) + 16
        return kind, pid, since, self.page[start:start + TEXT].split(b"\0", 1)[0].decode(errors="replace")

    def read(self):
        end, = struct.unpack_from("<Q", self.page, NEXT)
        require(end <= RECORDS, "the application started too many programs for one clock")
        while self.at < end:
            kind, pid, since, program = self.record(self.at)
            if not kind:
                return False  # Its writer has not finished.
            if kind == LOADED:
                self.runtime(program)
                self.loads[pid] = self.at
            elif kind == STARTED:
                self.waiting[self.at] = pid, since, program
            self.at += 1
        # A failed exec cancels its record after it was written.
        self.waiting = {index: (pid, since, program) for index, (pid, since, program) in self.waiting.items()
                        if self.record(index)[0] == STARTED and self.loads.get(pid, -1) < since}
        return True

    def runtime(self, program):
        if sys.platform != "linux" or program in self.checked or not self.missing():
            return
        self.checked.add(program)
        # Go on Linux reads the time from the kernel's own page, so a loaded library proves nothing.
        with open(program, "rb") as file, mmap.mmap(file.fileno(), 0, prot=mmap.PROT_READ) as image:
            require(image.find(b"\xff Go buildinf:") < 0, f"a clock cannot control the Go program {program}, because {self.missing()}")

    def follows(self, pid):
        """True if this process has loaded the library. One that answers has done so, or never will."""
        return self.read() and pid in self.loads

    def settle(self, done, reason):
        end = time.monotonic() + 2
        while not (self.read() and done()):
            require(time.monotonic() < end, reason())
            time.sleep(0.001)

    def loaded(self, pid):
        """Require this process to have taken the clock."""
        self.settle(lambda: pid in self.loads, lambda: "the application did not load the clock. " + (
            f"It may be static, and {self.missing()}" if self.missing() else
            "It may be protected by macOS or started through a protected program such as /bin/sh or /usr/bin/env"))

    def check(self):
        """Require every program the application started to have taken the clock."""
        self.settle(lambda: not self.waiting, lambda: "a program ran without the clock: " + (
            ", ".join(sorted({program for _, _, program in self.waiting.values()})) or "unfinished record"))

    def used(self):
        reads, = struct.unpack_from("<Q", self.page, READS)
        require(reads, "the application never read the clock")


def rows(line):
    """Split one batch into the exact text of each row."""
    decoder, at, found = json.JSONDecoder(), 1, []
    require(line.startswith("[") and line.endswith("]"), "expected a batch of rows")
    while at < len(line) - 1:
        _, end = decoder.raw_decode(line, at)
        found.append(line[at:end])
        require(line[end] in ",]", "expected a batch of rows")
        at = end + 1
    return found


def main(library, protocol, template, *argv):
    """Set the clock before each row of a direct call or JSON command, and pass the row on unchanged."""
    from outside import ENGINE, FOLDER, NOTES, isolated

    template, single = json.loads(template), protocol == "jsonl"
    app = None
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="clock-", dir=place()) as folder, Clock(library, folder) as clock:
        try:
            for line in sys.stdin:
                line, replies = line.rstrip("\n"), []
                for row in [line] if single else rows(line):
                    clock.set(template, json.loads(row, parse_float=Number))
                    if app is None:
                        env = dict(os.environ, TZ="UTC", **clock.environment(os.environ))
                        for name in ENGINE, FOLDER, NOTES:
                            env.pop(name, None)
                        app = subprocess.Popen(**clock.follow(isolated(start(library, list(argv), env))),
                                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
                    print(row if single else f"[{row}]", file=app.stdin, flush=True)
                    reply = app.stdout.readline()
                    require(reply.endswith("\n"), "the application stopped before replying")
                    clock.loaded(app.pid)
                    clock.check()
                    if not single:
                        reply = reply.strip()
                        require(len(rows(reply)) == 1, "expected one reply for each row")
                        reply = reply[1:-1]
                    replies.append(reply.rstrip("\n"))
                print(replies[0] if single else f"[{','.join(replies)}]", flush=True)
            if app:
                rest, _ = app.communicate()
                require(app.returncode == 0, f"the application ended with exit {app.returncode}")
                clock.check()
                clock.used()
                print(end=rest, flush=True)  # The engine reads what a caller says last, and refuses anything else.
        finally:
            if app and app.poll() is None:
                app.kill()
                app.wait()


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Exception as exc:
        sys.exit(f"Clock failed: {exc}")
