"""The gate itself: a stale pass, a weak case, a hidden test and a slowdown must all be noticed."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from itertools import count, cycle
import json
import os
from pathlib import Path
from random import Random
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import cases, coverage, linux, needs, report, schedule, speed, suites, work
from .gate import Gate, skipped
from .inputs import Passes, Snapshot, imported, place

ROOT = Path(__file__).resolve().parents[1]
GOOD = {"name": "correct", "command": ["prove", "x.json"], "expect": {"status": "pass"}}
BAD = {"name": "lost", "env": {"FAULT": "lost"}, "command": ["prove", "x.json"], "expect": {"status": "fail"}, "because": "balance"}
PASS = {"status": "pass", "coverage": "exhaustive", "rows": 3}
FAIL = {"status": "fail", "coverage": "exhaustive", "reports": {"A": {
    "status": "fail", "first": {"field": "balance", "values": {"actual": {"balance": 3}}}}}}


class Folder(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def project(self, **files):
        root = self.root / "project"
        for name, text in files.items():
            self.write(root / name, text)
        subprocess.run(["git", "init", "-q", root], check=True)
        return root

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


class Cases(unittest.TestCase):
    def load(self, **changes):
        case = {"covers": "a bank", "runs": [GOOD, BAD], **changes}
        return cases.load(json.dumps(case), needs.known)

    def test_a_case_needs_a_correct_run_and_a_planted_fault_with_its_reason(self):
        plain = {k: v for k, v in BAD.items() if k != "env"}
        self.load(runs=[GOOD, dict(plain, edit={"a.py": ["BEGIN", ""]})])
        self.load(needs=["python", "docker:mongo:8"], memory=600, inputs=["agent/db_mongo.py"])
        for runs, said in (([GOOD], "no planted fault"), ([BAD], "no run of the correct"), ([GOOD, plain], "no planted fault"),
                           ([GOOD, {k: v for k, v in BAD.items() if k != "because"}], "because must name"),
                           ([GOOD, dict(BAD, because="")], "because must name"),
                           ([GOOD, dict(BAD, because=[])], "because must name"),
                           ([GOOD, dict(BAD, because=[""])], "because must name"),
                           ([GOOD, dict(BAD, expect={"status": "pass"}, because=None)], "no planted fault"),
                           ([GOOD, dict(BAD, expect={})], "needs a status"), ([GOOD, GOOD, BAD], "own name"),
                           ([GOOD, dict(BAD, edit={"a.py": ["x", "x"]})], "edit must"), ([GOOD, dict(BAD, edit={"a.py": ["", "x"]})], "edit must"), ([GOOD, dict(BAD, skip=True)], "accepts only"),
                           ([], "runs must")):
            with self.subTest(said=said), self.assertRaisesRegex(ValueError, said):
                self.load(runs=runs)

    def test_a_case_names_only_what_the_gate_knows(self):
        for changes, said in (({"needs": ["cobol"]}, "unknown need cobol"), ({"needs": ["docker:a", "docker:b"]}, "one server"),
                              ({"covers": " "}, "covers"), ({"memory": "600"}, "memory"), ({"extra": 1}, "accepts only"),
                              ({"server": {"password": "x"}}, "server accepts"), ({"parts": 3}, "more parts than runs"), ({"parts": 0}, "parts")):
            with self.subTest(said=said), self.assertRaisesRegex(ValueError, said):
                self.load(**changes)
        with self.assertRaisesRegex(ValueError, "twice"):
            cases.load('{"covers": "a", "covers": "b"}', needs.known)

    def judge(self, run, reply, code=None):
        return cases.judge(run, cases.CODES[reply["status"]] if code is None else code, "noise\n" + json.dumps(reply) + "\n")

    def test_only_the_expected_reply_is_accepted(self):
        self.assertIsNone(self.judge(GOOD, PASS))
        self.assertIsNone(self.judge(BAD, FAIL))
        self.assertIn("status is", self.judge(GOOD, FAIL))
        self.assertIn("status is", self.judge(BAD, PASS))
        self.assertIn("exit 1", self.judge(GOOD, PASS, code=1))
        self.assertIn("without a JSON reply", cases.judge(GOOD, 0, "done\n"))
        self.assertIn("without a JSON reply", cases.judge(GOOD, 0, ""))
        self.assertIn("rows is 3", self.judge(dict(GOOD, expect={"status": "pass", "rows": 4}), PASS))
        self.assertIn("no checkpoint", self.judge(dict(GOOD, expect={"status": "pass", "checkpoint": {"reused": 1}}), PASS))
        self.assertIn("ok is true", self.judge(dict(GOOD, expect={"status": "pass", "ok": 1}), PASS | {"ok": True}))

    def test_a_sample_is_no_silent_replacement_for_a_proof(self):
        self.assertIn("coverage", self.judge(GOOD, PASS | {"coverage": "sampled"}))
        named = dict(GOOD, expect={"status": "pass", "coverage": "sampled"})
        self.assertIsNone(self.judge(named, PASS | {"coverage": "sampled"}))

    def test_a_fault_must_fail_for_the_stated_reason(self):
        self.assertIn("another reason", self.judge(dict(BAD, because="status"), FAIL))
        error = {"status": "error", "reports": {"A": {"status": "error", "reason": "worker stopped before replying"}}}
        stated = dict(BAD, expect={"status": "error"}, because="stopped before replying")
        self.assertIsNone(self.judge(stated, error))
        self.assertIn("another reason", self.judge(dict(stated, because="connection refused"), error))
        # How two callers met is a reason too: a fault may show in one way of meeting alone.
        met = {"status": "fail", "reports": {"A": {"status": "fail", "first": {"field": "take", "order": "run 3, for the first time"}}}}
        self.assertIsNone(self.judge(dict(BAD, because="for the first time"), met))
        # Every failing rule needs a stated reason, and every stated reason a failing rule.
        both = dict(FAIL, reports=FAIL["reports"] | {"B": {"status": "fail", "first": {"field": "stock"}}})
        self.assertIn("stock", self.judge(BAD, both))
        self.assertIsNone(self.judge(dict(BAD, because=["balance", "stock"]), both))
        self.assertIn("because of stock", self.judge(dict(BAD, because=["balance", "stock"]), FAIL))


class Inputs(Folder):
    def snapshot(self, root):
        return Snapshot(root, self.root / "tree")

    def test_the_snapshot_follows_every_change_and_leaves_ignored_files_out(self):
        root = self.project(**{"a.py": "1", "b/c.py": "2", ".gitignore": "secret\n", "secret": "x"})
        first = self.snapshot(root).files
        self.assertEqual(set(first), {"a.py", "b/c.py", ".gitignore"})
        copy = self.root / "tree/a.py"
        before = copy.stat().st_mtime_ns
        self.assertEqual(self.snapshot(root).files, first)
        self.assertEqual(copy.stat().st_mtime_ns, before)
        old = (root / "a.py").stat()
        (root / "a.py").write_text("3")
        os.utime(root / "a.py", ns=(old.st_atime_ns, old.st_mtime_ns))
        (root / "b/c.py").unlink()
        (root / "new.py").write_text("4")
        second = self.snapshot(root)
        self.assertEqual({k for k in first.keys() | second.files if first.get(k) != second.files.get(k)}, {"a.py", "b/c.py", "new.py"})
        self.assertEqual((copy.read_text(), (self.root / "tree/b/c.py").exists()), ("3", False))
        # Cargo compares times only, so changed bytes must carry a new one.
        self.assertGreater(copy.stat().st_mtime_ns, before)
        (root / "a.py").chmod(0o755)
        self.assertNotEqual(self.snapshot(root).files["a.py"], second.files["a.py"])

    def test_an_input_that_does_not_exist_is_refused(self):
        snapshot = self.snapshot(self.project(**{"app/a.py": "1", "apple.py": "2"}))
        self.assertEqual(snapshot.select(["app"]), ["app/a.py"])
        with self.assertRaisesRegex(ValueError, "missing.py does not exist"):
            snapshot.select(["missing.py"])

    def test_a_pass_is_reused_only_while_everything_is_the_same(self):
        passes = Passes(self.root / "passes.json")
        inputs = {"agent/project.py": "1", "node version": "v24", "docker:mongo:8": "sha256:1"}
        done = {"status": "pass", "seconds": 1}
        self.assertEqual(passes.find("a", inputs), (None, "no stored pass"))
        passes.keep("a", inputs, done)
        self.assertEqual(Passes(self.root / "passes.json").find("a", inputs), (done, None))
        for change, why in ((("agent/project.py", "2"), "agent/project.py changed"), (("node version", "v25"), "node version changed"),
                            (("docker:mongo:8", "sha256:2"), "docker:mongo:8 changed"), (("docker:mongo:8", None), "docker:mongo:8 changed"),
                            (("agent/new.py", "1"), "agent/new.py is new")):
            self.assertEqual(passes.find("a", inputs | dict([change])), (None, why))
        self.assertEqual(passes.find("a", {"agent/project.py": "2"}), (None, "agent/project.py changed, and 2 more"))
        passes.forget("a")
        self.assertEqual(Passes(self.root / "passes.json").find("a", inputs), (None, "no stored pass"))
        for damaged in ("", "[]", '{"a": 1}', '{"a": {"inputs": {}}}', json.dumps({"a": {"inputs": inputs, "result": {"status": "fail"}}})):
            (self.root / "passes.json").write_text(damaged)
            self.assertIsNone(Passes(self.root / "passes.json").find("a", inputs)[0], damaged)

    def test_an_undeclared_agent_file_reports_its_use(self):
        snapshot = self.snapshot(self.project(**{"agent/__init__.py": "", "agent/project.py": "from . import extra", "agent/extra.py": "",
                                                 "agent/hook.go.in": "package", "agent/test_x.py": ""}))
        folder, log = self.root / "part", self.root / "undeclared"
        place(snapshot, ["agent/__init__.py", "agent/project.py"], folder, log)
        done = subprocess.run([sys.executable, "-B", "-c", "try: import agent.project\nexcept ImportError: pass"], cwd=folder)
        self.assertEqual((done.returncode, log.read_text()), (0, "agent/extra.py\n"))
        self.assertNotEqual((folder / "agent/hook.go.in").read_text(), "package")
        self.assertFalse((folder / "agent/test_x.py").exists())

    def test_imports_are_followed_except_through_the_core(self):
        snapshot = self.snapshot(self.project(**{
            "agent/test_a.py": "from .databases import connect\nfrom . import challenge\nfrom agent.services import x\nimport json",
            "agent/databases.py": "def f():\n    from .db_wire import need", "agent/db_wire.py": "", "agent/challenge.py": "",
            "agent/services.py": "from .project import x", "agent/project.py": "from .hooks import x", "agent/hooks.py": "",
            "engine/test/check_a.py": "from check_b import x", "engine/test/check_b.py": "",
            "agent/plugin/checks.py": "from .. import databases\nfrom ..services import x\nfrom .fetch import x", "agent/plugin/fetch.py": ""}))
        self.assertEqual(imported(snapshot, "agent/plugin/checks.py"),
                         {"agent/databases.py", "agent/db_wire.py", "agent/services.py", "agent/plugin/fetch.py"})
        self.assertEqual(imported(snapshot, "agent/test_a.py"),
                         {"agent/databases.py", "agent/db_wire.py", "agent/challenge.py", "agent/services.py"})
        self.assertEqual(imported(snapshot, "engine/test/check_a.py"), {"engine/test/check_b.py"})


class Suites(Folder):
    def test_a_test_that_python_hides_is_refused(self):
        self.assertEqual(suites.classes("class A:\n  def test_a(self): pass\nclass B: pass\nclass C(A): pass\nclass D(C): pass", "x"),
                         ["A", "C", "D"])
        for source in ("class A:\n  def test_a(self): pass\nclass A: pass",
                       "class A:\n  def test_a(self): pass\n  def test_a(self): pass"):
            with self.assertRaisesRegex(ValueError, "twice"):
                suites.classes(source, "x")

    def test_every_real_part_has_its_own_name_and_no_test_runs_twice(self):
        snapshot = Snapshot(self.copy(), self.root / "tree")
        jobs = suites.every(snapshot)
        self.assertEqual(len({job.name for job in jobs}), len(jobs))
        files = {name for name in snapshot.files if "/test_" in name or name.startswith("engine/test/check")}
        self.assertEqual({name for job in jobs for name in job.files if name in files}, files)

    def copy(self):
        root = self.root / "project"
        shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns(".git", ".out", "target", ".proof-harness", "obj", ".tools"))
        subprocess.run(["git", "init", "-q", root], check=True)
        return root

    def test_cases_are_found_in_every_given_folder(self):
        case = json.dumps({"covers": "x", "runs": [GOOD, BAD]})
        snapshot = Snapshot(self.project(**{"cases/a/case.json": case, "cases/a/app/b.py": "", "cases/README.md": "", "mine/b/case.json": case,
                                            "mine/c/app.py": "", "minecraft/d/case.json": case}), self.root / "tree")
        self.assertEqual(cases.names(snapshot, "cases"), ["a"])
        self.assertEqual(cases.names(snapshot, "mine"), ["b", "c"])
        jobs = [job for name in cases.names(snapshot, "mine") for job in suites.case(snapshot, f"mine/{name}")]
        self.assertEqual([job.work(None) for job in jobs[1:]], [dict(status="error", reason="case.json is missing")])

    def test_a_part_depends_on_its_own_entry_and_on_no_other(self):
        self.enterContext(patch.multiple(suites, CORE=(), RUNNER=()))
        tests = "class A:\n  def test_a(self): pass"
        snapshot = Snapshot(self.project(**{"agent/test_a.py": tests, "agent/test_b.py": tests, "used.py": ""}), self.root / "tree")

        def inputs(**entry):
            with patch.object(suites, "UNIT", {"agent/test_a.py": entry} if entry else {}):
                return {job.name: job.inputs(snapshot) for job in suites.tests(snapshot)}
        before = inputs()
        for entry in dict(files=["used.py"]), dict(alone=True), dict(files=[], offline={"A": ["used.py"]}):
            after = inputs(**entry)
            self.assertNotEqual(after["test_a.A"], before["test_a.A"], entry)
            self.assertEqual(after["test_b.A"], before["test_b.A"])

    def test_a_declared_agent_file_brings_what_it_imports(self):
        self.enterContext(patch.multiple(suites, CORE=(), RUNNER=()))
        case = json.dumps({"covers": "x", "runs": [GOOD, BAD], "inputs": ["agent/d*.py", "app.py"]})
        snapshot = Snapshot(self.project(**{
            "cases/a/case.json": case, "agent/db.py": "from .wire import x", "agent/wire.py": "", "agent/other.py": "",
            "app.py": "import other"}), self.root / "tree")
        job, = suites.case(snapshot, "cases/a")
        self.assertEqual(job.files, ["agent/db.py", "agent/wire.py", "app.py", "cases/a/case.json"])

    def test_a_part_with_a_server_depends_on_no_other_servers_files(self):
        self.enterContext(patch.multiple(suites, CORE=(), RUNNER=()))
        self.enterContext(patch.object(suites, "UNIT", {"agent/test_a.py": dict(files=["agent/base"], servers={
            "PROOF_HARNESS_A": ("redis:8", "agent/db_a.py"), "PROOF_HARNESS_B": ("mongo:7", "agent/db_b.py", "agent/b.json")})}))
        snapshot = Snapshot(self.project(**{
            "agent/test_a.py": "class A:\n  def test_a(self): pass", "agent/base/all.py": "from ..wire import x", "agent/wire.py": "",
            "agent/db_a.py": "from .aes import x", "agent/aes.py": "", "agent/db_b.py": "", "agent/b.json": ""}), self.root / "tree")
        shared = ["agent/base/all.py", "agent/test_a.py", "agent/wire.py"]
        self.assertEqual({job.name: sorted(job.files) for job in suites.tests(snapshot)}, {
            "test_a a": sorted([*shared, "agent/db_a.py", "agent/aes.py"]), "test_a b": sorted([*shared, "agent/db_b.py", "agent/b.json"])})

    def test_a_fault_is_planted_for_one_run_and_built_into_the_application(self):
        self.write(self.root / "app/shop.py", "fee = 7")
        launcher = self.root / "launcher"
        # It proves the built application right only while the fee is 7.
        launcher.write_text("""#!/bin/sh
