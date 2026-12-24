"""Random programs for two callers: the explorers must find exactly the outcomes of a small model written from docs/threads.md.

This guards the word `exhaustive`. An outcome that the model has and an explorer has not is a hole in every proof."""
import itertools
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

AGENT = Path(os.environ.get("PROOF_HARNESS_AGENT", Path(__file__).resolve().parent))
LONGEST = 6, 6, 5, 3  # Operations of one caller, for each number of forced switches.


class Threads:
    """Two threads. Each read, write, wait and release is a step, and a switch may come before any of them.

    An operation is a word, the name of what it uses and a time limit in milliseconds, or None. What a caller waits for is
    `("sleep",)`, a lock, or to be told about an event, a condition or a store (a queue or a semaphore)."""
    TIMES = None, None, 2000, 1000, 50, 0
    OPS = [("r", "xy")] * 4 + [("w", "xy")] * 4 + [("lock", "lm", TIMES)] * 4 + [("unlock",)] * 2 + [("sleep", "abz")] * 2 + [
        ("set", "e"), ("clear", "e"), ("wait", "e", TIMES), ("put", "qszf", TIMES), ("put", "qszf", TIMES), ("get", "qszf", TIMES),
        ("get", "qszf", TIMES), ("cond", "c", TIMES), ("cond", "c", TIMES), ("notify", "c"), ("notify", "c"), ("fail",), ("make",),
        ("make",), ("call",)]
    SLEEPS = {"a": 10, "b": 1500, "z": 0}
    ROOM = {"f": 1}  # A queue that holds this many.
    ALWAYS = ()  # Pairs of programs that chance seldom gives.
    PATIENT = "sz"  # Stores that look at the clock only after a first wait, also with a limit of 0.

    def start(self, programs, made):
        two = lambda value: [value, value]
        return dict(ops=[list(p) for p in programs], v=two(0), seen=[[], []], held=[[], []], began=two(False), waits=two(None),
                    due=two(None), limit=two(None), raced=two(False), told=two(False), mem={"x": 0, "y": 0},
                    locks=dict.fromkeys("lmc"), count=dict.fromkeys("qszf", 0), event=False, made=made, now=0)

    def same(self, s):
        """What tells this state from another one."""
        return s

    # Who can go on.

    def over(self, s, who):
        return not s["ops"][who] and s["waits"][who] is None

    def free(self, s, who):
        """Whether it can go on without the end of a time limit."""
        kind, *name = s["waits"][who] or ("",)
        return not self.over(s, who) and (kind in ("", "sleep") or s["told"][who]
                                          or kind in ("lock", "relock") and s["locks"][name[0]] is None)

    def may(self, s, who):
        """Whether the limit of this waiting caller may run out although the other one can go on."""
        other, due = 1 - who, s["due"][who]
        return due is not None and s["waits"][who][0] != "sleep" and (
            s["limit"][who] < 1000 or due <= s["now"] or s["raced"][who] or not s["began"][other]
            or s["due"][other] is not None and due <= s["due"][other])

    # What may follow: (state, who goes on, forced switches left), or a word for a stop.

    def step(self, s, who, left):
        other = 1 - who
        if self.over(s, who):
            return self.resume(s, other, left) if self.free(s, other) or s["due"][other] is not None else ["deadlock"]
        found = []
        if left and (self.free(s, other) or self.may(s, other)):
            found += self.resume(s, other, left - 1)
        s = copy(s)
        if not s["began"][who]:
            s["began"][who] = s["raced"][other] = True
        self.run(s, who, *s["ops"][who].pop(0))
        return found + self.follow(s, who, left)

    def resume(self, s, who, left):
        """It has the turn. What it waited for is there, or its time has passed."""
        s = copy(s)
        if s["waits"][who]:
            waits, due = s["waits"][who], s["due"][who]
            late = waits[0] == "sleep" or not self.free(s, who)
            if late:
                s["now"] = max(s["now"], due)
            s["waits"][who], s["due"][who], s["told"][who] = None, None, False
            self.woken(s, who, late, due, *waits)
        return self.follow(s, who, left)

    def follow(self, s, who, left):
        """It has run until its next step, or until it waits."""
        if not s["waits"][who]:
            while s["ops"][who] and s["ops"][who][0][0] == "call":  # The next call begins with its first step.
                s["ops"][who].pop(0)
                s["seen"][who].append("next")
                s["v"][who], s["began"][who] = 0, False
            return [(s, who, left)]
        other, due, theirs, sleeps = 1 - who, s["due"][who], s["due"][1 - who], s["waits"][who][0] == "sleep"
        if self.over(s, other) or not self.free(s, other) and theirs is None:
            return ["deadlock"] if due is None else self.resume(s, who, left)
        if self.free(s, other):
            hands = sleeps or due is None or due > s["now"]
            both = sleeps or not hands or self.may(s, who)
        else:
            hands = due is None or theirs <= due
            both = due is not None and (sleeps or self.may(s, who) if hands else self.may(s, other))
        found = self.resume(s, other if hands else who, left)
        return found + self.resume(s, who if hands else other, left - 1) if both and left else found

    # What an operation does.

    def wait(self, s, who, limit, *what):
        s["waits"][who], s["limit"][who], s["raced"][who] = what, limit, False
        s["due"][who] = None if limit is None else s["now"] + limit

    def tell(self, s, *what):
        for who in range(2):
            if s["waits"][who] == what:
                s["told"][who] = True

    def run(self, s, who, op, name, limit):
        see = s["seen"][who].append
        if op == "r":
            s["v"][who] = s["mem"][name]
            see(s["v"][who])
        elif op == "w":
            s["mem"][name] = s["v"][who] * 2 + 1 + 2 * who
        elif op == "lock":
            if s["locks"][name] is None:
                self.locks(s, who, name)
            elif limit == 0:
                self.fails(s, who)
            else:
                self.wait(s, who, limit, "lock", name)
        elif op == "unlock":
            s["locks"][name] = None
            s["held"][who].pop()
        elif op == "sleep":
            self.wait(s, who, self.SLEEPS[name], "sleep")
        elif op == "set":
            s["event"] = True
            self.tell(s, "told", name)
        elif op == "clear":
            s["event"] = False
        elif op == "wait":
            if s["event"]:
                see(1)
            else:
                self.wait(s, who, limit, "told", name)
        elif op in ("put", "get"):
            self.store(s, who, limit, op, name, name not in self.PATIENT)
        elif op == "cond":
            s["locks"][name] = None
            self.wait(s, who, limit, "told", name)
        elif op == "notify":
            self.tell(s, "told", name)
        elif op == "fail" and s["v"][who] % 2:
            self.fails(s, who)
        elif op == "make":  # Two steps: look whether it is there, then make it.
            if s["made"]:
                see(0)
            else:
                s["ops"][who].insert(0, ("made", "", None))
        elif op == "made":
            s["made"] += 1
            see(1)

    def locks(self, s, who, name):
        s["locks"][name] = who
        s["held"][who].append(name)

    def store(self, s, who, limit, op, name, looks):
        """Put or get at once, give up, or wait to be told of the opposite."""
        count = s["count"]
        if count[name] < self.ROOM.get(name, 99) if op == "put" else count[name]:
            count[name] += 1 if op == "put" else -1
            s["seen"][who].append(1)
            self.tell(s, "get" if op == "put" else "put", name)
        elif looks and limit is not None and limit <= 0:
            s["seen"][who].append(0)
        else:
            self.wait(s, who, limit, op, name)

    def woken(self, s, who, late, due, kind, name=None):
        see = s["seen"][who].append
        if kind == "lock":
            self.fails(s, who) if late else self.locks(s, who, name)
        elif kind == "relock":
            s["locks"][name] = who
        elif kind == "told":
            see(int(not late))
            if name == "c":  # A condition takes its lock again, however long that lasts.
                if s["locks"][name] is None:
                    s["locks"][name] = who
                else:
                    self.wait(s, who, None, "relock", name)
        elif kind != "sleep":
            self.store(s, who, None if due is None else due - s["now"], kind, name, True)

    def fails(self, s, who):
        ops = s["ops"][who]
        later = next((i for i, op in enumerate(ops) if op[0] == "call"), len(ops))
        s["ops"][who] = [("unlock", name, None) for name in reversed(s["held"][who])] + ops[later:]
        s["seen"][who].append("raised")


