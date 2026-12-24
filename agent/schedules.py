"""Run two callers on one Python object in every order that a bounded number of forced switches allows.

Only one caller runs at a time. Before each instruction of the application that could touch shared state, a
schedule may hand over to the other caller. A caller that waits for a lock, sleeps or ends hands over for free.

Time only passes when a sleep or a time limit ends. A caller may be slow at any step, so a sleep may end at any later step
of the other caller, and so may a time limit that `Explorer.may_expire` allows.

What the application makes once and keeps, it makes in one schedule only. So its own data is put back after every
schedule, and all schedules of a row start from each state that earlier ones left, the first one included. A copy of the
process as it was right after loading shows whether anything else was kept, where Proof Harness cannot look.
"""
from array import array
import _imp
import _thread
import dis
import gc
import marshal
import math
import os
import pickle
import queue
import sys
import threading
import time
from collections import deque
from functools import partial, wraps
from importlib.machinery import ExtensionFileLoader
from importlib.util import module_from_spec, spec_from_file_location

MAX_SCHEDULES = 200_000  # For one row, from one start.
MAX_POINTS = 100_000  # For one schedule.
COPIES = 4  # Copies of the process that run at the same time.
MAX_STATES = 8  # States of the application's own data from which every row is explored.
WAIT = 3  # Seconds without a step or any work until a wait is one that nothing here can end.
NAMES = "AB"
NOISE = 1e-7  # Seconds. More than adding to a clock's reading loses, after three years without a restart too.
LONG = 1  # Seconds. The other caller's steps take less than a time limit from here on.
_allocate, _start, _sleep = _thread.allocate_lock, _thread.start_new_thread, time.sleep
_monotonic, _time = time.monotonic, time.time

# Instructions that only touch the frame's own names and stack. Every other one may be seen by the other caller.
_PRIVATE = ("LOAD_FAST", "STORE_FAST", "DELETE_FAST", "LOAD_CONST", "LOAD_SMALL_INT", "LOAD_COMMON_CONSTANT",
            "LOAD_CLOSURE", "POP_TOP", "POP_ITER", "NOP", "NOT_TAKEN", "RESUME", "JUMP", "COPY",
            "SWAP", "PUSH_NULL", "PRECALL", "KW_NAMES", "MAKE_", "SET_FUNCTION_ATTRIBUTE", "BUILD_TUPLE", "BUILD_LIST",
            "BUILD_SLICE", "RETURN_", "IS_OP", "PUSH_EXC_INFO", "POP_EXCEPT", "RERAISE", "RAISE_VARARGS",
            "CHECK_EXC_MATCH", "POP_JUMP_IF_NONE", "POP_JUMP_IF_NOT_NONE", "POP_JUMP_FORWARD_IF_NONE",
            "POP_JUMP_FORWARD_IF_NOT_NONE", "POP_JUMP_BACKWARD_IF_NONE", "POP_JUMP_BACKWARD_IF_NOT_NONE",
            "LOAD_BUILD_CLASS", "LOAD_ASSERTION_ERROR", "GEN_START", "RETURN_GENERATOR", "END_FOR", "END_SEND",
            "LOAD_SPECIAL")
_TESTS = ("COMPARE_OP", "CONTAINS_OP", "IS_OP", "UNARY_NOT", "TO_BOOL")
# What can wait besides the locks and sleeps of `install`. A wait that never ends is an error of its own, see `guard`.
_WAITS = {"select": ("select", "poll", "epoll", "kqueue", "devpoll"),
          "signal": ("pause", "sigwait", "sigwaitinfo", "sigtimedwait"),
          "os": ("wait", "wait3", "wait4", "waitid", "waitpid", "system", "lockf"),
          "fcntl": ("flock", "lockf"),
          "sqlite3": ("connect",),
          "subprocess.Popen": ("__init__", "wait"),
          "socket.socket": ("accept", "connect", "recv", "recv_into", "recvfrom", "send", "sendall", "sendto"),
          "ssl.SSLSocket": ("read", "write", "do_handshake"),
          "multiprocessing.synchronize.SemLock": ("_make_methods",),
          "selectors.SelectSelector": ("select",), "selectors.PollSelector": ("select",),
          "selectors.EpollSelector": ("select",), "selectors.KqueueSelector": ("select",)}
FORKS = hasattr(os, "fork")
MONITORING = getattr(sys, "monitoring", None)  # Python 3.12 and later. Before that, a trace function.
_FIXED = (type(gc.collect), type(lambda: 0), type, type(sys))


def _beside(name):
    """A module of this folder, loaded once under a name that no application has."""
    full = "_proof_harness_" + name
    if full not in sys.modules:
        spec = spec_from_file_location(full, os.path.join(os.path.dirname(__file__), name + ".py"))
        sys.modules[full] = module_from_spec(spec)
        spec.loader.exec_module(sys.modules[full])
    return sys.modules[full]


kept = _beside("kept")  # It tells the application's files from those of Python and of packages.


class Stopped(BaseException):
    """Unwinds a caller whose schedule has already ended."""


class Unsupported(Exception):
    """The rule cannot be explored for this application."""


class Diverged(Unsupported):
    """The same schedule took another path."""

    def __init__(self):
        super().__init__("the application did not take the same path twice, so its schedules cannot be repeated")