if grep -q "fee = 7" built; then echo '{"status":"pass","coverage":"exhaustive"}'; else
echo '{"status":"fail","reports":{"a":{"status":"fail","first":{"field":"'$FIELD'"}}}}'; exit 1; fi
""")
        launcher.chmod(0o755)

        def run(command, cwd, within, env=(), input=""):
            done = subprocess.run(command, cwd=cwd, env=os.environ | dict(env), input=input, capture_output=True, text=True)
            return done.returncode, done.stdout, done.stderr
        place = type("Place", (), dict(project=self.root, launcher=launcher, server="total", run=staticmethod(run)))
        wrong = dict(name="wrong", edit={"shop.py": ["7", "8"]}, command=["prove"], expect={"status": "fail"}, because="total")

        def judge(*runs, build=("cp", "shop.py", "built")):
            return cases.runs(dict(runs=runs, build=list(build), server={"variable": "FIELD"}), "app")(place)
        told = judge(GOOD, wrong, dict(GOOD, name="again"))
        self.assertEqual((told["status"], told["counts"], list(told["runs"])), ("pass", "3 runs, 1 planted", [GOOD["name"], "wrong", "again"]))
        self.assertIn("another reason", judge(GOOD, dict(wrong, because="tax"))["reason"])
        self.assertIn("holds 0 places", judge(dict(wrong, edit={"shop.py": ["9", "8"]}))["reason"])
        self.assertIn("not among the case's files", judge(dict(wrong, edit={"../../shop.py": ["7", "8"]}))["reason"])
        self.assertEqual(judge(GOOD, build=["false"]), dict(status="error", reason="correct: the application does not build", output=""))

    def test_a_case_in_parts_runs_every_run_once(self):
        self.enterContext(patch.multiple(suites, CORE=(), RUNNER=()))
        runs = [GOOD, BAD, dict(BAD, name="b"), dict(BAD, name="c"), dict(BAD, name="d")]
        snapshot = Snapshot(self.project(**{"cases/a/case.json": json.dumps({"covers": "a", "parts": 2, "runs": runs})}), self.root / "tree")
        parts, ran = suites.case(snapshot, "cases/a"), []
        self.assertEqual([part.name for part in parts], ["a 1/2", "a 2/2"])
        with patch.object(cases, "judge", lambda run, code, out: ran.append(run["name"])):
            for part in parts:
                place = type("Place", (), dict(project=self.root, launcher="", server=None, run=staticmethod(lambda *a, **k: (0, "", ""))))
                self.assertEqual(part.work(place)["status"], "pass")
        self.assertEqual(sorted(ran), sorted(run["name"] for run in runs))

    def test_every_plugin_has_to_pass_the_checks_with_the_hash_in_the_lock_file(self):
        self.enterContext(patch.multiple(suites, CORE=(), RUNNER=(), CHECKS=()))
        own = json.dumps({"needs": ["docker:acme/db:1"], "server": {"port": 9, "address": "db://{host}:{port}"}})
        snapshot = Snapshot(self.project(**{"plugins/a/check.json": '{"needs": ["docker:mongo:7", "node"]}', "plugins/a/a.py": "",
                                            "plugins/b/plugin.json": "{}", "plugins/c/check.json": own, "proof.lock": "{}", "other.py": ""}), self.root / "tree")
        job, broken = (suites.plugin(snapshot, name) for name in "ab")
        self.assertEqual((job.name, job.files), ("plugin a", ["plugins/a/a.py", "plugins/a/check.json", "proof.lock"]))
        self.assertEqual((job.needs, job.size["docker"]), (["docker:mongo:7", "node"], 500))
        self.assertEqual(broken.work(None)["status"], "error")
        self.assertEqual(suites.plugin(snapshot, "c").size["docker"], needs.HEAVY)

        def told(text):
            place = type("Place", (), dict(project=self.root, launcher="ph"))
            place.run = staticmethod(lambda command, cwd, within: self.assertEqual(command, ["ph", "plugin", "check"]) or (0, text, "why"))
            return job.work(place)
        self.assertEqual(told('{"status":"pass","plugins":[{"status":"pass","checks":{"step":["a","b"]},"cases":{"c":"2 runs"}}]}'),
                         dict(status="pass", counts="2 checks, 1 cases"))
        self.assertEqual(told('{"status":"fail","plugins":[{"status":"fail","reason":"it hangs"}]}')["reason"], "it hangs")
        self.assertEqual(told("")["status"], "error")

    def test_a_part_reports_failed_skipped_and_forgotten_tests(self):
        self.write(self.root / "sample.py", """import unittest
