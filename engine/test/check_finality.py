"""Public CLI regressions for resident reports, replay and worker lifetimes."""
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", HERE.parents[1] / "target/release/proof-harness"))
ECHO = HERE / "echo.py"
TRIAL = {"op": "run", "input": [10, 3]}
FINAL = {**TRIAL, "final": True}


class Finality(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.flow = self.folder / "sample.rf"
        self.flow.write_text("flow sample\nin a 0..20\nin b -5..5\nout sum=a+b\nout diff=a-b\ncase 10 3\n")

    def command(self, action="serve", *opts, mode="clean", script=ECHO, timeout=2000):
        return [BIN, action, self.flow, *opts, "--timeout-ms", str(timeout),
                "--", sys.executable, script, mode]

    def invoke(self, cmd, *messages, code=0):
        body = "".join(json.dumps(msg) + "\n" for msg in messages)
        p = subprocess.run(cmd, input=body, text=True, capture_output=True, timeout=8)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        return [json.loads(line) for line in p.stdout.splitlines()]

    def assert_error(self, reply):
        self.assertEqual(reply["status"], "error", reply)
        self.assertTrue(reply["reason"])
        self.assertFalse(reply.get("final", False))

    def test_trial_and_final_result_then_fresh_worker(self):
        for mode, status in (("clean", "pass"), ("wrong", "fail")):
            with self.subTest(mode=mode):
                a, b, c, d = self.invoke(self.command(mode=mode),
                                         TRIAL, {**TRIAL, "final": False}, FINAL, FINAL)
                for reply, final in zip((a, b, c, d), (False, False, True, True)):
                    self.assertIs(reply["final"], final)
                    self.assertEqual((reply["status"], reply["checks"]), (status, 2))
                    self.assertEqual(reply["failed"], int(mode == "wrong"))
                    self.assertEqual(reply["observations"], a["observations"])
                self.assertEqual((a["pid"], b["pid"]), (c["pid"], c["pid"]))
                self.assertNotEqual(c["pid"], d["pid"])

    def test_shutdown_error_never_returns_a_final_result(self):
        for mode in ("tail", "crash"):
            with self.subTest(mode=mode):
                cmd = self.command(mode=mode)
                first, retry = self.invoke(cmd, FINAL, FINAL)
                self.assert_error(first)
                self.assert_error(retry)
                self.assertIs(first["final"], False)
                self.assertIs(retry["final"], False)
                warm, final = self.invoke(cmd, TRIAL, FINAL)
                self.assertIs(warm["final"], False)
                self.assert_error(final)
                trial, shutdown = self.invoke(cmd, TRIAL, code=2)
                self.assertEqual(trial["status"], "pass")
                self.assertIs(trial["final"], False)
                self.assert_error(shutdown)

    @unittest.skipUnless(os.name == "posix", "pipe readiness")
    def test_superseded_preview_still_requires_clean_shutdown(self):
        product = self.folder / "product"
        script = self.folder / "worker.py"
        script.write_text(ECHO.read_text() + '\nif mode == "stall": time.sleep(30)\n')
        for change, mode, reason in (
            ("delete", "clean", None),
            ("replace", "clean", None),
            ("delete", "crash", "worker exited"),
            ("replace", "tail", "extra data"),
            ("delete", "stall", "timeout"),
        ):
            with self.subTest(change=change, mode=mode):
                product.write_text("original")
                cmd = self.command("serve", "--watch", product, script=script, mode=mode,
                                   timeout=1000 if mode == "stall" else 2000)
                with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      text=True) as p:
                    try:
                        print(json.dumps(TRIAL), file=p.stdin, flush=True)
                        self.assertTrue(select.select([p.stdout], [], [], 5)[0], "no preview")
                        trial = json.loads(p.stdout.readline())
                        self.assertEqual((trial["status"], trial["final"]), ("pass", False))
                        if change == "delete":
                            product.unlink()
                        else:
                            replacement = self.folder / "new"
                            replacement.write_text("replacement")
                            replacement.replace(product)
                        tail, _ = p.communicate(timeout=5)
                    finally:
                        if p.poll() is None:
                            p.kill()
                if reason is None:
                    self.assertEqual((p.returncode, tail), (0, ""))
                else:
                    self.assertEqual(p.returncode, 2, tail)
                    error = json.loads(tail)
                    self.assert_error(error)
                    self.assertIn(reason, error["reason"])

    def test_deadline_and_invalid_requests_leave_server_usable(self):
        timeout, inspect = self.invoke(self.command(mode="hang", timeout=500),
                                       FINAL, {"op": "inspect"})
        self.assert_error(timeout)
        self.assertIs(timeout["final"], False)
        self.assertIn("schema", inspect)
        invalid, ok = self.invoke(self.command(), {**TRIAL, "final": "true"}, FINAL)
        self.assert_error(invalid)
        self.assertEqual((ok["status"], ok["final"]), ("pass", True))

    def test_only_single_shot_evidence_is_replayable(self):
        record = self.folder / "record.json"
        for mode in ("tail", "crash"):
            error, = self.invoke(self.command("run", "--count", "1", "--save", record,
                                              mode=mode), code=2)
            self.assert_error(error)
            self.assertFalse(record.exists())
        for mode, code in (("clean", 0), ("wrong", 1)):
            with self.subTest(mode=mode):
                saved, = self.invoke(self.command("run", "--input", "[10,3]", "--save",
                                                   record, mode=mode), code=code)
                self.assertNotIn("final", saved)
                self.assertEqual(saved, json.loads(record.read_text()))
                replay = self.command("replay", record, mode=mode)
                result, = self.invoke(replay, code=code)
                self.assertEqual(result, {**saved, "pid": result["pid"]})
                trial, final = self.invoke(self.command(mode=mode), TRIAL, FINAL)
                for reply in (trial, final):
                    record.write_text(json.dumps(reply))
                    error, = self.invoke(replay, code=2)
                    self.assert_error(error)
                    self.assertIn("final", error["reason"])
                record.unlink()

    def test_self_edit_during_exchange_or_shutdown_invalidates_report(self):
        script = self.folder / "changing.py"
        change = (
            'if not os.path.exists(__file__ + ".once"):\n'
            '    open(__file__ + ".once", "w").close()\n'
            '    with open(__file__, "a") as f:\n'
            '        f.write("\\n# changed\\n")\n'
        )
        for at_eof in (False, True):
            with self.subTest(at_eof=at_eof):
                fixture = ECHO.read_text()
                if at_eof:
                    fixture += "\n" + change
                else:
                    point = "    data = cin.read(24 * count)\n"
                    self.assertEqual(fixture.count(point), 1)
                    block = "".join("    " + line for line in change.splitlines(True))
                    fixture = fixture.replace(point, point + block)
                script.write_text(fixture)
                bad, good = self.invoke(self.command(script=script),
                                        FINAL if at_eof else TRIAL, FINAL)
                self.assert_error(bad)
                self.assertIn("changed", bad["reason"])
                self.assertEqual((good["status"], good["final"]), ("pass", True))
                Path(str(script) + ".once").unlink()
                if at_eof:
                    preview, bad = self.invoke(self.command(script=script), TRIAL, FINAL)
                    self.assertEqual((preview["status"], preview["final"]), ("pass", False))
                    self.assert_error(bad)
                    self.assertIn("changed", bad["reason"])
                    Path(str(script) + ".once").unlink()
                evidence = self.folder / "changed.json"
                run = self.command("run", "--count", "1", "--save", evidence, script=script)
                rejected, = self.invoke(run, code=2)
                self.assert_error(rejected)
                self.assertIn("changed", rejected["reason"])
                self.assertFalse(evidence.exists())
                Path(str(script) + ".once").unlink()

    @unittest.skipUnless(os.name == "posix", "pipe readiness and Unix file stamps")
    def test_watch_refresh_and_missing_watch_retire_old_process(self):
        folder = self.folder / "files"
        folder.mkdir()
        watch = folder / "config"
        watch.write_text("one")
        cmd = self.command("serve", "--watch", watch)
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as p:
            def ask(message):
                print(json.dumps(message), file=p.stdin, flush=True)
                self.assertTrue(select.select([p.stdout], [], [], 5)[0], "no server reply")
                return json.loads(p.stdout.readline())

            try:
                a = ask(TRIAL)
                watch.write_text("two versions")
                b = ask(TRIAL)
                self.assertNotEqual(a["worker"], b["worker"])
                self.assertNotEqual(a["pid"], b["pid"])
                missing = folder.rename(self.folder / "offline")
                self.assert_error(ask(TRIAL))
                missing.rename(folder)
                c = ask(FINAL)
                self.assertEqual(b["worker"], c["worker"])
                self.assertNotEqual(b["pid"], c["pid"])
                self.assertIs(c["final"], True)
                p.stdin.close()
                self.assertEqual(p.wait(timeout=5), 0)
            finally:
                if p.poll() is None:
                    p.kill()

    @unittest.skipUnless(os.name == "posix", "Unix process groups")
    def test_watchdog_releases_inherited_pipes_and_cleans_own_group(self):
        import fcntl

        # Both processes inherit the lock. A survivor would keep it even if
        # it closed every standard stream. Removing the file also ends the fixture.
        script = self.folder / "family.py"
        for mode in ("exited", "hung", "inherited", "closed"):
            with self.subTest(mode=mode):
                lease = self.folder / mode
                lease.touch()
                script.write_text(f"""
import fcntl, os, sys, time
lease = open({str(lease)!r}, "r+")
fcntl.flock(lease, fcntl.LOCK_EX)
def linger():
    limit = time.monotonic() + 15
    while os.path.exists(lease.name) and time.monotonic() < limit:
        time.sleep(0.02)
    os._exit(0)
if os.fork() == 0:
    if sys.argv[1] == "closed":
        for fd in (0, 1, 2):
            os.close(fd)
    linger()
with open(lease.name + ".group", "w") as group:
    group.write(f"{{os.getpid()}} {{os.getpgrp()}}")
if sys.argv[1] == "exited":
    os._exit(0)
if sys.argv[1] == "hung":
    linger()
""" + ECHO.read_text())
                try:
                    start = time.monotonic()
                    if mode == "exited":
                        cmd = self.command("run", "--count", "1", script=script,
                                           mode=mode, timeout=300)
                        reply, = self.invoke(cmd, code=2)
                    else:
                        cmd = self.command(script=script, mode=mode,
                                           timeout=2000 if mode == "closed" else 300)
                        reply, = self.invoke(cmd, FINAL)
                    elapsed = time.monotonic() - start
                    if mode == "closed":
                        self.assertEqual((reply["status"], reply["final"]), ("pass", True))
                    else:
                        self.assert_error(reply)
                        self.assertLess(elapsed, 1.5, "timeout waited for a descendant")
                    pid, pgid = map(int, lease.with_suffix(".group").read_text().split())
                    self.assertEqual(pid, pgid)
                    self.assertNotEqual(pgid, os.getpgrp())
                    with lease.open("r+") as check:
                        limit = time.monotonic() + 1
                        while True:
                            try:
                                fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                break
                            except BlockingIOError:
                                if time.monotonic() >= limit:
                                    self.fail("worker descendant survived shutdown")
                                time.sleep(0.01)
                finally:
                    lease.unlink()


if __name__ == "__main__":
    unittest.main()
