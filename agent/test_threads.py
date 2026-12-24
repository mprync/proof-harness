"""How two callers at once are explored. benchmark/cases/threads-* hold the application with its planted faults."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from . import schedules
from .test_values import ENGINE, ROOT, Case

SMALL = """flow small
steps 1..1
threads 2
state n = 0
do go
  set n = n + 1
  out n = n
do read
  out n = n
"""


def small(body, start="self.n = 0", top="import threading, time, queue, asyncio"):
    body = "".join(f"  {line}\n" for line in body.splitlines())
    return (f"{top}\nclass Small:\n def __init__(self):\n  {start}\n def go(self):\n{body} def read(self): return self.n\n")


def ruby(body, start=""):
    body = "".join(f"  {line}\n" for line in body.splitlines())
    return f"class Small\n def initialize = (@n = 0; {start or None})\n def go\n{body} end\n def read = @n\nend\n".replace("; None)", ")")


def node(body, top="n = 0;"):
    return f"class Small {{\n {top}\n async go() {{\n  {body}\n }}\n read() {{ return this.n; }}\n}}\nmodule.exports = {{ Small }};\n"


class Threads(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def prove(self, source, status, *options, rule=SMALL, app="app.py", path=None, folder=None, coverage="exhaustive"):
        folder = folder or self.root
        (folder / "rule.rf").write_text(rule)
        (folder / app).write_text(source)
        env = {**os.environ, "PROOF_HARNESS_BIN": str(ENGINE)}
        if path:
            env["PATH"] = f"{path}{os.pathsep}{env['PATH']}"
        done = subprocess.run([sys.executable, ROOT / "ph", "prove", "rule.rf", "--call", f"{app}:Small", *options],
                              cwd=folder, env=env, capture_output=True, text=True, timeout=120)
        reply = json.loads(done.stdout)
        self.assertEqual(reply["status"], status, (done.stdout[:2000], done.stderr[-2000:]))
        self.assertEqual("proof_sha256" in reply, status == "pass" and coverage == "exhaustive")
        if status == "error":
            return done.stderr + done.stdout
        if status == "fail":
            return next(iter(reply["reports"].values()))["first"]
        self.assertEqual((reply["coverage"], reply["schedules"].get("switches")),
                         (coverage, int(rule.partition("switches ")[2][:1] or 2) if coverage == "exhaustive" else None))
        return reply

    def test_a_wait_that_no_whole_millisecond_ends_does_end(self):
        """Libraries wait again for what is left of a limit, and applications do the same by hand."""
        count = "\nwith self.m:\n self.n += 1\n return self.n"
        till = "till = time.monotonic() + 1 / 3\nwhile (left := till - time.monotonic()) > 0: "
        python = "self.n = 0; self.m = threading.Lock(); self.q = queue.Queue(); self.c = threading.Condition()"
        ruby_till = "till = Process.clock_gettime(Process::CLOCK_MONOTONIC) + 1 / 3.0\nwhile (left = till - Process.clock_gettime(Process::CLOCK_MONOTONIC)) > 0\n"
        ruby_count = "end\n@m.synchronize { @n += 1 }"
        for name, app, source in (
            ("queue", "app.py", small("try: self.q.get(timeout=1 / 3)\nexcept queue.Empty: pass" + count, python)),
            ("shortest", "app.py", small("try: self.q.get(timeout=1e-8)\nexcept queue.Empty: pass" + count, python)),
            ("condition", "app.py", small(till + "\n with self.c: self.c.wait(left)" + count, python)),
            ("sleep", "app.py", small(till + "time.sleep(left)" + count, python)),
            ("short sleeps", "app.py", small("till = time.monotonic() + 0.002\nwhile time.monotonic() < till: time.sleep(0.0001)" + count, python)),
            ("asyncio", "app.py", small("loop = asyncio.get_running_loop()\ntill = loop.time() + 1 / 3\n"
                                        "while (left := till - loop.time()) > 0: await asyncio.sleep(left)\nself.n += 1\nreturn self.n"
                                        ).replace(" def go", " async def go")),
            ("ruby condition", "app.rb", ruby(ruby_till + " @m.synchronize { @c.wait(@m, left) }\n" + ruby_count, "@m = Mutex.new; @c = ConditionVariable.new")),
            ("ruby sleep", "app.rb", ruby(ruby_till + " sleep(left)\n" + ruby_count, "@m = Mutex.new")),
            ("node", "app.cjs", node("const till = performance.now() + 1000 / 3; let left;\n"
                                     "  while ((left = till - performance.now()) > 0) await new Promise(done => setTimeout(done, left));\n  return ++this.n;")),
        ):
            with self.subTest(name):
                folder = self.root / name.replace(" ", "-")
                folder.mkdir()
                self.prove(source, "pass", app=app, folder=folder)

    def test_a_limit_ends_on_time_however_long_the_computer_has_run(self):
        explorer = schedules.Explorer()
        for uptime in (1, 1000, 32767, 32769, 37434, 86400 * 3 + 7, 2**20 + 1, 2**24 + 1, 10**8):
            for limit in (*(thousandth / 1000 for thousandth in range(1, 1200, 7)), 1 / 3, 1e-8, 0.0104, 3600.1):
                explorer.since, explorer.passed, explorer.moved = uptime, 0.0, 0
                for _ in range(20):  # One after another, as in a loop, and with something else in the middle.
                    till, due = explorer.clock() + limit, explorer.later(limit)
                    self.assertEqual(due, explorer.later(till - explorer.clock()))
                    if limit > 0.002:
                        explorer.pass_until(explorer.later(0.001))
                        self.assertEqual(due, explorer.later(till - explorer.clock()))
                    explorer.pass_until(due)
                    self.assertGreaterEqual(explorer.clock(), till, (uptime, limit))

    def test_each_python_explores_the_same_schedules(self):
        counts = {}
        for version in ("3.11", "3.12", "3.13", "3.14"):
            if not (found := shutil.which(f"python{version}")):
                continue
            real = subprocess.run([found, "-c", "import sys; print(sys.executable)"], capture_output=True, text=True)
            folder = self.root / version
            folder.mkdir()
            (folder / "python3").symlink_to(real.stdout.strip())
            for awaits in (False, True):
                right, wrong = ("async with self.l:\n n = self.n; await asyncio.sleep(0); self.n = n + 1\n return n + 1",
                                "n = self.n; await asyncio.sleep(0); self.n = n + 1\nreturn n + 1") if awaits else (
                                "with self.l:\n self.n += 1\n return self.n", "self.n += 1\nreturn self.n")
                start = f"self.n, self.l = 0, {'asyncio' if awaits else 'threading'}.Lock()"
                with self.subTest(version, awaits=awaits):
                    for body, status in ((right, "pass"), (wrong, "fail")):
                        app = small(body, start)
                        first, again = (self.prove(app.replace("def go", "async def go") if awaits else app, status, path=folder) for _ in range(2))
                        self.assertEqual(first, again)
                    counts[version, awaits] = first["order"]
        for awaits in (False, True):
            self.assertEqual(len({count for (_, kind), count in counts.items() if kind is awaits}), 1, counts)

    def test_switches_bound_what_is_explored(self):
        lost = "class Small:\n def __init__(self): self.n = 0\n def go(self):\n  self.n += 1\n  return self.n\n def read(self): return self.n\n"
        counts = [self.prove(lost, "pass" if n == 0 else "fail", rule=SMALL.replace("threads 2", f"threads 2 switches {n}")) for n in (0, 1)]
        self.assertEqual(counts[0]["schedules"], {"count": 24, "switches": 0})  # 2 for each of 4 rows, 3 times.
        self.assertRegex(counts[1]["order"], r"^A to app\.py:\d \(\d+\), B, A$|^A to app\.py:\d \(\d+\), B$")

    def test_waiting_and_waking_is_explored_without_blocking(self):
        turn = "while True:\n with self.c:\n  if not self.busy: self.busy = True; break\n  self.c.wait()\n"
        for start, body in (
                ("self.n, self.c, self.busy = 0, threading.Condition(), False",
                 turn + "self.n += 1; n = self.n\nwith self.c: self.busy = False; self.c.notify()\nreturn n"),
                ("self.n, self.s = 0, threading.Semaphore(1)", "with self.s:\n self.n += 1\n return self.n"),
                ("self.n, self.q = 0, queue.SimpleQueue(); self.q.put(0)", "n = self.q.get() + 1\nself.n = n\nself.q.put(n)\nreturn n"),
                ("self.n, self.q = 0, queue.Queue(); self.q.put(0)", "n = self.q.get() + 1\nself.n = n\nself.q.put(n)\nreturn n"),
                ("self.n, self.l = 0, threading.Lock()",
                 "while not self.l.acquire(timeout=0.01): time.sleep(1)\nself.n += 1; n = self.n\nself.l.release()\nreturn n")):
            with self.subTest(start):
                self.prove(small(body, start), "pass")
                self.prove(small("n = self.n\ntime.sleep(5)\nself.n = n + 1\nreturn n + 1", start), "fail")

    def test_what_cannot_be_explored_is_an_error_by_name(self):
        for reason, app in {
                "starts a thread of its own": small("t = threading.Thread(target=print); t.start(); t.join()\nreturn 1"),
                "did not take the same path twice": small("for _ in range(os.urandom(1)[0]): self.n\nself.n += 1\nreturn self.n", top="import os"),
                "did not end within 100,000 steps": small("while self.n == 0: pass\nreturn 1"),
                "returns nothing, and another caller may change n": small("self.n += 1"),
                "declare it with async def": small("async def later(): return 1\nreturn later()"),
                "a new object waits for a lock": small("return 1", "self.n = 0; l = threading.Lock(); l.acquire(); l.acquire()"),
        }.items():
            with self.subTest(reason):
                self.assertIn(reason, self.prove(app, "error"))
        for reason, body in {
                "uses a thread, the network or a process": "await asyncio.to_thread(print)\nreturn 1",
                "returns nothing, and another caller may change n": "self.n += 1"}.items():
            with self.subTest(reason, awaits=True):
                app = small(body).replace("def go", "async def go")
                self.assertIn(reason, self.prove(app, "error"))

    def test_waiting_and_waking_is_explored_in_ruby(self):
        turn = "@c.synchronize { @v.wait_while { @busy }; @busy = true }\n"
        for start, body in (
                ("@c = Monitor.new; @v = @c.new_cond",
                 turn + "n = @n += 1\n@c.synchronize { @busy = false; @v.signal }\nn"),
                ("@m = Mutex.new; @v = ConditionVariable.new",
                 "@m.synchronize { @v.wait(@m) while @busy; @busy = true }\nn = @n += 1\n"
                 "@m.synchronize { @busy = false; @v.broadcast }\nn"),
                ("@q = Queue.new; @q << 0", "n = @q.pop + 1\n@n = n\n@q << n\nn"),
                ("@q = SizedQueue.new(1)", "@q.push(1)\nn = @n += 1\n@q.pop\nn"),
                ("@m = Mutex.new", "sleep 1 until @m.try_lock\nn = @n += 1\n@m.unlock\nn")):
            with self.subTest(start):
                self.prove(ruby(body, start), "pass", app="app.rb")
                self.prove(ruby("n = @n\nsleep 5\n@n = n + 1", start), "fail", app="app.rb")

    def test_what_cannot_be_explored_in_ruby_is_an_error_by_name(self):
        for reason, app in {
                "starts a thread of its own": ruby("Thread.new { @n += 1 }.join\n1"),
                "did not take the same path twice": ruby("Random.urandom(1).ord.times { @n.to_s }\n@n += 1"),
                "did not end within 100000 steps": ruby("nil while @n == 0\n1"),
                "returns nothing, and another caller may change n": ruby("@n += 1\nnil").replace("def read", "attr_reader :n\n def read"),
                "a new object waits for something": ruby("1", "Queue.new.pop"),
                "sleeps until something wakes it": ruby("sleep\n1")}.items():
            with self.subTest(reason):
                self.assertIn(reason, self.prove(app, "error", app="app.rb"))

    def test_a_read_after_the_callers_can_wait_forever(self):
        for source, app in ((ruby("@m.lock\n@n += 1", "@m = Mutex.new").replace("def read = @n", "def read = @m.synchronize { @n }"), "app.rb"),
                            (small("self.l.acquire()\nself.n += 1\nreturn self.n", "self.n, self.l = 0, threading.Lock()").replace(
                                "def read(self): return self.n", "def read(self):\n  with self.l: return self.n"), "app.py")):
            with self.subTest(app):
                end = self.prove(source, "fail", app=app)["values"]["actual"]["end"]
                self.assertRegex(end, r"^deadlock: (the reads after both callers wait for|[AB] waits)")

    def test_a_language_that_cannot_run_two_callers_is_refused_by_name(self):
        reply = self.prove("<?php class Small {}", "error", rule=SMALL, app="app.php")
        self.assertIn("PHP cannot run two callers at once", reply)

    def test_time_limits_and_blocked_loops_between_awaits(self):
        def app(body, start="self.n, self.l, self.t = 0, asyncio.Lock(), threading.Lock()"):
            return small(body, start).replace("def go", "async def go")
        held = "async with asyncio.timeout({}), self.l:\n await asyncio.sleep(9)\n self.n += 1\n return self.n"
        self.prove(app(held.format(20)), "pass", coverage="sampled")
        self.assertIn("TimeoutError", self.prove(app(held.format(1)), "fail")["values"]["actual"]["n"])
        self.prove(app("async with self.l:\n try: await asyncio.wait_for(asyncio.Event().wait(), 5)\n except TimeoutError: self.n += 1\n return self.n"),
                   "pass")
        first = self.prove(app("with self.t:\n await asyncio.sleep(0)\n self.n += 1\n return self.n"), "fail")
        self.assertIn("blocks the event loop at app.py:", first["values"]["actual"]["end"])
        first = self.prove(app("await asyncio.gather(asyncio.sleep(0), asyncio.sleep(0))\nn = self.n\nawait asyncio.sleep(0)\n"
                               "self.n = n + 1\nreturn self.n"), "fail")
        self.assertEqual(first["values"]["returned"]["A"], first["values"]["returned"]["B"])

    def test_tasks_of_one_caller_wake_when_their_time_comes(self):
        def app(body):
            lines = "".join(f"  {line}\n" for line in body.splitlines())
            whole = small("async with self.l:\n self.n += await self.one()\n return self.n", "self.n, self.l = 0, asyncio.Lock()", "import asyncio")
            return whole.replace(" def go", f" async def one(self):\n  got, loop = [], asyncio.get_running_loop()\n{lines} async def go")
        late = "async def later(delay, value):\n await asyncio.sleep(delay); got.append(value)\n"
        cases = {
            "gather": late + "await asyncio.gather(later({0}, 1), later({1}, 2)); return got[0]",
            "tasks": late + "for work in [asyncio.create_task(later({0}, 1)), asyncio.create_task(later({1}, 2))]: await work\nreturn got[0]",
            "wait": late + "await asyncio.wait([asyncio.create_task(later({0}, 1)), asyncio.create_task(later({1}, 2))])\nreturn got[0]",
            "callbacks": "loop.call_later({0}, got.append, 1); loop.call_later({1}, got.append, 2); await asyncio.sleep(0.9); return got[0]",
            "limit": "try: await asyncio.wait_for(asyncio.sleep({0} * 40), {1} * 40); return 1\nexcept TimeoutError: return 2",
            "nested limit": "async def late():\n for _ in range(4): await asyncio.sleep({0} * 10)\n return 1\n"
                            "try: return await asyncio.wait_for(late(), {1} * 40)\nexcept TimeoutError: return 2",
        }
        self.small(*((f"{name} {status}", status, app(body.format(*delays)), "", "app.py") for name, body in cases.items()
                     for status, delays in (("pass", (0.03, 0.05)), ("fail", (0.05, 0.03)))))

    def test_what_starts_once_is_met_before_it_started(self):
        """The first schedule makes what a module, a class or the whole process keeps. Every other one must also meet its absence."""
        python = "{1}made = {0}\nif made is None: made = {0} = []\nwith self.l:\n made.append(self); self.n += 1\n return {0}.count(self)"
        start = "self.n, self.l = 0, threading.Lock()"
        locked = small("with LOCK:\n if KEPT is None: KEPT = [1]\n self.n += 1\n return self.n * len(KEPT)",
                       top="import threading\nKEPT, LOCK = None, threading.Lock()").replace(" def go(self):\n", " def go(self):\n  global KEPT\n")
        script = "if (!{0}) {{ await new Promise(r => setTimeout(r, 1)); {0} = new Map(); }} " \
                 "const n = ({0}.get(this) ?? 0) + 1; {0}.set(this, n); this.n = n; return n;"
        promise = "const made = await (kept ??= (async () => { await null; return new WeakMap(); })()); " \
                  "const n = (made.get(this) ?? 0) + 1; made.set(this, n); return this.n = n;"
        lazy = "made = {0} ||= {{}}.compare_by_identity\nn = made[self] = made.fetch(self, 0) + 1\n@n = n"
        self.small(
            ("module", "fail", small(python.format("KEPT", "global KEPT\n"), start, "import threading\nKEPT = None"), "go.n", "app.py"),
            ("class", "fail", small(python.format("Small.kept", ""), start).replace("class Small:\n", "class Small:\n kept = None\n"), "go.n", "app.py"),
            ("another module", "fail", small(python.format("os.kept", ""), start, "import os, threading\nos.kept = None"), "go.n", "app.py"),
            ("module under a lock", "pass", locked, "exhaustive", "app.py"),
            ("variable", "fail", node(script.format("kept")).replace("class", "let kept;\nclass", 1), "go.n", "app.cjs"),
            ("global", "fail", node(script.format("globalThis.kept")), "go.n", "app.cjs"),
            ("static", "fail", node(script.format("Small.kept")), "go.n", "app.cjs"),
            ("ES module", "fail", node(script.format("kept")).replace("class", "let kept;\nexport class", 1).partition("module.exports")[0],
             "go.n", "app.mjs"),
            ("one promise", "pass", node(promise).replace("class", "let kept;\nclass", 1), "exhaustive", "app.cjs"),
            ("ruby class", "fail", ruby(lazy.format("@@kept")).replace("class Small\n", "class Small\n @@kept = nil\n"), "go.n", "app.rb"),
            ("ruby global", "fail", ruby(lazy.format("$made")), "go.n", "app.rb"),
            ("ruby under a lock", "pass", "$lock = Mutex.new\n" + ruby("$lock.synchronize {\n $made = [1] if $made.nil?\n @n += $made.size\n}"),
             "exhaustive", "app.rb"),
        )

    def test_a_caller_may_stay_stopped_while_the_other_sleeps(self):
        rule = """flow small