class A(unittest.TestCase):
    def test_1(self): pass
    def test_2(self): self.skipTest("requires Go")
    def test_3(self): self.fail()
    @unittest.expectedFailure
    def test_4(self): pass
class B(unittest.TestCase):
    def test_1(self): pass
""")
        def part(name, part, parts, *known):
            return subprocess.run([sys.executable, "-B", ROOT / "benchmark/unit.py", self.root, "sample", name, part, parts, *known],
                                  capture_output=True, text=True)
        reply = json.loads(part("A", "0", "1", "A", "B").stdout)
        self.assertEqual(reply["skipped"], {"sample.A.test_2": "requires Go"})
        self.assertEqual(reply["failed"], ["sample.A.test_3", "sample.A.test_4"])
        halves = [json.loads(part("A", str(i), "2", "A", "B").stdout) for i in range(2)]
        self.assertEqual(sorted(t for h in halves for t in [*h["ran"], *h["skipped"]]), [f"sample.A.test_{i}" for i in range(1, 5)])
        self.assertIn("no part of the gate runs sample: B", part("A", "0", "1", "A").stderr)
        self.assertIn("no test for this part", part("B", "1", "2", "A", "B").stderr)
        # A class from another test file runs as part of that file. One from a helper would run nowhere.
        self.write(self.root / "test_other.py", "import unittest\nclass C(unittest.TestCase):\n  def test_1(self): pass")
        self.write(self.root / "helper.py", "import unittest\nclass D(unittest.TestCase):\n  def test_1(self): pass")
        with (self.root / "sample.py").open("a") as file:
            file.write("from test_other import C\n")
        self.assertEqual(json.loads(part("B", "0", "1", "A", "B").stdout)["ran"], ["sample.B.test_1"])
        with (self.root / "sample.py").open("a") as file:
            file.write("from helper import D\n")
        self.assertIn("no part of the gate runs sample: D", part("B", "0", "1", "A", "B").stderr)

    def test_a_skipped_test_counts_only_if_another_part_ran_it(self):
        def reason(why, **other):
            results = {"mac": dict(status="pass", ran=["a"], skipped={"b": why}), "other": dict(status="pass", skipped={}, **other)}
            skipped(results)
            return results["mac"].get("reason")
        self.assertEqual(reason("requires root on Linux", ran=[]), "skipped: requires root on Linux")
        self.assertIsNone(reason("requires root on Linux", ran=["b"], system="linux"))
        # Linux has its own Node. That says nothing about the one that this machine lacks.
        self.assertEqual(reason("requires Node", ran=["b"], system="linux"), "skipped: requires Node")
        self.assertIsNone(reason("requires a server", ran=["b"]))
        # One server's part, run by itself, cannot tell whether the part of another server passes. It says so.
        for whole, expected in (True, ("missing", None)), (False, ("pass", "5 tests, needs PROOF_HARNESS_MSSQL")):
            alone = {"mysql": dict(status="pass", ran=["a"], skipped={"b": "needs PROOF_HARNESS_MSSQL"}, counts="5 tests")}
            skipped(alone, whole)
            self.assertEqual((alone["mysql"]["status"], None if whole else alone["mysql"]["counts"]), expected)
        both = {name: dict(status="pass", ran=ran, skipped=dict.fromkeys(lost, "this Ruby is new"), system="linux")
                for name, ran, lost in (("debian", [], "ab"), ("alpine", ["a"], ""))}
        skipped(both)
        self.assertEqual((both["debian"]["status"], both["alpine"]["status"]), ("missing", "pass"))
        both["alpine"]["ran"], both["debian"]["status"] = ["a", "b"], "pass"
        skipped(both)
        self.assertEqual(both["debian"]["status"], "pass")

    def test_a_container_may_skip_only_what_its_image_leaves_out(self):
        def verdict(reason, failed=()):
            reply = dict(ran=["m.A.test_1"], skipped={"m.A.test_2": reason}, failed=failed)
            return linux.verdict(0, "said\n" + json.dumps(reply), "")
        for reason in "requires Go", "requires .NET SDK", "requires a JDK", "only macOS protects these programs":
            self.assertEqual(verdict(reason)["status"], "pass", reason)
        for reason in "requires Node", "requires a C compiler", "requires root on Linux", "requires a newer Node":
            self.assertEqual((verdict(reason)["status"], verdict(reason)["reason"]), ("fail", f"skipped: {reason}"))
        self.assertEqual(verdict("requires Go", ["m.A.test_3"])["reason"], "test_3")
        self.assertEqual(linux.verdict(137, "", "Killed\n")["status"], "error")
        kept = {"m.A.test_2": "requires Go"}, ["m.A.test_1"], "linux"
        self.assertEqual(tuple(verdict("requires Go")[key] for key in ("skipped", "ran", "system")), kept)

    def test_a_built_engine_is_kept_only_for_the_same_sources_tools_and_settings(self):
        gate = Gate.__new__(Gate)
        gate.snapshot = SimpleNamespace(folder=self.root, files={"engine/a.rs": "1", "agent/a.py": "1"})
        gate.machine = SimpleNamespace(identity={"rust version": "1"})
        engine = self.root / "target/release/proof-harness"
        engine.parent.mkdir(parents=True)

        def same(*settings):
            with gate.compiled("release", *settings) as found:
                engine.touch()
            return found
        self.assertEqual([same(), same()], [False, True])
        gate.snapshot.files["agent/a.py"] = "2"
        self.assertTrue(same())
        gate.snapshot.files["engine/a.rs"] = "2"
        self.assertEqual([same(), same(), same("musl"), same("musl")], [False, True, False, True])
        gate.machine.identity["rust version"] = "2"
        self.assertEqual([same("musl"), same("musl")], [False, True])
        engine.unlink()
        self.assertFalse(same("musl"))
        gate.snapshot.files["Cargo.lock"] = "1"
        with self.assertRaises(ValueError), gate.compiled("release", "musl"):
            raise ValueError("it does not build")
        self.assertFalse(same("musl"))

    def test_what_parts_share_is_made_once_and_fails_for_all(self):
        gate = Gate.__new__(Gate)
        gate.shared, gate.sharing, made = {}, Lock(), []

        def make(number):
            made.append(number)
            time.sleep(0.05)
            return 1 // number
        for number in 1, 0:
            with ThreadPoolExecutor(4) as pool:
                found = [pool.submit(gate.once, number, lambda: make(number)) for _ in range(4)]
            self.assertEqual([type(f.exception()) for f in found], [type(None) if number else ZeroDivisionError] * 4)
        self.assertEqual(made, [1, 0])


class Schedule(unittest.TestCase):
    def test_a_machine_on_which_failures_mean_nothing_is_named(self):
        def unfit(room, load):
            with patch.object(needs, "room", lambda: room), patch.object(os, "cpu_count", lambda: 8), \
                    patch.object(os, "getloadavg", lambda: (load, 0, 0)):
                return schedule.unfit()
        self.assertIsNone(unfit(11, 120))
        self.assertIn("the disk is too full: 9 GB are free", unfit(9, 1))
        self.assertIn("the machine is too busy: 121 programs want 8 processors", unfit(11, 121))

    def test_limits_and_single_use_hold_while_parts_overlap(self):
        class Job:
            def __init__(self, cores, memory=1, holds=()):
                self.size, self.holds = dict(cores=cores, memory=memory), holds
        jobs = [Job(1), Job(1, 90), Job(1, 90), Job(99), Job(2, 1, ("cargo",)), Job(2, 1, ("cargo",)), Job(1)]
        lock, now, seen, done = Lock(), [], [], []

        def execute(job):
            with lock:
                now.append(job)
                seen.append(list(now))
            time.sleep(0.02)
            with lock:
                now.remove(job)
            return "ok"
        schedule.run(jobs, execute, dict(cores=4, memory=100), lambda job, result: done.append(job), self.fail)
        self.assertCountEqual(done, jobs)
        self.assertGreater(max(map(len, seen)), 1)
        for together in seen:
            self.assertLessEqual(sum(min(j.size["cores"], 4) for j in together), 4)
            self.assertLessEqual(sum(j.size["memory"] for j in together), 100)
            self.assertLessEqual(sum("cargo" in j.holds for j in together), 1)

    def test_this_machine_has_something_to_give(self):
        self.assertGreaterEqual(schedule.processors(), 1)
        self.assertGreaterEqual(schedule.memory(), 1024)


class Needs(unittest.TestCase):
    def test_a_tool_that_is_missing_or_broken_has_no_version(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        broken = folder / "go"
        broken.write_text("#!/bin/sh\nexit 1\n")
        broken.chmod(0o755)
        self.addCleanup(needs.environment.cache_clear)
        self.enterContext(patch.dict(os.environ, PATH=str(folder)))
        self.enterContext(patch.object(needs, "HOMEBREW", folder / "opt"))
        needs.environment.cache_clear()
        self.assertIsNone(needs.version("go"))
        self.assertIsNone(needs.version("node"))
        broken.write_text("#!/bin/sh\necho go1.99\n")
        self.assertEqual(needs.version("go"), "go1.99")

    def test_a_version_that_homebrew_keeps_off_the_path_is_found_only_when_needed(self):
        folder = Path(self.enterContext(TemporaryDirectory()))

        def tool(place, name, answer):
            (folder / place).mkdir(parents=True, exist_ok=True)
            (folder / place / name).write_text(f"#!/bin/sh\necho '{answer}'\n")
            (folder / place / name).chmod(0o755)
            return str(folder / place)
        path = tool("bin", "java", 'openjdk version "11.0.12"')
        self.assertEqual(needs.kegs(path, folder / "opt"), [])
        for major in (9, 21, 17):
            tool(f"opt/openjdk@{major}/bin", "java", f'openjdk version "{major}.0.1"')
        tool("opt/go@1.22/bin", "go", "go version go1.22.1 darwin/arm64")
        self.assertEqual(needs.kegs(path, folder / "opt"), [str(folder / "opt" / name / "bin") for name in ("go@1.22", "openjdk@21")])
        tool("bin", "java", 'java version "17"')
        tool("bin", "go", "go version go1.21.0 darwin/arm64")
        self.assertEqual(needs.kegs(path, folder / "opt"), [])

    def test_a_port_that_answers_nothing_is_not_a_server_that_is_ready(self):
        listener = self.enterContext(socket.create_server(("127.0.0.1", 0)))

        def hang_up():  # As the port of a container does before its server listens.
            with suppress(OSError):
                while True:
                    listener.accept()[0].close()
        Thread(target=hang_up, daemon=True).start()
        for scheme in "mongodb", "redis":
            ready = subprocess.run([sys.executable, "-B", "-c", needs.READY, "1"], cwd=ROOT, capture_output=True, text=True,
                                   input=f"{scheme}://127.0.0.1:{listener.getsockname()[1]}")
            self.assertEqual(ready.returncode, 1, scheme)

    def test_a_server_that_stops_while_it_starts_is_named_at_once_with_its_last_words(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        (folder / "docker").write_text("""#!/bin/sh
