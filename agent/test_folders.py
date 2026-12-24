"""Whatever ends a run, nothing of it stays in the temporary folder."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

from . import folders
from .project import clock_library
from .test_cancel import CARGO
from .test_values import ENGINE, ROOT

HOLDER = f"""import os, signal, subprocess, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from agent.folders import Run
run = Run(Path(sys.argv[1]))
(run.path / "bank.db").touch()
if sys.argv[2] == "child":
    subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], pass_fds=run.locks)
print(run.path, flush=True)
if sys.argv[2] != "live":
    os.kill(os.getpid(), signal.SIGKILL)
sys.stdin.read()
"""
# It answers at once, or says who drives it and then holds its answer back.
SITE = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os, sys, time
def hold():
    if name := os.environ.get("HOLD"):
        with open(name + ".new", "w") as file:
            file.write(str(os.getppid()))
        os.rename(name + ".new", name)
        time.sleep(60)
if sys.argv[1] == "lines":
    for line in sys.stdin:
        time.time()
        hold()
        print("[1]", flush=True)
    sys.exit()
class App(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        body = b"<!doctype html><title>1</title>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.path.startswith("/held"):
            hold()
        self.wfile.write(body)
server = ThreadingHTTPServer(("127.0.0.1", 0), App)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
"""
RULE = "flow held\nin n 1..2\nout seen = 1\n"
SCHEMA = ["CREATE TABLE bank(n INTEGER)", "INSERT INTO bank VALUES(1)"]