steps 0..1
threads 2
state opened = 0
state version = 0
do open
  set opened = 1
  out seen = version
do upgrade
  set version = 1
  out waited = opened
do latest
  out version = version
"""
        app = """import threading, time
class Small:
 def __init__(self): self.opened, self.version, self.lock = 0, 0, threading.Lock()
 def open(self):
  with self.lock: self.opened = 1
  return self.version
 def upgrade(self):
  with self.lock:
   if not self.opened:
    self.version = 1
    return 0
  time.sleep(0.001)
  self.version = 1
  return 1
 def latest(self): return self.version
"""
        self.assertEqual(self.prove(app, "fail", rule=rule)["field"], "open.seen")
        self.prove(app.replace("self.opened = 1\n  return self.version", "self.opened = 1; seen = self.version\n  return seen"), "pass", rule=rule)

    def test_a_result_says_what_it_does_not_cover(self):
        """A pass that is no full proof, and one that rests on an assumption, name the reason."""
        locked = "with self.l:\n self.n += 1\n return self.n"
        start = "self.n, self.l = 0, threading.Lock()"
        many = small(f"with LOCK: KEPT.append(1)\n{locked}", start, "import threading\nKEPT, LOCK = [], threading.Lock()")
        hidden = small(f"with self.l: next(KEPT)\n{locked}", start, "import threading\nKEPT = (n for n in iter(int, 1))")
        other = small(f"select.select([], [], [], 0.001)\n{locked}", start, "import select, threading")
        self.compiled()
        for source, coverage, note in ((many, "sampled", "leave more than 8 different states of the application's data, such as in app.KEPT"),
                                       (hidden, "sampled", "cannot read app.KEPT"),
                                       (other, "sampled", "waits with select.select, and the other caller cannot go on meanwhile"),
                                       (small("with self.l:\n self.l.acquire(timeout=5)\n self.l.release()\n self.n += 1\n return self.n",
                                              "self.n, self.l = 0, threading.RLock()"), "exhaustive", None),
                                       (small(f"import ctypes; ctypes.CDLL(None)\n{locked}", start), "sampled",
                                        "compiled code that ctypes calls runs as one step"),
                                       (small(f"from fast import _queue\n{locked}", start), "sampled", "compiled code of fast"),
                                       (small(locked, start, "import threading\nfrom fast import _queue"), "sampled",
                                        "compiled code of fast runs as one step, also when it waits"),
                                       (small("assert self.l.acquire(timeout=5)\ntry:\n self.n += 1\n return self.n\nfinally: self.l.release()",
                                              start), "sampled", "the time limit of 5 s at app.py:")):
            with self.subTest(note):
                notes = json.dumps(self.prove(source, "pass", coverage=coverage).get("notes"))
                self.assertIn(note or "null", notes)
        subprocess.run(["ruby", "-e", "require 'fileutils'; FileUtils.cp(Dir[RbConfig::CONFIG['rubyarchdir'] + '/etc.{so,bundle}'], 'fast')"],
                       cwd=self.root, check=True)
        for body, coverage, note in (("$kept << 1\n@n += 1", "sampled", "leave more than 8 different states of the application's data, such as in $kept"),
                                     ("$steps.size\n@n += 1", "sampled", "cannot read $steps"),
                                     ("$pipe.read(1)\n@n += 1", "sampled", "waits with IO#read, and the other caller cannot go on meanwhile"),
                                     ("IO.select([], [], [], 0.001)\n@n += 1", "sampled", "waits with IO.select"),
                                     ("$lock ? @n += 1 : (@n = 1)", "exhaustive", None),
                                     ("require 'delegate'\n@n += 1", "exhaustive", None),
                                     ("$fast\n@n += 1", "sampled",
                                      "compiled code of etc runs as one step, also when it waits"),
                                     ("@odd = nil\n@n = @odd ? 1 : @n + 1", "sampled", "app.rb:7 decides and uses shared data in one line"),
                                     ("$opened.wait($lock, 5)\n@n += 1", "sampled", "the time limit of 5 s at app.rb:")):
            with self.subTest(note, ruby=body):
                held = {"$kept": "[]", "$steps": "[1].cycle", "$pipe": "IO.popen('yes')",
                        "$fast": "require_relative(Dir['fast/etc.*'][0])"}
                app = "$lock, $opened = Mutex.new, ConditionVariable.new; " + "".join(
                    f"{name} = {value}" for name, value in held.items() if name in body) + "\n" + ruby(f"$lock.synchronize do\n{body}\nend")
                notes = json.dumps(self.prove(app, "pass", app="app.rb", coverage=coverage).get("notes"))
                self.assertIn(note or "null", notes)

    def package(self, app, files):
        """Install a package beside this application, as each language does."""
        folder = self.root / ("node_modules" if app.endswith("js") else "gems" if app.endswith(".rb") else "site-packages")
        for name, text in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)

    def compiled(self):
        (self.root / "fast").mkdir()
        subprocess.run(["python3", "-c", "import _queue, shutil; shutil.copy(_queue.__file__, 'fast')"], cwd=self.root, check=True)

    def packaged(self, app, files, *cases):
        """Nothing interrupts a package or reads what it keeps, so a row that went into one is no full proof. Named as the
        application's own, it is explored like the application."""
        self.package(app, files)
        for name, source, without, own in cases:
            with self.subTest(name, app=app):
                found = self.prove(source, "fail" if without == "fail" else "pass", app=app, coverage=without)
                if without != "fail":
                    self.assertEqual("installed" in json.dumps(found.get("notes")), without == "sampled")
                    self.assertEqual("notes" in found, without == "sampled")
                if own:
                    self.prove(source, own, "--own", "tally", app=app)

    def test_a_python_package_makes_a_sample(self):
        path = "import sys, threading; sys.path.insert(0, 'site-packages'); import tally, begun\n"
        lock, locked = "self.n, self.l = 0, threading.Lock()", "with self.l:\n self.n += {}\n return self.n"
        python = lambda body, start=lock: small(body, start, path)
        self.packaged("app.py", {"tally/__init__.py": """class Tally:
 def __init__(self): self.n = 0
 def add(self):
  n = self.n
  self.n = n + 1
  return n + 1
ready = None
def lazy():
 global ready
 if ready is None:
  ready = []
  ready.append(1)
 return len(ready)
exec("def text(): return 1")
""", "begun.py": """def steps():
 while True: yield 1
made = steps()
next(made)
"""},
            ("race", python("return self.t.add()", "self.t = tally.Tally()").replace("self.n", "self.t.n"), "sampled", "fail"),
            ("once", python("n = tally.lazy()\n" + locked.format("n")), "sampled", "fail"),
            ("begun while it loads", python(locked.format("next(begun.made)")), "sampled", None),
            ("text", python(locked.format("tally.text()")), "sampled", "pass"),
            ("loaded", python(locked.format("1")), "exhaustive", "pass"))

    def test_a_package_that_only_finds_modules_costs_nothing(self):
        """As setuptools and editable installs have: Python asks it at every import, the application never does."""
        self.package("app.py", {"finds/__init__.py": "class Finder:\n def find_spec(self, name, path=None, target=None): return None\n",
                                "sitecustomize.py": "import finds, sys; sys.meta_path.insert(0, finds.Finder())\n"})
        body = "import calendar\nwith self.l:\n self.n += 1\n return self.n"
        with mock.patch.dict(os.environ, PYTHONPATH=str(self.root / "site-packages")):
            self.prove(small(body, "self.n, self.l = 0, threading.Lock()", "import threading"), "pass")

    def test_a_python_package_in_tasks_makes_a_sample(self):
        top = "import sys, asyncio, threading; sys.path.insert(0, 'site-packages'); import tally\n"
        steps = lambda body, start="self.n = 0": small(body, start, top).replace("def go", "async def go")
        self.packaged("app.py", {"tally.py": """import asyncio
class Tally:
 def __init__(self): self.n = 0
 async def later(self):
  n = self.n
  await asyncio.sleep(0)
  self.n = n + 1
  return n + 1
ready = None
async def slow():
 global ready
 if ready is None:
  ready = []
  await asyncio.sleep(0)
  ready.append(1)
 return len(ready)
def one(): return 1
"""},
            ("race", steps("return await self.t.later()", "self.t = tally.Tally()").replace("self.n", "self.t.n"), "fail", "fail"),
            ("once", steps("n = await tally.slow()\nself.n += n\nreturn self.n"), "fail", "fail"),
            ("called", steps("self.n += tally.one()\nreturn self.n"), "sampled", "pass"),
            ("loaded", steps("await asyncio.sleep(0)\nself.n += 1\nreturn self.n"), "exhaustive", "pass"))
        self.compiled()
        for note, body in (("compiled code of fast", "from fast import _queue\nself.n += 1\nreturn self.n"),
                           ("compiled code that ctypes calls", "import ctypes; ctypes.CDLL(None)\nself.n += 1\nreturn self.n"),
                           ("the time limit of 5 s at app.py:", "try: await asyncio.wait_for(self.l.acquire(), 5)\nexcept TimeoutError: return 0\n"
                            "await asyncio.sleep(0)\nself.n += 1\nn = self.n\nself.l.release()\nreturn n")):
            with self.subTest(note):
                found = self.prove(steps(body, "self.n, self.l = 0, asyncio.Lock()"), "pass", coverage="sampled")
                self.assertIn(note, json.dumps(found["notes"]))

    def test_a_gem_makes_a_sample(self):
        gem = "require_relative 'gems/tally-1.0/lib/tally'\n"
        inside = "@m.synchronize { @n += %s }"
        self.packaged("app.rb", {"tally-1.0/lib/tally.rb": """class Tally
 attr_reader :n
 def initialize = @n = 0
 def add
  n = @n
  @n = n + 1
 end
 def each = yield
end
def lazy
 if $ready.nil?
  $ready = []
  $ready << 1
 end
 $ready.size
end
BLOCK = proc { 1 }
"""},
            ("race", gem + ruby("@t.add", "@t = Tally.new").replace("read = @n", "read = @t.n"), "sampled", "fail"),
            ("once", gem + ruby("n = lazy\n" + inside % "n", "@m = Mutex.new"), "sampled", "fail"),
            ("block", gem + ruby(inside % "BLOCK.call", "@m = Mutex.new"), "sampled", "pass"),
            ("called by Ruby", gem + ruby(inside % "[1].map(&BLOCK).sum", "@m = Mutex.new"), "sampled", "pass"),
            ("loaded", gem + ruby(inside % "1", "@m = Mutex.new"), "exhaustive", "pass"))

    def test_a_node_package_makes_a_sample(self):
        needs = "const { Tally, slow, once, now } = require('tally');\n"
        self.packaged("app.cjs", {"tally/index.js": """class Tally {
 n = 0;
 async later() { const n = this.n; await null; this.n = n + 1; return n + 1; }
}
let ready;
async function slow() { if (!ready) { ready = []; await null; ready.push(1); } return ready.length; }
let made;
const once = async () => { if (!made) { await null; made = 1; } return made; };
module.exports = { Tally, slow, once, now: () => 1 };
"""},
            ("race", needs + node("return this.t.later();", "t = new Tally();").replace("this.n;", "this.t.n;"), "fail", "fail"),
            ("once", needs + node("const n = await slow(); return this.n += n;"), "fail", "fail"),
            ("once, in order", needs + node("const n = await once(); return this.n += n;"), "sampled", "pass"),
            ("called", needs + node("await null; return this.n += now();"), "sampled", "pass"),
            ("loaded", needs + node("await null; return ++this.n;"), "exhaustive", "pass"))

    def test_every_python_clock_follows_the_schedule(self):
        """A loop that waits until some time ends, and data that has expired shows it, whichever clock it reads."""
        top = "import datetime, threading, time\nfrom datetime import timedelta"
        clocks = {"now": "datetime.datetime.now().timestamp()", "utcnow": "(datetime.datetime.utcnow() - datetime.datetime(1970, 1, 1)).total_seconds()",
                  "zone": "datetime.datetime.now(datetime.timezone.utc).timestamp()", "zone by name": "datetime.datetime.now(tz=None).timestamp()",
                  "subclass": "type('D', (datetime.datetime,), {}).now().timestamp()", "today": "datetime.datetime.today().timestamp()",
                  "localtime": "time.mktime(time.localtime())", "gmtime": "__import__('calendar').timegm(time.gmtime())",
                  "strftime": "int(time.strftime('%s'))", "ctime": "time.mktime(time.strptime(time.ctime()))",
                  "asctime": "time.mktime(time.strptime(time.asctime()))", "realtime": "time.clock_gettime(time.CLOCK_REALTIME)",
                  "monotonic": "time.clock_gettime_ns(time.CLOCK_MONOTONIC) / 1e9"}
        body = "import warnings; warnings.simplefilter('ignore')\nwith self.l:\n end = {0} + 7\n while {0} < end: time.sleep(0.5)\n self.n += 1\n return self.n"
        self.small(*((name, "pass", small(body.format(clock), "self.n, self.l = 0, threading.Lock()", top), "exhaustive", "app.py")
                     for name, clock in clocks.items()))
        same = "assert type(datetime.datetime.now()) is datetime.datetime is type(datetime.datetime.max)\nwith self.l:\n self.n += 1\n return self.n"
        self.prove(small(same, "self.n, self.l = 0, threading.Lock()", top), "pass")

    def test_dates_in_ruby_follow_the_schedule(self):
        days = "@m.synchronize do\n a = {0}\n sleep 2 * 86400\n @n += 1 if {0} - a >= 2 && {0}.instance_of?({1})\n @n\nend"
        top = "require 'date'\nclass Day < Date; end\n"
        self.small(*((day, "pass", top + ruby(days.format(day, day.partition(".")[0]), "@m = Mutex.new"), "exhaustive", "app.rb")
                     for day in ("Date.today", "Day.today", "DateTime.now")),
                   ("late", "pass", ruby("@m.synchronize do\n require 'date'\n a = Date.today\n sleep 2 * 86400\n @n += 1 if Date.today - a == 2\n @n\nend",
                                         "@m = Mutex.new"), "exhaustive", "app.rb"))

    def test_a_limit_of_no_time(self):
        """It answers at once, but another caller can be in the way at that moment."""
        for start, wait in (("threading.Lock()", "self.w.acquire(timeout=0)"), ("threading.RLock()", "self.w.acquire(timeout=0)"),
                            ("threading.Semaphore(1)", "self.w.acquire(timeout=0)"), ("threading.Lock()", "self.w.acquire(timeout=0.0001)"),
                            ("queue.Queue(1)", "not self.put()")):
            with self.subTest(wait, start=start):
                app = small(f"if not {wait}: return -1\nself.n += 1\nn = self.n\nself.w.release() if hasattr(self.w, 'release') else self.w.get()\nreturn n",
                            f"self.n, self.w = 0, {start}")
                app += " def put(self):\n  try: self.w.put(1, timeout=0)\n  except queue.Full: return True\n"
                self.assertEqual(self.prove(app, "fail")["values"]["actual"]["n"], -1)

    def test_a_limit_of_no_time_in_ruby(self):
        for start, take, give in (("Queue.new << 1", "@w.pop(timeout: 0)", "@w << 1"), ("SizedQueue.new(1)", "@w.push(1, timeout: 0)", "@w.pop"),
                                  ("Mutex.new", "@w.try_lock", "@w.unlock"), ("Monitor.new", "@w.try_enter", "@w.exit"),
                                  ("Queue.new << 1", "@w.pop(timeout: 0.0001)", "@w << 1")):
            with self.subTest(take):
                app = ruby(f"return -1 unless {take}\nn = @n += 1\n{give}\nn", f"@w = {start}")
                self.assertEqual(self.prove(app, "fail", app="app.rb")["values"]["actual"]["n"], -1)
                self.prove(app.replace(f"return -1 unless {take}", f"Thread.pass until {take}"), "pass", app="app.rb")

    def test_what_a_waiting_caller_in_ruby_takes_is_there(self):
        rule = "flow pool\nsteps 0..1\nthreads 2 switches 3\nstate n = 0\ndo open\n  out used = 1\ndo read\n  out n = n\n"
        app = "class Small\n def initialize = (@n = 0; @pool = Queue.new)\n def open\n  @pool << [1]\n  c = @pool.pop\n  n = c.first\n" \
              "  @pool << c\n  n\n end\n def read = @n\nend\n"
        self.prove(app, "pass", rule=rule, app="app.rb")

    def test_time_reaches_a_loop_with_a_deadline(self):
        """Python's queues and semaphores wait again and again until the clock shows the end of their limit."""
        for start, wait, coverage in (
                ("queue.Queue()", "self.w.get(timeout=2)", "sampled"),
                ("threading.Semaphore(0)", "assert self.w.acquire(timeout=2)", "sampled"),
                ("threading.Condition()", "with self.w: assert self.w.wait_for(lambda: False, 2)", "sampled"),
                ("time.monotonic() + 2", "while time.monotonic() < self.w: time.sleep(0.5)", "exhaustive")):
            with self.subTest(wait):
                app = small(f"try:\n {wait}\nexcept (queue.Empty, AssertionError): pass\nwith self.l:\n self.n += 1\n return self.n",
                            f"self.n, self.l, self.w = 0, threading.Lock(), {start}")
                self.prove(app, "pass", rule=SMALL.replace("threads 2", "threads 2 switches 1"), coverage=coverage)
                self.prove(app.replace("with self.l:", "if True:"), "fail", rule=SMALL.replace("threads 2", "threads 2 switches 1"))

        clock = "Process.clock_gettime(Process::CLOCK_MONOTONIC)"
        for wait in (f"@m.synchronize {{ @c.wait(@m, @rest) while (@rest = @till - {clock}) > 0 }}", f"sleep 0.5 while {clock} < @till",
                     f"sleep 0.5 while Time.now < @later"):
            with self.subTest(wait):
                app = ruby(f"{wait}\n@m.synchronize do\n @n += 1\nend",
                           f"@m, @c, @till, @later = Mutex.new, ConditionVariable.new, {clock} + 2, Time.now + 2")
                self.prove(app, "pass", rule=SMALL.replace("threads 2", "threads 2 switches 1"), app="app.rb",
                           coverage="sampled" if "@c.wait" in wait else "exhaustive")
                self.prove(app.replace("@m.synchronize do", "begin"), "fail", rule=SMALL.replace("threads 2", "threads 2 switches 1"), app="app.rb")
        # The time can also end after the loop has looked at the clock, and then Ruby refuses to wait.
        app = ruby(f"@m.synchronize {{ @c.wait(@m, @till - {clock}) while {clock} < @till }}\n@m.synchronize {{ @n += 1 }}",
                   f"@m, @c, @till = Mutex.new, ConditionVariable.new, {clock} + 2")
        first = self.prove(app, "fail", rule=SMALL.replace("threads 2", "threads 2 switches 1"), app="app.rb")
        self.assertIn("time interval must not be negative", str(first["values"]["actual"]))

    def test_code_that_is_not_in_a_file_of_the_application(self):
        go = "def go(self):\n self.n += 1\n return self.n\n"
        self.small(
            ("text", "fail", small("return 1") + f"exec({go + 'Small.go = go'!r})\n", "<string>:2", "app.py"),
            ("generated class", "fail", "from dataclasses import make_dataclass\n" + f"exec({go!r})\n"
             "Small = make_dataclass('Small', [('n', int, 0)], namespace=dict(go=go, read=lambda self: self.n))\n", "<string>:2", "app.py"),
            ("ruby text", "fail", ruby("1") + "Small.class_eval 'def go = @n += 1'\n", "eval", "app.rb"),
            ("ruby method", "fail", ruby("1") + "Small.define_method(:go) { @n += 1 }\n", "app.rb:", "app.rb"),
        )

    def test_a_global_that_somebody_replaces_is_shared(self):
        app = small("if HOOK is not None: HOOK()\nwith self.l:\n self.n += 1\n return self.n",
                    "global HOOK; HOOK = print; self.n, self.l = 0, threading.Lock()")
        self.prove(app, "pass")
        first = self.prove(app.replace(" def go(self):\n", " def go(self):\n  global HOOK\n").replace("with self.l:", "HOOK = None\n  with self.l:"), "fail")
        self.assertIn("NoneType", first["values"]["actual"]["n"])

    def test_an_iterator_in_ruby_has_steps_without_a_place(self):
        self.prove(ruby("@l.synchronize { [1, 2].each.next; @n += 1 }", "@l = Mutex.new"), "pass", app="app.rb")

    def test_a_wait_for_something_outside_is_named(self):
        self.small(
            ("file", "error", small("file = HELD[self.n]\nself.n = 1\nfcntl.flock(file, fcntl.LOCK_EX)\nself.n\nfcntl.flock(file, fcntl.LOCK_UN)\nreturn 1",
                                    top="import fcntl\nHELD = [open(__file__), open(__file__)]"), "that Proof Harness cannot follow", "app.py"),
            ("process", "error", small("with LOCK: self.n += 1; return self.n", top="import multiprocessing\nLOCK = multiprocessing.Lock()"),
             "that Proof Harness cannot follow", "app.py"),
            ("ruby file", "error", ruby("file = @n.zero? ? $a : $b\n@n = 1\nfile.flock(File::LOCK_EX)\n@n\nfile.flock(File::LOCK_UN)\n1")
             + "$a, $b = File.open(__FILE__), File.open(__FILE__)\n", "that Proof Harness cannot follow", "app.rb"),
            ("task's thread", "error", small("threading.Thread(target=print).start()\nreturn 1").replace("def go", "async def go"),
             "starts a thread of its own", "app.py"),
        )

    def small(self, *cases):
        """Each application in its own folder, four at once. A pass is exhaustive, unless it says sampled."""
        def one(case):
            name, status, source, said, app = case
            folder = self.root / name
            folder.mkdir()
            try:
                options = {"status": "pass", "coverage": status} if status == "sampled" else {"status": status}
                return self.prove(source, app=app, folder=folder, **options), said, name
            except AssertionError as exc:
                exc.add_note(name)
                raise
        with ThreadPoolExecutor(4) as pool:
            for reply, said, name in pool.map(one, cases):
                with self.subTest(name):
                    self.assertIn(said, reply if isinstance(reply, str) else json.dumps(reply))

    def test_node_can_lose_its_turn_wherever_it_waits(self):
        waits = {
            "plain": "await null;", "promise": "await Promise.resolve(1);", "sleep": "await new Promise(r => setTimeout(r, 5));",
            "library": "await require('timers/promises').setTimeout(5);", "immediate": "await new Promise(r => setImmediate(r));",
            "promisify": "await require('util').promisify(setTimeout)(5);", "tick": "await new Promise(r => process.nextTick(r));",
            "microtask": "await new Promise(r => queueMicrotask(r));", "finally": "await Promise.resolve(7).finally(() => {});",
            "all": "await Promise.all([1, Promise.resolve(2), null]);", "race": "await Promise.race([Promise.resolve(2)]);",
            "generator": "async function* g() { yield 1; yield 2; }  for await (const x of g());",
            "file": "await require('fs').promises.readFile(__filename);",
            "callback": "await new Promise(r => require('fs').readFile(__filename, r));",
            "hash": "await crypto.subtle.digest('SHA-256', new Uint8Array(3));",
            "scrypt": "await require('util').promisify(require('crypto').scrypt)('a', 'b', 8);",
            "subclass": "class P extends Promise {}  await P.resolve(1).then(x => x);",
            "thenable": "await { then(done) { done(1); } };",
        }
        self.small(*((name, "fail", node(f"const n = this.n; {wait} this.n = n + 1; return this.n;"), '"n": 1', "app.cjs")
                     for name, wait in waits.items()),
                   ("then", "fail", node("const n = this.n; return Promise.resolve().then(() => this.n = n + 1);"), '"n": 1', "app.cjs"),
                   ("typescript", "fail", node("const n: number = this.n; await null; this.n = n + 1; return this.n;", "n: number = 0;")
                    .replace("module.exports = { Small }", "export { Small }"), "app.mts:4", "app.mts"))

    def test_node_without_a_race_passes(self):
        hold = "const before = this.last; let free; this.last = new Promise(done => { free = done; });"
        work = "const n = this.n; await require('timers/promises').setTimeout(3); await null; this.n = n + 1; free(); return n + 1;"
        cases = {
            "no wait": "this.n++; return this.n;", "value kept": "const n = ++this.n; await null; return n;",
            "chain": "return this.last = (this.last ?? Promise.resolve()).then(async () => "
                     "{ const n = this.n; await null; this.n = n + 1; return n + 1; });",
            "time limit": f"{hold} await Promise.race([before, new Promise((_, no) => setTimeout(() => no(Error('late')), 5000))]); {work}",
            "abort": f"{hold} const late = AbortSignal.timeout(5000); await new Promise((yes, no) => "
                     f"{{ late.addEventListener('abort', () => no(late.reason)); before ? before.then(yes) : yes(); }}); {work}",
            "interval": "setInterval(() => {}, 10); setInterval(() => {}, 5000).unref(); return ++this.n;",
            "event": "const e = new (require('events'))(); setTimeout(() => e.emit('x'), 1); "
                     "await require('events').once(e, 'x'); return ++this.n;",
            "context": "const s = new (require('async_hooks').AsyncLocalStorage)(); return s.run(5, async () => { await null; "
                       "await Promise.resolve(1); await new Promise(r => setTimeout(r, 1)); return s.getStore() === 5 ? ++this.n : 99; });",
            "finally": "const n = ++this.n; return await Promise.resolve(n).finally(() => 1);",
            "key": "require('crypto').randomBytes(4); await null; return ++this.n;",
            "packed": "require('zlib').gzipSync('a'); await null; return ++this.n;",
            "same promise": "const p = Promise.resolve(1); await null; return Promise.resolve(p) === p ? ++this.n : 0;",
            "log": "process.stdout.write('hello'); console.log('hello'); await null; return ++this.n;",
        }
        self.small(*((name, "sampled" if name in ("time limit", "abort") else "pass", node(body), '"schedules"', "app.cjs")
                     for name, body in cases.items()))

    def test_node_steps_of_a_plain_await(self):
        """The other caller's code runs before an await of a plain value goes on, as Node does it."""
        late = "const n = this.n; await {}; this.n = n + 1; return n + 1;"
        self.small(*((f"after {name}", "fail", node(f"await {first}; {late.format('null')}"), '"n": 1', "app.cjs") for name, first in {
            "a promise": "Promise.resolve()", "a call": "(async () => 1)()", "a timer": "new Promise(r => setTimeout(r, 1))",
            "a tick": "new Promise(r => process.nextTick(r))"}.items()),
            ("two steps", "pass", node("const n = ++this.n; await null; await null; return n;"), "exhaustive", "app.cjs"))

    def test_node_keeps_time(self):
        """Timers end in the order of their times, two can end together, and every clock agrees with them."""
        both = "let done = false; const late = new Promise(r => setTimeout(r, {0})); await Promise.race([new Promise(() => {{}}), late]); " \
               "const n = this.n; {1} this.n = n + 1; return n + 1;"
        until = "const end = {0} + 2000; while ({0} < end) await new Promise(r => setTimeout(r, 500)); {1}"
        order = "const seen = []; setTimeout(() => seen.push(2), 900); setTimeout(() => seen.push(1), 100); " \
                "await new Promise(r => setTimeout(r, 950)); return seen[0] === 1 && seen.length === 2 ? ++this.n : 0;"
        shown = "new Intl.DateTimeFormat('en-US', { dateStyle: 'short', timeStyle: 'medium' })"
        clocks = {"date": "Date.now()", "new date": "+new Date()", "performance": "performance.now()",
                  "hrtime": "Number(process.hrtime.bigint() / 1000000n)", "seconds": "process.hrtime()[0] * 1000",
                  "uptime": "process.uptime() * 1000", "Intl": f"Date.parse({shown}.format())",
                  "Intl in parts": f"Date.parse({shown}.formatToParts().map(part => part.value).join(''))"}
        self.small(("both limits", "fail", node(both.format(1000, "await new Promise(r => setImmediate(r));")), '"n": 1', "app.cjs"),
                   ("own order", "pass", node(order), "exhaustive", "app.cjs"),
                   ("a day", "sampled", node("const a = new Date(); await new Promise(r => setTimeout(r, 86400000)); "
                                          "return new Date() - a >= 86400000 && a.constructor === Date ? ++this.n : 0;"), "the time limit of 86400 s", "app.cjs"),
                   ("blocked", "pass", node("const a = Date.now(); Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 3000); "
                                            "return Date.now() - a >= 3000 ? ++this.n : 0;"), "exhaustive", "app.cjs"),
                   *((name, "pass", node(until.format(clock, "return ++this.n;")), "exhaustive", "app.cjs") for name, clock in clocks.items()),
                   ("a race after it", "fail", node(until.format("Date.now()", "const n = this.n; await null; this.n = n + 1; return n + 1;")),
                    '"n": 1', "app.cjs"))

    def test_node_starts_from_what_earlier_calls_left(self):
        """Also from what only the third object finds, and from what is kept on Node's own objects."""
        third = "let made = 0, line = {};\n" + node("if (!line) { await null; line = {}; this.opened++; } return this.opened < 2 ? ++this.n : 0;",
                                                  "n = 0; opened = 0; constructor() { made = (made + 1) % 3; if (!made) line = null; }")
        kept = "const own = {0}.own ??= {{ to: null }}; if (own.to === null) {{ own.to = 1; await null; own.to = 2; }} " \
               "return own.to === 2 ? ++this.n : 0;"
        self.small(("third", "fail", third, "go.n", "app.cjs"),
                   ("process", "fail", node(kept.format("process")), "go.n", "app.cjs"),
                   ("agent", "fail", node(kept.format("require('http').globalAgent")), "go.n", "app.cjs"),
                   ("module of Node", "fail", node(kept.format("require('os')")), "go.n", "app.cjs"),
                   ("weak", "fail", "const kept = new WeakMap();\n" + node(kept.format("(kept.get(Small) ?? kept.set(Small, {}).get(Small))")), "go.n", "app.cjs"))

    def test_node_says_what_it_does_not_cover(self):
        (self.root / "fast.node").write_text("")
        for name, coverage, note, app in (
                ("many", "sampled", "leave more than 8 different states of the application's data, such as in app.kept",
                 "const kept = [];\n" + node("kept.push(1); return ++this.n;")),
                ("hidden", "sampled", "cannot read app.steps", "const steps = [1, 2].values();\n" + node("steps.next(); await null; return ++this.n;")),
                ("early timer", "sampled", "the timer that the application starts at app.cjs:1 while it loads never ends",
                 "setInterval(() => {}, 60000).unref();\n" + node("return ++this.n;")),
                ("limit", "sampled", "the time limit of 5 s at app.cjs:", node(
                    "const before = this.last; let free; this.last = new Promise(done => { free = done; }); await Promise.race([before, "
                    "new Promise((_, no) => setTimeout(no, 5000))]); await null; const n = ++this.n; free(); return n;")),
                ("file", "sampled", "the application waits for a file, which is taken to be ready before anybody goes on",
                 node("await require('fs').promises.stat(__filename); return ++this.n;")),
                ("hash", "sampled", "the application waits for a hash, a key or other work of Node's own threads, which is taken",
                 node("await crypto.subtle.digest('SHA-256', new Uint8Array(3)); return ++this.n;")),
                ("addon", "sampled", "the native addon fast.node may wait in a way that Proof Harness does not see",
                 "try { require('./fast.node'); } catch {}\n" + node("return ++this.n;")),
                ("late import", "exhaustive", None, node("await import('node:path'); return ++this.n;")),
                ("its own key", "exhaustive", None, "const key = require('crypto').randomUUID();\n" + node("return key ? ++this.n : 0;")),
                ("chance", "exhaustive", None, node("await new Promise(r => setTimeout(r, Math.random() * 50)); return ++this.n;"))):
            with self.subTest(name):
                notes = json.dumps(self.prove(app, "pass", app="app.cjs", coverage=coverage).get("notes"))
                self.assertIn(note or "null", notes)

    def test_node_imports_a_module_late(self):
        """One application has one copy of each module, also when a call imports it."""
        (self.root / "ledger.mjs").write_text("export const ledger = { n: 0 };\nlet c;\nexport const get = async () => "
                                              "{ if (!c) { await null; c = {}; } return c; };\n")
        same = "import { ledger } from './ledger.mjs';\n" + node("return (await import('./ledger.mjs')).ledger === ledger ? ++this.n : 0;")
        self.prove(same.replace("module.exports =", "export"), "pass", app="app.mjs")
        lazy = node("const { get } = await import('./ledger.mjs'); const c = await get(); c.by ??= this; return c.by === this ? ++this.n : 0;")
        self.prove(lazy, "fail", app="app.cjs")

    def test_node_says_what_it_cannot_explore(self):
        cases = {
            "nothing": ("this.n++;", "returns nothing, and another caller may change n"),
            "server": ("await new Promise(r => require('net').createServer().listen(0, '127.0.0.1', r)); return 1;", "uses the network"),
            "worker": ("new (require('worker_threads').Worker)('1', { eval: true }); return 1;", "uses the network, a process or a worker"),
            "process": ("await new Promise(r => require('child_process').exec('true', r)); return 1;", "a process"),
            "compression": ("await require('util').promisify(require('zlib').gzip)('abc'); return ++this.n;", "waits for compressed data"),
            "endless": ("for (;;) await null;", "did not end within 100000 steps"),
            "polling": ("for (;;) await new Promise(r => setTimeout(r, 1));", "did not end within 100000 steps"),
            "another path": ("if (require('crypto').randomBytes(1)[0] % 2) await Promise.resolve(1); await null; return ++this.n;",
                             "same path twice"),
            "shared memory": ("await Atomics.waitAsync(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 5).value; return ++this.n;", "Atomics.waitAsync"),
            "lock manager": ("return navigator.locks.request('a', () => ++this.n);", "uses navigator.locks"),
        }
        self.small(*((name, "error", node(body), said, "app.cjs") for name, (body, said) in cases.items()))

    def test_node_names_a_deadlock_and_a_late_limit(self):
        self.small(("never", "fail", node("await new Promise(() => {}); return 1;"),
                    "deadlock: A waits at app.cjs:4 and B waits at app.cjs:4, and nothing can wake them", "app.cjs"),
                   ("limit", "fail", node("if (this.held) await new Promise((_, no) => setTimeout(() => no(Error('late')), 5000)); "
                                          "this.held = true; return ++this.n;"), "raised Error: late", "app.cjs"))