class Rubies(Threads):
    """Two threads of Ruby. Locks have no time limit, `try_lock` is one of 0. `wait` takes from a queue that `set` closes."""
    TIMES = Threads.TIMES
    OPS = [("r", "xy")] * 4 + [("w", "xy")] * 4 + [("lock", "lm", (None, None, 0))] * 4 + [("unlock",)] * 2 + [("sleep", "abz")] * 2 + [
        ("set", "e"), ("wait", "e", TIMES), ("put", "qf", TIMES), ("put", "qf", TIMES), ("get", "qf", TIMES), ("get", "qf", TIMES),
        ("cond", "c", TIMES), ("cond", "c", TIMES), ("notify", "c"), ("notify", "c"), ("nap", "c", (1500, 10)), ("fail",), ("make",),
        ("make",), ("call",)]
    PATIENT = ""

    def free(self, s, who):
        kind, *name = s["waits"][who] or ("",)
        if kind in ("put", "get"):
            count = s["count"][name[0]]
            return bool(count < self.ROOM.get(name[0], 99) if kind == "put" else count)
        return super().free(s, who)

    def run(self, s, who, op, name, limit):
        if op == "nap":
            s["locks"][name] = None
            self.wait(s, who, limit, "sleep", name)
        elif op == "wait" and (s["event"] or limit == 0):
            pass
        else:
            super().run(s, who, op, name, limit)

    def woken(self, s, who, late, due, kind, name=None):
        if kind == "sleep" and name:
            kind = "relock"
            if s["locks"][name] is not None:
                return self.wait(s, who, None, kind, name)
        if (kind, name) != ("told", "e"):
            super().woken(s, who, late, due, kind, name)


