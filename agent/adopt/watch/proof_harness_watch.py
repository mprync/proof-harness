"""Watch one Python process of a test run: which test ran what, and the calls that a test made to the product."""
import atexit
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
import functools
import hashlib
import json
import os
from pathlib import PurePath
import re
import sys
import threading
from time import perf_counter, time as clock
import time as TIME
from types import BuiltinFunctionType, FunctionType, MethodType
import uuid

SETTINGS = json.load(open(os.environ["PROOF_HARNESS_ADOPT"], encoding="utf-8"))
ROOT = SETTINGS["root"]
MODE = SETTINGS["mode"]
CHOSEN = None if SETTINGS["select"] is None else set(SETTINGS["select"])
SOURCES = {os.path.join(ROOT, name): name for name in SETTINGS["sources"]}
TESTS = {os.path.join(ROOT, name): name for name in SETTINGS["tests"]}
CALLS = 60  # Of one function in one test. More say nothing new.
GENERATOR = 0x20
UNSEEN = SETTINGS["unseen"]  # The names of programs that no watch can see into, and of the commands that start them.
STARTS = {"subprocess.Popen", "os.exec", "os.posix_spawn", "os.system", "os.spawn", "pty.spawn"}
OURS = {**SOURCES, **TESTS}
LIBRARY = os.path.dirname(os.__file__) + os.sep
PASSES_ON = {os.path.join(LIBRARY, name) for name in ("random.py", "secrets.py")}
# What gives another value each time or in each process: these, a new UUID, `now` and `today` of a date, and a file of random bytes.
# A clock that can only measure how long something took is none of them.
CLOCKS = {"time", "time_ns", "localtime", "gmtime", "ctime", "asctime", "strftime"}
IDENTITIES = {"getpid", "getppid", "get_ident", "get_native_id"}
FRESH = os.urandom
OUT = os.path.join(SETTINGS["out"], f"{os.getpid()}-{uuid.uuid4().hex}.jsonl")