def _points(code):
    """The instructions to stop before: their place in the source, what tells them from all others, and for a global its
    name, because reading a function that nobody replaces is not worth a stop."""
    file = os.path.basename(code.co_filename)
    found, before, wide = {}, None, []
    for step in dis.get_instructions(code):
        name = step.opname
        if name == "CACHE":
            continue
        if name == "EXTENDED_ARG":
            wide.append(step.offset)
            continue
        if not (name.startswith(_PRIVATE) or name.startswith("POP_JUMP") and (
                sys.version_info >= (3, 13) or before in _TESTS)):
            # Python 3.11 reports the prefix of a wide instruction in its place.
            place = f"{file}:{step.positions.lineno}"
            point = place, hash((place, code.co_qualname, step.offset)), step.argval if name == "LOAD_GLOBAL" else None
            found.update(dict.fromkeys((step.offset, *(() if MONITORING else wide)), point))
        before, wide = name, []
    return found


_GIVES = {dis.opmap[kind] for kind in ("STORE_GLOBAL", "DELETE_GLOBAL", "STORE_ATTR", "DELETE_ATTR")}


def _assigned(code):
    """Names of globals and attributes that this code, or a function in it, gives another value."""
    kinds, wide = _GIVES, 0
    if code.co_name == "<module>" and code.co_filename.startswith("<"):
        kinds = _GIVES | {dis.opmap["STORE_NAME"], dis.opmap["DELETE_NAME"]}  # Text that runs with the names of a module.
    steps = code.co_code  # `dis` takes 40 times as long, and every start of an application would wait for it.
    for kind, name in zip(steps[::2], steps[1::2]):
        if kind in kinds:
            yield code.co_names[wide | name]
        wide = (wide | name) << 8 if kind == dis.EXTENDED_ARG else 0
    for value in code.co_consts:
        if isinstance(value, type(code)):
            yield from _assigned(value)


def combined(found, more, when):
    """Add the outcomes of other schedules. A new one says when it came."""
    names = {outcome["order"] for outcome in found.values()}
    for key, outcome in more.items():
        if key in found:
            found[key]["times"] += outcome["times"]
        else:
            if outcome["order"] in names:
                outcome = outcome | {"order": f"{outcome['order']}, {when}"}
            found[key] = outcome
    return found


def finished(work):
    """The result of a coroutine that has nothing to wait for."""
    try:
        work.send(None)
    except StopIteration as done:
        return done.value
    raise Unsupported("the application waits for something to await outside an event loop")


class State:
    """The application's own data between two schedules."""

    def __init__(self, data, before=None, how=()):
        self.data, self.before, self.how = data, before, how  # The state and the schedule that led here.
        self.rows = set()  # Rows that were explored from here.

    def enter(self, play):
        """Make this the state of the process. False when that is not possible."""
        if self.data.restore():
            return True
        if not self.before or not self.before.enter(play):
            return False
        play(*self.how)  # What cannot be put back, such as a full cache, may come again.
        data = type(self.data)()
        if data.found != self.data.found:
            return False
        self.data = data
        return True


class Adrift(Exception):
    """The application's data cannot be put back."""


class Lock:
    """A lock whose waiter hands over to the other caller instead of blocking the only one that runs."""

    def __init__(self):
        self._held = False

    def acquire(self, blocking=True, timeout=-1):
        if not blocking and timeout != -1:
            raise ValueError("can't specify a timeout for a non-blocking call")
        if timeout < 0 and timeout != -1:
            raise ValueError("timeout value must be a non-negative number")
        while self._held:
            if not blocking or not timeout or not EXPLORER.wait(self, None if timeout == -1 else timeout):
                return False
        self._held = True
        return True

    def release(self):
        if not self._held:
            if EXPLORER.stopping:
                return
            raise RuntimeError("release unlocked lock")
        self._held = False

    def locked(self):
        return self._held

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.release()

    def _at_fork_reinit(self):
        self._held = False


class RLock:
    def __init__(self):
        self._lock, self._owner, self._count = Lock(), None, 0

    def acquire(self, blocking=True, timeout=-1):
        me = _thread.get_ident()
        if self._owner != me:
            if not self._lock.acquire(blocking, timeout):
                return False
            self._owner = me
        self._count += 1
        return True

    def release(self):
        if self._owner != _thread.get_ident():
            if EXPLORER.stopping:
                return
            raise RuntimeError("cannot release un-acquired lock")
        self._count -= 1
        if not self._count:
            self._owner = None
            self._lock.release()

    __enter__, __exit__ = Lock.__enter__, Lock.__exit__

    def locked(self):
        return self._count > 0

    # Condition needs these to give up a lock that is held several times.
    def _is_owned(self):
        return self._owner == _thread.get_ident()

    def _release_save(self):
        saved, self._count, self._owner = self._count, 0, None
        self._lock.release()
        return saved

    def _acquire_restore(self, saved):
        self._lock.acquire()
        self._count, self._owner = saved, _thread.get_ident()

    def _recursion_count(self):
        return self._count if self._is_owned() else 0

    def _at_fork_reinit(self):
        self.__init__()


class Caller:
    """One of the two callers within one schedule."""

    def __init__(self, name):
        self.name, self.gate = name, _allocate()
        self.gate.acquire()
        self.ended = False
        self.waits = None  # The lock it needs.
        self.limit = self.due = None  # How long it waits at most, and when that or its sleep ends.
        self.raced = False  # The other's call began during this wait, so any time may have passed before it.
        self.calls = None  # What it has yet to do. A thread that ends must not keep the object alive.
        self.quiet = True  # Its call has ended and only its result is being read.
        self.replies = []
        self.idle = True  # Nothing shared was touched since it was given the turn.
        self.begun = False  # The history shows that its current call began.
        self.place = "its start"

    def ready(self):
        """Whether it can go on without a time limit that runs out."""
        return not self.ended and (self.waits is None or not self.waits._held)