class Tasks:
    """Two tasks on one event loop. What a caller does next is a queue of jobs, and a switch may come before any of them.

    An operation runs at once until it waits for something. That is `lock`, `told`, `put` or `get` with a name, or `sleep`."""
    TIMES = None, None, 2000, 1000, 50, 0
    OPS = [("r", "xy")] * 4 + [("w", "xy")] * 4 + [("zero",)] * 4 + [("lock", "lm", TIMES)] * 4 + [("unlock",)] * 2 + [
        ("sleep", "ab")] * 2 + [("set", "e"), ("clear", "e"), ("wait", "e", TIMES), ("put", "qsf", TIMES), ("put", "qsf", TIMES),
        ("get", "qsf", TIMES), ("get", "qsf", TIMES), ("cond", "c", TIMES), ("cond", "c", TIMES), ("notify", "c"), ("notify", "c"),
        ("fail",), ("make",), ("call",), ("plain",), ("gather", "xy"), ("slowly", "xy"), ("cancel", "xy"), ("under", "xy", (50, 2000))]
    SLEEPS = Threads.SLEEPS
    ROOM = Threads.ROOM
    ALWAYS = ()

    def start(self, programs, made):
        two = lambda value: [value, value]
        return dict(ops=[list(p) for p in programs], v=two(0), seen=[[], []], held=[[], []], began=two(False), done=two(False),
                    queue=[[("go",)], [("go",)]], timers=[[], []], waits=two(None), future=two(""), cancelled=two(False),
                    after=two(None), children=two(0), turned=two(False), calls=0, mem={"x": 0, "y": 0}, locks=dict.fromkeys("lmc"),
                    count=dict.fromkeys("qsf", 0), event=False, made=made, now=0)

    same = Threads.same

    def over(self, s, who):
        return s["done"][who]

    # Who can go on. A timer is (when it ends, its job, the time limit or None for a sleep, the calls that had begun).

    def refresh(self, s, who):
        while s["timers"][who] and s["timers"][who][0][0] <= s["now"]:
            s["queue"][who].append(s["timers"][who].pop(0)[1])

    def free(self, s, who):
        return bool(s["queue"][who]) or any(limit is None for _, _, limit, _ in s["timers"][who])

    def may(self, s, who):
        other = 1 - who
        if self.free(s, who) or not s["timers"][who]:
            return False
        due, _, limit, calls = s["timers"][who][0]
        return limit < 1000 or calls != s["calls"] or not s["began"][other] or (
            not s["queue"][other] and bool(s["timers"][other]) and due <= s["timers"][other][0][0])

    def step(self, s, who, left):
        s, other = copy(s), 1 - who
        self.refresh(s, who)
        self.refresh(s, other)
        turned, timers, theirs = s["turned"][who], s["timers"][who], s["timers"][other]
        if s["queue"][who]:
            found = []
            if left and (self.free(s, other) or self.may(s, other)):
                found.append(self.turn(s, other, left - 1))
            if left and timers and (timers[0][2] is None or timers[0][2] < 1000):
                found.append(self.fire(s, who, left - 1))
            s["turned"][who] = False
            job, *given = s["queue"][who].pop(0)
            getattr(self, job)(s, who, *given)
            return [*found, (s, who, left)]
        if turned and timers:
            return [self.fire(s, who, left)]
        sleeps = any(limit is None for _, _, limit, _ in timers)
        if not timers:
            return [self.turn(s, other, left)] if self.free(s, other) or theirs else ["deadlock"]
        if self.free(s, other):
            hands, both = True, not sleeps and self.may(s, who)
        elif not theirs:
            hands, both = False, False
        else:
            hands = theirs[0][0] <= timers[0][0]
            both = sleeps or self.may(s, who) if hands else self.may(s, other)
        found = [self.turn(s, other if hands else who, left)]
        return found + [self.turn(s, who if hands else other, left - 1)] if both and left else found

    def turn(self, s, who, left):
        s = copy(s)
        s["turned"][who] = True
        return s, who, left

    def fire(self, s, who, left):
        s = copy(s)
        s["now"] = max(s["now"], s["timers"][who][0][0])
        return s, who, left

    # Jobs.

    def go(self, s, who):
        """The caller goes on after what it waited for, until it waits again."""
        waits, given, cancelled = s["waits"][who], s["future"][who] == "granted", s["cancelled"][who]
        s["waits"][who], s["future"][who], s["cancelled"][who] = None, "", False
        if waits:
            self.woken(s, who, cancelled, given, *waits)
        ops = s["ops"][who]
        while s["waits"][who] is None:
            if not s["began"][who]:
                s["began"][who], s["v"][who] = True, 0
                s["calls"] += 1
            if ops and ops[0][0] != "call":
                self.run(s, who, *ops.pop(0))
                ops = s["ops"][who]
                continue
            s["began"][who] = False
            if not ops:
                s["done"][who] = True
                return
            ops.pop(0)
            s["seen"][who].append("next")
            self.pause(s, who)

    def expire(self, s, who):
        """A time limit has run out. The caller is cancelled, also when what it waits for has just been given."""
        s["cancelled"][who] = True
        if s["future"][who] == "waits":
            s["future"][who] = "cancelled"
            s["queue"][who].append(("go",))

    def child(self, s, who, tmp, *ops):
        """A task of the caller goes on until it waits. The last one that ends wakes the caller."""
        for i, (op, name) in enumerate(ops):
            if op == "r":
                tmp = s["mem"][name]
            elif op == "w":
                s["mem"][name] = tmp * 2 + 1 + 2 * who
            else:
                rest = "child", tmp, *ops[i + 1:]
                return self.timer(s, who, self.SLEEPS[name], ("hop", rest), None) if op == "sleep" else self.hop(s, who, rest)
        s["children"][who] -= 1
        if not s["children"][who]:
            self.grant(s, who)

    def hop(self, s, who, job):
        s["queue"][who].append(job)

    def grant(self, s, who):
        if s["future"][who] == "waits":
            s["future"][who] = "granted"
            s["queue"][who].append(("go",))

    # What waits.

    def timer(self, s, who, time, job, limit):
        s["timers"][who].append((s["now"] + time, job, limit, s["calls"]))
        s["timers"][who].sort(key=lambda timer: timer[0])

    def wait(self, s, who, *what):
        s["waits"][who], s["future"][who] = what, "waits"

    def pause(self, s, who):
        self.wait(s, who, "pause")
        self.grant(s, who)

    def queues(self, s, who, *what):
        return s["waits"][who] == what and s["future"][who] != "cancelled"

    def tell(self, s, who, *what):
        """Wake the other caller if it waits for this."""
        found = s["waits"][1 - who] == what and s["future"][1 - who] == "waits"
        if found:
            self.grant(s, 1 - who)
        return found

    def limited(self, s, who, limit):
        if limit is not None:
            self.timer(s, who, limit, ("expire",), limit)

    def unlimited(self, s, who):
        s["timers"][who] = [timer for timer in s["timers"][who] if timer[1] != ("expire",)]
        s["queue"][who] = [job for job in s["queue"][who] if job != ("expire",)]

    # What an operation does.

    def run(self, s, who, op, name, limit):
        see = s["seen"][who].append
        if op == "put" and name == "s":
            s["count"][name] += 1
            self.give(s, who)
            see(1)
        elif op in ("lock", "wait", "put", "get", "cond"):
            if limit == 0:  # It is cancelled before it begins.
                self.wait(s, who, "never", op, name)
                return self.grant(s, who)
            self.limited(s, who, limit)
            if op == "cond":
                self.release(s, who, name)
                self.wait(s, who, "told", name)
            elif op != "wait":
                self.enter(s, who, op, name)
            elif s["event"]:
                self.ends(s, who, op, name, 1)
            else:
                self.wait(s, who, "told", name)
        elif op == "r":
            s["v"][who] = s["mem"][name]
            see(s["v"][who])
        elif op == "w":
            s["mem"][name] = s["v"][who] * 2 + 1 + 2 * who
        elif op == "unlock":
            s["held"][who].pop()
            self.release(s, who, name)
        elif op == "zero":
            self.pause(s, who)
        elif op == "sleep":
            self.wait(s, who, "sleep")
            self.timer(s, who, self.SLEEPS[name], ("grant",), None)
        elif op in ("set", "clear"):
            s["event"] = op == "set"
            if op == "set":
                self.tell(s, who, "told", name)
        elif op == "notify":
            self.tell(s, who, "told", name)
        elif op == "fail" and s["v"][who] % 2:
            self.fails(s, who)
        elif op == "make":
            if s["made"]:
                see(0)
            else:
                s["ops"][who].insert(0, ("made", "", None))
                self.pause(s, who)
        elif op == "made":
            s["made"] = 1
            see(1)
        elif op in ("gather", "slowly"):
            change = [("r", name), ("zero", ""), ("zero", ""), ("zero", ""), ("w", name)]
            second = [("sleep", "a"), ("r", name), ("w", "y")] if op == "slowly" else [("r", "x"), ("zero", ""), ("w", "x")]
            s["children"][who] = 2
            self.wait(s, who, "children")
            s["queue"][who] += [("child", 0, *change), ("child", 0, *second)]
        elif op == "cancel":  # The child has come to its pause by the time that the caller cancels it.
            s["children"][who] = 2
            s["queue"][who].append(("child", 0, ("w", name), ("zero", ""), ("w", "y")))
            s["ops"][who].insert(0, ("stop", "", None))
            self.pause(s, who)
        elif op == "stop":
            s["queue"][who] = [job for job in s["queue"][who] if job[0] != "child"]
            self.pause(s, who)
        elif op == "under":
            self.limited(s, who, limit)
            s["ops"][who][:0] = [("sleep", "a", None), ("w", name, None), ("sleep", "b", None), ("w", "x", None), ("ended", "", None)]
        elif op == "ended":
            self.unlimited(s, who)
            see(1)

    def release(self, s, who, name):
        s["locks"][name] = None
        self.tell(s, who, "lock", name)

    def give(self, s, who):
        """Give what a semaphore has to the other caller if that waits."""
        if s["count"]["s"] and self.tell(s, who, "get", "s"):
            s["count"]["s"] -= 1

    def enter(self, s, who, op, name):
        """Take a lock, or put or get, or wait behind the other caller."""
        count, other = s["count"], 1 - who
        if op == "lock":
            waits = s["locks"][name] is not None or self.queues(s, other, op, name)
        elif name == "s":
            waits = not count[name] or self.queues(s, other, op, name)
        else:
            waits = count[name] == self.ROOM.get(name, 99) if op == "put" else not count[name]
        if waits:
            return self.wait(s, who, op, name)
        if op == "lock":
            s["locks"][name] = who
        else:
            count[name] += 1 if op == "put" else -1
            if name != "s":
                self.tell(s, who, "get" if op == "put" else "put", name)
        self.ends(s, who, op, name, 1)

    def woken(self, s, who, cancelled, given, kind, name="", of=""):
        if kind == "never":
            self.ends(s, who, name, of, 0)
        elif kind == "sleep" and cancelled:
            ops = s["ops"][who]
            del ops[:next(i for i, op in enumerate(ops) if op[0] == "ended") + 1]
            s["timers"][who], s["queue"][who] = [], []
            s["seen"][who].append(0)
        elif kind == "told" and name == "c":  # A condition takes its lock again, however long that lasts.
            s["after"][who] = int(not cancelled)
            self.enter(s, who, "lock", name)
        elif kind == "told":
            self.ends(s, who, "wait", name, int(not cancelled))
        elif kind == "lock" and not cancelled:
            s["locks"][name] = who
            self.ends(s, who, kind, name, 1)
        elif kind == "lock":
            if s["locks"][name] is None:
                self.tell(s, who, kind, name)
            if s["after"][who] is None:
                self.ends(s, who, kind, name, 0)
            else:
                s["after"][who] = 0
                self.enter(s, who, kind, name)
        elif kind in ("put", "get") and name == "s":
            s["count"][name] += cancelled and given
            self.give(s, who)
            self.ends(s, who, kind, name, int(not cancelled))
        elif kind in ("put", "get") and not cancelled:
            self.enter(s, who, kind, name)
        elif kind in ("put", "get"):
            count = s["count"][name]
            if given and (count < self.ROOM.get(name, 99) if kind == "put" else count):
                self.tell(s, who, kind, name)
            self.ends(s, who, kind, name, 0)

    def ends(self, s, who, op, name, well):
        """The operation is over, and its time limit with it."""
        after, s["after"][who] = s["after"][who], None
        self.unlimited(s, who)
        if after is not None:
            s["seen"][who].append(after)
            if not after:
                self.tell(s, who, "told", name)
        elif op != "lock":
            s["seen"][who].append(well)
        elif well:
            s["held"][who].append(name)
        else:
            self.fails(s, who)

    fails = Threads.fails


