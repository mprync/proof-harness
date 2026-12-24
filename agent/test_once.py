"""Exercise the launcher boundary without building or running the engine."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import os
from runpy import run_path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

LAUNCHER = Path(__file__).resolve().parents[1] / "ph"


class CheckOnce(unittest.TestCase):
    def invoke(self, *args, build_exit=0, op="check"):
        engine = Path(self.enterContext(tempfile.TemporaryDirectory())) / "engine"
        engine.write_bytes(b"fixture")
        engine.with_name("clock").write_bytes(b"library")
        artifact = {"reason": "compiler-artifact", "target": {"name": "proof-harness"},
                    "executable": str(engine)}
        build = Mock(returncode=build_exit)
        build.communicate.return_value = (json.dumps(artifact).encode(), None)
        out = StringIO()
        with patch.object(sys, "argv", [str(LAUNCHER), op, *args]), \
                patch("agent.project._Child") as child, redirect_stdout(out), \
                patch.object(sys, "pycache_prefix", sys.pycache_prefix), \
                patch.object(sys, "dont_write_bytecode", sys.dont_write_bytecode), \
                self.assertRaises(SystemExit) as stop:
            child.return_value.__enter__.return_value = build
            run_path(str(LAUNCHER), run_name="__main__")
        body = json.loads(out.getvalue())
        self.assertIsInstance(body, dict)
        self.assertEqual(out.getvalue(), json.dumps(body, separators=(",", ":")) + "\n")
        return stop.exception.code, body

    @patch("agent.project.Project")
    def test_prove_never_accepts_a_sample_or_incomplete_coverage(self, project):
        project.return_value.checkpoints = set()
        project.return_value.flows = {"a": {}}
        ordinary = dict(status="pass", final=True, full=True, flows=1, rows=1, checks=1, reports={})
        proof = dict(ordinary, coverage="exhaustive", proof_sha256="a"*64)
        project.return_value.dispatch.return_value = proof
        self.assertEqual(self.invoke("project.json", op="prove"), (0, proof))
        project.return_value.dispatch.assert_called_once_with({"op": "prove", "summary": True})
        for result in (ordinary, dict(proof, proof_sha256=""), dict(proof, flows=0),
                       dict(proof, coverage="sample"), dict(proof, reports={"A": {}})):
            project.return_value.dispatch.return_value = result
            self.assertEqual(self.invoke("project.json", op="prove")[0], 2)

    @patch("agent.project.Project")
    def test_fresh_never_accepts_reuse_or_inconsistent_checkpoint_totals(self, project):
        project.return_value.checkpoints = {"a", "b"}
        project.return_value.flows = {"a": {}, "b": {}}
        ordinary = dict(status="pass", full=True, final=True, coverage="exhaustive", reports={},
                        proof_sha256="a"*64, flows=2, rows=6, checks=8)
        counts = dict(executed=1, reused=1, executed_rows=3, executed_checks=4,
                      reasons=dict(unchanged=1, changed=1))
        valid = dict(ordinary, fresh=False, checkpoint=counts)
        project.return_value.dispatch.return_value = valid
        self.assertEqual(self.invoke("project.json", op="prove"), (0, valid))
        self.assertEqual(self.invoke("project.json", "--fresh", op="prove")[0], 2)
        project.return_value.dispatch.assert_called_with({"op":"prove", "summary":True, "fresh":True})
        for bad in (ordinary, dict(valid, fresh=True), dict(valid, fresh=0),
                    *(dict(valid, checkpoint=dict(counts, **change)) for change in (
                        dict(executed=True), dict(reused=2), dict(executed_rows=0),
                        dict(executed_checks=2), dict(executed_rows=6, executed_checks=8),
                        dict(reasons={"changed":2}), dict(reasons={"unchanged":1}),
                        dict(reasons={"unchanged":True, "changed":1})))):
            with self.subTest(bad=bad):
                project.return_value.dispatch.return_value = bad
                self.assertEqual(self.invoke("project.json", op="prove")[0], 2)

    @patch("agent.project.Project")
    def test_forwards_a_single_final_summary(self, project):
        for status, code in (("pass", 0), ("fail", 1), ("error", 2)):
            with self.subTest(status=status):
                project.reset_mock()
                reply = dict(status=status, full=True, final=True, coverage="sampled", checks=10)
                project.return_value.dispatch.return_value = reply
                self.assertEqual(self.invoke("path with spaces/manifest.json"), (code, reply))
                copy, source = project.call_args.args
                self.assertEqual(source, Path("path with spaces/manifest.json"))
                self.assertFalse(Path(copy).exists())
                project.return_value.dispatch.assert_called_once_with({"op": "check", "summary": True})

    @patch("agent.project.Project")
    def test_incomplete_or_malformed_results_are_errors(self, project):
        for reply in ({"status": "pass"}, {"status": "pass", "full": True, "final": 1},
                      {"status": "pass", "full": True, "final": True},
                      {"status": "pass", "full": True, "final": True, "coverage": "exhaustive"},
                      {"status": "fail", "full": False, "final": True},
                      {"status": "preview", "full": True, "final": True}, None):
            with self.subTest(reply=reply):
                project.return_value.dispatch.return_value = reply
                code, result = self.invoke("manifest.json")
                self.assertEqual((code, result["status"]), (2, "error"))

    @patch("agent.project.Project")
    def test_shutdown_precedes_output_and_closes_every_host(self, project):
        for status in ("pass", "fail"):
            good, bad = Mock(returncode=0, folder=None), Mock(returncode=9, folder=None)
            good.communicate.return_value = bad.communicate.return_value = ("", None)
            project.return_value.hosts = {"good": good, "bad": bad}
            project.return_value.dispatch.return_value = dict(status=status, full=True, final=True, coverage="sampled")
            code, reply = self.invoke("manifest.json")
            self.assertEqual((code, reply["status"]), (2, "error"))
            self.assertIn("engine exit 9", reply["reason"])
            good.communicate.assert_called_once()
            bad.communicate.assert_called_once()

    @patch("agent.project.Project")
    def test_dispatch_error_still_closes_the_host(self, project):
        host = Mock(returncode=0, folder=None)
        host.communicate.return_value = ("", None)
        project.return_value.hosts = {"A": host}
        project.return_value.dispatch.side_effect = ValueError("changed during check")
        code, reply = self.invoke("manifest.json")
        self.assertEqual((code, reply), (2, {"status": "error", "reason": "changed during check"}))
        host.communicate.assert_called_once()

    @unittest.skipUnless(os.name == "posix", "the stand-in for Cargo is a script")
    def test_launchers_started_together_never_lose_the_engine(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cargo = folder / "cargo"  # Like Cargo, it holds its own lock only until it exits, and links by replacing.
        cargo.write_text(f"""#!{sys.executable}