class Explorer:
    awaits = False
    unseen = "code of the installed package {} ran as one step, so nothing interrupted it"

    def __init__(self):
        self.known, self.idents = {}, {}
        self.notes = {}  # What the result does not cover, and whether that makes it a sample.
        self.assigned, self.globals = set(), {}  # Names that get another value, and the first value of the others.
        self.stopping = self.settled = self.active = False
        self.guarded = None
        self.states, self.full = [], False  # `full`: a state was left out.
        # A package can help Python to find modules, as setuptools does. It then runs at every import and shares nothing.
        self.finders = {getattr(sys.modules.get(getattr(one, "__module__", None)), "__file__", None) for one in sys.meta_path}
        self.modules = 0  # How many were loaded when `follow_waits` looked.
        self.strict = True  # Whether each schedule must follow the one it came from.
        self.now = self.broken = None
        self.trace, self.played = array("q"), 0
        self.since = self.today = self.passed = 0.0  # What the clocks showed when this schedule began, and the time since.
        self.reads = self.moved = 0  # How often the time of day was read, and how often time passed.

    # What the application calls, on the one caller that runs.

    def wait(self, lock, limit):
        """Hand over until the lock may be free. False when the time limit has run out."""
        me = self.idents.get(_thread.get_ident())
        if self.stopping:
            raise Stopped
        if me is None:
            if limit is None:
                raise Stopped("a lock that is never released")
            self.pass_until(self.later(limit))
            return False
        me.waits, me.limit, me.due, me.raced = lock, limit, None if limit is None else self.later(limit), False
        try:
            other = self.other(me)
            if other.ready():
                over = me.due is None or me.due > self.passed
                over = self.choose(me, over, not over or self.may_expire(me, other))
            elif me.due is None and (other.ended or other.due is None):
                self.stuck = f"{me.name} waits for a lock at {me.place}, " + (
                    f"after {other.name} ended" if other.ended else f"{other.name} waits for one at {other.place}")
                self.stop()
            elif other.ended or other.due is None:
                over = False
            else:
                over = me.due is None or other.due <= me.due
                over = self.choose(me, over, me.due is not None and (
                    self.may_expire(me, other) if over else self.may_expire(other, me)))
            if over:
                self.hand(me, other)
                if me.due is None or not lock._held:
                    return True
            self.pass_until(me.due)
            return False
        finally:
            me.waits = me.due = None
            me.idle = False  # It got the lock or gave up.

    def sleep(self, seconds):
        """Let the other caller run."""
        me = self.idents.get(_thread.get_ident())
        if self.stopping:
            raise Stopped
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        if me is None and not self.active:
            return _sleep(seconds)
        due = self.later(seconds)
        if me:
            me.due, other = due, self.other(me)
            if other.waits is None or other.ended:
                self.step(me, "sleep")
                over = not other.ended
            elif other.ready():
                over = self.choose(me, True, True)
            else:
                first = other.due is not None and other.due <= due
                over = self.choose(me, first, first or self.may_expire(other, me))
            if over:
                self.hand(me, other, idle=False)
            me.due = None
        self.pass_until(due)

    # Time.

    def later(self, seconds):
        """This much later, in whole milliseconds and never too early, because whoever then finds a rest waits again."""
        due = self.passed + seconds
        if seconds <= 0 or due == math.inf:
            return due
        return max(math.ceil((due - NOISE) * 1000), round(self.passed * 1000) + 1) / 1000

    def pass_until(self, due):
        if due > self.passed:
            self.passed, self.moved = due, self.moved + 1

    def clock(self):
        """A little ahead each time that time has passed, so no sum with an earlier reading is still to come."""
        return self.since + self.passed + self.moved * 2 * NOISE

    def may_expire(self, me, other):
        """Whether the time limit of this waiting caller can run out although the other one can go on."""
        if me.due is None:
            return False
        may = (me.limit < LONG or me.due <= self.passed or me.raced or not other.begun
               or other.due is not None and me.due <= other.due)
        if not may:
            self.notes[f"the time limit of {me.limit:g} s at {me.place} was taken to be longer than the other caller needs "
                       "for its steps"] = True
        return may

    # Turns.

    def other(self, me):
        return self.callers[me is self.callers[0]]

    def choose(self, me, over, both):
        """Whether to hand over. When both callers can go on, the other way costs a forced switch."""
        index = self.step(me, "wait")
        if both:
            self.free.append(index)
            if index in self.forced:
                over = not over
                self.force(me, self.other(me) if over else me, index)
        return over

    def hand(self, me, other, idle=True):
        """Let the other go on. When it slept, or its time limit runs out, it moves the time first."""
        moves = other.due is not None and other.due > self.passed and not (other.waits and other.ready())
        self.now, other.idle = other, idle and not moves
        other.gate.release()
        me.gate.acquire()
        if self.stopping:
            raise Stopped

    def stop(self):
        """End this schedule. The other caller unwinds when it next gets a turn."""
        self.stopping = True
        raise Stopped

    def fault(self, reason):
        self.broken = self.broken or reason
        self.stop()

    def step(self, me, place):
        """Follow the parent schedule up to the last switch both share."""
        index = len(self.trace)
        if index >= MAX_POINTS:
            self.fault(f"a call did not end within {MAX_POINTS:,} steps")
        here = hash((me.name, place))
        if self.strict and index < self.shared and self.parent[index] != here:
            self.fault(Diverged())
        self.trace.append(here)
        return index

    def force(self, me, other, index):
        if not self.names and me.name != self.last:
            self.names.append(self.last)  # It waited or ended before this first switch.
        self.names.append(f"{me.name} to {me.place} ({index})")
        self.last = other.name
        if other.waits and other.waits._held:
            self.last += " after its time limit"
        self.left -= 1

    def before(self, me, place, point):
        """An instruction that may touch shared state comes next."""
        me.place = place
        other, back = self.other(me), True
        while back:
            back = False
            index = self.step(me, point)
            # Handing over again before doing anything would repeat a schedule with fewer switches.
            if not me.idle and (other.ready() or self.may_expire(other, me)):
                self.free.append(index)
                if index in self.forced:
                    self.force(me, other, index)
                    self.hand(me, other)
                    back = not me.idle  # The other only sleeps, so this caller may stay stopped for longer.
        me.idle = False
        if not me.begun:
            me.begun = other.raced = True
            self.history.append(me.name)

    def points(self, code, frame):
        """What to stop before in this code. The body of a module runs once, so its import counts as one step."""
        known = self.known.get(id(code))
        if known is None:
            file = self.maker(code.co_filename, frame)
            mine = self.inside(file)
            imported = code.co_name == "<module>" and not code.co_filename.startswith("<")
            if mine:
                self.assigned.update(_assigned(code))
            else:
                self.outside(file)
            known = self.known[id(code)] = _points(code) if mine and not imported else {}, code
        return known[0]

    def reach(self, code, offset, frame):
        """The running caller is about to execute one of the points."""
        place, point, name = self.points(code, frame)[offset]
        fixed = name is not None and self.settles(name, frame.f_globals)
        me = self.now
        if me is None or me.quiet:
            return
        if self.stopping:
            raise Stopped
        if not fixed:
            try:
                self.before(me, place, point)
            except Exception as exc:  # The application must never seem to have raised this.
                self.fault(f"the explorer failed: {type(exc).__name__}: {exc}")

    def settles(self, name, names):
        """Whether this global is a function, class or module that nobody replaces. The first who finds another one there
        shows that somebody does, however it was put there."""
        if name in self.assigned:
            return False
        value = names.get(name, len)
        if self.globals.setdefault((names.get("__name__"), name), value) is not value:
            self.assigned.add(name)
            return False
        return isinstance(value, _FIXED)

    def begins(self, code, _, frame=None):
        if self.points(code, frame or sys._getframe(1)) and MONITORING:
            MONITORING.set_local_events(self.tool, code, MONITORING.events.INSTRUCTION)
        return MONITORING and MONITORING.DISABLE

    def instruction(self, code, offset):
        frame = sys._getframe(1)
        if offset not in self.points(code, frame):
            return MONITORING.DISABLE
        self.reach(code, offset, frame)

    def watch(self):
        """Report instructions from now on."""
        if MONITORING:
            events = MONITORING.events
            self.tool = next(tool for tool in range(6) if not MONITORING.get_tool(tool))
            MONITORING.use_tool_id(self.tool, "proof-harness")
            for event in (events.PY_START, events.PY_RESUME):  # A generator can be older than the first row.
                MONITORING.register_callback(self.tool, event, self.begins)
            MONITORING.register_callback(self.tool, events.INSTRUCTION, self.instruction)
        self.learn()
        if MONITORING:
            MONITORING.set_events(self.tool, events.PY_START | events.PY_RESUME)

    def learn(self):
        """Read all code that is there, so that every copy of this process knows it."""
        for function in gc.get_objects():
            if type(function) is _FIXED[1]:
                self.read(function.__code__)

    def read(self, code):
        if not code.co_filename.startswith("<") and self.inside(code.co_filename):
            self.begins(code, 0, sys._getframe())
            for value in code.co_consts:
                if isinstance(value, type(code)):
                    self.read(value)

    def trace_call(self, frame, event, arg):
        code = frame.f_code
        points = self.points(code, frame)
        if not points:
            return None
        frame.f_trace_opcodes, frame.f_trace_lines = True, False

        def trace(frame, event, arg):
            if event == "opcode" and frame.f_lasti in points:
                self.reach(code, frame.f_lasti, frame)
            return trace
        return trace

    def maker(self, file, frame):
        """The file that this code is from. Code made at run time belongs to the module whose names it uses. None when that
        is built into Python."""
        if not file.startswith("<"):
            return file
        module = sys.modules.get(frame.f_globals.get("__name__")) if frame else None
        made = getattr(module, "__file__", None)
        return made if isinstance(made, str) else None if getattr(module, "__spec__", None) else file

    def inside(self, file):
        """Whether the application wrote this code, not Python or an installed package."""
        return file is not None and (file.startswith("<") or kept.own(file))

    def outside(self, file):
        """Say which installed package ran as one step."""
        if package := file and file not in self.finders and kept.origin(file):
            self.notes[self.unseen.format(package)] = True

    def proves(self, name, method):
        """This action is under proof, also when it is not in a file of the application."""
        import inspect

        method = inspect.unwrap(method)
        code = getattr(getattr(method, "func", method), "__code__", None) or getattr(
            getattr(type(method), "__call__", None), "__code__", None)
        if code is None:
            self.notes[f"{name} is not written in Python, so nothing could interrupt it"] = True
        elif not self.inside(code.co_filename):
            kept.OWN.add(kept.origin(code.co_filename) or os.path.realpath(code.co_filename))

    # Schedules.

    def body(self, me):
        self.idents[_thread.get_ident()] = me
        me.gate.acquire()
        calls, me.calls = me.calls, None
        try:
            if not self.stopping:
                if not MONITORING:
                    sys.settrace(self.trace_call)
                while calls:
                    me.begun, me.quiet = False, False
                    me.replies.append(finished(calls.pop(0)(me)))
                    if not me.begun:
                        me.begun = True
                        self.history.append(me.name)
                    self.history.append(me.name.lower())
        except Stopped:
            pass
        except BaseException as exc:
            self.broken = self.broken or (exc if isinstance(exc, Unsupported) else f"{type(exc).__name__}: {exc}")
            self.stopping = True
        finally:
            sys.settrace(None)
            del self.idents[_thread.get_ident()]
            me.ended = True
            other = self.other(me)
            (self.done if other.ended else other.gate).release()

    def check(self):
        if self.broken:
            raise self.broken if isinstance(self.broken, Unsupported) else Unsupported(self.broken)

    def new(self, begin):
        self.stopping, self.broken = False, None
        try:
            made = begin()
        except Stopped as exc:
            self.check()
            raise Unsupported(f"a new object waits for {exc}") from None
        self.check()
        return made

    finish = staticmethod(finished)

    def race(self, works):
        self.done = _allocate()
        self.done.acquire()
        for me, calls in zip(self.callers, works):
            me.calls = list(calls)
            _start(self.body, (me,))
        self.now.gate.release()
        self.done.acquire()

    def guard(self):
        """End the process when a call waits for what only a stopped caller could give and nothing here can see."""
        seen = None
        while not self.guarded.acquire(timeout=WAIT / 6):
            here, spent = (self.played, len(self.trace)), time.process_time()
            if not self.active or here != seen or spent - worked > WAIT / 30:
                seen, since, worked = here, _monotonic(), spent
            elif _monotonic() - since > WAIT:
                at = f"{self.now.name} waits at {self.now.place}" if self.now and self.now.name in NAMES else "the application waits"
                self.give_up(f"{at} for something that Proof Harness cannot follow, such as a lock between processes, a "
                             "locked file or a database")
        self.unguarded.release()

    def rest(self):
        """End the guard. Another thread that still runs is then the application's."""
        self.guarded.release()
        self.unguarded.acquire()
        self.guarded = None

    def give_up(self, reason):
        print(reason, file=sys.stderr, flush=True)
        os._exit(1)

    def play(self, row, start, forced, parent):
        """One schedule. `begin` makes a new object and gives both callers' calls and the reads after them."""
        self.played += 1
        self.active = True
        if not self.guarded:
            self.guarded, self.unguarded = _allocate(), _allocate()
            self.guarded.acquire()
            self.unguarded.acquire()
            _start(self.guard, ())
        try:
            return self.schedule(partial(self.begin, row), start, forced, parent)
        finally:
            self.active = False
            self.now = None

    def schedule(self, begin, start, forced, parent):
        self.stuck = None
        if len(sys.modules) != self.modules:
            self.modules = len(sys.modules)
            follow_waits()
        self.trace, self.free, self.names, self.history = array("q"), [], [], []
        # The clocks never go back, and no schedule depends on how long another one took.
        # In whole seconds, so that sums with them are rounded alike in every schedule.
        self.since = math.ceil(max(_monotonic(), self.clock()))
        self.today, self.passed, self.reads = math.ceil(max(_time(), self.today + self.passed + self.reads / 1e6)), 0.0, 0
        self.moved = 0
        self.parent, self.forced = parent, frozenset(forced)
        self.shared = forced[-1] + 1 if forced else 0
        self.callers = [Caller(name) for name in NAMES]
        self.last, self.left = NAMES[start], len(forced)
        works, after = self.new(begin)
        self.now = self.callers[start]
        self.race(works)
        self.now = None
        self.names.append(self.last if self.names else f"{self.last} first")
        self.check()
        if self.strict and self.left:
            raise Diverged
        result = {"order": ", ".join(self.names)}
        if self.stuck:
            return result | {"deadlock": self.stuck}
        self.stopping = False
        try:
            last = self.finish(after())
        except Stopped as exc:
            self.check()
            return result | {"deadlock": f"the reads after both callers wait for {exc}"}
        self.check()
        return result | {"history": "".join(self.history), "replies": [c.replies for c in self.callers], "after": last}

    def each(self, row, schedules):
        """One after another in this process."""
        for schedule in schedules:
            yield schedule, self.play(row, *schedule)

    def every(self, play, row, switches, usual=None):
        """Every outcome. Once more when a global turned out to get another value, because its readers can now stop."""
        known = None
        while known != len(self.assigned):
            known = len(self.assigned)
            found = self.search(play, row, switches, usual)
        return found

    def search(self, play, row, switches, usual):
        """Every outcome, once, under its first schedule and with the number of schedules that gave it. Stop at one
        forced switch when each schedule until then took its usual path to its usual outcome."""
        found, self.paths, ran = {}, {}, 0
        waiting = [(start, (), ()) for start in range(2)]
        while waiting and not (len(waiting[0][1]) > 1 and self.paths == usual):
            following = []
            for (start, forced, _), outcome in play(row, waiting):
                ran += 1
                if ran > MAX_SCHEDULES:
                    raise Unsupported(f"one row needs more than {MAX_SCHEDULES:,} schedules: use fewer steps, or "
                                      "fewer forced switches as in threads 2 switches 1")
                key = tuple(str(v) for k, v in outcome.items() if k != "order")
                found.setdefault(key, {**outcome, "times": 0})["times"] += 1
                if len(forced) < 2:
                    self.paths[start, *forced] = hash((self.trace.tobytes(), key))
                if len(forced) < switches:
                    trace = self.trace
                    following += [(start, (*forced, at), trace) for at in self.free if not forced or at > forced[-1]]
                if not ran % 1000:
                    gc.collect()
            waiting = following
        return found

    def settle(self):
        """Get ready to run the application."""
        if not self.settled:
            self.settled = True
            gc.collect()
            gc.freeze()  # What the application loaded is not worth another look for every row.
            self.watch()

    def practise(self):
        """Run two callers that do nothing, so that a copy finds the explorer's own code ready."""
        async def nothing(me):
            return ""
        begin, self.begin = self.begin, lambda row: ([[nothing], [nothing]], lambda: nothing(None))
        self.guarded = True
        self.play(None, 0, (), ())
        self.guarded, self.begin = None, begin

    def explore(self, row, switches):
        """Every outcome in this process, from every known state of the application's data."""
        self.settle()
        self.usual = None
        gc.disable()  # A collection could run the application's finalizers at any instruction.
        try:
            try:
                return self.from_each(row, switches)
            except Adrift as exc:
                self.states = []
                self.notes[f"{exc}, so a schedule started from what earlier ones had left there"] = True
            return self.here(self.each, row, switches)
        finally:
            gc.enable()
            self.rest()

    def here(self, play, row, switches, again=False):
        """All schedules in this process. The first of them make what Proof Harness cannot see, so those need not take the same
        path."""
        self.strict = False
        first = {} if again else self.every(play, row, min(switches, 1))
        self.strict = True
        try:
            found = self.every(play, row, switches)
        except Diverged:
            if not FORKS:
                raise
            if self.states:
                self.state.enter(self.play)
            with Copies(self) as copies:
                found = self.every(copies.each, row, switches)  # Each from what has been left until now.
        self.usual = self.usual or self.paths
        return combined(found, first, "for the first time in this process")

    def from_each(self, row, switches):
        """All schedules from each state, also from those that they lead to. A row that comes back starts from the states
        that are new to it."""
        found, key = {}, repr(row)
        for state in self.states:
            if key in state.rows and (found or state is not self.states[-1]):
                continue
            self.enter(state)
            found = combined(found, self.here(self.from_state, row, switches, bool(found)), "after earlier calls")
            state.rows.add(key)
        if not self.states:
            return self.here(self.each, row, switches)
        return found

    def enter(self, state):
        self.state = state
        if not state.enter(self.play):
            now = type(state.data)()
            names = [name for name in {**state.data.found, **now.found} if state.data.found.get(name) != now.found.get(name)]
            raise Adrift(f"Proof Harness cannot put back what {', '.join(names[:3]) or 'the application'} holds")

    def from_state(self, row, schedules):
        """One after another. Each finds the application's data as the first one did."""
        for schedule in schedules:
            outcome = self.play(row, *schedule)
            if not self.state.data.same():
                path = self.trace, self.free
                self.met((row, *schedule))
                self.enter(self.state)
                self.trace, self.free = path
            yield schedule, outcome

    def met(self, how):
        """Keep this state if it is new."""
        if self.full:
            return
        for again in range(2):
            data = type(self.state.data)()
            if any(data.found == state.data.found for state in self.states):
                return
            if not again:
                gc.collect()  # An object that is only in a cycle is no longer there.
        self.look(data)
        if len(self.states) < MAX_STATES:
            self.states.append(State(data, self.state, how))
        else:
            self.full = True
            last = self.states[-1].data.found
            names = [name for name in data.found if data.found[name] != last.get(name)]
            self.notes[f"earlier calls leave more than {MAX_STATES} different states of the application's data, such as in "
                       f"{', '.join(names[:3])}, and only the first {MAX_STATES} were explored"] = True

    def look(self, data):
        for name, reason in data.unread.items():
            self.notes[f"Proof Harness cannot read {name} ({reason}), so it does not see when earlier calls change it"] = True