class Private:
    """Text for a value, without what looks secret or personal. It never runs code of the product to get it."""

    def __init__(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "private.json"), encoding="utf-8") as file:
            known = json.load(file)
        self.names = re.compile(known["names"], re.I)
        self.values = [(why, re.compile(pattern)) for why, pattern in known["values"].items()]
        self.inherited = {v for k, v in os.environ.items() if len(v) >= 8 and k != "PROOF_HARNESS_ADOPT"}
        self.secrets = [v for k, v in os.environ.items() if len(v) >= 6 and self.names.search(k)]
        self.left_out = {}

    def leave(self, why):
        self.left_out[why] = self.left_out.get(why, 0) + 1
        return {"left out": why}

    def named(self, name, value, seen, depth):
        if value is not None and type(value) is not bool and self.names.search(name):
            return self.leave(name[:40])
        return self.value(value, seen, depth)

    def text(self, text):
        if text in self.inherited or any(s in text for s in self.secrets):
            return self.leave("a value of the environment")
        for why, pattern in self.values:
            if pattern.search(text):
                return self.leave(why)
        return text if len(text) <= 300 else {"text": text[:300], "length": len(text)}

    def value(self, value, seen=None, depth=0):
        kind = type(value)
        if value is None or kind is bool:
            return value
        if kind is int:
            return self.text(str(value)) if abs(value) >= 10 ** 12 else value
        if kind is float:
            return value if value == value and abs(value) != float("inf") else {"float": repr(value)}
        if kind is str:
            return self.text(value)
        if kind in (Decimal, date, datetime, time, timedelta, uuid.UUID) or isinstance(value, PurePath) and kind.__module__.startswith("pathlib"):
            return {kind.__name__: self.text(str(value))}
        if kind in (bytes, bytearray):
            shown = bytes(value[:300]).decode("utf-8", "backslashreplace")
            return {kind.__name__: self.text(shown)} if shown.isprintable() else {f"{kind.__name__} in hex": self.text(value[:150].hex())}
        if isinstance(value, Enum):
            return {kind.__name__: value.name}
        seen = {} if seen is None else seen
        if id(value) in seen:
            return {"same as": seen[id(value)]}
        name = f"{kind.__name__}#{len(seen) + 1}"
        if depth >= 5:
            return {kind.__name__: "deeper"}
        if self.names.search(kind.__name__) or kind.__name__ in ("_Environ", "Headers", "HTTPMessage"):
            return self.leave(kind.__name__)
        seen[id(value)] = name
        for shape in (list, tuple, set, frozenset):
            if isinstance(value, shape):
                loose = shape in (set, frozenset)  # Its order differs from run to run.
                items = [self.value(v, seen, depth + 1) for _, v in zip(range(1000 if loose else 30), shape.__iter__(value))]
                items = sorted(items, key=json.dumps)[:30] if loose else items
                more = shape.__len__(value) - len(items)
                items += [{"more": more}] if more else []
                return items if kind is list else {kind.__name__: items}
        if isinstance(value, dict):
            fields = {}
            for _, (key, item) in zip(range(40), dict.items(value)):
                plain = self.value(key, seen, depth + 1)
                plain = plain if type(plain) is str else json.dumps(plain)
                fields[plain] = self.named(plain, item, seen, depth + 1)
            if dict.__len__(value) > 40:
                fields["more"] = dict.__len__(value) - 40
            return fields if kind is dict else {kind.__name__: fields}
        if isinstance(value, type):
            return {"class": type.__getattribute__(value, "__name__")}
        if kind in (FunctionType, MethodType):
            return {"function": value.__code__.co_name}
        try:
            fields = dict(object.__getattribute__(value, "__dict__"))
        except AttributeError:
            fields = {}
        for base in kind.__mro__:
            slots = base.__dict__.get("__slots__", ())
            for slot in (slots,) if type(slots) is str else slots:
                try:
                    fields[slot] = base.__dict__[slot].__get__(value)
                except (AttributeError, KeyError, TypeError):
                    pass  # Not set yet.
        return {name: {str(k): self.named(str(k), v, seen, depth + 1) for _, (k, v) in zip(range(30), fields.items())}}