def until(true, seconds=30):
    end = time.monotonic() + seconds
    while not (found := true()) and time.monotonic() < end:
        time.sleep(0.02)
    return found


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Folders(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "runs"
        self.root.mkdir(0o700)

    def left(self):
        return {path.name for path in self.root.iterdir()}

    def holder(self, how):
        process = subprocess.Popen([sys.executable, "-c", HOLDER, self.root, how], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (process.stdin.close(), process.stdout.close(), process.wait()))
        name = Path(process.stdout.readline().strip()).name
        if how != "live":
            process.wait()
        return name, process

    def test_only_the_folder_of_a_run_that_is_gone_is_removed(self):
        live, _ = self.holder("live")
        child, last = self.holder("child")
        gone, _ = self.holder("gone")
        outside, unlocked = self.root.parent / "outside", self.root / "unlocked"
        for folder in outside, unlocked:
            folder.mkdir()
            (folder / "bank.db").touch()
        (outside / folders.LOCK).touch()
        (self.root / "link").symlink_to(outside)
        (self.root / "file").touch()
        kept = {live, "unlocked", "link", "file"}
        self.assertEqual(self.left(), kept | {child, gone})
        folders.sweep(self.root)
        self.assertEqual(self.left(), kept | {child})  # Its owner was killed, but a process it started still runs.
        last.stdin.close()
        self.assertTrue(until(lambda: folders.sweep(self.root) or self.left() == kept))
        self.assertEqual({p.name for p in outside.iterdir()}, {"bank.db", folders.LOCK})

    def test_an_owner_removes_what_an_application_protected(self):
        outside = self.root.parent / "outside"
        outside.mkdir(0o500)
        run = folders.Run(self.root)
        deep = run.path / "a/b"
        deep.mkdir(parents=True)
        (deep / "bank.db").touch()
        (deep / "link").symlink_to(outside)
        deep.chmod(0)
        deep.parent.chmod(0o500)
        run.remove()
        self.assertEqual(self.left(), set())
        self.assertEqual(outside.stat().st_mode & 0o777, 0o500)

    def test_a_removal_that_was_stopped_is_finished_later(self):
        run = folders.Run(self.root)
        (run.path / "case").mkdir()
        real, stopped = shutil.rmtree, []
        with mock.patch("shutil.rmtree", lambda path, **options: stopped.append(path)), \
                mock.patch("time.sleep"), self.assertRaisesRegex(OSError, "cannot remove"):
            folders.remove(run.path)
        self.assertTrue(stopped and (run.path / folders.LOCK).exists())
        run.remove.detach()
        os.close(*run.locks)
        folders.sweep(self.root)
        self.assertEqual(self.left(), set())

    def test_a_folder_that_others_could_have_made_is_refused(self):
        private = self.root.parent / "private"
        private.mkdir(0o700)
        self.root.rmdir()
        self.root.symlink_to(private)
        with self.assertRaisesRegex(OSError, "not a private folder"):
            folders.Run(self.root)
        private.chmod(0o777)
        with self.assertRaisesRegex(OSError, "not a private folder"):
            folders.Run(private)
        self.assertEqual(list(private.iterdir()), [])

    def test_runs_that_start_and_end_together_never_lose_a_folder(self):
        script = f"""import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from agent.folders import Run
for n in range(150):
    run = Run(Path(sys.argv[1]))
    (run.path / "case").mkdir()
    (run.path / "case/bank.db").touch()
    run.remove()
"""
        runs = [subprocess.Popen([sys.executable, "-c", script, self.root], stderr=subprocess.PIPE, text=True) for _ in range(4)]
        self.assertEqual([run.communicate()[1] for run in runs], [""] * 4)
        self.assertEqual(self.left(), set())


class Http(unittest.TestCase):
    """Each kind of run ends in every way. Its application says when it is busy, and which process drives it."""
    FLOW = {"scenario": "steps.json", "worker": [sys.executable, "app.py", "site", "{db}"]}
    PLAN = {"schema": SCHEMA, "files": {"note": "1"}, "steps": [{"http": "GET /held/$0", "take": ["status"]},
                                                              {"read": "SELECT count(*) FROM bank"}]}
    RULE = RULE.replace("out seen = 1", "out status = 200\nout seen = 1")
    WRONG = "seen = 1", "seen = 2"

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir="/tmp" if sys.platform == "linux" else None))).resolve()
        self.temporary, self.busy, tools = self.root / "t", self.root / "busy", self.root / "tools"
        for folder in (self.temporary, tools):
            folder.mkdir()
        self.engine = Path(shutil.copy(ENGINE, tools / "proof-harness"))
        shutil.copy(clock_library(ENGINE), tools / "clock")
        (tools / "cargo").write_text(CARGO)
        (tools / "cargo").chmod(0o755)
        self.tools = tools
        (self.root / "app.py").write_text(SITE)
        (self.root / "held.rf").write_text(self.RULE)
        (self.root / "steps.json").write_text(json.dumps(self.PLAN))
        self.manifest = self.root / "proof.json"
        self.manifest.write_text(json.dumps({"version": 1, "global": [], "flows": [
            dict(id="F0", contract="held.rf", seed=1, count=2, dependencies=[], watch=["app.py"], **self.FLOW)]}))
        self.env = dict(os.environ, TMPDIR=str(self.temporary), ENGINE=str(self.engine), HOLD_CARGO="",
                        PATH=str(tools) + os.pathsep + os.environ["PATH"], PYTHONDONTWRITEBYTECODE="1")

    def left(self):
        """The folders of runs, in the temporary folder and beside the engine, and whatever is not in one."""
        home = self.temporary / f"rf-{os.getuid()}"
        return sorted(str(p.relative_to(self.root)) for p in (
            *self.temporary.glob("*"), *home.glob("*"), *self.tools.glob(".rf/*")) if p != home)

    def start(self, hold=True):
        self.busy.unlink(missing_ok=True)
        run = subprocess.Popen([sys.executable, "-B", ROOT / "ph", "prove", self.manifest], cwd=self.root,
                               env=self.env | ({"HOLD": str(self.busy)} if hold else {}), stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        self.addCleanup(run.stdout.close)
        self.addCleanup(run.wait)
        self.addCleanup(run.kill)
        if hold:
            until(lambda: self.busy.exists() or run.poll() is not None)
            self.assertTrue(self.busy.exists(), run.poll() is not None and run.stdout.read())
            self.assertTrue(self.left())
            self.driver = int(self.busy.read_text())
        return run

    def passes(self):
        run = self.start(hold=False)
        out = run.communicate()[0]
        self.assertEqual(json.loads(out)["status"], "pass", out)

    def test_a_run_that_ends_by_itself_leaves_nothing(self):
        self.passes()
        self.assertEqual(self.left(), [])
        (self.root / "held.rf").write_text(self.RULE.replace(*self.WRONG))
        self.assertEqual(json.loads(self.start(hold=False).communicate()[0])["status"], "fail")
        self.assertEqual(self.left(), [])

    def test_a_cancelled_run_leaves_nothing(self):
        for stop in signal.SIGINT, signal.SIGTERM:
            with self.subTest(stop=stop):
                run = self.start()
                run.send_signal(stop)
                self.assertEqual(run.wait(20), 128 + stop)
                self.assertEqual(self.left(), [])

    def test_a_run_whose_driver_was_killed_leaves_nothing(self):
        run = self.start()
        os.kill(self.driver, signal.SIGKILL)
        self.assertEqual(json.loads(run.communicate(timeout=30)[0])["status"], "error")
        self.assertEqual(self.left(), [])

    def test_the_run_after_a_killed_one_removes_what_it_left(self):
        run = self.start()
        run.kill()
        run.wait()
        kept = self.left()
        self.passes()
        self.assertEqual(self.left(), kept)  # The engine and the driver of the killed run still use them.
        os.kill(self.driver, signal.SIGKILL)
        self.assertTrue(until(lambda: self.passes() or not self.left()), self.left())

    def test_a_session_keeps_nothing_of_a_run_that_took_too_long(self):
        script = f"""import sys
sys.path.insert(0, {str(ROOT)!r})
from pathlib import Path
from agent.project import Project
project = Project(*map(Path, sys.argv[1:]))
project.timeout_ms = 4000
print(project.dispatch({{"op": "prove"}})["status"], flush=True)
sys.stdin.read()
"""
        with subprocess.Popen([sys.executable, "-c", script, self.engine, self.manifest], cwd=self.root, text=True,
                              env=self.env | {"HOLD": str(self.busy)}, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as session:
            self.assertEqual(session.stdout.readline(), "error\n")
            self.assertTrue(self.busy.exists())
            self.assertEqual([p.name for p in self.temporary.glob("*/*/*")], [folders.LOCK])
        self.assertEqual(self.left(), [])


class Clock(Http):
    FLOW = {"clock": "2024-01-01T00:00:00Z", "worker": [sys.executable, "app.py", "lines"], "protocol": "jsonl"}
    RULE = RULE


class Load(Http):
    FLOW = {"scenario": "steps.json", "worker": [sys.executable, "app.py", "site"]}
    PLAN = {"steps": [{"load": {"http": "GET /held/$0", "users": 2, "rate": 20, "seconds": 0.5}, "take": ["count"]}]}
    RULE = RULE.replace("seen = 1", "count = 10")
    WRONG = "= 10", "= 11"


class Browser(Http):
    FLOW = Load.FLOW
    PLAN = {"steps": [{"browser": "open", "path": "/first"}, {"browser": "open", "path": "/held/$0", "take": ["title"]}]}
    RULE = RULE.replace("seen = 1", 'title = "1"')
    WRONG = '"1"', '"2"'


if __name__ == "__main__":
    unittest.main()
