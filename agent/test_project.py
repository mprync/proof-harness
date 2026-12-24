"""Run with python3 -m unittest agent.test_project after integrating the engine."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, current_thread
import unittest
from unittest.mock import patch
from weakref import WeakValueDictionary

from .manifest import load
from .project import Project, batch_reports, shape

ROOT = Path(__file__).resolve().parents[1]
RULE = """flow arithmetic
in x 0..9
in y 0..9
in spare 0..1
let subtotal = x + y
out sum = subtotal
out total = sum + 1
out other = spare
sweep 4 5 1
"""
WORKER = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent.caller import serve
mode = Path(sys.argv[2] + ".mode").read_text()
serve(lambda x, y, z: (x+y, x+y+1+(mode == 'wrong'), z), sys.stdin.buffer, sys.stdout.buffer)
if mode.startswith("replace "):
    target = Path(mode.split()[1])
    replacement = Path("replacement")
    replacement.write_bytes(target.read_bytes())
    replacement.replace(target)
sys.exit(9 if mode == 'bad exit' else 0)
"""


def flow(key):
    return dict(id=key, contract=f"{key}.rf", dependencies=[f"{key}.src"],
                watch=[f"{key}.mode", "worker.py"], count=32, seed=42,
                worker=[sys.executable, "worker.py", str(ROOT), key])