class Watch:
    def __init__(self):
        self.lock = threading.RLock()
        self.private = Private()
        self.test = None
        self.clear()

    def clear(self):
        self.lines, self.direct, self.calls, self.open = {}, {}, [], {}
        self.drew, self.used, self.known, self.read = None, set(), False, None
        self.private.left_out = {}

    # Tests

    def begin(self, name, file):
        with self.lock:
            self.write(None)
            self.test, self.file, self.began, self.at = name, file, perf_counter(), clock()
            os.environ["PROOF_HARNESS_ADOPT_TEST"] = name
            self.clear()
            self.numpy = arrays()
        restart()

    def end(self, ok, why=""):
        with self.lock:
            self.write({"test": self.test, "file": self.file, "ok": ok, "seconds": round(perf_counter() - self.began, 4),
                        "when": [self.at, clock()], "why": self.private.text(str(why)[:300])})
            self.test = None
            self.clear()
            os.environ.pop("PROOF_HARNESS_ADOPT_TEST", None)
        restart()

    def write(self, report):
        """What ran outside tests, such as imports and set-up of a class, is written without a name."""
        report = report or {"test": None, "within": os.environ.get("PROOF_HARNESS_ADOPT_TEST")}
        if self.test is not None and (now := arrays()) != self.numpy:
            self.drew = self.drew or (hashlib.sha256(), "numpy.random")
            self.drew[0].update(now)
        if self.lines or self.calls or self.drew or self.used or self.read or report["test"] is not None:
            report.update(lines={name: sorted(lines) for name, lines in self.lines.items()}, left_out=self.private.left_out,
                          direct=[[*key, count] for key, count in self.direct.items()], calls=self.calls,
                          drew=[[self.drew[0].hexdigest(), self.drew[1]]] if self.drew else [], used=sorted(self.used),
                          read=[[self.read[0].hexdigest(), self.read[1]]] if self.read else [])
            with open(OUT, "ab", buffering=0) as out:
                out.write(json.dumps(report).encode() + b"\n")

    # Random values. Two runs that draw the same ones have the same digest, so a fixed seed is no chance.

    def draw(self, value):
        """Something drew a random value, or gave a generator its seed. Libraries of Python do so for names of their own."""
        frame = sys._getframe(2)
        while frame and frame.f_code.co_filename in PASSES_ON:
            frame = frame.f_back
        file = frame.f_code.co_filename if frame else ""
        if file.startswith(LIBRARY) and "site-packages" not in file or file.startswith("<frozen") or not file:
            return False
        while frame and frame.f_code.co_filename not in SOURCES and frame.f_code.co_filename not in TESTS:
            frame = frame.f_back
        if self.test is None and file not in SOURCES and file not in TESTS and not os.environ.get("PROOF_HARNESS_ADOPT_TEST"):
            return False  # A library that is being loaded.
        with self.lock:
            if self.drew is None:
                known = frame and frame.f_code.co_filename
                self.drew = hashlib.sha256(), f"{SOURCES.get(known) or TESTS[known]}:{frame.f_lineno}" if known else os.path.basename(file)
            self.drew[0].update(repr(value() if callable(value) else value).encode())
        return True

    def random(self):
        import random
        shared = random._inst
        state = shared.getstate

        def passed(draw):
            def drawn(*args, **named):
                if not self.known:  # The state says all that comes after it, up to the next seed.
                    self.known = self.draw(state) and self.test is not None
                return draw(*args, **named)
            return functools.wraps(draw)(drawn)

        for name, draw in list(vars(random).items()):
            if getattr(draw, "__self__", None) is shared and name not in ("seed", "getstate", "setstate"):
                setattr(random, name, passed(draw))
        seed, system, setstate = random.Random.seed, os.urandom, shared.setstate

        def seeded(this, *args, **named):
            seed(this, *args, **named)
            if this is shared:
                self.known = False
            else:
                self.draw(this.getstate)

        def restored(found):
            self.known = False
            setstate(found)

        def urandom(size):
            found = system(size)
            self.draw(found)
            return found

        random.Random.seed = seeded
        random.seed, random.setstate = shared.seed, restored
        os.urandom = random._urandom = urandom

    # Values of the moment

    def asked(self, called, frame, given="the same text"):
        """The product or a test calls a function. What it gives counts if it is another in each run, also when a test sets the clock."""
        name = getattr(called, "__name__", "")
        if type(called) is BuiltinFunctionType:
            owner = getattr(called, "__self__", None)
            if owner is TIME and name in CLOCKS:
                # The others of these turn a given time into another form.
                if name in ("time", "time_ns") or frame.f_code.co_code[frame.f_lasti + 1] == (name == "strftime"):
                    self.reads(frame, TIME.time())
            elif isinstance(owner, type) and issubclass(owner, date) and name in ("now", "utcnow", "today"):
                self.reads(frame, TIME.time())
            elif name in IDENTITIES and getattr(owner, "__name__", "") in ("posix", "nt", "_thread"):
                self.reads(frame, called())
            elif called is hash and type(given) not in (int, bool, float, Decimal) and frame.f_code.co_name != "__hash__":
                self.reads(frame, hash(given))
        elif type(called) is FunctionType and called.__module__ == "uuid" and re.fullmatch(r"uuid[14678]", name):
            self.reads(frame, FRESH(16))

    def reads(self, frame, value):
        with self.lock:
            if self.read is None:
                file = frame.f_code.co_filename
                self.read = hashlib.sha256(), f"{SOURCES.get(file) or TESTS[file]}:{frame.f_lineno}"
            self.read[0].update(repr(value).encode())

    def opened(self, event, args):
        if event == "open" and type(args[0]) in (str, bytes) and os.fsdecode(args[0]) in ("/dev/urandom", "/dev/random"):
            frame = sys._getframe(1)
            while frame and frame.f_code.co_filename not in OURS and (frame.f_code.co_filename.startswith((LIBRARY, "<frozen"))
                                                                      or frame.f_code.co_filename == __file__):
                frame = frame.f_back
            if frame and frame.f_code.co_filename in OURS:
                self.reads(frame, FRESH(16))

    # Programs that no watch can see into

    def use(self, event, args):
        try:
            if event == "open":
                if type(args[0]) is str and (names := UNSEEN.get(os.path.basename(args[0]))):
                    path = os.path.realpath(args[0])
                    self.used.update(n for n in names if os.path.realpath(os.path.join(ROOT, n)) == path)
            elif event in STARTS:
                self.used.update(started(args))
        except Exception:  # A hook that fails would stop what the test does.
            self.used.add(f"a program that could not be told ({event})")

    # Code

    def line(self, code, line):
        self.lines.setdefault(SOURCES[code.co_filename], set()).add(line)

    def start(self, code, frame):
        """Returns whether to go on watching this function."""
        if code.co_name.startswith("<") and code.co_name != "<lambda>" or MODE != "record" or not SETTINGS["calls"]:
            return True
        if wraps(frame):
            return True
        above = frame.f_back
        while above and above.f_code.co_filename not in TESTS:
            if above.f_code.co_filename in SOURCES and not wraps(above):
                return True  # The product calls itself.
            above = above.f_back
        if not above:
            return True
        with self.lock:
            key = (SOURCES[code.co_filename], code.co_firstlineno)
            count = self.direct[key] = self.direct.get(key, 0) + 1
            if count > CALLS:
                return False
            names = code.co_varnames[:code.co_argcount + code.co_kwonlyargcount + bool(code.co_flags & 4) + bool(code.co_flags & 8)]
            values, seen = frame.f_locals, {}
            call = {"function": [*key, code.co_name], "in": {n: self.private.named(n, values[n], seen, 0) for n in names if n in values}}
            self.calls.append(call)
            self.open[id(frame)] = call, seen
        return True

    def finish(self, frame, **result):
        with self.lock:
            if id(frame) in self.open:
                call, seen = self.open.pop(id(frame))
                if "raises" in result:
                    exc = result["raises"]
                    call["raises"] = type(exc).__name__
                    if exc.args and type(exc.args[0]) is str:
                        call["message"] = self.private.text(exc.args[0])
                elif not (frame.f_code.co_flags & GENERATOR and result["out"] is None and "yields" in call):
                    call["out"] = self.private.value(result["out"], seen)
                if "self" in call["in"] and (after := self.private.value(frame.f_locals.get("self"))) != call["in"]["self"]:
                    call["self after"] = after

    def yielded(self, frame, value):
        with self.lock:
            if id(frame) in self.open and frame.f_code.co_flags & GENERATOR:
                call, seen = self.open[id(frame)]
                if len(call.setdefault("yields", [])) < 30:
                    call["yields"].append(self.private.value(value, seen))