class Projects(Case):
    """The same rule in a project: jobs, replay, the smallest pair of sequences and stored proofs."""

    def flow(self, body, **options):
        self.rule.write_text(SMALL.replace("steps 1..1", "steps 0..2"))
        (self.root / "app.py").write_text(small(body, "self.n, self.l = 0, threading.Lock()"))
        return self.project(dict(worker=[sys.executable, "app.py"], call=dict(name="Small"), **options))

    def test_a_failure_is_replayed_and_cut_to_the_smallest_pair(self):
        project = self.flow("self.n += 1\nreturn self.n")
        first = self.first(project)
        self.assertEqual(project.dispatch(dict(op="replay", id="F0"))["index"], first["index"])
        self.assertEqual(project.dispatch(dict(op="replay", id="F0", budget=300))["shrunk"], [1, 1])  # Only go and go.

    def test_schedules_run_every_time(self):
        for _ in range(2):
            reply = self.prove(self.flow("with self.l:\n self.n += 1\n return self.n", checkpoint=True, jobs=2))
            self.assertEqual((reply["checkpoint"]["executed"], reply["checkpoint"]["unstored"]),
                             (1, {"F0": "its schedules run every time"}))
            self.assertEqual(reply["schedules"]["switches"], 2)

    def test_only_jobs_starts_copies_of_the_application(self):
        """Two copies would share its files. So a sequence of calls uses one, and a failure under jobs names the copies."""
        (self.root / "app.py").write_text("""import os, pathlib, time
HERE = pathlib.Path("here")
HERE.mkdir(exist_ok=True)
(HERE / str(os.getpid())).touch()
class Small:
 def __init__(self, shop): self.n = 0
 def go(self):
  time.sleep(0.002)  # Slow enough for a copy to help.
  self.n += len(os.listdir(HERE))
  return self.n
 def read(self): return self.n
""")
        self.rule.write_text(SMALL.replace("threads 2\n", "").replace("steps", "in shop 0..1499\nsteps"))
        for jobs, status in (({}, "pass"), ({"jobs": 2}, "fail")):
            with self.subTest(jobs):
                for left in self.root.glob("here/*"):
                    left.unlink()
                reply = self.prove(self.project(dict(worker=[sys.executable, "app.py"], call=dict(name="Small"), **jobs)), status)
                self.assertEqual("several copies of the application" in json.dumps(reply), status == "fail")