class Promises(Tasks):
    """Two async calls in Node. An await of a promise is a job, as is a timer that rings.

    An await of anything else goes on without a turn, but the jobs that the other caller had ready may come before it.
    `poll` looks at the clock, `under` has a time limit for several waits and `once` for one event."""
    OPS = [("r", "xy")] * 4 + [("w", "xy")] * 4 + [("settled",), ("soon",), ("micro",), ("zero",), ("then",)] + [("plain",)] * 6 + [
        ("lock", "lm", Threads.TIMES)] * 4 + [("unlock",)] * 2 + [("sleep", "ab")] * 2 + [("set", "e"), ("clear", "e"),
        ("wait", "e", Threads.TIMES), ("put", "q"), ("put", "q"), ("get", "q", Threads.TIMES), ("get", "q", Threads.TIMES),
        ("emit", "n"), ("emit", "n"), ("once", "n", (None, 2000, 50)), ("race", "e", Threads.TIMES[2:]), ("poll", "e"), ("fail",), ("make",), ("make",),
        ("call",), ("late",), ("gather", "xy"), ("cancel", "xy"), ("under", "xy", (50, 2000))] + [("slowly", "xy")] * 4
    SLEEPS = {**Threads.SLEEPS, "i": 1 / 1024}
    # The second caller already waits when the first one puts. Node itself would let it go on at the first plain await, and
    # to see y without the last x it has to come at the second one.
    ALWAYS = [[[("w", "x", None), ("put", "q", None), ("plain", "", None), ("r", "x", None), ("w", "y", None), ("plain", "", None),
                ("r", "y", None), ("w", "x", None)], [("r", "x", None), ("get", "q", None), ("r", "y", None), ("r", "x", None)]],
              # The tick of the first caller goes before the promises of the second one, in a turn of its own.
              [[("soon", "", None), ("slowly", "x", None)],
               [("cancel", "x", None), ("w", "x", None), ("settled", "", None), ("slowly", "y", None)]],
              # The time limit ends before the caller that would put something there begins at all.
              [[("put", "q", None), ("w", "y", None)], [("get", "q", 0), ("plain", "", None)]],
              # One caller goes on at an await although the job of the other one came first, and more than once.
              [[("sleep", "b", None), ("slowly", "x", None)], [("slowly", "x", None)]]]

    def start(self, programs, made):
        return super().start(programs, made) | dict(ready=[], asks=[], signal=[None, None], number=0)

    def step(self, s, who, left):
        """`ready` are the calls that go on before anybody has a turn, and `asks` one that may let the other go first."""
        if s["asks"]:
            me, count, after = s["asks"]
            found = [copy(s)]
            found[0]["asks"] = []
            found[0]["ready"].append((me, after, ("go",)))
            if count and left:
                found.append(copy(s))
                found[1]["ready"].append((1 - me, 0, found[1]["queue"][1 - me].pop(0)))
                found[1]["asks"] = [me, count - 1, after]
            return [(then, who, left - i) for i, then in enumerate(found)]
        if s["ready"]:
            s = copy(s)
            me, after, (job, *given) = s["ready"].pop(0)
            if after:
                s["ready"].append((me, after - 1, (job, *given)))
            else:
                getattr(self, job)(s, me, *given)
            return [(s, who, left)]
        return super().step(s, who, left)

    def same(self, s):
        """Only how long a timer still lasts matters, unless the caller looks at the clock."""
        if any(op == "again" for ops in s["ops"] for op, *_ in ops):
            return s
        return s | dict(now=0, timers=[[(round(due - s["now"], 3), *timer) for due, *timer in timers] for timers in s["timers"]])

    def ask(self, s, who, after):
        self.wait(s, who, "pause")
        s["future"][who] = "granted"
        self.refresh(s, 1 - who)
        s["asks"] = [who, len(s["queue"][1 - who]), after]

    def child(self, s, who, tmp, *ops):
        super().child(s, who, tmp, *[("sleep", "i") if op == ("zero", "") else op for op in ops])

    # Time limits. The timer of a signal is never cleared. Nothing tells a limit from a sleep except how long it lasts.

    def timer(self, s, who, time, job, limit):
        super().timer(s, who, time, job, time if time >= 1000 else None)

    def limited(self, s, who, limit, job="expire"):
        s["number"] += 1
        if limit is not None:
            self.timer(s, who, max(limit, 1), (job, s["number"]), None)
        return s["number"]

    def unlimited(self, s, who, job="expire"):
        s["timers"][who] = [timer for timer in s["timers"][who] if timer[1][0] != job]
        s["queue"][who] = [one for one in s["queue"][who] if one[0] != job]
        s["ready"] = [one for one in s["ready"] if one[0] != who or one[2][0] != job]

    def grant(self, s, who):
        if s["future"][who] == "waits":
            self.unlimited(s, who)
        super().grant(s, who)

    def expire(self, s, who, number):
        """What the caller waits for has not come in time."""
        if s["future"][who] == "waits" and s["waits"][who][-1] == number:
            s["future"][who] = "expired"
            s["queue"][who].append(("go",))

    late = expire

    def abort(self, s, who, number):
        if s["signal"][who] == number:
            s["signal"][who] = 0
            if s["future"][who] == "waits":
                self.unlimited(s, who, "grant")
                s["future"][who] = "expired"
                s["queue"][who].append(("go",))

    def background(self, s, who, name):
        s["mem"][name] = 1 + 2 * who

    def woken(self, s, who, cancelled, given, kind, *what):
        see = s["seen"][who].append
        if kind == "lock" and given:
            s["held"][who].append(what[0])
        elif kind == "lock":
            self.fails(s, who)
        elif kind == "told":
            see(int(given))
        elif kind == "sleep" and not given:  # Its signal has ended all of it.
            ops = s["ops"][who]
            del ops[:next(i for i, op in enumerate(ops) if op[0] == "ended") + 1]
            s["signal"][who] = None
            see(0)

    def run(self, s, who, op, name, limit):
        see, count, ops = s["seen"][who].append, s["count"], s["ops"][who]
        if op in ("settled", "soon", "micro", "late"):
            self.pause(s, who)
        elif op == "zero":
            super().run(s, who, "sleep", "i", None)
        elif op in ("plain", "then"):
            self.ask(s, who, 2 if op == "then" else 0)
        elif op == "lock" and s["locks"][name] is None:
            s["locks"][name] = who
            s["held"][who].append(name)
            self.pause(s, who)
        elif op == "lock":
            self.wait(s, who, op, name, self.limited(s, who, limit))
        elif op == "unlock":
            s["held"][who].pop()
            s["locks"][name] = 1 - who if self.tell(s, who, "lock", name) else None
        elif op in ("wait", "race") and s["event"] or op == "get" and count[name]:
            if op == "get":
                count[name] -= 1
            elif op == "race":  # Its timer is there all the same.
                self.limited(s, who, limit, "late")
            see(1)
            self.pause(s, who)
        elif op in ("wait", "get", "once", "race"):
            self.wait(s, who, "told", name, self.limited(s, who, limit, "expire" if op in ("wait", "get") else "late"))
        elif op in ("set", "clear"):
            s["event"] = op == "set"
            if op == "set":
                self.tell(s, who, "told", name)
        elif op == "put":
            count[name] += not self.tell(s, who, "told", name)
        elif op == "emit":
            self.tell(s, who, "told", name)
        elif op == "poll":
            ops.insert(0, ("again", "", s["now"] + 30))
        elif op == "again":
            if not s["event"] and s["now"] < limit:
                ops.insert(0, (op, name, limit))
                self.wait(s, who, "pause")
                self.timer(s, who, 20, ("grant",), None)
            else:
                see(int(s["event"]))
        elif op in ("gather", "slowly"):
            change = [("r", name), ("zero", ""), ("zero", ""), ("zero", ""), ("w", name)]
            second = [("sleep", "a"), ("r", name), ("w", "y")] if op == "slowly" else [("r", "x"), ("zero", ""), ("w", "x")]
            s["children"][who] = 2
            self.wait(s, who, "children")
            self.child(s, who, 0, *change)
            self.child(s, who, 0, *second)
        elif op == "cancel":
            self.timer(s, who, 10, ("background", name), None)
            ops.insert(0, ("stop", "", None))
            self.pause(s, who)
        elif op == "stop":
            self.unlimited(s, who, "background")
        elif op == "under":
            s["signal"][who] = self.limited(s, who, limit, "abort")
            ops[:0] = [("sleep", "a", None), ("w", name, None), ("sleep", "b", None), ("w", "x", None), ("ended", "", None)]
        elif op == "ended":
            s["signal"][who] = None
            see(1)
        elif op == "sleep" and s["signal"][who] == 0:
            self.wait(s, who, "sleep")
            s["future"][who] = "expired"
            s["queue"][who].append(("go",))
        else:
            super().run(s, who, op, name, limit)

    def tell(self, s, who, *what):
        found = s["future"][1 - who] == "waits" and s["waits"][1 - who][:len(what)] == what
        if found:
            self.grant(s, 1 - who)
        return found