class Copies:
    """Copies of this process as it is now. Each runs one schedule, a few at the same time."""

    def __init__(self, explorer):
        self.explorer, self.ready, self.ended = explorer, deque(), []
        self.known = set(explorer.assigned)
        chance = sys.modules.get("random")  # A copy would begin with random numbers of its own.
        self.chance = chance and chance.getstate()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for pid, ask, tell in self.ready:
            ask.close()
            tell.close()
            self.ended.append(pid)
        self.reap()

    def reap(self):
        while self.ended:
            os.waitpid(self.ended.pop(), 0)

    def add(self):
        asked, ask = os.pipe()
        tell, told = os.pipe()
        pid = os.fork()
        if not pid:
            try:
                for file in (ask, tell, *(file.fileno() for _, *files in self.ready for file in files)):
                    os.close(file)
                self.serve(asked, told)
            finally:
                os._exit(1)
        os.close(asked)
        os.close(told)
        self.ready.append((pid, open(ask, "wb"), open(tell, "rb")))

    def serve(self, asked, told):
        with open(asked, "rb") as source:
            request = source.read()
        if not request:
            os._exit(0)  # Not needed.
        explorer = self.explorer
        request, names = pickle.loads(request)
        explorer.assigned.update(names)
        known = set(explorer.assigned)

        def answer(kind, *found):
            with open(told, "wb") as out:
                marshal.dump((kind, *found), out)
            os._exit(0)

        explorer.guarded, explorer.give_up = None, partial(answer, "unsupported")
        if self.chance:
            sys.modules["random"].setstate(self.chance)
        try:
            outcome = explorer.play(*request)
            answer("ran", outcome, explorer.free, explorer.trace.tobytes(), explorer.notes, list(explorer.assigned - known))
        except Diverged:
            answer("diverged")
        except Unsupported as exc:
            answer("unsupported", str(exc))
        except SystemExit as exc:
            answer("exit", str(exc.code))
        except BaseException as exc:
            sys.excepthook(*sys.exc_info())
            answer("exit", f"{type(exc).__name__}: {exc}")

    def each(self, row, schedules):
        """The outcomes in the order of the schedules."""
        schedules, running = iter(schedules), deque()
        try:
            while True:
                while len(running) < COPIES and (schedule := next(schedules, None)):
                    running.append((schedule, self.begin(row, *schedule)))
                if not running:
                    return
                schedule, copy = running.popleft()
                yield schedule, self.end(*copy)
        finally:
            for _, (pid, tell) in running:
                tell.close()
                self.ended.append(pid)

    def begin(self, *request):
        self.reap()
        if not self.ready:
            self.add()
        pid, ask, tell = self.ready.popleft()
        with ask:
            pickle.dump((request, self.explorer.assigned - self.known), ask)
        self.add()
        return pid, tell

    def end(self, pid, tell):
        with tell:
            data = tell.read()
        if not data:
            status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
            raise Unsupported(f"a copy of the application's process ended with {status}")
        self.ended.append(pid)
        kind, *found = marshal.loads(data)
        if kind == "diverged":
            raise Diverged
        if kind == "unsupported":
            raise Unsupported(*found)
        if kind == "exit":
            sys.exit(*found)
        outcome, self.explorer.free, trace, notes, names = found
        self.explorer.assigned.update(names)
        self.explorer.trace = array("q", trace)
        self.explorer.notes.update(notes)
        return outcome