HOOKS = {
    "small.c:small_new": ("cc", """#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
struct small { pthread_mutex_t lock; int n; };
struct small *small_new(void) {
    struct small *s = calloc(1, sizeof *s);
    pthread_mutex_init(&s->lock, NULL);
    return s;
}
int small_go(struct small *s) {
    puts("[[0]]");
    pthread_mutex_lock(&s->lock);
    int n = ++s->n;
    pthread_mutex_unlock(&s->lock);
    return n;
}
int small_read(struct small *s) {
    pthread_mutex_lock(&s->lock);
    int n = s->n;
    pthread_mutex_unlock(&s->lock);
    return n;
}
"""),
    "small.cpp:Small": ("c++", """#include <iostream>
#include <mutex>
struct Small {
    std::mutex lock;
    int n = 0;
    int go() {
        std::cout << "[[0]]" << std::endl;
        std::lock_guard hold(lock);
        return ++n;
    }
    int read() {
        std::lock_guard hold(lock);
        return n;
    }
};
"""),
    "small.go:New": ("go", """package small

import (
	"fmt"
	"sync"
)

type Small struct {
	lock sync.Mutex
	N    int
}

func New() *Small { return &Small{} }

func (s *Small) Go() int {
	fmt.Println("[[0]]")
	s.lock.Lock()
	defer s.lock.Unlock()
	s.N++
	return s.N
}

func (s *Small) Read() int {
	s.lock.Lock()
	defer s.lock.Unlock()
	return s.N
}
"""),
    "Small.swift:Small": ("swiftc", """import Foundation
final class Small {
    private let lock = NSLock()
    private var n = 0
    func go() -> Int {
        print("[[0]]")
        lock.lock()
        defer { lock.unlock() }
        n += 1
        return n
    }
    func read() -> Int { lock.withLock { n } }
}
"""),
    "small.rs:Small": ("rustc", """use std::sync::Mutex;
use std::sync::atomic::{AtomicI64, Ordering::SeqCst};
#[derive(Default)]
pub struct Small { n: AtomicI64, turn: Mutex<()> }
impl Small {
    pub fn new() -> Self { Self::default() }
    pub fn go(&self) -> i64 {
        println!("[[0]]");
        let _turn = self.turn.lock().unwrap();
        let n = self.n.load(SeqCst);
        self.n.store(n + 1, SeqCst);
        n + 1
    }
    pub fn read(&self) -> i64 {
        let _turn = self.turn.lock().unwrap();
        self.n.load(SeqCst)
    }
}
"""),
    "Small.csproj:Tiny.Small": ("dotnet", """namespace Tiny;
public sealed class Small {
    private readonly object _lock = new();
    private int _n;
    public int Go() {
        Console.WriteLine("[[0]]");
        lock (_lock)
            return ++_n;
    }
    public int Read() { lock (_lock) return _n; }
}
"""),
    "Small.java:Small": ("javac", """public final class Small {
    private int n;
    int go() {
        System.out.println("[[0]]");
        synchronized (this) {
            return ++n;
        }
    }
    synchronized int read() { return n; }
}
"""),
}
UNLOCKED = {"small.c": ("    int n = ++s->n;\n    pthread_mutex_unlock(&s->lock);\n", "    pthread_mutex_unlock(&s->lock);\n    int n = ++s->n;\n"),
            "small.cpp": ("std::lock_guard hold(lock);\n        return ++n;", "return ++n;"),
            "small.go": ("s.lock.Lock()\n\tdefer s.lock.Unlock()\n\ts.N++", "s.N++"),
            "Small.swift": ("        lock.lock()\n        defer { lock.unlock() }\n        n += 1", "        n += 1")}