def copy(s):
    return {k: [list(x) if isinstance(x, list) else x for x in v] if isinstance(v, list) else dict(v) if isinstance(v, dict) else v
            for k, v in s.items()}


def replies(seen):
    """What each call of one caller returned or raised."""
    calls = [[]]
    for value in seen:
        if value == "next":
            calls.append([])
        else:
            calls[-1].append(value)
    return [["raised"] if "raised" in call else call for call in calls]


def leads(seen, wanted):
    """Whether what a caller has seen so far can become what it has seen in the end."""
    *done, last = replies(seen)
    then = wanted[len(done)] if len(done) < len(wanted) else None
    return then is not None and done == wanted[:len(done)] and (then == ["raised"] or last == then[:len(last)])


def outcomes(model, programs, bound, made, sought=None):
    """What two callers can see with this many forced switches, or only which of the `sought` outcomes."""
    found, known = set(), set()
    state = model.start(programs, made)
    waiting = [(state, who, bound) for who in range(2)]
    ends = [json.loads(one)[:2] for one in sought or () if one != "deadlock"]
    while waiting and not (sought is not None and sought <= found):
        s, who, left = waiting.pop()
        if all(model.over(s, c) for c in range(2)):
            assert not any(s["held"])
            found.add(json.dumps([*map(replies, s["seen"]), list(s["mem"].values())]))
            continue
        for then in model.step(s, who, left):
            if then == "deadlock":
                found.add("deadlock")
            elif (key := repr((model.same(then[0]), *then[1:]))) not in known:
                known.add(key)
                if sought is None or "deadlock" in sought or any(all(map(leads, then[0]["seen"], end)) for end in ends):
                    waiting.append(then)
    return found


def program(chance, model, longest):
    """One caller's operations. Locks are held within each other."""
    done, held = [], []

    def unlock(names):
        done.extend(("unlock", name, None) for name in reversed(names))
        del held[len(held) - len(names):]

    for _ in range(chance.randint(2, longest)):
        op, names, times = (*chance.choice(model.OPS), "", ())[:3]
        name, limit = chance.choice(names) if names else "", chance.choice(times) if times else None
        if op == "lock":
            if name not in held:
                held.append(name)
                done.append((op, name, limit))
        elif op == "unlock":
            unlock(held[-1:])
        elif op == "call":
            unlock(held[:])
            done.append((op, "", None))
        elif op in ("cond", "notify", "nap"):
            ours = "c" not in held
            if ours:
                held.append("c")
                done.append(("lock", "c", None))
            done.append((op, name, limit))
            if ours and chance.random() < 0.7:
                unlock(["c"])
        else:
            done.append((op, name, limit))
    unlock(held[:])
    while done and done[0][0] == "call":
        del done[0]
    return done or [("w", "x", None)]


def calls(ops):
    """The operations of each call."""
    found = [[]]
    for op in ops:
        if op[0] == "call":
            found.append([])
        else:
            found[-1].append(op)
    return found


def methods(pairs):
    """Each method's name, its number within the pair, its caller and its operations."""
    for i, pair in enumerate(pairs):
        for who, ops in enumerate(pair):
            for n, call in enumerate(calls(ops)):
                yield f"{'ab'[who]}{i}x{n}", i, who, call