case "$1" in
run) echo "$PASS" > "$0.pass";;
port) echo 127.0.0.1:1;;
logs) sleep 0.5; echo starting; echo "$(cat "$0.pass"): No space left on device" >&2;;
esac
""")
        (folder / "docker").chmod(0o755)
        self.enterContext(patch.dict(os.environ, PATH=f"{folder}:{os.environ['PATH']}"))
        keeper, began = SimpleNamespace(hold=lambda *_: None, release=lambda *_: None), time.monotonic()
        own = {"port": 1, "address": "http://{host}:{port}", "env": {"PASS": "{password}"}}
        with self.assertRaisesRegex(ValueError, r"^acme/db:1 stopped while it was starting: \*\*\*: No space left on device$"):
            with needs.server("acme/db:1", own, 100, keeper, ROOT, 20):
                self.fail("it is not ready")
        self.assertLess(time.monotonic() - began, 10)

    def test_only_one_large_server_runs_on_the_machine(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(needs, "gettempdir", lambda: folder))
        held = subprocess.Popen([sys.executable, "-B", "-c", "import time\nfrom benchmark import needs\n"
                                 "with needs.alone(701): print(flush=True); time.sleep(0.5); print(time.time())"],
                                cwd=ROOT, stdout=subprocess.PIPE, text=True, env=os.environ | {"TMPDIR": folder})
        held.stdout.readline()
        with needs.alone(700):
            self.assertIsNone(held.poll())
        with needs.alone(701):
            self.assertGreater(time.time(), float(held.communicate()[0]))

    def test_only_an_image_that_the_gate_fetched_is_removed_and_only_when_space_is_scarce(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        (folder / "old").touch()
        (folder / "docker").write_text(f"""#!/bin/sh