class Clean:
    """The application as it was right after loading. This process runs none of it. Its copies do."""

    def __init__(self, explorer, learn, switches, streams):
        ask, self._ask = os.pipe()
        self._told, tell = os.pipe()
        if os.fork():
            os.close(ask)
            os.close(tell)
            self._ask, self._told = open(self._ask, "wb"), open(self._told, "rb")
            return
        copies = None
        try:
            for file in (self._ask, self._told, *(stream.fileno() for stream in streams)):
                os.close(file)  # They close when the engine or the first process ends.
            learn()
            with open(ask, "rb") as source, open(tell, "wb") as sink:
                while True:
                    row, usual, awaits, own = pickle.load(source)
                    if copies is None:
                        explorer = on_an_event_loop() if awaits else explorer
                        kept.OWN.update(own)
                        explorer.settle()
                        explorer.practise()
                        copies = Copies(explorer)
                    try:
                        reply = "ran", explorer.every(copies.each, row, switches, usual), explorer.notes
                    except Unsupported as exc:
                        reply = "unsupported", str(exc)
                    except SystemExit as exc:
                        reply = "exit", str(exc.code)
                    pickle.dump(reply, sink)
                    sink.flush()
        except (EOFError, BrokenPipeError):
            pass
        except BaseException:
            sys.excepthook(*sys.exc_info())
        finally:
            os._exit(0)

    def explore(self, explorer, row):
        pickle.dump((row, explorer.usual, explorer.awaits, kept.OWN), self._ask)
        self._ask.flush()
        kind, found, *notes = pickle.load(self._told)
        if kind == "unsupported":
            raise Unsupported(found)
        if kind == "exit":
            sys.exit(found)
        explorer.notes.update(*notes)
        return found