def python(pairs):
    lines = ["import queue, threading, time", "made = [None]", "class App:", " def __init__(self):",
             "  self.x = self.y = 0", "  self.l, self.m, self.c = threading.Lock(), threading.RLock(), threading.Condition()",
             "  self.e, self.s = threading.Event(), threading.Semaphore(0)",
             "  self.q, self.z, self.f = queue.Queue(), queue.SimpleQueue(), queue.Queue(1)",
             " def read(self): return dict(x=self.x, y=self.y)"]
    for method, _, who, ops in methods(pairs):
        lines += [f" def {method}(self):", "  v, seen, k = 0, [], 0"]
        depth, undo = 2, []
        for op, name, limit in ops:
            pad, most = " " * depth, None if limit is None else limit / 1000
            if op == "unlock":
                depth -= 1
                lines += [" " * (depth + 1) + "k += 1"] + ([" " * depth + f"finally: self.{name}.release()"] if undo.pop() else [])
            elif op == "lock":
                if limit is not None:
                    how = f"timeout={most}" if limit or name == "l" else "False"
                    lines.append(pad + f"if not self.{name}.acquire({how}): raise ValueError")
                lines.append(pad + (f"with self.{name}:" if limit is None else "try:"))
                undo.append(limit is not None)
                depth += 1
            else:
                lines += [pad + line for line in {
                    "r": [f"v = self.{name}", "seen.append(v)"], "w": [f"self.{name} = v * 2 + {1 + 2 * who}"],
                    "sleep": [f"time.sleep({Threads.SLEEPS.get(name, 0) / 1000})"], "set": ["self.e.set()"],
                    "clear": ["self.e.clear()"], "wait": [f"seen.append(int(self.e.wait({most})))"],
                    "cond": [f"seen.append(int(self.c.wait({most})))"], "notify": ["self.c.notify()"],
                    "put": ["self.s.release()", "seen.append(1)"] if name == "s" else [
                        f"try: self.{name}.put(1, timeout={most}); k = 1", "except queue.Full: k = 0", "seen.append(k)"],
                    "get": [f"seen.append(int(self.s.acquire(timeout={most})))"] if name == "s" else [
                        f"try: self.{name}.get(timeout={most}); k = 1", "except queue.Empty: k = 0", "seen.append(k)"],
                    "fail": ["if v % 2: raise ValueError"],
                    "make": ["if made[0] is None:", " made[0] = 1", " seen.append(1)", "else: seen.append(0)"]}[op]]
        lines.append("  return seen")
    return "\n".join(lines) + "\n"


def tasks(pairs):
    lines = ["import asyncio", "made = [None]", "async def plain(): pass", "class App:", " def __init__(self):", "  self.x = self.y = 0",
             "  self.l, self.m, self.c = asyncio.Lock(), asyncio.Lock(), asyncio.Condition()",
             "  self.e, self.s, self.q, self.f = asyncio.Event(), asyncio.Semaphore(0), asyncio.Queue(), asyncio.Queue(1)",
             " def read(self): return dict(x=self.x, y=self.y)", " async def change(self, name, by, pauses):",
             "  v = getattr(self, name)", "  for _ in range(pauses): await asyncio.sleep(0)", "  setattr(self, name, v * 2 + by)",
             " async def later(self, name, by):", "  await asyncio.sleep(0.01)", "  self.y = getattr(self, name) * 2 + by",
             " async def twice(self, name, by):", "  setattr(self, name, by)", "  await asyncio.sleep(0)", "  self.y = by"]
    for method, _, who, ops in methods(pairs):
        lines += [f" async def {method}(self):", "  v, seen, k = 0, [], 0"]
        depth, by, undo = 2, 1 + 2 * who, []
        for op, name, limit in ops:
            pad, most = " " * depth, None if limit is None else limit / 1000
            until = lambda work: f"await {work}" if most is None else f"await asyncio.wait_for({work}, {most})"
            known = lambda work: [f"try: {until(work)}; k = 1", "except TimeoutError: k = 0", "seen.append(k)"]
            if op == "unlock":
                depth -= 1
                lines += [" " * (depth + 1) + "k += 1"] + ([" " * depth + f"finally: self.{name}.release()"] if undo.pop() else [])
            elif op == "lock":
                lines += [pad + f"async with self.{name}:"] if limit is None else [pad + until(f"self.{name}.acquire()"), pad + "try:"]
                undo.append(limit is not None)
                depth += 1
            else:
                lines += [pad + line for line in {
                    "r": [f"v = self.{name}", "seen.append(v)"], "w": [f"self.{name} = v * 2 + {by}"],
                    "zero": ["await asyncio.sleep(0)"], "plain": ["await plain()"],
                    "sleep": [f"await asyncio.sleep({Tasks.SLEEPS.get(name, 0) / 1000})"], "set": ["self.e.set()"],
                    "clear": ["self.e.clear()"], "wait": known("self.e.wait()"), "cond": known("self.c.wait()"),
                    "notify": ["self.c.notify()"], "put": ["self.s.release()", "seen.append(1)"] if name == "s" else known(f"self.{name}.put(1)"),
                    "get": known("self.s.acquire()" if name == "s" else f"self.{name}.get()"), "fail": ["if v % 2: raise ValueError"],
                    "make": ["if made[0] is None:", " await asyncio.sleep(0)", " made[0] = 1", " seen.append(1)", "else: seen.append(0)"],
                    "gather": [f"await asyncio.gather(self.change('{name}', {by}, 3), self.change('x', {by}, 1))"],
                    "slowly": ["async with asyncio.TaskGroup() as group:", f" group.create_task(self.change('{name}', {by}, 3))",
                               f" group.create_task(self.later('{name}', {by}))"],
                    "cancel": [f"task = asyncio.create_task(self.twice('{name}', {by}))", "await asyncio.sleep(0)", "task.cancel()",
                               "try: await task", "except asyncio.CancelledError: pass"],
                    "under": ["try:", f" async with asyncio.timeout({most}):", "  await asyncio.sleep(0.01)", f"  self.{name} = v * 2 + {by}",
                              "  await asyncio.sleep(1.5)", f"  self.x = v * 2 + {by}", " seen.append(1)", "except TimeoutError: seen.append(0)"],
                }[op]]
        lines.append("  return seen")
    return "\n".join(lines) + "\n"