case "$1 $2" in
"pull -q") touch "{folder}/$3";;
"image inspect") test -e "{folder}/$5" && echo sha256:1;;
"image rm") rm "{folder}/$3";;
esac
""")
        (folder / "docker").chmod(0o755)
        self.enterContext(patch.dict(os.environ, PATH=f"{folder}:/bin:/usr/bin"))
        machine = needs.Machine.__new__(needs.Machine)
        machine.fetched = set()
        for name in "old", "new":
            machine.fetch(name)
        for free, left in (needs.SCARCE + 1, {"old", "new"}), (needs.SCARCE - 1, {"old"}):
            with patch.object(needs, "room", lambda: free):
                for name in "old", "new":
                    machine.tidy(name)
            self.assertEqual({file.name for file in folder.iterdir()} - {"docker"}, left)

    def test_a_server_needs_a_way_to_be_reached(self):
        self.assertEqual(needs.settings("postgres:17-alpine")[0], 5432)
        self.assertEqual(needs.settings("mcr.microsoft.com/mssql/server:2022-latest")[0], 1433)
        self.assertEqual(needs.settings("mysql:8.4@sha256:0a1b")[0], 3306)
        self.assertEqual(needs.settings("acme/db:1", {"port": 9, "address": "http://{host}:{port}"})[:3], (9, {}, "http://{host}:{port}"))
        for image in ("acme/db:1", "acme/postgres", "localhost:5000/db"):
            with self.subTest(image), self.assertRaisesRegex(ValueError, "how to reach"):
                needs.settings(image)


class Speed(Folder):
    """A budget of 40 million instructions in 4 loops of 1 ms, on a machine whose interruptions follow the seed."""

    def judged(self, took, seed, busy=0.0, slower=1.0, work=40, warm=0.0, patience=2):
        chance, now = Random(seed), 0

        def on(loops):
            """The milliseconds that these loops take. A long sample is interrupted more often than a short one."""
            nonlocal now
            took = slower * (loops + sum(chance.random() for _ in range(round(loops * 10)) if chance.random() < busy))
            now += took / 1000
            return took

        def sample():
            counted = 0.5 if chance.random() < 0.01 else 1  # The system sometimes adds a part to the next sample.
            return on(took) / 1000, work * (counted + chance.random() / 20) * (1.5 if now < warm else 1)
        with patch.object(speed, "monotonic", lambda: now):
            return speed.judge(sample, lambda: on(1) / 1000, dict(work=40, time=4, loop=1), patience=patience)[0]

    def test_a_quarter_more_work_or_waiting_is_always_noticed(self):
        for seed in range(20):
            self.assertEqual(self.judged(4, seed), "pass")
            self.assertEqual(self.judged(4, seed, work=50), "fail")
            self.assertEqual(self.judged(4, seed, work=50, busy=0.5), "fail")
            self.assertEqual(self.judged(5, seed), "fail")
            self.assertEqual(self.judged(5, seed, slower=3), "fail")
            self.assertEqual(self.judged(5, seed, busy=0.03), "fail")
            self.assertNotEqual(self.judged(5, seed, busy=0.5), "pass")

    def test_a_slower_or_busier_machine_is_no_slowdown(self):
        for seed in range(20):
            self.assertEqual(self.judged(4, seed, slower=3), "pass")
            self.assertEqual(self.judged(4, seed, busy=0.03), "pass")
            self.assertEqual(self.judged(4, seed, slower=3, busy=0.03), "pass")
            self.assertNotEqual(self.judged(4, seed, busy=0.5), "fail")

    def test_a_runtime_that_first_has_to_compile_does_no_more_work(self):
        for seed in range(20):
            self.assertEqual(self.judged(4, seed, warm=1.5, patience=10), "pass")

    def test_a_hurry_gives_up_what_nobody_can_tell_and_never_what_is_too_much(self):
        with patch.object(speed, "PATIENCE", 20):
            self.assertEqual(self.judged(4, 0, warm=1.5, patience=0.5), "pass")
            self.assertEqual(self.judged(4, 0, work=50, patience=0.5), "fail")

    def test_a_figure_is_not_measured_when_the_loop_never_repeats(self):
        slower, budget = count(100), dict(work=40, time=8, loop=1)
        self.assertEqual(speed.judge(lambda: (1.0, 40), lambda: next(slower) ** 2, budget, patience=0.02)[0], "error")
        with patch.object(schedule, "crowded", lambda most: "99 programs want 8 processors"):
            self.assertEqual(speed.part("start")(None), dict(status="error", reason="not measured: 99 programs want 8 processors"))

    def test_a_busy_machine_records_no_budget(self):
        for taken, loops in ((8, 9, 9.5), (1, 1, 1)), ((8, 8, 8), (1, 1.2, 1.3)):
            with self.assertRaisesRegex(ValueError, "too busy to record"):
                speed.budget([(40, *session) for session in zip(taken, loops)])
        self.assertEqual(speed.budget([(41, 8.8, 1.0), (40, 8.0, 1.1), (90, 12.0, 2.0)]), dict(work=41, time=8, loop=1000))

    def test_a_count_that_came_too_late_is_no_budget(self):
        works = cycle([40, 40, 20, 60, 40])
        self.assertEqual(speed.measure(lambda: (8.0, next(works)), lambda: 1.0, seconds=0), (40, 8.0, 1.0))

    @unittest.skipUnless(sys.platform == "darwin", "counting instructions needs macOS")
    def test_real_programs_do_the_same_work_every_time_and_a_quarter_more_is_seen(self):
        def did(rounds):
            code = f"print('x', flush=True)\nfor i in range({rounds}): pass"
            with subprocess.Popen([sys.executable, "-S", "-c", code], stdout=subprocess.PIPE) as process:
                self.assertEqual(work.family(process.pid), [process.pid])
                return work.after(process)
        least = [min(did(rounds) for _ in range(10)) for rounds in (0, 1_000_000, 1_000_000, 1_250_000)]
        nothing, first, again, more = least
        self.assertLess(abs(first - again), 0.02 * first)
        self.assertGreater((more - nothing) / (first - nothing), 1.2)

    def test_a_budget_belongs_to_one_processor_and_one_python(self):
        path = self.root / "speed.json"
        figures = {"start: one row": dict(work=40, time=8)}
        with patch.object(speed, "machine", return_value="A"):
            speed.record(path, [dict(figures=figures), dict(status="error")])
            limits = json.loads(path.read_text())
            self.assertEqual(speed.recorded(limits, "start"), ({"one row": dict(work=40, time=8)}, None))
            self.assertIn("no speed limit is recorded for A", speed.recorded(limits, "reuse")[1])
            limits["A"]["python"] = "2.7"
            self.assertIn("recorded with Python 2.7", speed.recorded(limits, "start")[1])
        with patch.object(speed, "machine", return_value="B"):
            self.assertIn("no speed limit is recorded for B", speed.recorded(json.loads(path.read_text()), "start")[1])
            speed.record(path, [dict(figures=figures)])
        self.assertEqual(json.loads(path.read_text()).keys(), {"A", "B"})


class Report(unittest.TestCase):
    PAGE = """| Claim | How | State | Cases |
