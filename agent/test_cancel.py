"""Cancel only the Python launcher. The release engine must already be built."""
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()
RULE = "flow sample\nin a 0..20\nin b -5..5\nout sum=a+b\nout diff=a-b\n"
CARGO = """#!/usr/bin/env python3
import json, os, sys
if os.environ.get("HOLD_CARGO"):
    os.execv(sys.executable, [sys.executable, os.environ["FIXTURE"], os.environ["HOLD_CARGO"]])
print(json.dumps(dict(reason="compiler-artifact", target=dict(name="proof-harness"),
                      executable=os.environ["ENGINE"])))
"""


BACKGROUND = """import os, sys, time
from pathlib import Path
status, marker = sys.argv[1:]
if os.fork() == 0:
    if status != "pipe":
        with open(os.devnull, "r+b") as null:
            for fd in (0, 1, 2):
                os.dup2(null.fileno(), fd)
    time.sleep(0.45)
    Path(marker).touch()
    os._exit(0)
if status == "pipe":
    sys.stdout.buffer.write(b"x" * 262144)
    sys.stdout.flush()
    os._exit(7)
if status == "timeout":
    time.sleep(5)
os._exit(int(status))
"""


def fixture(phase):
    import fcntl

    root = Path(os.environ["FIXTURE_DIR"])
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    lease = (root / f"lease-{phase}").open("w")
    fcntl.flock(lease, fcntl.LOCK_EX)

    def hold():
        # Prevent a broken launcher from leaving test processes behind.
        limit = time.monotonic() + 10
        while (root / "live").exists() and time.monotonic() < limit:
            if (root / "cancelled").exists():
                (root / "late-product").touch()
            time.sleep(0.01)
        os._exit(0)

    child = os.fork()
    if phase == "orphan":
        if child:
            os._exit(0)  # A linker still holds the Cargo output pipe.
    elif not child:
        hold()
    if phase in ("idle", "shutdown"):
        sys.argv = [str(ROOT / "engine/test/echo.py")]
        runpy.run_path(sys.argv[0], run_name="__main__")
    print(phase, file=sys.stderr, flush=True)
    hold()