import fcntl, json, pathlib, time
lock, engine = open({str(folder / "lock")!r}, "w"), pathlib.Path({str(folder / "proof-harness")!r})
fcntl.flock(lock, fcntl.LOCK_EX)
engine.unlink(missing_ok=True)
time.sleep(0.1)
engine.write_bytes(b"engine")
engine.with_name("clock").write_bytes(b"clock")
print(json.dumps(dict(reason="compiler-artifact", target=dict(name="proof-harness"), executable=str(engine))))
""")
        cargo.chmod(0o755)
        script = f"""from runpy import run_path
import sys
sys.path.insert(0, {str(LAUNCHER.parent)!r})
with run_path({str(LAUNCHER)!r})["session_engine"]() as engine:
    print(open(engine).read())
"""
        env = dict(os.environ, PATH=f"{folder}{os.pathsep}{os.environ['PATH']}")
        runs = [subprocess.Popen([sys.executable, "-B", "-c", script], env=env, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(4)]
        for run in runs:
            out, errors = run.communicate()
            self.assertEqual((run.returncode, out), (0, "engine\n"), errors)

    def test_bad_arguments_manifest_and_build_never_signal_mismatch(self):
        for args, build_exit in (([], 0), (["a", "b"], 0), ([__file__], 0), (["project.json"], 1)):
            with self.subTest(args=args, build_exit=build_exit):
                code, reply = self.invoke(*args, build_exit=build_exit)
                self.assertEqual((code, reply["status"]), (2, "error"))
                self.assertTrue(reply["reason"])
