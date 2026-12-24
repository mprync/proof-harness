"""Unix CLI cancellation with real worker groups and inherited descriptors."""
import json
import os
from pathlib import Path
import runpy
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve()
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", HERE.parents[2] / "target/release/proof-harness"))
FLOW = "flow sample\nin a 0..20\nin b -5..5\nout sum=a+b\nout diff=a-b\n"


def worker(phase, path):
    import fcntl

    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    lease = open(path, "r+")
    fcntl.flock(lease, fcntl.LOCK_EX)

    def linger():
        # Let the test recover even if the engine under test leaks this group.
        end = time.monotonic() + 12
        while path.exists() and time.monotonic() < end:
            time.sleep(0.01)
        os._exit(0)

    if os.fork() == 0:
        if phase in ("wait", "restart"):
            os.close(1)
        linger()

    def ready():
        print(os.getpid(), os.getpgrp(), file=sys.stderr, flush=True)

    if phase == "read":
        sys.stdin.buffer.read(24)
    if phase in ("read", "write", "exited", "startup"):
        ready()
        if phase == "exited":
            os._exit(0)
        linger()
    if phase in ("idle", "restart"):
        ready()
    sys.argv = [str(HERE.with_name("echo.py"))]
    runpy.run_path(sys.argv[0], run_name="__main__")
    if phase == "restart":
        os._exit(0)
    if phase == "wait":
        os.close(1)
    ready()
    linger()


@unittest.skipUnless(os.name == "posix", "Unix cancellation and process groups")
class Cancel(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.flow = self.folder / "sample.rf"
        self.flow.write_text(FLOW)

    def line(self, pipe):
        self.assertTrue(select.select([pipe], [], [], 4)[0], "worker did not reach test phase")
        line = pipe.readline()
        self.assertTrue(line, "unexpected EOF")
        return line

    def released(self, path):
        import fcntl

        # Parent and descendant share the lock. Zombies have closed their descriptors.
        with path.open("r+") as check:
            end = time.monotonic() + 1
            while True:
                try:
                    fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    if time.monotonic() >= end:
                        self.fail("worker or descendant survived cancellation")
                    time.sleep(0.01)

    def exercise(self, phase, sig, delay=None):
        path = self.folder / f"{phase}-{sig}-{delay}"
        path.touch()
        serving = phase in ("idle", "restart", "startup", "empty")
        command = [BIN, "serve" if serving else "run", self.flow, "--timeout-ms", "60000"]
        if not serving:
            n = "65536" if phase == "write" else "1"
            command += ["--count", n, "--batch", n, "--save", self.folder / "record"]
        command += ["--", sys.executable, HERE, "--worker", phase, path]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as p:
            try:
                if serving:
                    p.stdin.write(b'{"op":"inspect"}\n')
                    p.stdin.flush()
                    self.assertIn("schema", json.loads(self.line(p.stdout)))
                    if phase == "restart":
                        p.stdin.write(b'{"op":"run","count":1,"final":true}\n')
                        p.stdin.flush()
                        leader, group = map(int, self.line(p.stderr).split())
                        first = json.loads(self.line(p.stdout))
                        self.assertEqual((first["status"], first["final"]), ("pass", True))
                        self.assertEqual((leader, group), (first["pid"], first["pid"]))
                    if phase != "empty":
                        p.stdin.write(b'{"op":"run","count":1}\n')
                        p.stdin.flush()
                if delay is not None:
                    time.sleep(delay)
                elif phase != "empty":
                    pid, group = map(int, self.line(p.stderr).split())
                    self.assertEqual(pid, group)
                    self.assertNotEqual(group, p.pid)
                    if phase in ("idle", "restart"):
                        trial = json.loads(self.line(p.stdout))
                        self.assertEqual(trial["pid"], pid)
                        self.assertEqual((trial["status"], trial["final"]), ("pass", False))
                    elif phase in ("wait", "exited"):
                        time.sleep(0.05)

                # Keep stdin open throughout. Closing it would also wake an idle server.
                p.send_signal(sig)
                self.assertEqual(p.wait(timeout=3), 128 + sig)
                self.released(path)
                stdout, _ = p.communicate(timeout=1)
                self.assertEqual(stdout, b"")
                self.assertFalse((self.folder / "record").exists())
            finally:
                path.unlink(missing_ok=True)
                if p.poll() is None:
                    p.kill()

    def test_idle_resident_with_and_without_worker(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            for phase in ("empty", "idle"):
                with self.subTest(sig=sig, phase=phase):
                    self.exercise(phase, sig)

    def test_cancel_replacement_worker_without_disturbing_another_cli(self):
        command = [BIN, "serve", self.flow, "--", sys.executable, HERE.with_name("echo.py")]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as other:
            def trial():
                other.stdin.write(b'{"op":"run","count":1}\n')
                other.stdin.flush()
                reply = json.loads(self.line(other.stdout))
                self.assertEqual((reply["status"], reply["final"]), ("pass", False))
                return reply["pid"]

            try:
                pid = trial()
                self.exercise("restart", signal.SIGTERM)
                self.assertEqual(trial(), pid)
                out, err = other.communicate(timeout=4)
                self.assertEqual((other.returncode, out, err), (0, b"", b""))
            finally:
                if other.poll() is None:
                    other.kill()

    def test_inherited_ignored_sigchld_allows_cleanup_and_clean_exit(self):
        def invoke(*worker):
            return subprocess.run(
                [sys.executable, HERE, "--ignore-sigchld", "run", self.flow, "--count", "1",
                 "--timeout-ms", "1500", "--", sys.executable, *worker],
                capture_output=True, start_new_session=True, timeout=5,
            )

        with self.subTest(worker="exited"):
            # The leader exits while its descendant holds stdout and the lease.
            path = self.folder / "ignored"
            path.touch()
            try:
                p = invoke(HERE, "--worker", "exited", path)
                self.assertEqual(p.returncode, 2, (p.stdout, p.stderr))
                leader, group = map(int, p.stderr.split())
                self.assertEqual(leader, group)
                error = json.loads(p.stdout)
                self.assertEqual(error["status"], "error")
                self.assertTrue(error["reason"].startswith("worker read or deadline:"), error)
                self.released(path)
            finally:
                path.unlink(missing_ok=True)

        with self.subTest(worker="clean"):
            p = invoke(HERE.with_name("echo.py"))
            self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
            self.assertEqual(json.loads(p.stdout)["status"], "pass")

    def test_blocked_pipe_io_and_exited_group_leader(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            for phase in ("read", "write", "exited"):
                with self.subTest(sig=sig, phase=phase):
                    self.exercise(phase, sig)

    def test_shutdown_waiting_for_stdout_or_exit(self):
        for phase in ("eof", "wait"):
            for sig in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(sig=sig, phase=phase):
                    self.exercise(phase, sig)

    def test_cancel_around_first_launch(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            for delay in (0, 0.001, 0.005, None):
                with self.subTest(sig=sig, delay=delay):
                    self.exercise("startup", sig, delay)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        worker(sys.argv[2], Path(sys.argv[3]))
    elif sys.argv[1:2] == ["--ignore-sigchld"]:
        # Change only the process that becomes the native CLI, leaving unittest alone.
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        os.execv(BIN, [str(BIN), *sys.argv[2:]])
    else:
        unittest.main()