def ruby(pairs):
    lines = ["require 'monitor'", "MADE = [nil]", "class App", "def initialize", "@x = @y = 0", "@l, @m, @e, @q, @f = Mutex.new, "
             "Monitor.new, Queue.new, Queue.new, SizedQueue.new(1)", "@c, @d = Mutex.new, Monitor.new",
             "@c_cond, @d_cond = ConditionVariable.new, @d.new_cond", "end", "def read = { x: @x, y: @y }"]
    for method, i, who, ops in methods(pairs):
        lines += [f"def {method}", "v = 0", "seen = []"]
        naps = any(op == "nap" for pair in pairs[i] for op, *_ in pair)  # Only a mutex can.
        c, undo = "c" if i % 2 or naps else "d", []
        for op, name, limit in ops:
            most = "" if limit is None else f"timeout: {limit / 1000}"
            told = ", ".join(["@c"] * (c == "c") + ([] if limit is None else [str(limit / 1000)]))
            if op == "unlock":
                lines += undo.pop()
            elif op == "lock":
                name = c if name == "c" else name
                lines += [f"@{name}.synchronize do"] if limit is None else [f"raise ArgumentError unless @{name}.try_{'lock' if name != 'm' else 'enter'}",
                                                                          "begin"]
                undo.append(["end"] if limit is None else ["ensure", f"@{name}.{'unlock' if name != 'm' else 'exit'}", "end"])
            else:
                lines += {
                    "r": [f"v = @{name}", "seen << v"], "w": [f"@{name} = v * 2 + {1 + 2 * who}"],
                    "sleep": ["Thread.pass" if name == "z" else f"sleep {Threads.SLEEPS.get(name, 0) / 1000}"],
                    "set": ["@e.close"], "wait": [f"@e.pop({most})"], "nap": [f"@c.sleep({limit and limit / 1000})"],
                    "cond": [f"seen << (@{c}_cond.wait({told}) ? 1 : 0)"], "notify": [f"@{c}_cond.signal"],
                    "put": [f"seen << (@{name}.push(1{', ' + most if most and name == 'f' else ''}) ? 1 : 0)"],
                    "get": [f"seen << (@{name}.pop({most}) || 0)"], "fail": ["raise ArgumentError if v.odd?"],
                    "make": ["if MADE[0].nil?", "MADE[0] = 1", "seen << 1", "else", "seen << 0", "end"]}[op]
        lines += ["seen", "end"]
    return "\n".join([*lines, "end", ""])


JAVASCRIPT = """const { setTimeout: sleep, setImmediate: pause } = require("node:timers/promises");
const { EventEmitter, once } = require("node:events");
const made = [null];
class Waiting {
  all = [];
  until(limit) {
    return new Promise(done => {
      const timer = limit === undefined ? undefined : setTimeout(() => {
        this.all.splice(this.all.findIndex(one => one.done === done), 1);
        done(0);
      }, limit);
      this.all.push({ done, timer });
    });
  }
  wake() {
    const one = this.all.shift();
    clearTimeout(one?.timer);
    one?.done(1);
    return one !== undefined;
  }
}
class Lock extends Waiting {
  held = false;
  take(limit) {
    if (this.held) return this.until(limit);
    this.held = true;
    return Promise.resolve(1);
  }
  give() { this.held = this.wake(); }
}
class Event extends Waiting {
  on = false;
  wait(limit) { return this.on ? Promise.resolve(1) : this.until(limit); }
  set() { this.on = true; while (this.wake()); }
}
class Store extends Waiting {
  count = 0;
  put() { if (!this.wake()) this.count++; }
  get(limit) {
    if (!this.count) return this.until(limit);
    this.count--;
    return Promise.resolve(1);
  }
}
exports.App = class App {
  x = 0; y = 0; l = new Lock(); m = new Lock(); e = new Event(); q = new Store(); n = new EventEmitter();
  read() { return { x: this.x, y: this.y }; }
  async change(name, by, pauses) {
    const v = this[name];
    while (pauses--) await pause();
    this[name] = v * 2 + by;
  }
  async later(name, by) {
    await sleep(10);
    this.y = this[name] * 2 + by;
  }"""


def javascript(pairs):
    lines = [JAVASCRIPT]
    for method, _, who, ops in methods(pairs):
        lines += [f"async {method}() {{", "let v = 0; const seen = [];"]
        by, undo = 1 + 2 * who, []
        for op, name, limit in ops:
            most = "" if limit is None else limit
            until = "" if limit is None else f", {{ signal: AbortSignal.timeout({limit}) }}"
            if op == "unlock":
                lines.append(f"}} finally {{ this.{name}.give(); }}")
            else:
                lines += {
                    "r": [f"v = this.{name}; seen.push(v);"], "w": [f"this.{name} = v * 2 + {by};"], "settled": ["await Promise.resolve();"],
                    "soon": ["await new Promise(done => process.nextTick(done));"], "micro": ["await new Promise(done => queueMicrotask(done));"],
                    "zero": ["await new Promise(done => setImmediate(done));"], "plain": ["await null;"], "then": ["await { then(done) { done(1); } };"],
                    "sleep": [f"await new Promise(done => setTimeout(done, {Tasks.SLEEPS.get(name, 0)}));"], "late": ["await import('node:path');"],
                    "lock": [f"if (!await this.{name}.take({most})) throw new Error();", "try {"],
                    "set": ["this.e.set();"], "clear": ["this.e.on = false;"], "wait": [f"seen.push(await this.e.wait({most}));"],
                    "put": ["this.q.put();"], "get": [f"seen.push(await this.q.get({most}));"], "emit": ["this.n.emit('n');"],
                    "once": [f"seen.push(await once(this.n, 'n'{until}).then(() => 1, () => 0));"],
                    "race": [f"seen.push(await Promise.race([this.e.wait(), sleep({most}, 0)]));"],
                    "poll": ["for (const end = Date.now() + 30; !this.e.on && Date.now() < end;) await sleep(20);", "seen.push(+this.e.on);"],
                    "fail": ["if (v % 2) throw new Error();"],
                    "make": ["if (made[0]) seen.push(0);", "else { await Promise.resolve(); made[0] = 1; seen.push(1); }"],
                    "gather": [f"await Promise.all([this.change('{name}', {by}, 3), this.change('x', {by}, 1)]);"],
                    "slowly": [f"await Promise.all([this.change('{name}', {by}, 3), this.later('{name}', {by})]);"],
                    "cancel": [f"{{ const timer = setTimeout(() => {{ this.{name} = {by}; }}, 10); await Promise.resolve(); clearTimeout(timer); }}"],
                    "under": [f"try {{ const signal = AbortSignal.timeout({most}); await sleep(10, 0, {{ signal }}); this.{name} = v * 2 + {by};",
                              f"await sleep(1500, 0, {{ signal }}); this.x = v * 2 + {by}; seen.push(1); }} catch {{ seen.push(0); }}"],
                }[op]
        lines += ["return seen; }"]
    return "\n".join([*lines, "};", ""])