def arrays():
    """The state of NumPy's own generator, which its older functions share."""
    numpy = sys.modules.get("numpy.random")
    return hashlib.sha256(repr(numpy.get_state()[2:]).encode() + numpy.get_state()[1].tobytes()).digest() if hasattr(numpy, "get_state") else None


def started(args):
    """The programs in the arguments of a start that nobody watches."""
    words, first = [], None
    for arg in args[:2]:
        for part in [arg] if isinstance(arg, (str, bytes, os.PathLike)) else arg or ():
            part = os.fsdecode(part)
            first = first or part
            words += re.split(r"""[\s'"`;|&()<>=,]+""", part)
    found = {name for word in words for name in UNSEEN.get(os.path.basename(word), ())}
    program = first.split()[0] if first and first.split() else ""
    if os.sep in program:
        folder = args[2] if len(args) > 2 and isinstance(args[2], (str, bytes, os.PathLike)) else os.getcwd()
        path = os.path.realpath(os.path.join(os.path.abspath(os.fsdecode(folder)), program))
        inner = os.path.relpath(path, ROOT)
        parts = inner.split(os.sep)
        if parts[0] != ".." and path not in SOURCES and path not in TESTS and not any(p in SETTINGS["others"] or p.startswith(".") for p in parts):
            found.add(inner)
    return found