WITHOUT_A_DETECTOR = {"Small.java": ("synchronized (this) ", ""), "Small.cs": ("lock (_lock)\n", "\n"),
                      "small.rs": ('println!("[[0]]");\n        let _turn = self.turn.lock().unwrap();\n        let n', "let n")}
KEPT = {"small.c": [("++s->n;\n    pthread_mutex_unlock(&s->lock);\n", "++s->n;\n")],
        "small.cpp": [("std::lock_guard hold(lock);\n        return ++n;", "lock.lock();\n        return ++n;")],
        "small.go": [("defer s.lock.Unlock()\n\ts.N++", "s.N++")],
        "Small.swift": [("defer { lock.unlock() }", "")],
        "Small.cs": [("lock (_lock)\n", "Monitor.Enter(_lock);\n")],
        "small.rs": [("        n + 1\n", "        std::mem::forget(_turn);\n        n + 1\n")],
        "Small.java": [("int n;", "int n;\n    private final java.util.concurrent.Semaphore turn = new java.util.concurrent.Semaphore(1);"),
                       ("synchronized (this) {", "{\n            turn.acquireUninterruptibly();"),
                       ("synchronized int read() {", "int read() {\n        turn.acquireUninterruptibly();\n        turn.release();\n       ")]}
SILENT = {"small.c": (("int small_go", "void small_go"), ("&s->lock);\n    return n;\n}\nint", "&s->lock);\n    (void)n;\n}\nint")),
          "small.cpp": (("int go()", "void go()"), ("return ++n;", "++n;")),
          "small.go": (("Go() int", "Go()"), ("s.N++\n\treturn s.N", "s.N++")),
          "Small.swift": (("go() -> Int", "go()"), ("n += 1\n        return n", "n += 1")),
          "Small.java": (("int go()", "void go()"), ("return ++n", "++n")),
          "small.rs": (("go(&self) -> i64", "go(&self)"), ("        n + 1\n", "")),
          "Small.cs": (("int Go()", "void Go()"), ("return ++_n", "++_n"))}