class ProjectTests(unittest.TestCase):
    def test_invalid_manifests(self):
        a = flow("A")
        grouped = dict(a, group="tiny")
        other = dict(grouped, id="B")
        for items in ([], [a, a], [dict(a, group="../x")], [dict(a, group=None)],
                      [grouped, dict(other, cwd="child")], [grouped, dict(other, worker=["other"])],
                      [grouped, dict(other, watch=[])], [dict(a, count=True)], [dict(a, seed=-1)],
                      [dict(a, protocol="bad")], [grouped, dict(other, protocol="jsonl")],
                      [dict(a, worker="echo")], [dict(a, extra=1)],
                      [dict(a, watch=["a", "./a"])]):
            with self.subTest(items=items), self.assertRaises(ValueError):
                load(json.dumps({"version": 1, "global": [], "flows": items}).encode())
        with self.assertRaisesRegex(ValueError, "duplicate key"):
            load(b'{"version":1,"version":1}')

    def test_sparse_selection_never_scans_flows(self):
        class IndexedOnly(dict):
            def __iter__(self):
                raise AssertionError("scanned the full project")
            items = values = __iter__

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "project.json"
            manifest.write_text(json.dumps({"version": 1, "global": [],
                                            "flows": [flow(str(i)) for i in range(100)]}))
            project = Project("unused", manifest)
            project.flows = IndexedOnly(project.flows)
            with patch.object(project, "check", side_effect=lambda ids, *_, prove=False: (list(ids), prove)):
                paths = ["90.src", "2.rf", "2.src"]
                self.assertEqual(project.dispatch(dict(op="recheck", paths=paths)), (["2", "90"], False))
                self.assertEqual(project.dispatch(dict(op="recheck", paths=paths, exhaustive=True)),
                                 (["2", "90"], True))
                self.assertEqual(project.dispatch(dict(op="prove", paths=paths)), (["2", "90"], True))
            if os.name == "posix" and manifest.stat().st_ino:
                with patch.object(Path, "open", side_effect=AssertionError("reread manifest")):
                    reply = project.dispatch({"op": "discover", "path": "90.mode"})
                    self.assertEqual([f["id"] for f in reply["flows"]], ["90"])

    def test_engine_finality_requires_matching_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "project.json"
            manifest.write_text(json.dumps({"version": 1, "global": [], "flows": [flow("A")]}))
            project = Project("unused", manifest)
            (manifest.parent / "A.rf").write_bytes(RULE.encode())
            digest = hashlib.sha256(RULE.encode()).hexdigest()
            project.contracts["A"] = digest, 0, shape(RULE)
            report = dict(contract=digest, status="pass", executed=32, checks=96, failed=0)
            with patch.object(project, "host"), patch("agent.project.ask", return_value=report):
                for requested in (True, False):
                    for value in ({}, {"final": not requested}, {"final": int(requested)}):
                        report.pop("final", None)
                        report.update(value)
                        with self.assertRaisesRegex(ValueError, "final"):
                            project.run("A", requested)

    def test_batch_protocol(self):
        digest = "a" * 64
        request = dict(seed=42, count=32, batch=512, input=None, offset=0)
        report = dict(flow="arithmetic", pid=7, worker=digest, contract=digest, request=request,
                      executed=32, checks=96, failed=0, first=None, status="pass", final=True,
                      inputs=digest, observations=digest)
        other = dict(report, contract="b" * 64)
        expected = [(flow("A"), digest, shape(RULE)), (flow("B"), other["contract"], shape(RULE))]

        def read(code=0, **overrides):
            envelope = dict(status="pass", final=True, reports=[report, other])
            envelope.update(overrides)
            return batch_reports(subprocess.CompletedProcess([], code, json.dumps(envelope).encode()),
                                 expected)

        self.assertEqual(read(), [report, other])
        for change in (dict(pid=8), dict(worker="f" * 64), dict(final=1), dict(executed=31),
                       dict(first={}), dict(checks=32), dict(failed=1), dict(status="fail"),
                       dict(request=dict(request, seed=43)), dict(request=dict(request, offset=False))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                read(reports=[report, dict(other, **change)])
        for args in (dict(code=1), dict(code=2), dict(status="fail"), dict(final=False),
                     dict(reports=[other, report]), dict(reports=[report]), dict(extra=True)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                read(**args)

    def test_summary_releases_passes_and_orders_interleaved_diagnostics(self):
        class Report(dict):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "project.json"
            items = [dict(flow(k), worker=["unused"], watch=[]) for k in "ABCDEFG"]
            for item in items:
                if item["id"] in "ADF":
                    item["group"] = "first"
                elif item["id"] in "CE":
                    item["group"] = "second"
            manifest.write_text(json.dumps({"version": 1, "global": [], "flows": items}))
            project = Project("unused", manifest)
            live = WeakValueDictionary()

            def outcome(key):
                if key in "BD":
                    return dict(status="fail", executed=3, checks=9, final=True)
                report = Report(status="pass", executed=2, checks=6, final=True)
                live[key] = report
                return report

            def batch(keys, final):
                if "C" in keys:
                    raise ValueError("group rejected")
                return {key: outcome(key) for key in keys}

            def run(key, final):
                self.assertFalse(live, "successful batch reports survived into the next flow")
                return outcome(key)

            with patch.object(project, "release_files", return_value={}), \
                    patch.object(project, "batch", batch), patch.object(project, "run", run):
                result = project.dispatch({"op": "check", "summary": True})
            self.assertEqual((result["status"], result["flows"]), ("error", 7))
            self.assertEqual((result["rows"], result["checks"]), (12, 36))
            self.assertEqual(list(result["reports"]), list("BCDE"))
            self.assertEqual([r["status"] for r in result["reports"].values()],
                             ["fail", "error", "fail", "error"])
            self.assertIsNone(project.failed_check)

    def test_final_batch_preparation_stays_one_group_ahead(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            items = []
            for i in range(2):
                for group in "ABCDE":
                    key = f"{group}{i}"
                    items.append(dict(flow(key), group=group, worker=[sys.executable],
                                      dependencies=[], watch=[]))
                    (root / f"{key}.rf").write_text(RULE.replace("arithmetic", key))
            manifest = root / "project.json"
            manifest.write_text(json.dumps({"version": 1, "global": [], "flows": items}))
            project = Project(sys.executable, manifest)
            owner = current_thread()
            following = {"A": "B", "B": "C", "D": "E"}
            running = {k: Event() for k in following.values()}
            ready = {k: Event() for k in following.values()}
            launches, submitted = [], []
            submit = ThreadPoolExecutor.submit
            prepare = project.prepare_batch

            def enqueue(pool, fn, keys, final):
                submitted.append(keys[0][0])
                return submit(pool, fn, keys, final)

            def prepare_group(keys, final):
                group = keys[0][0]
                if group in running:
                    self.assertIsNot(current_thread(), owner)
                    self.assertTrue(running[group].wait(2))
                payload = prepare(keys, final)
                if group in ready:
                    ready[group].set()
                if group == "C":
                    raise ValueError("bad shape")
                return payload

            def engine(argv, cwd, body, env):
                self.assertIs(current_thread(), owner)
                group = json.loads(body)[0]["source"].split()[1][0]
                launches.append(group)
                self.assertEqual(submitted, [following[k] for k in launches if k in following])
                if group in following:
                    running[following[group]].set()
                    self.assertTrue(ready[following[group]].wait(2))
                return group

            def reports(group, expected):
                keys = [item["id"] for item, _, _ in expected]
                self.assertEqual(keys, [group + "0", group + "1"])
                return [dict(status="fail" if key in ("A1", "E0") else "pass", executed=2, checks=6)
                        for key in keys]

            with patch("agent.project.PREFETCH_MIN", 2), patch.object(ThreadPoolExecutor, "submit", enqueue), \
                    patch.object(project, "prepare_batch", prepare_group), \
                    patch("agent.project._run_engine", engine), patch("agent.project.batch_reports", reports):
                result = project.dispatch({"op": "check", "summary": True})
            self.assertEqual(launches, list("ABDE"))
            self.assertEqual((result["status"], result["flows"], result["rows"], result["checks"]),
                             ("error", 10, 16, 48))
            self.assertEqual(list(result["reports"]), ["C0", "E0", "A1", "C1"])
            self.assertEqual(result["reports"]["C0"]["reason"], "bad shape")
            self.assertEqual(result["reports"]["A1"]["status"], "fail")
            self.assertIsNone(project.failed_check)

    def test_prefetch_requires_adjacent_large_groups_and_final_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "project.json"
            items = [dict(flow(str(i)), group=k, worker=["unused"], watch=[])
                     for i, k in enumerate("AAABBCCCDDD")]
            manifest.write_text(json.dumps({"version": 1, "global": [], "flows": items}))
            project = Project("unused", manifest)

            def batch(keys, final):
                return {key: {"status": "pass"} for key in keys}

            with patch.object(project, "release_files", return_value={}), patch.object(project, "batch", batch), \
                    patch("concurrent.futures.ThreadPoolExecutor", side_effect=AssertionError):
                self.assertEqual(project.dispatch({"op": "check"})["status"], "pass")
                with patch("agent.project.PREFETCH_MIN", 3):
                    self.assertEqual(project.check(list(project.flows)[:8], True, False)["status"], "partial")
                    self.assertEqual(project.dispatch({"op": "recheck", "paths": ["unknown"]})["status"], "preview")

    def test_grouped_session(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        (folder / "worker.py").write_text(WORKER)
        mode = folder / "A.mode"
        mode.write_text("good")
        a = flow("A")
        items = [dict(flow(k), worker=a["worker"], watch=a["watch"]) for k in "ABCD"]
        items[0].update(group="pair")
        items[2].update(group="pair", count=33, seed=99)
        items[3].update(group="solo")
        for k in "ABCD":
            (folder / f"{k}.src").touch()
            (folder / f"{k}.rf").write_text(RULE.replace("arithmetic", k))
        manifest = folder / "project.json"
        manifest.write_text(json.dumps({"version": 1, "global": [], "flows": items}))
        with subprocess.Popen([ROOT / "ph", "project", manifest],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            def ask(*paths, **opts):
                msg = dict(op="recheck", paths=paths) if paths else dict(op="check")
                print(json.dumps(dict(msg, **opts)), file=proc.stdin, flush=True)
                return json.loads(proc.stdout.readline())

            solo = ask("A.rf")["reports"]["A"]
            self.assertEqual(ask("A.rf")["reports"]["A"]["pid"], solo["pid"])
            pair = ask("C.src", "A.src")
            self.assertEqual(pair["status"], "partial")
            self.assertEqual(list(pair["reports"]), ["A", "C"])
            self.assertTrue(all(r["final"] is False for r in pair["reports"].values()))
            self.assertNotEqual(pair["reports"]["A"]["pid"], solo["pid"])
            full = ask()
            self.assertEqual(full["status"], "pass")
            self.assertEqual(list(full["reports"]), list("ABCD"))
            pids = [r["pid"] for r in full["reports"].values()]
            self.assertEqual(pids[0], pids[2])
            self.assertEqual(len(set(pids)), 3)
            self.assertNotIn("rows", full)
            self.assertEqual(ask(summary=1)["status"], "error")
            brief = ask("worker.py", summary=True)
            self.assertEqual((brief["status"], brief["reports"]), ("preview", {}))
            self.assertEqual((brief["flows"], brief["rows"], brief["checks"]), (4, 129, 387))

            c = folder / "C.rf"
            c.write_text(RULE.replace("sum + 1", "sum + 2"))
            failed = ask(summary=True)
            self.assertEqual((failed["status"], list(failed["reports"])), ("fail", ["C"]))
            self.assertEqual(failed["reports"]["C"]["first"]["field"], "total")
            for invalid in (RULE + "out extra = 1\n", RULE + "case 0 0 0\n" * 34):
                c.write_text(invalid)
                result = ask("A.rf", "C.rf", summary=True)
                self.assertEqual(result["status"], "error")
                self.assertEqual(set(result["reports"]), {"A", "C"})
                self.assertEqual(result["rows"], 0)
            c.write_text(RULE)
            mode.write_text("bad exit")
            self.assertEqual(ask("A.rf", "C.rf")["status"], "error")
            mode.write_text("replace C.src")
            self.assertIn("changed", ask()["reason"])
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=30), 0)

    def test_session(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        (folder / "worker.py").write_text(WORKER)
        (folder / "common.cfg").touch()
        for key in ("A", "B"):
            (folder / f"{key}.src").touch()
            (folder / f"{key}.rf").write_text(RULE)
            (folder / f"{key}.mode").write_text("good")
        manifest = folder / "project.json"
        manifest.write_text(json.dumps({"version": 1, "global": ["common.cfg"],
                                        "flows": [flow("A"), flow("B")]}))

        with subprocess.Popen([ROOT / "ph", "project", manifest], cwd=folder.parent,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            def ask(op, **args):
                print(json.dumps(dict(op=op, **args)), file=proc.stdin, flush=True)
                return json.loads(proc.stdout.readline())

            def edit(*names):
                return ask("recheck", paths=names)

            for selector in ({"id": "A"}, {"path": "./A.src"}):
                self.assertEqual([f["id"] for f in ask("discover", **selector)["flows"]], ["A"])
            self.assertIn("total", ask("discover", id="A")["flows"][0]["observations"])
            view = ask("get", id="A", observation="total")
            self.assertEqual([d["name"] for d in view["definitions"]], ["subtotal", "sum"])
            self.assertEqual([i["name"] for i in view["inputs"]], ["x", "y"])
            self.assertNotIn("pinned", json.dumps(view))
            self.assertEqual(ask("get", id="A", observation="subtotal")["status"], "error")
            self.assertEqual(ask("check", worker=["false"])["status"], "error")
            self.assertEqual(ask("get", id="../worker.py", observation="sum")["status"], "error")
            self.assertEqual(ask("replay", evidence="worker.py")["status"], "error")
            self.assertEqual(edit()["status"], "error")
            preview = edit("A.rf")["reports"]["A"]
            verified = ask("check")
            self.assertEqual(verified["status"], "pass")
            self.assertNotEqual(preview["pid"], verified["reports"]["A"]["pid"])

            first = edit("A.src")
            self.assertEqual((first["status"], list(first["reports"])), ("partial", ["A"]))
            a = folder / "A.rf"
            a.write_text(RULE.replace("sum + 1", "sum + 2"))
            failed = edit("A.rf")["reports"]["A"]
            self.assertEqual(failed["pid"], first["reports"]["A"]["pid"])
            self.assertEqual(failed["first"]["field"], "total")
            self.assertEqual(edit("B.src")["status"], "partial")
            self.assertEqual(ask("check")["status"], "fail")

            a.write_text("invalid")
            self.assertEqual(edit("A.rf")["status"], "error")
            a.write_text(RULE + "case 1 1 1\n" * 33)
            self.assertEqual(edit("A.rf")["status"], "error")
            a.write_text(RULE)
            before = edit("A.rf")["reports"]["A"]
            mode = folder / "A.mode"
            mode.write_text("wrong")
            after = edit("A.mode")["reports"]["A"]
            self.assertNotEqual(before["pid"], after["pid"])
            self.assertEqual(after["failed"], 32)
            for change in ("common.cfg", "unknown"):
                result = edit("B.src", change)
                self.assertTrue(result["fallback"])
                self.assertEqual(set(result["reports"]), {"A", "B"})
                self.assertEqual(result["status"], "fail")
            mode.write_text("bad exit")
            self.assertEqual(ask("check")["status"], "error")
            mode.write_text("good")
            self.assertEqual(ask("check")["status"], "pass")
            # B replaces a file after A has already finished, keeping identical bytes.
            for target in ("A.src", "A.mode", "A.rf", "common.cfg", "project.json"):
                (folder / "B.mode").write_text("replace " + target)
                result = ask("check")
                self.assertEqual(result["status"], "error", target)
                self.assertIn("changed", result["reason"])
            self.assertEqual(ask("discover")["status"], "error")
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=30), 0)

    def test_helpers_that_end_a_moment_after_their_worker_are_no_error(self):
        # A program with much memory, such as a browser, takes some milliseconds to end.
        helper = "x = bytearray(200 << 20); x[::4096] = b'1' * len(x[::4096]); print(flush=True); input()"
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "worker.py").write_text(WORKER.replace("sys.exit(", f"""import os, subprocess
helpers = [subprocess.Popen([sys.executable, "-c", {helper!r}], stdin=subprocess.PIPE, stdout=subprocess.PIPE) for _ in range(3)]
for helper in helpers: helper.stdout.read(1)
for helper in helpers: helper.kill()
os._exit("""))
            for name, text in (("A.src", ""), ("A.rf", RULE), ("A.mode", "good")):
                (folder / name).write_text(text)
            (folder / "project.json").write_text(json.dumps({"version": 1, "global": [], "flows": [flow("A")]}))
            done = subprocess.run([ROOT / "ph", "prove", folder / "project.json"], capture_output=True, text=True, timeout=60)
            self.assertEqual(json.loads(done.stdout)["status"], "pass", done.stdout)


if __name__ == "__main__":
    unittest.main()