def wraps(frame):
    """Whether this is what a decorator put around a function of the product. The call is then one of that function."""
    return any(type(inner := frame.f_locals.get(name)) is FunctionType and inner.__code__.co_filename in SOURCES for name in frame.f_code.co_freevars)


def restart():
    if MONITOR:
        sys.monitoring.restart_events()


MONITOR = hasattr(sys, "monitoring") and MODE != "judge"


def monitor():
    on = sys.monitoring
    events, tool = on.events, next(n for n in (4, 3, 1, 0) if on.get_tool(n) is None)
    on.use_tool_id(tool, "proof-harness")
    ours = events.LINE | events.PY_RETURN | events.PY_YIELD | events.CALL

    def start(code, offset):
        if code.co_filename in TESTS:
            on.set_local_events(tool, code, events.CALL)
        if code.co_filename not in SOURCES:
            return on.DISABLE
        if on.get_local_events(tool, code) != ours:
            on.set_local_events(tool, code, ours)
        watch.line(code, code.co_firstlineno)
        return None if watch.start(code, sys._getframe(1)) else on.DISABLE

    def line(code, number):
        watch.line(code, number)
        return on.DISABLE

    def unwind(code, offset, exc):
        if code.co_filename in SOURCES:
            watch.finish(sys._getframe(1), raises=exc)

    def call(code, offset, called, given):
        if type(called) in (BuiltinFunctionType, FunctionType):
            watch.asked(called, sys._getframe(1), given)

    on.register_callback(tool, events.CALL, call)
    on.register_callback(tool, events.PY_START, start)
    on.register_callback(tool, events.LINE, line)
    on.register_callback(tool, events.PY_RETURN, lambda code, offset, value: watch.finish(sys._getframe(1), out=value))
    on.register_callback(tool, events.PY_YIELD, lambda code, offset, value: watch.yielded(sys._getframe(1), value))
    on.register_callback(tool, events.PY_UNWIND, unwind)
    on.set_events(tool, events.PY_START | events.PY_UNWIND)


def trace():
    """The same for Python 3.11, which has no monitoring."""
    from opcode import opmap
    returns, yields, resume = opmap["RETURN_VALUE"], opmap["YIELD_VALUE"], opmap["RESUME"]
    raised = {}

    def inside(frame, event, value):
        if event == "line":
            watch.line(frame.f_code, frame.f_lineno)
        elif event == "exception":
            raised[id(frame)] = value[1]
        elif event == "return":
            exc, last = raised.pop(id(frame), None), frame.f_code.co_code[frame.f_lasti]
            if last == yields:
                watch.yielded(frame, value)
            elif last == returns or exc is None:
                watch.finish(frame, out=value)
            else:
                watch.finish(frame, raises=exc)
        return inside

    def outer(frame, event, value):
        code, at = frame.f_code, frame.f_lasti
        if code.co_filename not in SOURCES:
            return None
        if not (code.co_code[at] == resume and code.co_code[at + 1]):  # Otherwise a generator goes on.
            watch.line(code, code.co_firstlineno)
            watch.start(code, frame)
        return inside

    def called(frame, event, value):
        if event == "c_call" and frame.f_code.co_filename in OURS:
            watch.asked(value, frame)
        elif event == "call" and frame.f_code in identities and frame.f_back.f_code.co_filename in OURS:
            watch.asked(identities[frame.f_code], frame.f_back)

    identities = {made.__code__: made for name, made in vars(uuid).items() if type(made) is FunctionType}
    for place in threading, sys:
        place.settrace(outer)
        place.setprofile(called)