EXPLORER = Explorer()


def sleep(seconds):
    EXPLORER.sleep(seconds)


def monotonic():
    """Time stands still during a schedule until a sleep or a time limit ends."""
    return EXPLORER.clock() if EXPLORER.active else _monotonic()


def monotonic_ns():
    return round(monotonic() * 1e9)


def wall():
    if not EXPLORER.active:
        return _time()
    EXPLORER.reads += 1  # Two readings differ, as in reality.
    return EXPLORER.today + EXPLORER.passed + EXPLORER.reads / 1e6


def wall_ns():
    return round(wall() * 1e9)


def _dated(name, place, moment):
    """This function of the time module takes the time from the system when nobody gives it one."""
    real = getattr(time, name)

    @wraps(real)
    def call(*given):
        return real(*given, moment()) if EXPLORER.active and len(given) == place else real(*given)
    return real, call


def _clocks():
    """The clocks of Unix by their number."""
    own = [getattr(time, f"CLOCK_{name}_CPUTIME_ID", None) for name in ("PROCESS", "THREAD")]
    for name, unit in ("clock_gettime", 1), ("clock_gettime_ns", 1e9):
        def call(clock, real=getattr(time, name, None), unit=unit):
            if not EXPLORER.active or clock in own:
                return real(clock)
            now = wall() if clock == time.CLOCK_REALTIME else monotonic()
            return now if unit == 1 else round(now * unit)
        if hasattr(time, name):
            yield getattr(time, name), call


