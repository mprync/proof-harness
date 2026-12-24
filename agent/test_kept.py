"""What a proof says about the data that an application still held after its last call."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from .project import Project
from . import test_direct
from .test_values import ENGINE

RULE = "flow f\nin a 0..3\nout y = a\n"
# Every application answers correctly. The value is the state that the result must name, with a name it must show.
NOTHING = "nothing", ""
PYTHON = {
    "from functools import cache\nRATES = {'a': [1, 2.5]}\nclass P:\n  n = 1\n  def __init__(s, a=[]): s.a = a\nONE = P()\n"
    "def f(a):\n  b = [a]\n  return P(b).a[0]": NOTHING,
    "last = 0\ndef f(a):\n  global last\n  last = a\n  return a": ("changed", "app.last"),
    "odd = False\ndef f(a):\n  global odd\n  odd = not odd\n  return a": ("changed", "app.odd"),
    "def f(a, seen=[]):\n  seen.append(a)\n  return a": ("changed", "app.f"),
    "from functools import cache\n@cache\ndef f(a): return a": ("changed", "app.f"),
    "class A: total = 0\ndef f(a):\n  A.total += 1\n  return a": ("changed", "app.A.total"),
    "class A:\n  def go(s): s.n = 1\nONE = A()\ndef f(a):\n  ONE.go()\n  return a": ("changed", "app.ONE"),
    "def make():\n  n = 0\n  def g(a):\n    nonlocal n\n    n += 1\n    return a\n  return g\nf = make()": ("changed", "app.f"),
    "import random\nR = random.Random(1)\ndef f(a):\n  R.random()\n  return a": ("changed", "app.R"),
    "import threading\nL = threading.local()\ndef f(a):\n  L.x = 1\n  return a": ("changed", "app.L"),
    "def f(a):\n  import helper\n  return a": ("changed", "helper (loaded)"),
    "import itertools\nG = (i for i in itertools.count())\ndef f(a):\n  next(G)\n  return a": ("unread", "app.G (generator)"),
    "import sqlite3\nDB = sqlite3.connect(':memory:')\ndef f(a): return a": ("unread", "app.DB (sqlite3.Connection)"),
    "import threading, time\nthreading.Thread(target=time.sleep, args=(60,), daemon=True).start()\ndef f(a): return a":
        ("unread", "a thread (it still runs)"),
    "import asyncio\nT = []\nasync def f(a):\n  T.append(1)\n  return a": ("changed", "app.T"),
    "BIG = [[] for _ in range(100_001)]\ndef f(a): return a": ("unread", "the data (more than 100,000 objects)"),
}
NODE = {
    "import { basename } from 'node:path';\nconst T = { a: [1, 2.5], m: new Map([[1, NaN]]) }; let z = -0;\nclass P { #a; constructor(a) "
    "{ this.#a = a } get a() { return this.#a } }\nexport const f = a => basename('x') && T && z === 0 ? new P(a).a : 9;": NOTHING,
    "let last = 0;\nexport function f(a) { last = a; return a }": ("changed", "app.last"),
    "let odd = false;\nexport function f(a) { odd = !odd; return a }": ("changed", "app.odd"),
    "const seen = new Map();\nexport function f(a) { seen.set(a, a); return a }": ("changed", "app.seen"),
    "class A { static n = 0; static go() { A.n++ } }\nexport function f(a) { A.go(); return a }": ("changed", "app.A.n"),
    "class A { #n = 0; go() { this.#n++ } }\nconst one = new A();\nexport function f(a) { one.go(); return a }": ("changed", "app.one"),
    "class A { static #n = 0; static go() { A.#n++ } }\nexport function f(a) { A.go(); return a }": ("changed", "app.A"),
    "function make() { let n = 0; return a => { n++; return a } }\nexport const f = make();": ("changed", "app.f"),
    "export function f(a) { globalThis.count = (globalThis.count ?? 0) + 1; return a }": ("changed", "global.count"),
    "import * as state from './helper.mjs';\nexport function f(a) { state.list.push(a); return a }": ("changed", "app.state"),
    "const b = new Uint8Array(4);\nexport function f(a) { b[0] = a; return a }": ("changed", "app.b"),
    "const g = (function* () { for (;;) yield 1 })();\nexport function f(a) { g.next(); return a }": ("unread", "app.g (an iterator)"),
    "const p = new Proxy({}, {});\nexport function f(a) { p.x = a; return a }": ("unread", "app.p (Proxy)"),
    "const w = new WeakMap(), k = {};\nexport function f(a) { w.set(k, a); return a }": ("changed", "app.w"),
    "const w = new WeakMap();\nexport function f(a) { w.set({}, a); return a }": NOTHING,
    "const w = new WeakRef([]);\nexport function f(a) { return w ? a : 9 }": NOTHING,
    "process.seen = { n: 0 };\nexport function f(a) { process.seen.n++; return a }": ("changed", "process.seen"),
    "import http from 'node:http';\nexport function f(a) { http.globalAgent.last = a; return a }": ("changed", "http.globalAgent.last"),
    "import http from 'node:http';\nexport function f(a) { http.globalAgent.maxSockets = 5; return a }": ("changed", "http.globalAgent.maxSockets"),
    "import events from 'node:events';\nexport function f(a) { events.prototype.last = a; return a }": ("changed", "events.prototype.last"),
    "export function f(a) { process.env.LAST = a; return a }": ("changed", "process.env"),
    "export function f(a) { process.on('exit', () => {}); return a }": ("changed", "process.on"),
    "export async function f(a) { await import('./helper.mjs'); return a }": ("unread", "app.f (import())"),
    "setInterval(() => {}, 1e6).unref();\nlet t;\nexport function f(a) { t ??= require('node:net').createServer().listen(0).unref(); "
    "return a }\nimport { createRequire } from 'node:module';\nconst require = createRequire(import.meta.url);": ("unread", "app.t (TCP)"),
}
COMMON = {
    "const T = { a: 1 };\nexports.f = a => a + T.a - 1;": NOTHING,
    "exports.n = 0;\nexports.f = a => { exports.n++; return a };": ("changed", "app.n"),
    "exports.f = a => { require('./state.cjs').n++; return a };": ("changed", "state.n"),
    "const { make } = require('kit');\nconst next = make();\nexports.f = a => { next(); return a };": ("changed", "app.next"),
    "const kit = require('kit');\nexports.f = a => kit.same(a);": NOTHING,
}
RUBY = {
    "require 'logger'\nL = Logger.new($stderr)\nT = { a: [1, 2.5, 'x', 0.0 / 0] }\nclass P; attr_reader :a; def initialize(a) = @a = a; end\n"
    "ONE = P.new(3)\ndef f(a) = P.new(a).a": NOTHING,
    "$last = 0\ndef f(a) = $last = a": ("changed", "$last"),
    "def f(a) = (@seen ||= {})[a] ||= a": ("changed", "@seen"),
    "S = +''\ndef f(a)\n  S << 'x'\n  a\nend": ("changed", "S"),
    "class A; @@n = 0; def self.go = @@n += 1; end\ndef f(a)\n  A.go\n  a\nend": ("changed", "A.@@n"),
    "class A; @n = 0; def self.go = (@n += 1); end\ndef f(a)\n  A.go\n  a\nend": ("changed", "A.@n"),
    "module M; module N; X = {}; end; end\ndef f(a) = M::N::X[a] = a": ("changed", "M::N::X"),
    "n = 0\nG = -> { n += 1 }\ndef f(a)\n  G.call\n  a\nend": ("changed", "G"),
    "def f(a)\n  Thread.current[:x] = 1\n  a\nend": ("changed", "Thread.current[:x]"),
    "n = 0\nself.class.send(:define_method, :f) { |a| n += 1; a }": ("unread", "f (a method made from a block)"),
    "E = [1].cycle\ndef f(a)\n  E.next\n  a\nend": ("unread", "E (Enumerator)"),
    "Q = Queue.new\nThread.new { Q.pop }\ndef f(a) = a": ("unread", "a thread (it still runs)"),
}
PHP = {
    "const T = [1, 2.5]; class P { function __construct(public int $a) {} } class R { static $d; static $n = NAN; }\n"
    "R::$d = new DateTimeImmutable('2024-01-01'); function f($a) { return (new P($a))->a; }": NOTHING,
    "function f($a) { static $last = 0; $last = $a; return $a; }": ("changed", "f.$last"),
    "function f($a) { $GLOBALS['m'] = $a; return $a; }": ("changed", "$m"),
    "class A { static $n = 0; } function f($a) { A::$n++; return $a; }": ("changed", "A::$n"),
    "class A { function go() { static $n = 0; $n++; } } function f($a) { (new A)->go(); return $a; }": ("changed", "A::go.$n"),
    "class A { private $n = 0; function go() { $this->n++; } } class R { static $a; } R::$a = new A;\n"
    "function f($a) { R::$a->go(); return $a; }": ("changed", "R::$a"),
    "class R { static $a; } R::$a = (function () { $n = 0; return function () use (&$n) { $n++; }; })();\n"
    "function f($a) { (R::$a)(); return $a; }": ("changed", "R::$a"),
    "class R { static $a; } R::$a = (function () { while (1) yield 1; })(); function f($a) { R::$a->next(); return $a; }":
        ("unread", "R::$a (Generator)"),
    "class R { static $a; } R::$a = fopen('/dev/null', 'r'); function f($a) { return $a; }": ("unread", "R::$a (stream)"),
}
RUNTIMES = {**test_direct.RUNTIMES, ".cjs": "node"}
LANGUAGES = {".py": PYTHON, ".mjs": NODE, ".cjs": COMMON, ".rb": RUBY, ".php": PHP}
FILES = {"helper.py": "x = 1\n", "helper.mjs": "export const list = [];\n", "state.cjs": "exports.n = 0;\n",
         "node_modules/kit/index.js": "exports.make = () => { let n = 0; return () => n++ };\nlet calls = 0;\n"
                                      "exports.same = a => { calls++; return a };\n"}


class Kept(unittest.TestCase):
    def folder(self):
        root = tempfile.TemporaryDirectory(prefix="proof-harness-kept-")
        self.addCleanup(root.cleanup)
        for name, text in FILES.items():
            (Path(root.name) / name).parent.mkdir(parents=True, exist_ok=True)
            (Path(root.name) / name).write_text(text)
        return Path(root.name)

    def project(self, suffix, text, rules=(RULE,), root=None, **options):
        root = root or self.folder()
        (root / f"app{suffix}").write_text(("<?php\n" if suffix == ".php" else "") + text + "\n")
        flows = []
        for i, rule in enumerate(rules):
            (root / f"r{i}.rf").write_text(rule)
            flows.append({"id": f"r{i}", "contract": f"r{i}.rf", "dependencies": [], "watch": [f"app{suffix}"], "count": 4,
                          "seed": 1, "worker": [RUNTIMES[suffix], f"app{suffix}"], "call": {"name": "f"}, **options})
        (root / "rules.json").write_text(json.dumps({"version": 1, "flows": flows, "global": []}))
        return Project(ENGINE, root / "rules.json")

    def prove(self, *args, **options):
        reply = self.project(*args, **options).dispatch({"op": "prove"})
        self.assertEqual(reply["status"], "pass", reply)
        return reply

    def test_the_result_names_what_changed_or_could_not_be_read(self):
        def judge(suffix, text, expected):
            state, name = expected
            return {state: 1, **({"names": [name]} if name else {})}, self.prove(suffix, text)["kept"]

        with ThreadPoolExecutor(4) as pool:
            jobs = [(suffix, text, pool.submit(judge, suffix, text, expected)) for suffix, apps in LANGUAGES.items()
                    if shutil.which(RUNTIMES[suffix]) for text, expected in apps.items()]
            for suffix, text, job in jobs:
                with self.subTest(suffix, app=text):
                    expected, found = job.result()
                    names = expected.get("names", [])
                    self.assertEqual({k: v for k, v in found.items() if k != "names"},
                                     {k: v for k, v in expected.items() if k != "names"}, found)
                    self.assertLessEqual({*names}, {*found.get("names", [])})

    def test_the_service_that_an_initializer_makes_is_the_applications_data(self):
        for suffix, text in {
                ".py": "class S:\n  n = 0\n  def f(s, a):\n    s.n += 1\n    return a\ndef make(register): register(S())",
                ".mjs": "export function make(register) { let n = 0; register({ f(a) { n++; return a } }) }"}.items():
            with self.subTest(suffix):
                kept = self.prove(suffix, text, call={"name": "f", "init": "make"})["kept"]
                self.assertEqual((kept["changed"], kept["names"][0]), (1, "the service"))

    def test_every_copy_of_the_application_says_it(self):
        # Only one of the copies meets this row.
        text = "N = []\ndef f(a):\n  if a == 2999: N.append(1)\n  return a"
        rule = RULE.replace("0..3", "0..3999")
        for jobs in (1, 4):
            with self.subTest(jobs):
                self.assertEqual(self.prove(".py", text, [rule], jobs=jobs)["kept"], {"changed": 1, "names": ["app.N"]})

    def test_rules_of_one_process_share_the_answer(self):
        rules = [RULE.replace("flow f", f"flow f{i}") for i in range(3)]
        text = "N = []\ndef f(a):\n  N.append(a)\n  return a"
        self.assertEqual(self.prove(".py", text, rules, group="g")["kept"], {"changed": 3, "names": ["app.N"]})
        self.assertEqual(self.prove(".py", "def f(a): return a", rules, group="g")["kept"], {"nothing": 3})

    def test_a_clock_passes_it_on(self):
        text = "import time\nN = []\ndef f(a):\n  N.append(int(time.time()))\n  return a"
        self.assertEqual(self.prove(".py", text, clock="2024-01-01T00:00:00Z")["kept"], {"changed": 1, "names": ["app.N"]})

    def test_a_reused_pass_keeps_its_answer(self):
        root = self.folder()
        for text, kept in {"N = []\ndef f(a):\n  N.append(a)\n  return a": {"changed": 1, "names": ["app.N"]},
                           "def f(a): return a": {"nothing": 1}}.items():
            with self.subTest(text):
                first = self.prove(".py", text, root=root, checkpoint=True)
                project = Project(ENGINE, root / "rules.json")
                again, resident = project.dispatch({"op": "prove"}), project.dispatch({"op": "prove"})
                self.assertEqual([r["checkpoint"]["reused"] for r in (first, again, resident)], [0, 1, 1], first)
                self.assertEqual([r["kept"] for r in (first, again, resident)], [kept] * 3)

    def test_nobody_else_can_claim_it(self):
        root = self.folder()
        (root / "worker.py").write_text(
            "import json, sys\nfor line in sys.stdin:\n  print(json.dumps(json.loads(line)), "
            "flush=True)\nif len(sys.argv) > 1: print(sys.argv[1])\n")
        (root / "r.rf").write_text(RULE)

        def prove(*args):
            flow = {"id": "r", "contract": "r.rf", "dependencies": [], "watch": ["worker.py"], "count": 4, "seed": 1,
                    "worker": [sys.executable, "worker.py", *args], "protocol": "jsonl"}
            (root / "rules.json").write_text(json.dumps({"version": 1, "flows": [flow], "global": []}))
            return Project(ENGINE, root / "rules.json").dispatch({"op": "prove"})
        self.assertEqual((prove()["status"], prove()["kept"]), ("pass", {"unknown": 1}))
        claim = '{"$kept":{"changed":[],"unread":[]}}'
        for line, reason in ((claim, "unexpected statement"), ("extra", "extra data"), (claim + "\n" + claim, "extra data"),
                             ('{"$kept":{"changed":[]}}', "extra data")):
            with self.subTest(line):
                reply = prove(line)
                self.assertEqual(reply["status"], "error")
                self.assertIn(reason, reply["reports"]["r"]["reason"])

    def test_a_failure_replays_whatever_was_kept(self):
        text = "from random import SystemRandom\nN = []\ndef f(a):\n  globals()['x%d' % SystemRandom().randrange(9**9)] = 1\n  return a + (a == 3)"
        project = self.project(".py", text)
        self.assertEqual(project.dispatch({"op": "prove"})["status"], "fail")
        self.assertEqual(project.dispatch({"op": "replay", "id": "r0"})["status"], "fail")
        self.assertEqual(project.dispatch({"op": "replay", "id": "r0", "budget": 20})["status"], "fail")


if __name__ == "__main__":
    unittest.main()