@unittest.skipUnless(os.name == "posix", "Unix process groups")
class Cancellation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.engine = shutil.copy(ENGINE, self.root / "native")
        (self.root / "clock").write_bytes(b"library")
        cargo = self.root / "cargo"
        cargo.write_text(CARGO)
        cargo.chmod(0o755)
        self.manifest = self.root / "manifest.json"

    def flow(self, name, phase):
        contract = f"{name}.rf"
        (self.root / contract).write_text(RULE.replace("sample", name))
        flow = dict(id=name, contract=contract, dependencies=[], watch=[], count=1, seed=42,
                    worker=[sys.executable, str(Path(__file__).resolve()), phase])
        if phase == "build":
            flow["build"] = flow["worker"]
        if phase == "batch":
            flow["group"] = "both"
        return flow

    def line(self, pipe):
        self.assertTrue(select.select([pipe], [], [], 5)[0], "phase never reached")
        line = pipe.readline()
        self.assertTrue(line, "unexpected EOF")
        return line

    def exercise(self, phase, sig, mode="check"):
        import fcntl

        flows = [self.flow("A", phase)]
        if phase == "batch":
            flows.append(self.flow("B", phase))
            if mode == "project":
                flows.append(self.flow("C", "idle"))
        self.manifest.write_text(json.dumps({"version": 1, "flows": flows, "global": []}))
        env = dict(os.environ, TMPDIR=str(self.root), PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                   PYTHONDONTWRITEBYTECODE="1", ENGINE=self.engine, FIXTURE=str(Path(__file__).resolve()),
                   FIXTURE_DIR=str(self.root), HOLD_CARGO=phase if phase in ("cargo", "orphan") else "")
        live = self.root / "live"
        live.touch()
        (self.root / "cancelled").unlink(missing_ok=True)
        with subprocess.Popen([sys.executable, "-B", ROOT / "ph", mode, self.manifest],
                              env=env, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as proc:
            try:
                active = [phase]
                if mode == "project":
                    path = "C.rf" if phase == "batch" else "A.rf"
                    proc.stdin.write(json.dumps(dict(op="recheck", paths=[path])).encode() + b"\n")
                    proc.stdin.flush()
                    reply = json.loads(self.line(proc.stdout))
                    self.assertIn(reply["status"], ("preview", "partial"), reply)
                    if phase == "batch":
                        active.append("idle")
                        proc.stdin.write(b'{"op":"recheck","paths":["A.rf","B.rf"]}\n')
                        proc.stdin.flush()
                if phase != "idle":
                    self.assertEqual(self.line(proc.stderr).strip(), phase.encode())
                proc.send_signal(sig)
                self.assertEqual(proc.wait(timeout=4), 128 + sig)
                (self.root / "cancelled").touch()
                # A leaked helper holds both the lock and the diagnostic pipe.
                stdout, _ = proc.communicate(timeout=1)
                self.assertEqual(stdout, b"")
                for name in active:
                    with (self.root / f"lease-{name}").open() as lease:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertFalse((self.root / "late-product").exists())
                self.assertEqual(list(self.root.glob("*/native")), [])
                self.assertEqual(list(self.root.glob("*/inputs.json")), [])
            finally:
                live.unlink(missing_ok=True)
                if proc.poll() is None:
                    proc.kill()

    def test_background_builds_cannot_write_after_success_failure_or_timeout(self):
        from agent.project import build_worker, cancellation

        def run(status):
            build_worker(self.root, [sys.executable, "-c", BACKGROUND, status, status])

        run("0")
        with cancellation():
            with self.assertRaisesRegex(ValueError, "build failed .*7"):
                run("7")
            with patch("agent.project.BUILD_TIMEOUT", 0.2), self.assertRaisesRegex(ValueError, "timed out"):
                run("timeout")
        time.sleep(0.55)
        self.assertEqual([s for s in ("0", "7", "timeout") if (self.root / s).exists()], [])

    def test_communicate_drains_output_and_stops_a_helper_holding_the_pipe(self):
        from agent.project import _Child, cancellation

        marker = self.root / "late"
        with cancellation(), _Child([sys.executable, "-c", BACKGROUND, "pipe", marker],
                                    build=True, start_new_session=True, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE) as proc:
            output, _ = proc.communicate()
        self.assertEqual(proc.returncode, 7)
        self.assertEqual(output, b"x" * 262144)
        self.assertFalse(marker.exists())

    def test_import_and_scope_restore_signal_policy(self):
        script = """import signal
import threading
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
signals = (signal.SIGINT, signal.SIGTERM, signal.SIGCHLD)
def state():
    return [signal.getsignal(s) for s in signals], threading.enumerate()
before = state()
from agent.project import cancellation
assert state() == before
with cancellation(), cancellation():
    assert state()[0][:2] != before[0][:2]
    assert signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL
assert state() == before
"""
        subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, timeout=5, check=True)

    def test_cargo_and_manifest_compiler_with_linker(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            for phase in ("cargo", "orphan", "build"):
                with self.subTest(signal=sig, phase=phase):
                    self.exercise(phase, sig)

    def test_batch_with_and_without_an_idle_resident(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            for mode in ("project", "check"):
                with self.subTest(signal=sig, mode=mode):
                    self.exercise("batch", sig, mode)

    def test_idle_server_and_worker_shutdown(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig):
                self.exercise("idle", sig, "project")
                self.exercise("shutdown", sig)


if __name__ == "__main__":
    if sys.argv[1:] and sys.argv[1] in ("cargo", "orphan", "build", "batch", "idle", "shutdown"):
        fixture(sys.argv[1])
    else:
        unittest.main()