| --- | --- | --- | --- |
| Numbers, money | `in` | Ready | [a](../benchmark/cases/a/), [b](../benchmark/cases/b/) |
| Later | x | Planned | |
"""

    def check(self, page, results):
        return coverage.check(type("Snapshot", (), {"read": lambda self, name: page})(), results)["coverage"]

    def test_a_ready_row_names_a_case_that_exists(self):
        self.assertEqual(self.check(self.PAGE, {"a 1/2": {}, "a 2/2": {}, "b": {}})["status"], "pass")
        self.assertEqual(self.check(self.PAGE, {"a": {}, "b": {}})["status"], "pass")
        self.assertIn("names b", self.check(self.PAGE, {"a": {}})["reason"])
        self.assertIn("“Later” names no case", self.check(self.PAGE.replace("Planned", "Ready"), {"a": {}, "b": {}})["reason"])
        self.assertEqual(self.check("nothing", {})["status"], "fail")
        page = self.PAGE.replace("../benchmark/cases/b/", "../plugins/b/")
        self.assertEqual(self.check(page, {"a": {}, "plugin b": {}})["status"], "pass")
        self.assertIn("names plugin b, which does not exist", self.check(page, {"a": {}, "b": {}})["reason"])

    def test_a_failed_method_is_named_once(self):
        self.assertEqual(report.failures(["a.test_b.C.test_d (x='1.5 = y')", "a.test_b.C.test_d (x='2')", "a.test_b.C.test_e"]), "test_d, test_e")

    def test_only_a_complete_gate_passes(self):
        done, absent, wrong = (dict(status=s, seconds=0) for s in ("pass", "missing", "fail"))
        self.assertEqual(report.status({"a": done}, True, False), "pass")
        self.assertEqual(report.status({"a": done}, False, False), "partial")
        self.assertEqual(report.status({"a": done, "b": absent}, True, False), "error")
        self.assertEqual(report.status({"a": done, "b": absent}, True, True), "pass")
        self.assertEqual(report.status({"a": done, "b": absent, "c": wrong}, True, True), "fail")
        self.assertEqual(report.status({}, True, True), "error")


if __name__ == "__main__":
    unittest.main()