# Runs each pair in Node itself, with nothing of Proof Harness's but a clock of its own: the second caller begins at once, after
# some steps of the first one or after some timers.
NATURAL = """const later = require("node:timers/promises");
const turn = setImmediate, step = queueMicrotask;
const [file, pairs] = [process.argv[2], JSON.parse(process.argv[3])];
let timers = [], now = 0, made = 0;
const begin = (run, delay) => {
  const timer = { due: now + delay, order: made++, run };
  timers.push(timer);
  return timer;
};
globalThis.setTimeout = (run, delay) => begin(run, Math.max(delay, 1));
globalThis.setImmediate = run => begin(run, 1 / 1024);
globalThis.clearTimeout = timer => { timers = timers.filter(one => one !== timer); };
later.setImmediate = () => new Promise(done => setImmediate(done));
later.setTimeout = (delay, value, { signal } = {}) => new Promise((done, fail) => {
  if (signal?.aborted) return fail(signal.reason);
  const timer = setTimeout(() => done(value), delay);
  signal?.addEventListener("abort", () => { clearTimeout(timer); fail(signal.reason); });
});
AbortSignal.timeout = delay => {
  const control = new AbortController();
  setTimeout(() => control.abort(), delay);
  return control.signal;
};
Date.now = () => Math.floor(now);

async function run(App, pair, first, [steps, rings]) {
  const app = new App(), replies = [[], []];
  timers = [];
  let ended = 0, rang = 0, begun = false;
  const caller = async who => {
    for (const name of pair[who]) {
      try {
        replies[who].push(await app[name]());
      } catch {
        replies[who].push(["raised"]);
      }
    }
    ended++;
  };
  const second = () => {
    if (!begun) caller(1 - first);
    begun = true;
  };
  const count = left => left ? step(() => count(left - 1)) : second();
  caller(first);
  if (steps !== undefined) count(steps);
  for (;;) {
    await new Promise(done => turn(done));
    if (!begun && rang === rings) second();
    else {
      timers.sort((a, b) => a.due - b.due || a.order - b.order);
      const timer = timers.shift();
      if (!timer && begun) return ended === 2 ? [...replies, Object.values(app.read())] : "deadlock";
      if (!timer) second();
      else {
        rang++;
        now = Math.max(now, timer.due);
        timer.run();
      }
    }
  }
}

(async () => {
  for (const pair of pairs) {
    const found = [];
    for (const first of [0, 1]) for (const at of [[0], [1], [2], [3], [5], [8], [, 0], [, 1], [, 2], [, 4]]) {
      // From a promise, and in a turn of its own, where process.nextTick goes before the promises.
      for (const from of [run => run(), run => new Promise(done => turn(() => run().then(done)))]) {
        delete require.cache[require.resolve(file)];
        const { App } = require(file); // Twice, because the first run leaves something in the module.
        for (let i = 0; i < 2; i++) found.push(await from(() => run(App, pair, first, at)));
      }
    }
    console.log(JSON.stringify(found));
  }
})();
"""


def natural(app, pairs):
    """What Node itself gives for each pair. Nobody knows how long an import takes, so those are left out."""
    runner = app.with_name(f"natural{app.stem}.cjs")
    runner.write_text(NATURAL)
    names = [[] if any(op == "late" for ops in pair for op, *_ in ops) else
             [[f"{who}{i}x{n}" for n in range(len(calls(ops)))] for who, ops in zip("ab", pair)] for i, pair in enumerate(pairs)]
    done = subprocess.run(["node", runner, app, json.dumps([both or [[], []] for both in names])], capture_output=True, text=True,
                          timeout=300, check=True)
    return [{one if one == "deadlock" else json.dumps(one) for one in json.loads(line)} if both else set()
            for both, line in zip(names, done.stdout.splitlines(), strict=True)]


# The model, the writer, the command and how many pairs of programs for 0 to 3 switches. Threads need a new process for each schedule.
KINDS = {
    "threads.py": (Threads(), python, [sys.executable, "-B", AGENT / "call.py"], (24, 24, 10, 6)),
    "threads.rb": (Rubies(), ruby, ["ruby", AGENT / "call.rb"], (24, 24, 10, 6)),
    "promises.cjs": (Promises(), javascript, ["node", AGENT / "call.cjs"], (24, 32, 8, 6)),
    "tasks.py": (Tasks(), tasks, [sys.executable, "-B", AGENT / "call.py"], (24, 24, 10, 6)),
}


def explored(command, app, pairs, bound):
    """What the explorer of this language finds for each pair of programs."""
    plan = {"in": [], "do": {**{name: [[], ["n"]] for name, *_ in methods(pairs)}, "read": [[], ["x", "y"]]},
            "switches": bound, "after": ["read"], "own": []}
    rows = "".join(json.dumps([[[[f"{who}{i}x{n}"] for n in range(len(calls(ops)))] for who, ops in zip("ab", pair)]]) + "\n"
                   for i, pair in enumerate(pairs))
    notes = app.with_suffix(".notes")
    notes.touch()
    done = subprocess.run([*command, app, "App", json.dumps(plan)], input=rows, capture_output=True, text=True, timeout=300,
                          env={**os.environ, "PROOF_HARNESS_NOTES": str(notes)})
    # A long limit makes a sample, as it may run out earlier than the model takes it to. Nothing else may.
    others = [note for note in notes.read_text().splitlines() if "the time limit of" not in note]
    assert not others, others
    found = []
    for line in done.stdout.splitlines()[:len(pairs)]:
        whole = json.loads(line)[0]["$threads"]
        assert whole.get("switches", bound) == bound, whole
        seen = set()
        for one in whole["schedules"]:
            if "deadlock" in one:
                seen.add("deadlock")
            else:
                both = [[["raised"] if "$raised" in r else r["$return"] for r in caller] for caller in one["replies"]]
                seen.add(json.dumps([*both, list(one["after"][0].values())]))
        found.append(seen)
    assert len(found) == len(pairs), done.stderr[-3000:]
    return found


def compare(kind, bound, folder, count, seed=""):
    """Each random pair of programs whose outcomes differ from the model."""
    model, write, command, _ = KINDS[kind]
    chance = random.Random(f"{kind} {bound}{seed}")
    pairs = [*model.ALWAYS, *([program(chance, model, LONGEST[bound]) for _ in range(2)] for _ in range(count))]
    node = kind == "promises.cjs"
    every, real = [], []
    share = 4 if node else len(pairs)  # For Node an application is loaded again and again, which a large one makes slow.
    for start in range(0, len(pairs), share):
        app, some = Path(folder) / f"{bound}{seed}x{start}{kind}", pairs[start:start + share]
        app.write_text(write(some))
        every += explored(command, app, some, bound)
        real += natural(app, some) if node else [set()] * len(some)
    wrong = []
    for i, (pair, found, besides) in enumerate(zip(pairs, every, real, strict=True)):
        wanted = outcomes(model, pair, bound, 0) | outcomes(model, pair, bound, 1) | besides
        # It has more of Node's own orders, which the model has with enough switches. One more is often enough.
        for most, made in itertools.product((bound + 1, float("inf")), (0, 1)) if node else ():
            if more := found - wanted:
                wanted |= more & outcomes(model, pair, most, made, more)
        if found != wanted:
            wrong.append(f"{i}: {pair}\n missed {sorted(wanted - found)[:3]}\n added {sorted(found - wanted)[:3]}")
    return wrong


class Outcomes(unittest.TestCase):
    """The explorers find every outcome of random programs and no other."""

    def compared(self, kind, bounds=range(4)):
        if not shutil.which(str(KINDS[kind][2][0])):
            self.skipTest(f"{KINDS[kind][2][0]} is not installed")
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for bound in bounds:
            with self.subTest(switches=bound):
                wrong = compare(kind, bound, folder, KINDS[kind][3][bound])
                self.assertFalse(wrong, f"{len(wrong)} are wrong:\n" + "\n".join(wrong[:3]))

    def test_python_threads(self):
        self.compared("threads.py")

    def test_python_tasks(self):
        self.compared("tasks.py")

    def test_ruby_threads(self):
        self.compared("threads.rb")

    def test_node_promises(self):
        self.compared("promises.cjs", (0, 3))

    def test_node_promises_with_few_switches(self):  # Apart, as they take as long as the others.
        self.compared("promises.cjs", (1, 2))


if __name__ == "__main__":
    unittest.main()