# The first call makes what all objects share, and two first calls may each make their own.
FIRST = {
    "small.c:small_new": ("cc", """#include <stdatomic.h>
#include <stdlib.h>
static _Atomic(atomic_int *) sold;
struct small { int before; };
static int count(void) { atomic_int *all = atomic_load(&sold); return all ? atomic_load(all) : 0; }
struct small *small_new(void) { struct small *s = malloc(sizeof *s); s->before = count(); return s; }
int small_go(struct small *s) {
    if (!atomic_load(&sold)) atomic_store(&sold, calloc(1, sizeof(atomic_int)));
    return atomic_fetch_add(atomic_load(&sold), 1) + 1 - s->before;
}
int small_read(struct small *s) { return count() - s->before; }
"""),
    "small.cpp:Small": ("c++", """#include <atomic>
struct Small {
    static inline std::atomic<std::atomic<int> *> sold{nullptr};
    static int count() { auto all = sold.load(); return all ? all->load() : 0; }
    int before = count();
    int go() {
        if (!sold.load()) sold = new std::atomic<int>(0);
        return ++*sold.load() - before;
    }
    int read() { return count() - before; }
};
"""),
}
# One action is two atomic updates in a row, and the read sees when the other caller came in between.
TORN = {
    "small.c:small_new": ("cc", """#include <stdatomic.h>
#include <stdlib.h>
struct small { atomic_int a, b; };
struct small *small_new(void) { return calloc(1, sizeof(struct small)); }
int small_go(struct small *s) { atomic_fetch_add(&s->a, 1); return atomic_fetch_add(&s->b, 1) + 1; }
int small_read(struct small *s) { int b = atomic_load(&s->b); return b == atomic_load(&s->a) ? b : -1; }
"""),
    "small.cpp:Small": ("c++", """#include <atomic>
struct Small {
    std::atomic<int> a{0}, b{0};
    int go() { a++; return ++b; }
    int read() { int seen = b; return seen == a ? seen : -1; }
};
"""),
    "small.go:New": ("go", """package small

import "sync/atomic"

type Small struct{ a, b atomic.Int64 }

func New() *Small { return &Small{} }
func (s *Small) Go() int64 { s.a.Add(1); return s.b.Add(1) }
func (s *Small) Read() int64 {
	if b := s.b.Load(); b == s.a.Load() {
		return b
	}
	return -1
}
"""),
    "small.rs:Small": ("rustc", """use std::sync::atomic::{AtomicI64, Ordering::SeqCst};
#[derive(Default)]
pub struct Small { a: AtomicI64, b: AtomicI64 }
impl Small {
    pub fn new() -> Self { Self::default() }
    pub fn go(&self) -> i64 { self.a.fetch_add(1, SeqCst); self.b.fetch_add(1, SeqCst) + 1 }
    pub fn read(&self) -> i64 { let b = self.b.load(SeqCst); if b == self.a.load(SeqCst) { b } else { -1 } }
}
"""),
    "Small.java:Small": ("javac", """import java.util.concurrent.atomic.AtomicInteger;
public final class Small {
    private final AtomicInteger a = new AtomicInteger(), b = new AtomicInteger();
    int go() { a.incrementAndGet(); return b.incrementAndGet(); }
    int read() { int seen = b.get(); return seen == a.get() ? seen : -1; }
}
"""),
}
# These hold their lock in ways that a detector or a stop could take for a fault.
FENCES = {"small.cpp:Small": ("c++", """#include <atomic>
class Small {
    std::atomic<bool> held{false};
    int n = 0;
    void lock() { while (held.exchange(true, std::memory_order_relaxed)) {} std::atomic_thread_fence(std::memory_order_acquire); }
    void unlock() { std::atomic_thread_fence(std::memory_order_release); held.store(false, std::memory_order_relaxed); }
public:
    int go() { lock(); int now = ++n; unlock(); return now; }
    int read() { lock(); int now = n; unlock(); return now; }
};
""")}
# The work is done by a thread that the object starts itself.
HELPED = {
    "small.c:small_new": ("cc", """#include <pthread.h>
#include <stdlib.h>
struct small { pthread_mutex_t lock; int n; };
struct small *small_new(void) { struct small *s = calloc(1, sizeof *s); pthread_mutex_init(&s->lock, NULL); return s; }
static void *more(void *n) { ++*(int *)n; return NULL; }
int small_go(struct small *s) {
    pthread_mutex_lock(&s->lock);
    pthread_t helper;
    pthread_create(&helper, NULL, more, &s->n);
    pthread_join(helper, NULL);
    int n = s->n;
    pthread_mutex_unlock(&s->lock);
    return n;
}
int small_read(struct small *s) { pthread_mutex_lock(&s->lock); int n = s->n; pthread_mutex_unlock(&s->lock); return n; }
"""),
    "small.rs:Small": ("rustc", """use std::sync::Mutex;
#[derive(Default)]
pub struct Small { n: Mutex<i64> }
fn more(n: i64) -> i64 { if n < 0 { 0 } else { n + 1 } }
impl Small {
    pub fn new() -> Self { Self::default() }
    pub fn go(&self) -> i64 { let mut n = self.n.lock().unwrap(); let was = *n; *n = std::thread::spawn(move || more(was)).join().unwrap(); *n }
    pub fn read(&self) -> i64 { *self.n.lock().unwrap() }
}
"""),
    "Small.java:Small": ("javac", """public final class Small {
    private int n;
    synchronized int go() throws InterruptedException { Thread helper = new Thread(this::more); helper.start(); helper.join(); return n; }
    private void more() { n++; }
    synchronized int read() { return n; }
}
"""),
}
DOTNET = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net10.0</TargetFramework><ImplicitUsings>enable</ImplicitUsings></PropertyGroup>
</Project>
"""


class Compiled(Case):
    """Many runs of two callers in the languages that cannot replay an order."""

    def each(self, edits=None, hooks=HOOKS):
        self.rule.write_text(SMALL.replace("steps 1..1", "steps 0..1"))
        for hook, (compiler, source) in hooks.items():
            name = hook.partition(":")[0].replace(".csproj", ".cs")
            if shutil.which(compiler) and (edits is None or name in edits):
                for old, new in (edits or {}).get(name, ()):
                    self.assertEqual(source.count(old), 1, (name, old))
                    source = source.replace(old, new)
                folder = self.root / name.replace(".", "-")
                folder.mkdir()
                (folder / name).write_text(source)
                if name.endswith(".cs"):
                    (folder / "Small.csproj").write_text(DOTNET)
                with self.subTest(name):
                    yield folder / name, self.project(dict(hook=f"{folder.name}/{hook}"))

    def test_locked_callers_pass_by_a_sample(self):
        for _, project in self.each():
            reply = self.prove_all(project)
            self.assertNotIn("proof_sha256", reply)
            self.assertNotIn("notes", reply)
            self.assertGreater(reply["schedules"]["count"], 9 * 10)

    def test_a_race_is_replayed_by_its_place(self):
        for path, project in self.each({name: [edit] for name, edit in UNLOCKED.items()}):
            line = re.split("[+][+=]", path.read_text())[0].count("\n") + 1
            end, place = self.first(project)["values"]["actual"]["end"], rf"\w+ at {path.name}(:{line})?"
            self.assertRegex(end, rf"^data race: {place}, {place}$")
            self.assertIn(f"{path.name}:{line}", end)  # Swift knows the line of one of the two alone.
            again = project.dispatch(dict(op="replay", id="F0", budget=300))
            self.assertIn("data race: ", again["values"]["actual"]["end"])
            self.assertEqual(again["shrunk"], [1, 1])

    def test_a_lost_update_needs_no_race_detector(self):
        for path, project in self.each({name: [edit] for name, edit in WITHOUT_A_DETECTOR.items()}):
            line = re.split("[+][+]|let n", path.read_text())[0].count("\n") + 1
            first = self.first(project)
            self.assertEqual(first["values"]["actual"], {"n": 1})
            self.assertRegex(first["order"], rf"stops at {path.name}:({line}|{line + 1})\b")
            again = project.dispatch(dict(op="replay", id="F0", budget=300))
            self.assertEqual((again["status"], again["shrunk"]), ("fail", [1, 1]))

    def test_two_atomic_updates_are_two_steps(self):
        for _, project in self.each(hooks=TORN):
            first = self.first(project)
            self.assertEqual((first["action"], first["values"]["actual"]), ("read", {"n": -1}))

    def test_what_the_first_call_makes_is_met_before_it_is_made(self):
        for _, project in self.each(hooks=FIRST):
            self.assertIn("for the first time in this process", self.first(project)["order"])

    def test_a_lock_made_of_fences_is_no_race(self):
        for _, project in self.each(hooks=FENCES):
            self.prove_all(project)

    def test_threads_that_nothing_stops_are_named_in_the_result(self):
        for _, project in self.each(hooks=HELPED):
            self.assertIn("threads of its own", str(self.prove_all(project)["notes"]))

    def prove_all(self, project):
        reply = project.dispatch(dict(op="prove"))
        self.assertEqual((reply["status"], reply["coverage"]), ("pass", "sampled"), reply)
        return reply

    def test_a_lock_that_is_never_given_back(self):
        for _, project in self.each(KEPT):
            self.assertEqual(self.first(project)["values"]["actual"]["end"], "deadlock: the reads after both callers do not end")

    def test_an_action_must_return_what_it_shows(self):
        for path, project in self.each(SILENT):
            self.assertEqual(project.dispatch(dict(op="prove"))["status"], "error")

    def test_a_rust_object_that_only_one_may_use(self):
        for edits in ([("pub fn go(&self)", "pub fn go(&mut self)")],
                      [("turn: Mutex<()>", "turn: Mutex<()>, seen: std::cell::Cell<i64>")]):
            for _, project in self.each({"small.rs": edits}):
                with self.assertRaisesRegex(ValueError, "build failed"):
                    project.dispatch(dict(op="prove"))
            shutil.rmtree(self.root / "small-rs", ignore_errors=True)

    def test_a_swift_struct_is_no_shared_object(self):
        edits = [("final class Small", "struct Small"), ("func go", "mutating func go"), ("private var n = 0", "private var n = 0\n    init() {}")]
        for _, project in self.each({"Small.swift": edits}):
            self.assertEqual(project.dispatch(dict(op="prove"))["status"], "error")


if __name__ == "__main__":
    unittest.main()