def follow_dates():
    """`datetime` asks the system for the time. It is written in C, so its own methods have to be replaced there."""
    import ctypes
    from datetime import datetime, timezone

    def now(cls, tz=None):
        """Return the current date and time, in this time zone."""
        return cls.fromtimestamp(wall(), tz) if EXPLORER.active else real_now.__get__(None, cls)(tz)

    def utcnow(cls):
        """Return the current date and time in UTC."""
        return cls.fromtimestamp(wall(), timezone.utc).replace(tzinfo=None) if EXPLORER.active else real_utcnow.__get__(None, cls)()

    methods = gc.get_referents(datetime.__dict__)[0]
    real_now, real_utcnow = methods["now"], methods["utcnow"]
    methods.update(now=classmethod(now), utcnow=classmethod(utcnow))
    ctypes.pythonapi.PyType_Modified(ctypes.py_object(datetime))


_CLOCKS = ((_sleep, sleep), (_monotonic, monotonic), (time.monotonic_ns, monotonic_ns), (time.perf_counter, monotonic),
           (time.perf_counter_ns, monotonic_ns), (_time, wall), (time.time_ns, wall_ns), *_clocks(),
           *(_dated(name, 0, wall) for name in ("localtime", "gmtime", "ctime")), _dated("asctime", 0, lambda: time.localtime()),
           _dated("strftime", 1, lambda: time.localtime()))