def wanted(name):
    return CHOSEN is None or name in CHOSEN


def file_wanted(path):
    """A test file that holds no chosen test need not load."""
    name = TESTS.get(os.path.abspath(str(path)))
    return name is None or CHOSEN is None or any(c.partition("::")[0] == name for c in CHOSEN)


def patch_unittest(module):
    original = module.TestCase.run

    def run(self, result=None):
        if watch.test is not None:
            return original(self, result)  # Another runner has begun this test.
        kind = type(self)
        file = os.path.abspath(getattr(sys.modules.get(kind.__module__), "__file__", None) or "")
        file = TESTS.get(file, os.path.relpath(file, ROOT))
        name = f"{file}::{kind.__qualname__.replace('.', '::')}::{self._testMethodName}"
        if not wanted(name):
            return result
        result = self.defaultTestResult() if result is None else result
        before = [len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses), len(result.skipped)]
        watch.begin(name, file)
        try:
            return original(self, result)
        finally:
            bad = len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses) > before[0]
            why = (result.failures + result.errors)[-1][1].strip().splitlines()[-1] if bad and result.failures + result.errors else ""
            watch.end(None if len(result.skipped) > before[1] and not bad else not bad, why)

    module.TestCase.run = run


def patch_discovery(module):
    original = module.TestLoader._match_path
    module.TestLoader._match_path = lambda self, path, full, pattern: file_wanted(full) and original(self, path, full, pattern)


class Import:
    """Patches unittest when the program loads it, so that a program without it does not."""
    waiting = {"unittest.case": patch_unittest, "unittest.loader": patch_discovery}

    def find_spec(self, name, path=None, target=None):
        if name not in self.waiting:
            return None
        patch = self.waiting.pop(name)
        from importlib.util import find_spec
        spec = find_spec(name)
        load = spec.loader.exec_module

        def exec_module(module):
            load(module)
            patch(module)
        spec.loader.exec_module = exec_module
        return spec


# What follows is the plugin that pytest loads by the name of this module.

def item_name(item):
    file = os.path.abspath(str(item.path))
    return f"{TESTS.get(file, os.path.relpath(file, ROOT))}::{item.nodeid.partition('::')[2]}"


def pytest_ignore_collect(collection_path, config):
    return None if file_wanted(collection_path) else True


def pytest_collection_modifyitems(config, items):
    if CHOSEN is not None:
        config.hook.pytest_deselected(items=[i for i in items if not wanted(item_name(i))])
        items[:] = [i for i in items if wanted(item_name(i))]


reports = {}


def pytest_runtest_logstart(nodeid, location):
    reports.clear()


def pytest_runtest_logreport(report):
    reports[report.when] = report
    if report.when == "teardown" and watch.test is not None:
        bad = [r for r in reports.values() if r.failed]
        skipped = any(r.skipped and not hasattr(r, "wasxfail") for r in reports.values())
        why = str(getattr(getattr(bad[0].longrepr, "reprcrash", None), "message", "")) if bad else ""
        watch.end(None if skipped and not bad else not bad, why)


def pytest_runtest_setup(item):
    if watch.test is None:
        name = item_name(item)
        watch.begin(name, name.partition("::")[0])


pytest_runtest_setup.pytest_impl = {"tryfirst": True, "wrapper": False, "hookwrapper": False, "optionalhook": False,
                                    "trylast": False, "specname": None}


def start():
    original = SETTINGS.get("original")
    if original:  # An installed package can point at the folder that this copy was made from.
        sys.path[:] = [ROOT + p[len(original):] if p == original or p.startswith(original + os.sep) else p for p in sys.path]
    sys.meta_path.insert(0, Import())
    if MODE != "judge":
        monitor() if MONITOR else trace()
        sys.addaudithook(watch.opened)
    watch.random()
    if UNSEEN:
        sys.addaudithook(watch.use)
    atexit.register(lambda: watch.write(None) if watch.test is None else None)


watch = Watch()
