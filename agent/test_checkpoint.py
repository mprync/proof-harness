"""Check which applications actually run, including across process and source changes."""
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from .project import Project, clock_library, close
from .test_project import ROOT, RULE, WORKER, flow

ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()
# A pipe tells the test who ran. A file that grows would keep the pass from being stored.
LOGGED = """import os, sys
os.write(os.open("calls", os.O_WRONLY), sys.argv[2].encode())
""" + WORKER


class Checkpoints(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.manifest = self.root / "project.json"
        self.listen()
        self.raw = {"version":1, "global":["lock"], "shared":{"checkpoint":True},
                    "flows":[flow("A"), flow("B")]}
        (self.root/"lock").write_text("one")
        (self.root/"worker.py").write_text(LOGGED)
        for key in "AB":
            (self.root/f"{key}.rf").write_text(RULE)
            (self.root/f"{key}.mode").write_text("good")
            (self.root/f"{key}.src").write_text("one")
        self.save()

    def save(self):
        self.manifest.write_text(json.dumps(self.raw))

    def project(self):
        p = Project(ENGINE, self.manifest)
        self.addCleanup(lambda: [close(host) for host in p.hosts.values()])
        return p

    def listen(self):
        os.mkfifo(self.root/"calls")
        self.log = os.open(self.root/"calls", os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, self.log)

    def calls(self):
        with suppress(BlockingIOError):
            return list(os.read(self.log, 1000).decode())
        return []

    def prove(self, ran, reused, *, project=None, status="pass", **args):
        if sys.platform == "linux":
            time.sleep(.03)  # A pass is not stored if a file changed in the same tick of the clock as the proof read it.
        answer = (project or self.project()).dispatch(dict(op="prove", **args))
        self.assertEqual(answer["status"], status, answer)
        self.assertEqual(answer["final"], True)
        counts = answer["checkpoint"]
        self.assertEqual((counts["executed"], counts["reused"]), (ran, reused))
        self.assertEqual((counts["executed_rows"], counts["executed_checks"]), (ran*200, ran*600))
        self.assertEqual(sum(counts["reasons"].values()), ran+reused)
        self.assertEqual(answer["fresh"], reused == 0)
        self.assertEqual(answer["rows"], 200*(ran+reused))
        self.assertEqual(answer["checks"], 600*(ran+reused))
        return answer

    def test_restart_mixed_hits_and_force_preserve_receipt_without_pretending_to_run(self):
        first = self.prove(2, 0)
        self.assertEqual(self.calls(), ["A","B"])
        again = self.prove(0, 2)
        self.assertEqual(self.calls(), [])
        self.assertEqual(first["proof_sha256"], again["proof_sha256"])
        self.assertEqual(again["checkpoint"]["reasons"], {"unchanged":2})
        for key, report in again["reports"].items():
            self.assertTrue(report["reused"])
            self.assertNotIn("pid", report)
            for name in ("inputs","observations","worker","contract"):
                self.assertEqual(report[name], first["reports"][key][name])
        (self.root/"A.src").write_text("two")
        mixed = self.prove(1, 1, summary=True)
        self.assertEqual(mixed["reports"], {})
        self.assertEqual(self.calls(), ["A"])
        self.assertNotEqual(first["proof_sha256"], mixed["proof_sha256"])
        forced = self.prove(2, 0, fresh=True)
        self.assertEqual(self.calls(), ["A","B"])
        self.assertEqual(mixed["proof_sha256"], forced["proof_sha256"])
        self.prove(0, 2)

    @unittest.skipUnless(os.name == "posix", "requires stable ctime and inode")
    def test_large_compiler_inputs_are_hashed_once_per_stable_identity(self):
        from . import tracking

        tool = self.root.resolve() / "compiler"
        tool.write_bytes(b"1" * (1 << 20))
        self.raw["flows"][0]["build"] = [sys.executable, "-c", "pass", tool.name]
        self.save()
        project = self.project()
        read = tracking.digest
        inputs = []

        def record(path):
            if Path(path) == tool:
                inputs.append(path)
            return read(path)

        with patch.object(tracking, "digest", side_effect=record):
            self.prove(2, 0, project=project)
            self.prove(0, 1, project=project, status="partial", paths=["A.rf"])
            if tool.stat().st_ctime_ns % 1_000_000:
                self.assertEqual(len(inputs), 1)
            before = tool.stat()
            tool.write_bytes(b"2" * before.st_size)
            os.utime(tool, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.prove(1, 1, project=project)
            self.assertGreaterEqual(len(inputs), 2)
            previous = len(inputs)
            self.prove(2, 0, project=project, fresh=True)
            self.assertGreater(len(inputs), previous)
            previous = len(inputs)
            self.prove(0, 2)
            self.assertGreater(len(inputs), previous)

    def test_same_size_timestamp_changes_to_every_input_and_global_fallback(self):
        p = self.project()
        self.prove(2, 0, project=p)
        self.calls()
        for name, old, new, wanted in [("A.rf", "arithmetic", "arithmetic".upper(), ["A"]),
                                       ("B.src", "one", "two", ["B"]),
                                       ("A.mode", "good", "okay", ["A"]),
                                       ("worker.py", "sys.exit(9", "sys.exit(8", ["A","B"]),
                                       ("lock", "one", "two", ["A","B"])]:
            path = self.root/name
            stat = path.stat()
            source = path.read_text()
            self.assertIn(old, source)
            path.write_text(source.replace(old,new))
            os.utime(path, ns=(stat.st_atime_ns,stat.st_mtime_ns))
            with self.subTest(name=name):
                self.prove(len(wanted), 2-len(wanted), project=p)
                self.assertEqual(self.calls(), wanted)
                self.prove(0, 2, project=p)
        result = self.prove(2, 0, paths=["not-declared"])
        self.assertTrue(result["fallback"])

    def test_coarse_file_times_read_content_and_wide_timestamps_remain_distinct(self):
        from types import SimpleNamespace
        from .project import stamp

        name = self.root/"A.src"
        info = SimpleNamespace(st_mode=name.stat().st_mode, st_ino=2, st_dev=1, st_size=3,
                               st_mtime_ns=1000000000, st_ctime_ns=1000000000)
        with patch("agent.project.os.lstat", return_value=info):
            before = stamp(name)
            name.write_text("two")
            self.assertNotEqual(stamp(name), before)
            info.st_ctime_ns = 2**64 + 1
            large = stamp(name)
            info.st_ctime_ns = 1
            self.assertNotEqual(stamp(name), large)

    def test_partial_selection_and_replay_do_not_promote_a_cached_sibling(self):
        p = self.project()
        part = self.prove(1, 0, project=p, paths=["B.rf"], status="partial")
        again = self.prove(0, 1, project=p, paths=["B.rf"], status="partial")
        self.assertFalse(again["full"])
        self.assertEqual(part["proof_sha256"], again["proof_sha256"])
        whole = self.prove(1, 1, project=p)
        self.assertNotEqual(whole["proof_sha256"], part["proof_sha256"])
        self.assertEqual(self.calls(), ["B","A"])
        edited = self.root/"A.mode"
        edited.write_text("wrong")
        for _ in range(2):
            failure = self.prove(1, 1, project=p, status="fail", summary=True)
            self.assertEqual(list(failure["reports"]), ["A"])
            self.assertNotIn("proof_sha256", failure)
        self.assertEqual(self.calls(), ["A","A"])
        self.assertEqual(p.dispatch(dict(op="replay", id="A"))["field"], "total")
        edited.write_text("good")
        self.prove(1, 1, project=p)

    def test_only_completed_exhaustive_results_can_be_stored(self):
        p = self.project()
        for request in (dict(op="check"),dict(op="recheck",paths=["A.rf"],exhaustive=True)):
            answer = p.dispatch(request)
            self.assertNotIn("checkpoint", answer)
        self.assertFalse((self.root/".proof-harness").exists())
        (self.root/"B.mode").write_text("wrong")
        self.prove(2, 0, project=p, status="fail")
        (self.root/"B.mode").write_text("good")
        self.prove(1, 1, project=p)
        for value in [1, None, "true", 0, []]:
            with self.assertRaises(ValueError):
                p.dispatch(dict(op="prove",fresh=value))
        with self.assertRaises(ValueError):
            p.dispatch(dict(op="check",fresh=True))

    def test_unstable_and_failed_forced_runs_cannot_leave_green_entries(self):
        self.prove(2, 0)
        p = self.project()
        run = p.run
        def change(key, final):
            report = run(key, final)
            if key == "B":
                (self.root/"A.src").write_text("one")
            return report
        with patch.object(p, "run", change), self.assertRaisesRegex(ValueError,"changed"):
            p.dispatch(dict(op="prove",fresh=True))
        self.prove(2, 0)
        with patch.object(p, "run", side_effect=ValueError("stopped")):
            error = p.dispatch(dict(op="prove",fresh=True))
            self.assertEqual(error["status"],"error")
            self.assertNotIn("proof_sha256", error)
        self.prove(2, 0)

    def test_reused_flow_is_guarded_while_another_runs(self):
        self.prove(2, 0)
        (self.root/"B.mode").write_text("replace A.rf")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.project().dispatch(dict(op="prove"))

    def test_effective_plan_and_environment_changes(self):
        self.prove(2, 0)
        self.raw["flows"][1]["worker"].insert(1,"-B")
        self.save()
        self.prove(1, 1)
        with patch.dict(os.environ, PROOF_HARNESS_FIXTURE="other"):
            self.prove(2, 0)
            self.prove(0, 2)
        self.prove(2, 0)
        self.raw["shared"].clear()
        self.raw["flows"][1]["checkpoint"] = True
        self.save()
        self.prove(1, 1)
        self.prove(1, 1)
        self.raw["flows"][0]["checkpoint"] = 1
        self.save()
        with self.assertRaises(ValueError):
            self.project()

    def test_grouped_misses_keep_original_receipt_order(self):
        a, b = self.raw["flows"]
        for entry in (a,b):
            entry.update(worker=a["worker"], watch=a["watch"], group="both")
        self.save()
        self.prove(2, 0)
        self.assertEqual(self.calls(), ["A"])
        (self.root/"B.src").write_text("two")
        mixed = self.prove(1, 1)
        self.assertEqual(self.calls(), ["A"])
        self.assertTrue(mixed["reports"]["A"]["reused"])
        self.assertEqual(mixed["proof_sha256"], self.prove(2, 0, fresh=True)["proof_sha256"])

    def test_copied_checkpoint_cannot_cover_a_different_checkout(self):
        self.prove(2, 0)
        self.calls()
        new = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        shutil.copytree(self.root,new,ignore=shutil.ignore_patterns("calls"),dirs_exist_ok=True)
        self.root, self.manifest = new, new/"project.json"
        self.listen()
        self.prove(2, 0)
        self.assertEqual(self.calls(), ["A","B"])

    def test_damaged_or_swapped_pass_is_a_miss(self):
        self.prove(2, 0)
        db, = (self.root/".proof-harness").glob("*.sqlite3")
        self.assertLess(db.stat().st_size, 32768)
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE passes SET record=(SELECT record FROM passes WHERE id='B') WHERE id='A'")
        conn.close()
        self.prove(1, 1)
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE passes SET record=zeroblob(length(record))")
        conn.close()
        self.prove(2, 0)
        self.prove(0, 2)

    def test_cli_checkpoint_survives_process_restarts_and_explicit_refresh(self):
        def invoke(*options):
            proc = subprocess.run([ROOT/"ph","prove",self.manifest,*options],
                                  capture_output=True,timeout=10)
            self.assertEqual(proc.returncode,0,proc.stderr+proc.stdout)
            return json.loads(proc.stdout)
        self.assertTrue(invoke()["fresh"])
        self.assertFalse(invoke()["fresh"])
        self.assertTrue(invoke("--fresh")["fresh"])
        self.assertEqual(self.calls(),["A","B","A","B"])

    def test_compiler_and_all_shared_inputs_and_products_are_verified_before_skipping_build(self):
        build = self.root/"build.py"
        build.write_text("""from pathlib import Path
with Path('builds').open('a') as log:
    print('compiled', file=log)
Path('generated.py').write_bytes(Path('worker.py').read_bytes())
""")
        for f in self.raw["flows"]:
            f["build"] = [sys.executable, "build.py"]
            f["worker"][1] = "generated.py"
            f["watch"] = [f["watch"][0], "generated.py"]
            f["dependencies"].append("worker.py")
        self.save()
        def builds():
            return len((self.root/"builds").read_text().splitlines())
        self.prove(2, 0)
        self.prove(0, 2)
        self.assertEqual(builds(), 1)
        (self.root/"B.src").write_text("two")
        self.prove(1, 0, paths=["A.rf"], status="partial")
        self.assertEqual(builds(), 2)
        self.prove(1, 1)
        self.prove(0, 2)
        self.assertEqual(builds(), 3)
        build.write_text(build.read_text() + "# rebuild\n")
        self.prove(2, 0)
        self.assertEqual(builds(), 4)
        (self.root/"generated.py").unlink()
        self.prove(2, 0)
        self.assertEqual(builds(), 5)
        (self.root/"generated.py").write_text("broken")
        self.prove(2, 0)
        self.assertEqual(builds(), 6)
        self.prove(2, 0, fresh=True)
        self.assertEqual(builds(), 7)
        build.write_text("raise SystemExit(1)")
        with self.assertRaisesRegex(ValueError,"build failed"):
            self.project().dispatch(dict(op="prove"))
        self.assertEqual(builds(), 7)

    def test_a_concurrent_refresh_never_runs_two_workers_for_an_unchanged_flow(self):
        from threading import Event
        from concurrent.futures import ThreadPoolExecutor
        first, other = self.project(), self.project()
        entered = Event()
        started = Event()
        launch = first.run
        def run(key, final):
            entered.set()
            self.assertTrue(started.wait(3))
            return launch(key, final)
        def read():
            started.set()
            return self.prove(0,2,project=other)
        with patch.object(first,"run",run), ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(self.prove, 2, 0, project=first)
            self.assertTrue(entered.wait(3))
            b = pool.submit(read)
            self.assertEqual(a.result()["proof_sha256"], b.result()["proof_sha256"])
        self.assertEqual(self.calls(), ["A","B"])

    def test_corrupt_database_falls_back_to_execution_without_trusting_any_bytes(self):
        self.prove(2, 0)
        db, = (self.root/".proof-harness").glob("*.sqlite3")
        db.write_bytes(b"damaged checkpoint")
        self.prove(2, 0)
        self.prove(0, 2)

    def test_previews_and_samples_with_real_mismatches_invalidate_previous_pass(self):
        p = self.project()
        self.prove(2, 0, project=p)
        for request in (dict(op="check"),dict(op="recheck",paths=["A.mode"],exhaustive=True)):
            (self.root/"A.mode").write_text("wrong")
            self.assertEqual(p.dispatch(request)["status"], "fail")
            (self.root/"A.mode").write_text("good")
            self.prove(1, 1, project=p)

    def test_engine_bytes_and_file_arguments_participate_in_identity(self):
        copy = self.root/"local-engine"
        shutil.copyfile(ENGINE, copy)
        (self.root/"data").mkdir()  # Python lists the folder of its own files.
        library = Path(clock_library(ENGINE))
        shutil.copyfile(library, self.root/library.name)
        copy.chmod(0o700)
        for f in self.raw["flows"]:
            f["worker"].append(f"data/{f['id']}")
        self.save()
        def attempt(run):
            p = self.project()
            p.engine = str(copy)
            with patch("agent.project._run_engine") as unused:
                result = self.prove(run, 2-run, project=p)
            unused.assert_not_called()
            return result
        attempt(2)
        attempt(0)
        (self.root/"data/A").write_text("one")
        attempt(1)
        (self.root/"data/A").write_text("two")
        attempt(1)
        (self.root/"data/A").unlink()
        attempt(1)
        # An earlier session still runs the old file, so give the name to a new one.
        broken = self.root/"broken-engine"
        broken.write_bytes(b"broken")
        broken.chmod(0o700)
        broken.replace(copy)
        p = self.project()
        p.engine = str(copy)
        self.assertEqual(p.dispatch(dict(op="prove"))["status"], "error")

    def test_aliased_database_cannot_replace_a_manifest_or_shared_file(self):
        self.prove(2, 0)
        db, = (self.root/".proof-harness").glob("*.sqlite3")
        db.unlink()
        db.symlink_to(self.root/"lock")
        with self.assertRaisesRegex(ValueError,"symlink"):
            self.project().dispatch(dict(op="prove"))
        self.assertEqual((self.root/"lock").read_text(),"one")

    def test_resident_summary_is_private_and_reopens_after_external_invalidations(self):
        p = self.project()
        first = self.prove(2,0,project=p,summary=True)
        receipt = first["proof_sha256"]
        first.update(status="tampered",proof_sha256="wrong",checks=0)
        with patch.object(p, "read_rule", wraps=p.read_rule) as reads:
            hit = self.prove(0,2,project=p,summary=True)
            self.assertEqual(hit["proof_sha256"], receipt)
            if os.name=="posix" and self.manifest.stat().st_ctime_ns % 1_000_000:
                reads.assert_not_called()
        hit["checkpoint"]["reasons"]["unchanged"] = 0
        self.prove(0,2,project=p,summary=True)
        other = self.project()
        with patch.object(other, "run", side_effect=ValueError("forced failure")):
            self.assertEqual(other.dispatch(dict(op="prove",fresh=True))["status"],"error")
        self.prove(2,0,project=p,summary=True)
        self.assertEqual(self.calls(), ["A","B","A","B"])
        self.prove(2,0,project=p,summary=True,fresh=True)

    @unittest.skipUnless(os.name == "posix", "session reuse requires POSIX file identities")
    def test_resident_build_rechecks_tool_selection_outputs_and_tree_membership(self):
        from .checkpoint import Checkpoint

        (self.root / "src").mkdir()
        compiler = self.root / "build.py"
        compiler.write_text("import shutil\nshutil.copyfile('worker.py', 'generated.py')\n")
        for f in self.raw["flows"]:
            f["build"] = [sys.executable, "build.py", "optional-file"]
            f["worker"][1] = "generated.py"
            f["watch"][1] = "generated.py"
            f["dependencies"].append("worker.py")
            f["trees"] = ["src"]
        self.save()
        p = self.project()
        original = self.prove(2, 0, project=p, summary=True)["proof_sha256"]
        with patch.object(Checkpoint, "lookup", side_effect=AssertionError("repeated per-flow lookup")):
            self.assertEqual(self.prove(0, 2, project=p, summary=True)["proof_sha256"], original)
        (self.root / "optional-file").touch()
        self.prove(2, 0, project=p, summary=True)
        compiler.write_text(compiler.read_text() + "# compiler edit\n")
        self.prove(2, 0, project=p, summary=True)
        (self.root / "generated.py").unlink()
        self.prove(2, 0, project=p, summary=True)
        (self.root / "src/new.txt").touch()
        self.assertNotEqual(self.prove(2, 0, project=p, summary=True)["proof_sha256"], original)
        self.prove(0, 2, project=p, summary=True)
        self.prove(2, 0, project=p, summary=True, fresh=True)

    def test_resident_summary_revalidates_every_source_and_rule_after_same_time_writes(self):
        p = self.project()
        self.prove(2,0,project=p,summary=True)
        for name, old, new, expected in [
            ("A.rf", "arithmetic", "Arithmetic",1), ("B.src", "one","two",1),
            ("lock","one","two",2), ("A.mode","good","okay",1),
            ("worker.py","sys.exit(9","sys.exit(8",2)]:
            f = self.root/name
            stamp = f.stat()
            f.write_text(f.read_text().replace(old,new))
            os.utime(f,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
            with self.subTest(name=name):
                self.prove(expected,2-expected,project=p,summary=True)
                self.prove(0,2,project=p,summary=True)
        with patch.dict(os.environ, PROOF_HARNESS_FIXTURE="changed"):
            self.prove(2,0,project=p,summary=True)
        (self.root/"B.src").unlink()
        with self.assertRaises(FileNotFoundError):
            p.dispatch(dict(op="prove",summary=True))

    def test_scoped_after_full_never_returns_a_resident_whole_project_receipt(self):
        p = self.project()
        first = self.prove(2,0,project=p,summary=True)
        partial = self.prove(0,1,status="partial",paths=["A.src"],project=p,summary=True)
        self.assertNotEqual(first["proof_sha256"],partial["proof_sha256"])
        self.prove(0,2,project=p,summary=True)
        self.prove(2,0,project=p,summary=True,paths=["unknown"])
        self.prove(0,2,project=p,summary=True)
        full = self.prove(0,2,project=p)
        self.assertEqual(list(full["reports"]),["A","B"])

    def test_finished_proofs_release_request_data_and_keep_only_failed_replay_scope(self):
        p = self.project()
        self.prove(2, 0, project=p, summary=True)
        self.assertIsNone(p.proof)
        self.prove(0, 2, project=p, summary=True)
        self.assertIsNone(p.proof)
        (self.root/"A.mode").write_text("wrong")
        self.prove(1, 0, project=p, status="fail", paths=["A.src"], summary=True)
        self.assertEqual(p.proof, {"A":None})
        (self.root/"B.src").unlink()
        self.assertEqual(p.dispatch(dict(op="replay", id="A"))["status"], "fail")
        (self.root/"A.mode").write_text("good")
        self.prove(1, 0, project=p, status="partial", paths=["A.src"], summary=True)
        self.assertIsNone(p.proof)

    def test_forced_refresh_releases_the_superseded_full_plan_before_reading_inputs(self):
        p = self.project()
        self.prove(2, 0, project=p, summary=True)
        read = p.read_rule
        def observe(key):
            self.assertFalse(p.rule_plans)
            return read(key)
        with patch.object(p, "read_rule", side_effect=observe):
            self.prove(2, 0, project=p, fresh=True, summary=True)

    def test_partial_proofs_cannot_hide_incompatible_group_widths(self):
        a,b = self.raw["flows"]
        for entry in (a,b):
            entry.update(group="pair",watch=a["watch"],worker=a["worker"])
        self.save()
        wider = RULE.replace("in spare 0..1","in spare 0..1\nin extra 1..1")
        (self.root/"B.rf").write_text(wider.replace("sweep 4 5 1","sweep 4 5 1 1"))
        # A width-flexible application can succeed on either rule separately.
        (self.root/"worker.py").write_text("""import json, sys
for line in sys.stdin:
    print(json.dumps([[x+y,x+y+1,z] for x,y,z,*_ in json.loads(line)]),flush=True)
""")
        for f in (a,b):
            f["protocol"]="json-batch"
        self.save()
        p = self.project()
        for which in "AB":
            self.prove(1,0,status="partial",paths=[which+".rf"],project=p)
        result = p.dispatch(dict(op="prove",summary=True))
        self.assertEqual(result["status"],"error")
        self.assertNotIn("proof_sha256",result)

    @unittest.skipUnless(os.name == "posix", "local POSIX change times")
    def test_in_place_edit_reuses_only_stable_rule_plans_and_restart_rehashes(self):
        p = self.project()
        self.prove(2,0,project=p,summary=True)
        (self.root/"A.rf").write_text(RULE.replace("sum + 1", "sum + 2"))
        with patch.object(p,"read_rule",wraps=p.read_rule) as reads:
            self.prove(1,1,project=p,summary=True,status="fail")
            self.assertEqual([args.args[0] for args in reads.call_args_list],["A"])
        (self.root/"A.rf").write_text(RULE)
        self.prove(1,1,project=p,summary=True)
        (self.root/"B.src").write_text("new source")
        with patch.object(p,"read_rule",side_effect=AssertionError("unchanged rule was planned again")):
            self.prove(1,1,project=p,summary=True)
        other = self.project()
        with patch.object(other,"read_rule",wraps=other.read_rule) as reads:
            self.prove(0,2,project=other,summary=True)
            self.assertEqual(reads.call_count,2)
            self.prove(2,0,project=other,summary=True,fresh=True)
            self.assertEqual(reads.call_count,4)

    def test_failed_preview_never_authorises_a_renewed_checkpoint(self):
        p = self.project()
        self.prove(2,0,project=p,summary=True)
        (self.root/"A.rf").write_text(RULE.replace("sum + 1","sum + 2"))
        self.assertEqual(p.dispatch(dict(op="recheck",paths=["A.rf"],exhaustive=True))["status"],"fail")
        self.prove(1,1,project=p,status="fail",summary=True)
        (self.root/"A.rf").write_text(RULE)
        self.prove(1,1,project=p,summary=True)

    def test_bulk_restart_matches_live_checks_and_rejects_invalid_inventory(self):
        from . import project
        self.prove(2,0,summary=True)
        p = self.project()
        with patch("agent.checkpoint.BULK",2), patch.object(p,"read_rule",side_effect=AssertionError):
            self.prove(0,2,project=p,summary=True)
        real = project._run_engine
        for change in ("count","order","digest","width"):
            def damaged(argv,*args,**kwargs):
                proc = real(argv,*args,**kwargs)
                if "inventory" in argv:
                    data = json.loads(proc.stdout)
                    rows = data["contracts"]
                    if change=="count":
                        rows.pop()
                    if change=="order":
                        rows.reverse()
                    if change=="digest":
                        rows[0]["contract"]="bad"
                    if change=="width":
                        rows[0]["outputs"]=True
                    proc.stdout = json.dumps(data).encode()
                return proc
            with self.subTest(change=change),patch("agent.checkpoint.BULK",2), \
                    patch("agent.project._run_engine",damaged),self.assertRaises(ValueError):
                self.project().dispatch(dict(op="prove",summary=True))
        self.prove(0,2)
        (self.root/"A.rf").write_text(RULE.replace("sum + 1","sum + 2"))
        with patch("agent.checkpoint.BULK",2):
            self.prove(1,1,summary=True,status="fail")

    def test_preflight_error_does_not_erase_unaffected_proofs(self):
        self.prove(2, 0)
        bad = self.root/"B.rf"
        bad.write_text(RULE.replace("0..9","0..99999999"))
        with self.assertRaisesRegex(ValueError,"exceeds"):
            self.project().dispatch(dict(op="prove"))
        self.prove(0,1,status="partial",paths=["A.src"])
        bad.write_text(RULE.replace("sum + 1","sum + 2"))
        self.prove(1,1,status="fail")

    def test_real_python_and_node_port_reuse_only_unchanged_implementation(self):
        stock = self.root / "stock"
        shutil.copytree(ROOT / "examples/stock", stock, ignore=shutil.ignore_patterns(".proof-harness", "__pycache__"))
        self.manifest = stock / "port.json"
        js = stock / "js/inventory.mjs"
        source = js.read_text()
        initial = self.project().dispatch(dict(op="prove"))
        self.assertEqual((initial["rows"],initial["checks"]),(62418,749016))
        self.assertEqual(initial["checkpoint"]["executed"],2)
        python, node = initial["reports"].values()
        for name in ("contract","inputs","observations"):
            self.assertEqual(python[name], node[name])
        self.assertNotEqual(python["worker"], node["worker"])
        again = self.project().dispatch(dict(op="prove",summary=True))
        self.assertEqual(again["proof_sha256"],initial["proof_sha256"])
        self.assertEqual(again["checkpoint"]["executed"],0)
        js.write_text(source.replace("this.shipped += units","this.shipped += units + 1"))
        changed = self.project()
        result = changed.dispatch(dict(op="prove"))
        self.assertTrue(result["reports"]["STOCK-01.py"]["reused"])
        self.assertEqual(result["reports"]["STOCK-01.js"]["first"]["field"],"shipped")
        self.assertEqual(changed.dispatch(dict(op="replay",id="STOCK-01.js"))["field"],"shipped")
        js.write_text(source)
        fixed = self.project().dispatch(dict(op="prove"))
        self.assertEqual(fixed["proof_sha256"],initial["proof_sha256"])
        self.assertEqual(fixed["checkpoint"]["executed"],1)
        self.assertEqual(self.project().dispatch(dict(op="prove",fresh=True))["checkpoint"]["executed"],2)

    def test_messages_sent_to_a_file_that_grows_do_not_run_a_proof_again(self):
        stock = self.root / "stock"
        shutil.copytree(ROOT / "examples/stock", stock, ignore=shutil.ignore_patterns(".proof-harness", "__pycache__"))
        self.manifest = stock / "port.json"
        screen = os.dup(2)
        self.addCleanup(os.close, screen)
        with open(self.root/"messages", "a") as messages:
            os.dup2(messages.fileno(), 2)
            self.addCleanup(os.dup2, screen, 2)
            for executed in 2, 0:
                self.assertEqual(self.project().dispatch(dict(op="prove"))["checkpoint"]["executed"], executed)
                print("another line", file=messages, flush=True)


if __name__ == "__main__":
    unittest.main()