def install():
    """Replace what makes one thread wait for another, before the application can keep a copy."""
    def start(*_, **__):
        reason = "the application starts a thread of its own, which a threads rule cannot control"
        if EXPLORER.settled:
            EXPLORER.fault(reason)
        sys.exit(reason)

    def wait(self, timeout=None):
        # Without a time limit above 0 nothing would let the other caller take the lock that this gives up.
        return waited(self, timeout if timeout is None or timeout > 0 else 1e-9)

    waited, threading.Condition.wait = threading.Condition.wait, wait
    queue.SimpleQueue = queue._PySimpleQueue
    replaced = [(_allocate, Lock), (_thread.allocate, Lock), (threading.Lock, Lock), (threading.RLock, RLock),
                (_thread.RLock, RLock), *_CLOCKS, (_start, start), (_thread.start_new, start),
                (getattr(_thread, "start_joinable_thread", start), start)]
    replace(replaced)
    threading.Thread.start = start
    try:
        follow_dates()
    except (ImportError, AttributeError, KeyError):
        EXPLORER.notes["datetime.now shows the real time, which stands still for a caller that sleeps"] = True
    follow_compiled()


def follow_compiled():
    """Say which compiled code is not Python's own. Nobody sees when it runs, or whether it waits then."""
    def loaded(name, file):
        if isinstance(file, str) and kept.origin(file) != "":
            EXPLORER.notes[f"compiled code of {name.partition('.')[0]} runs as one step, also when it waits"] = True

    def load(spec, *rest):
        loaded(spec.name, spec.origin)
        return load_compiled(spec, *rest)

    load_compiled, _imp.create_dynamic = _imp.create_dynamic, load
    for name, module in list(sys.modules.items()):
        spec = getattr(module, "__spec__", None)
        if isinstance(getattr(spec, "loader", None), ExtensionFileLoader):
            loaded(name, spec.origin)
    if ctypes := sys.modules.get("ctypes"):
        def opened(name, *rest):
            EXPLORER.notes["compiled code that ctypes calls runs as one step, also when it waits"] = True
            return opens(name, *rest)
        opens, ctypes._dlopen = ctypes._dlopen, opened


def replace(replaced):
    """Python's own modules and the application may have a copy already."""
    for module in list(sys.modules.values()):
        if module is not sys.modules[__name__]:
            for name, value in list(getattr(module, "__dict__", {}).items()):
                for old, new in replaced:
                    if value is old:
                        setattr(module, name, new)


def follow_waits():
    """Say so when a caller waits in a way that lets nobody else go on here."""
    def followed(name, real, timed):
        @wraps(real)
        def call(*args, **options):
            if not (EXPLORER.active and EXPLORER.now):
                return real(*args, **options)
            EXPLORER.notes[f"the application waits with {name}, and the other caller cannot go on meanwhile"] = True
            found = real(*args, **options)
            limit = options.get("timeout", args[1] if len(args) > 1 else None) if timed and not found else None
            if limit and limit > 0:
                EXPLORER.pass_until(EXPLORER.later(limit))  # Or a loop that waits until some time would never end.
            return found
        call.follows = True
        return call

    functions = []
    for owner, names in _WAITS.items():
        module, _, kind = owner.rpartition(".")
        holder = sys.modules.get(module or kind)
        if module and holder:
            holder = getattr(holder, kind, None)
        for name in names if holder else ():
            real = getattr(holder, name, None)
            if real and not hasattr(real, "follows"):
                new = followed(owner if module else f"{owner}.{name}", real, module == "selectors")
                if module:
                    setattr(holder, name, new)
                else:
                    functions.append((real, new))
    if functions:
        replace(functions)


def on_an_event_loop():
    """The explorer for an object with async methods. Both callers are tasks on one event loop."""
    global EXPLORER
    awaits = _beside("awaits")
    before, EXPLORER = EXPLORER, awaits.explorer(sys.modules[__name__])
    EXPLORER.begin, EXPLORER.notes = before.begin, before.notes
    return EXPLORER
