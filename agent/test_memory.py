"""A stored pass must not outlive anything its answers came from, and must outlive everything else."""
from contextlib import closing
from json import dumps
import os
from pathlib import Path
import plistlib
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
from threading import Thread
from time import sleep
import unittest
from unittest.mock import patch

from . import tracking
from .test_checkpoint import ENGINE
from .project import Project, close

RULE = "flow a\nin n 0..5\nout r = n\n"
HERE = {"py": "import os, pathlib\nD = pathlib.Path(__file__).parent\n",
        "cjs": "const fs = require('node:fs'), path = require('node:path'), D = __dirname;\n",
        "rb": "D = __dir__\n", "php": "<?php\n"}
FAILS = ("fail", "error")
NETWORK = "opened a network connection"
PROTECTED = "" if sys.platform == "linux" else "macOS"  # It keeps every library out of its own programs.


def missing(command):
    return shutil.which(command) is None


class Case(unittest.TestCase):
    way = {"call": {"name": "f"}}  # How the flow reaches the application.

    def write(self, root, files):
        """Text that starts with an arrow makes a link."""
        for name, text in files.items():
            file = root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            if text.startswith("->"):
                file.unlink(missing_ok=True)
                file.symlink_to(text[2:])
            elif text == "a database":
                with closing(sqlite3.connect(file)) as db:
                    db.execute("create table t(k)")
            else:
                file.write_text(text)
                if text.startswith("#!"):
                    file.chmod(0o755)

    def case(self, app, change, files=(), *, language="py", stale=True, first="pass", unstored="", resident=(False, True),
             once=False, command=None, clock=None, prepare=None, place="project",
             **fields):
        """Prove, change something and prove again, in a new process and in a session that stays open."""
        for resident in resident:
            root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / place
            self.write(root, {f"src/app.{language}": HERE[language] + app, "r.rf": RULE, **dict(files)})
            if prepare:
                prepare(root)
            command = command or {"py": "python3", "cjs": "node", "rb": "ruby", "php": "php"}[language]
            flow = {"id": "A", "contract": "r.rf", "worker": [command, f"src/app.{language}"], **self.way}
            if clock:
                flow["clock"] = clock
            # Many of these applications start a program in every call.
            shared = {"checkpoint": True, "watch": [], "dependencies": [], "count": 10, "seed": 1, "calls": 12, **fields}
            (root / "m.json").write_text(dumps({"version": 1, "global": [], "shared": shared, "flows": [flow]}))
            project = Project(ENGINE, root / "m.json")
            self.addCleanup(lambda p=project: [close(host) for host in p.hosts.values()])

            def prove(**extra):
                if sys.platform == "linux":
                    sleep(0.03)  # A file that was written in the same tick of the clock is not trusted.
                found = project if resident else Project(ENGINE, root / "m.json")
                try:
                    return found.dispatch(dict(op="prove", summary=True, **extra))
                finally:
                    if not resident:
                        for host in found.hosts.values():
                            close(host)
            with self.subTest(app, resident=resident):
                before = prove()
                self.assertEqual(before["status"], first, before)
                if first != "pass":
                    self.reason = before["reports"]["A"]["reason"]
                    continue
                if unstored is not None:
                    self.assertRegex(before["checkpoint"].get("unstored", {}).get("A", ""), unstored or "^$")
                again = prove()
                if once:
                    self.assertIn(again["status"], FAILS, again)
                    continue
                self.assertEqual(again["status"], "pass", again)
                if unstored is not None:
                    self.assertEqual(again["checkpoint"]["reused"], 0 if unstored else 1, again)
                if change is None:
                    continue
                change(root) if callable(change) else self.write(root, change)
                after = prove()
                if stale:
                    self.assertIn(after["status"], FAILS, after)
                    self.assertIn(prove(fresh=True)["status"], FAILS)
                else:
                    # None is for a change that matters, although the answers stay the same.
                    self.assertEqual((after["status"], after["checkpoint"]["reused"]), ("pass", int(stale is False)), after)

    def add(name, text="1"):
        return lambda root: (root / name).write_text(text)

    def drop(name):
        return lambda root: (root / name).unlink()


class Python(Case):
    def test_python_notices_what_was_missing(self):
        add = Case.add
        for app, name in (
            ("def f(n):\n    try: return n + int((D / 'x').read_text())\n    except FileNotFoundError: return n\n", "src/x"),
            ("def f(n): return n + (D / 'x').exists()\n", "src/x"),
            ("def f(n): return n + os.path.isfile(D / '../conf')\n", "conf"),
            ("def f(n): return n + os.access(D / 'x', os.R_OK)\n", "src/x"),
            ("def f(n): return n + len(os.listdir(D)) - 1 - (D / '__pycache__').is_dir()\n", "src/x"),
            ("def f(n): return n + len(list(D.parent.glob('*.txt')))\n", "x.txt"),
            ("try: from local import OFF\nexcept ImportError: OFF = 0\ndef f(n): return n + OFF\n", "src/local.py"),
            ("def f(n):\n    try: from local import OFF\n    except ImportError: OFF = 0\n    return n + OFF\n", "src/local.py"),
            ("import this_one, colorsys\nOFF = getattr(colorsys, 'OFF', 0)\ndef f(n): return n + OFF\n", "src/colorsys.py"),
        ):
            self.case(app, add(name, "OFF = 1\n" if name.endswith(".py") else "1"),
                      {"src/this_one.py": ""} if "this_one" in app else ())

    def test_python_notices_what_was_there(self):
        self.case("def f(n): return n + (not (D / 'x').exists())\n", Case.drop("src/x"), {"src/x": "1"})
        self.case("def f(n): return n + (D / 'x').stat().st_size - 1\n", Case.add("src/x", "12"), {"src/x": "1"})
        self.case("def f(n): return n + int((D / 'x').read_text())\n", Case.add("src/x"), {"src/x": "0"})

    def test_a_path_the_application_leaves_or_changes_is_not_remembered(self):
        for app, reason in (
            ("K = 9 if (D / 'k').exists() else 1\n(D / 'k').write_text('1')\n", "left .*/k behind"),
            ("try: K = int((D / 'x').read_text()); os.remove(D / 'x')\nexcept OSError: K = 9\n", "/x changed while"),
            ("K = int((D / 'x').read_text())\n(D / 'x').write_text('2')\n", "/x changed while"),
            ("K = len(os.listdir(D)) - 1\n(D / 'k').mkdir()\n", "/src changed while|left .*/k behind"),
        ):
            self.case(app + PY, None, {"src/x": "1"}, unstored=reason, once=True)

    def test_python_follows_what_it_starts(self):
        run = "import subprocess, sys\ndef f(n): return n + int(subprocess.run([%s, D / 'x'], capture_output=True%s).stdout)\n"
        self.case(run % ("'cat'", ""), Case.add("src/x"), {"src/x": "0"}, unstored=PROTECTED and "started /bin/cat, which .* cannot follow")
        self.case(run % ("sys.executable", ""), Case.add("src/x", "print(1)"), {"src/x": "print(0)"})
        self.case(run % ("sys.executable", ", env={}"), Case.add("src/x", "print(1)"), {"src/x": "print(0)"},
                  unstored="started .*python.*, which .* cannot follow")
        self.case("import subprocess\ndef f(n): return n + int(subprocess.check_output([D / 'x']))\n",
                  {"src/x": f"#!{sys.executable}\nprint(1)\n"}, {"src/x": f"#!{sys.executable}\nprint(0)\n"})

    def test_another_java_that_starts_changes_nothing(self):
        """Every Java lists this folder when it starts, and leaves a file there as long as it runs."""
        self.case("os.listdir(D / '../hsperfdata_me')\ndef f(n): return n\n", Case.add("hsperfdata_me/12"), {"hsperfdata_me/11": ""}, stale=False)

    def test_a_pass_that_used_a_network_is_not_stored(self):
        self.case("import socket\nS = socket.create_server(('127.0.0.1', 0))\n"
                  "def f(n):\n    with socket.create_connection(S.getsockname()): return n\n", None, unstored=NETWORK)

    def test_a_pass_that_waited_for_the_network_is_not_stored(self):
        for app in ("S = socket.socket(type=socket.SOCK_DGRAM); S.bind(('127.0.0.1', 0))\n",
                    "S = socket.socket(); S.bind(('127.0.0.1', 0))\n", "S = socket.socket(); S.listen()\n",
                    "S = socket.socket(socket.AF_INET6); S.bind(('::1', 0))\n"):
            self.case("import socket\n" + app + "def f(n): return n\n", None, unstored="opened a network port", resident=(False,))

    def test_a_local_socket_is_allowed_only_to_the_application_itself(self):
        app = ("import socket, tempfile, threading\nS, P = socket.socket(socket.AF_UNIX), tempfile.mktemp()\nS.bind(P)\nS.listen()\n"
               "import atexit; atexit.register(os.remove, P)\nX = (D / 'x').read_bytes()\n"
               "def serve():\n    while True: S.accept()[0].sendall(X)\n"
               "threading.Thread(target=serve, daemon=True).start()\n"
               "def f(n):\n    with socket.socket(socket.AF_UNIX) as c: c.connect(P); return n + int(c.recv(1))\n")
        self.case(app, Case.add("src/x"), {"src/x": "0"})
        self.case("import socket\ndef f(n):\n    with socket.socket(socket.AF_UNIX) as c:\n        try: c.connect(str(D / 's'))\n"
                  "        except FileNotFoundError: return n\n        except OSError: return n + 1\n", Case.add("src/s"))
        name = Path(self.enterContext(tempfile.TemporaryDirectory())) / "s"
        with socket.socket(socket.AF_UNIX) as other:
            other.bind(str(name))
            other.listen(99)
            self.case(f"import socket\ndef f(n):\n    with socket.socket(socket.AF_UNIX) as c: c.connect({str(name)!r}); return n\n",
                      None, unstored="connected to .*/s, which it did not open")

    def test_a_local_socket_that_another_program_uses(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            name = f"{folder}/s"
            stream = ("import socket\nS = socket.socket(socket.AF_UNIX)\nS.bind(P)\nS.listen(99)\nimport atexit; atexit.register(os.remove, P)\n"
                      "def f(n):\n    with S.accept()[0] as c: return n + int(c.recv(1))\n")
            push = ("import socket, sys, time\nwhile True:\n    try:\n        with socket.socket(socket.AF_UNIX) as s: s.connect(sys.argv[1]); s.sendall(b'0'); s.recv(1)\n"
                    "    except OSError: time.sleep(.01)\n")
            other = subprocess.Popen([sys.executable, "-c", push, name])
            self.addCleanup(other.wait)
            self.addCleanup(other.kill)
            self.case(f"P = {name!r}\n" + stream, None, unstored="a program that Proof Harness does not follow connected", resident=(False,))
            self.case(f"import socket\nS = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)\nP = {folder + '/d'!r}\nS.bind(P)\nos.remove(P)\n"
                      "def f(n): return n\n", None, unstored="opened .*/d, where any program", resident=(False,))

    def test_a_library_is_followed_in_a_process_that_never_ends(self):
        self.case("import subprocess, sys\nP = subprocess.Popen([sys.executable, '-c', 'import time, _multiprocessing; print(flush=True); time.sleep(99)'], "
                  "stdout=subprocess.PIPE)\nP.stdout.readline()\ndef f(n): return n\n", None, resident=(False,))

    def test_a_damaged_log_stores_nothing(self):
        self.case("import mmap, struct\nwith open(os.environ['PROOF_HARNESS_FILES'], 'r+b') as log, mmap.mmap(log.fileno(), 0) as page:\n"
                  "    struct.pack_into('<Q', page, 8, struct.unpack_from('<Q', page, 8)[0] + 128)\ndef f(n): return n\n",
                  None, unstored="a process stopped while")

    def test_what_needs_doubt_stores_nothing(self):
        import _posixshmem

        self.addCleanup(_posixshmem.shm_unlink, "/proof-harness-left")
        self.addCleanup(lambda: [subprocess.run(["ipcrm", kind, "0x52464c54"], capture_output=True) for kind in ("-Q", "-S")])
        for app, reason in (
            ("import _posixshmem\n_posixshmem.shm_open('/proof-harness-left', os.O_CREAT | os.O_RDWR, 0o600)\n",
             "left /dev/shm/proof-harness-left behind|opened proof-harness-left, shared memory"),
            ("import shutil\nos.rename(D / 'one', D / 'two')\nos.rename(D / 'two', D / 'one')\n", "moved or copied the folder"),
            ("import ctypes\nctypes.CDLL(None).msgget(0x52464c54, 0o1600)\n", "opened a message queue"),
            ("import ctypes\nctypes.CDLL(None).semget(0x52464c54, 1, 0o1600)\n", "opened a semaphore"),
        ):
            self.case(app + "def f(n): return n\n", None, {"src/one/x": "1"}, unstored=reason)

    def test_what_proof_harness_cannot_follow_still_runs(self):
        run = "import subprocess\ndef f(n): return n + int(subprocess.check_output([str(D / 'tool')], env={'PATH': os.environ['PATH']}))\n"
        script = f"#!{sys.executable}\nprint(0)\n"
        self.case(run, None, {"src/tool": script}, unstored="started .*/tool, which Proof Harness cannot follow")
        self.case(run.replace(", env={'PATH': os.environ['PATH']}", ""), {"src/tool": script.replace("0", "1")}, {"src/tool": script})
        if sys.platform == "darwin":
            self.case("def f(n): return n\n", None, command="/usr/bin/python3", unstored="started /usr/bin/python3, which")

    @unittest.skipIf(sys.platform != "darwin" or missing("clang"), "requires macOS and a C compiler")
    def test_a_program_for_another_processor_still_runs(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "a.c").write_text("#include <stdio.h>\nint main(void) { puts(\"0\"); }\n")
        subprocess.run(["clang", "-arch", "arm64e", folder / "a.c", "-o", folder / "a"], check=True)
        for run in "check_output([A])", "check_output([A], preexec_fn=int)", "check_output(['a'], env=dict(os.environ, PATH=A[:-2]))":
            self.case(f"import subprocess\nA = {str(folder / 'a')!r}\ndef f(n): return n + int(subprocess.{run})\n", None,
                      unstored="started .*/a, which")

    def test_a_clock_and_files_are_followed_together(self):
        app = "import time\ndef f(n): return n + int((D / 'x').read_text()) + int(time.time()) - 86400\n"
        for language, app in (("py", app), ("cjs", "exports.f = n => n + +fs.readFileSync(D + '/x') + Date.now() / 1000 - 86400;\n"),
                              ("php", "function f(int $n): int { return $n + (int) file_get_contents(__DIR__ . '/x') + time() - 86400; }\n")):
            if not missing({"py": "python3", "cjs": "node", "php": "php"}[language]):
                self.case(app, Case.add("src/x"), {"src/x": "0"}, language=language, clock="1970-01-02T00:00:00Z")

    def test_unrelated_changes_keep_a_pass(self):
        for app in (
            "import json, tempfile, shutil\ndef f(n):\n    with tempfile.TemporaryDirectory() as t:\n"
            "        p = pathlib.Path(t, 'a'); p.write_text(str(n)); p.exists(); os.listdir(t)\n"
            "        return int(p.read_text())\n",
            "def f(n): return n + (D / 'x').exists()\n",
            "import shutil, tempfile\ndef f(n):\n    with tempfile.TemporaryDirectory() as t:\n"
            "        shutil.copy2(__file__, t); shutil.copytree(D, t + '/d'); return n\n",
        ):
            self.case(app, Case.add("other.py"), stale=False)
        if not missing("node"):
            self.case("exports.f = n => n + fs.existsSync(path.join(D, 'x'));\n", Case.add("src/other.cjs"),
                      language="cjs", stale=False)
        if not missing("ruby"):
            self.case("require 'tmpdir'\ndef f(n) = Dir.mktmpdir { |t| File.write(t + '/a', n.to_s); File.exist?(t + '/a'); "
                      "File.read(t + '/a').to_i }\n", Case.add("src/other.rb"), language="rb", stale=False)


@unittest.skipUnless(sys.platform == "darwin", "only macOS keeps preferences")
class Preferences(Case):
    NAME = "proof-harness-memory-test"
    PROGRAM = """#include <CoreFoundation/CoreFoundation.h>
#include <stdio.h>
int main(int count, char **words) {
    CFStringRef name = count > 1 ? CFSTR("proof-harness-memory-other") : kCFPreferencesCurrentApplication;
    printf("%ld", CFPreferencesGetAppIntegerValue(CFSTR("v"), name, NULL));
}
"""

    def test_what_macos_keeps_for_an_application(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "a.c").write_text(self.PROGRAM)
        subprocess.run(["clang", "-framework", "CoreFoundation", folder / "a.c", "-o", folder / self.NAME], check=True)

        def forget():
            for name in self.NAME, "proof-harness-memory-other":
                subprocess.run(["defaults", "delete", name], capture_output=True)
                Path.home().joinpath("Library/Preferences", name + ".plist").unlink(missing_ok=True)

        self.addCleanup(forget)
        app = f"import subprocess\ndef f(n): return n + int(subprocess.check_output([{str(folder / self.NAME)!r}, *MORE]))\n"
        for more, unstored in (([], ""), (["other"], "read the preferences of proof-harness-memory-other from macOS")):
            for held in False, True:
                forget()
                write = lambda value: subprocess.run(
                    ["defaults", "write", "proof-harness-memory-other" if more else self.NAME, "v", "-int", value], check=True)
                if held:
                    write("0")
                self.case(app.replace("MORE", str(more)), lambda _: write("1"), resident=(False,), unstored=unstored)

    def test_only_what_the_system_notes_for_itself_does_not_count(self):
        file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "all.plist"
        seen = []
        with patch("agent.tracking.preferences", lambda name: [file]):
            for held in {"AppleLocale": "en"}, {"AppleLocale": "en", "NSLinguisticDataAssetsRequestTime": 5}, {"AppleLocale": "nl"}, {"new": 1}:
                file.write_bytes(plistlib.dumps(held))
                seen.append(tracking.Look({}).at("", tracking.PREFERENCES))
        self.assertEqual([seen.index(state) for state in seen], [0, 0, 2, 3])


@unittest.skipUnless(sys.platform == "linux" and Path("/.dockerenv").exists(), "only Linux in a container may change these files")
class OfTheSystem(Case):
    """What the C library reads for itself."""
    ZONE = (b"TZif2" + bytes(15) + struct.pack(">6I", 0, 0, 0, 0, 1, 4) + struct.pack(">iBB", 3600, 0, 0) + b"RFT\0") * 2 + b"\nRFT-1\n"

    def test_users_names_and_the_time_zone(self):
        found = "def f(n):\n    try: {}; return n + 1\n    except (KeyError, OSError): return n\n"
        hour = "import time\ndef f(n): return n + time.localtime(0).tm_hour\n"
        for app, name, change in (
            ("import pwd\n" + found.format("pwd.getpwnam('rfuser')"), "/etc/passwd", b"rfuser:x:4242:4242::/:/bin/sh\n"),
            ("import grp\n" + found.format("grp.getgrnam('rfgroup')"), "/etc/group", b"rfgroup:x:4242:\n"),
            ("import socket\n" + found.format("socket.getservbyname('rfservice')"), "/etc/services", b"rfservice 4242/tcp\n"),
            ("import socket\n" + found.format("socket.gethostbyname('localhost') == '127.0.0.5' or {}['']"), "/etc/hosts", None),
            (hour, "/etc/localtime", self.ZONE),
            ("os.environ['TZ'] = ':/tmp/rfzone'\n" + hour.replace("def", "time.tzset()\ndef"), "/tmp/rfzone", self.ZONE),
            ("os.environ['TZ'] = 'RF/Zone'\n" + hour.replace("def", "time.tzset()\ndef"), "/usr/share/zoneinfo/RF/Zone", self.ZONE),
        ):
            file = Path(name)
            link, held = file.is_symlink() and file.readlink(), file.read_bytes() if file.exists() else None

            def put(_):
                file.parent.mkdir(parents=True, exist_ok=True)
                if link:
                    file.unlink()
                file.write_bytes(change if change == self.ZONE else (held or b"") + change if change else b"127.0.0.5 localhost\n")

            try:
                self.case(app, put, resident=(False,))
            finally:
                if link:
                    file.unlink()
                    file.symlink_to(link)
                elif held is None:
                    file.unlink(missing_ok=True)
                else:
                    file.write_bytes(held)


WORKER = """import json, sys
import sibling
for line in sys.stdin:
    print(json.dumps([json.loads(line)[0] + sibling.X]), flush=True)
"""
SERVER = """import http.server, socket
import sibling
MORE
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = str(int(self.path[1:]) + sibling.X).encode()
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_): pass
server = http.server.HTTPServer(("127.0.0.1", 0), App)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
"""
SIBLING = {"src/sibling.py": "X = 0\n"}
WRONG = {"src/sibling.py": "X = 1\n"}


class Moment(Case):
    """A stored pass cannot notice another date, so its result says that the application asked for it."""

    def test_the_time_of_day_is_named_each_time_and_a_declared_clock_is_not(self):
        for app, clock, said in (("import time\ndef f(n): return n + (time.time() < 0)\n", None, True),
                                 ("import datetime\nTODAY = datetime.date.today()\ndef f(n): return n\n", None, True),
                                 ("import time\ndef f(n): return n + (time.monotonic() < 0)\n", None, False),
                                 ("import time\ndef f(n): return n + (time.time() < 0)\n", "2028-03-01", False)):
            found = []
            real = Project.dispatch
            with patch.object(Project, "dispatch", lambda self, request: found.append(real(self, request)) or found[-1]):
                self.case(app, None, clock=clock)
            self.assertEqual([reply["checkpoint"]["reused"] for reply in found], [0, 1, 0, 1])
            for reply in found:
                self.assertEqual("asked for the time of day" in str(reply.get("notes")), said, (app, clock, reply))


class Undeclared(Case):
    """A file that no manifest names is noticed however Proof Harness reaches the application."""
    way = {}

    def steps(self, *steps):
        return {**SIBLING, "steps.json": dumps({"reuse": True, "late": 0, "steps": steps})}

    def test_a_worker_of_ones_own(self):
        self.case(WORKER, WRONG, SIBLING, protocol="jsonl")
        self.case(WORKER, {"other.py": "X = 1\n"}, SIBLING, stale=False, protocol="jsonl")

    def test_an_http_server(self):
        self.way = {"scenario": "steps.json"}
        steps = self.steps({"http": "GET /$0", "take": [""]})
        self.case(SERVER.replace("MORE", ""), WRONG, steps)
        self.case(SERVER.replace("MORE", "U = socket.socket(type=socket.SOCK_DGRAM); U.bind(('127.0.0.1', 0))"),
                  {"other.py": "X = 1\n"}, steps, stale=False)

    def test_a_port_of_its_own_choice(self):
        self.way = {"scenario": "steps.json"}
        steps = self.steps({"http": "GET /$0", "take": [""]})
        for kind in ("SOCK_DGRAM", "SOCK_STREAM"):
            with socket.socket(type=getattr(socket, kind)) as free:
                free.bind(("127.0.0.1", 0))
                port = free.getsockname()[1]
            self.case(SERVER.replace("MORE", f"U = socket.socket(type=socket.{kind}); U.bind(('127.0.0.1', {port}))"), None, steps,
                      unstored=f"opened port {port}, where any program", resident=(False,))

    def test_the_program_of_a_run_step(self):
        self.way = {"scenario": "steps.json"}
        app = "import sys\nimport sibling\nprint(int(sys.argv[1]) + sibling.X)\n"
        for argv in (["{app}", "$0"], ["python3", "{project}/src/app.py", "$0"]):
            self.case(app, WRONG, self.steps({"run": argv, "take": [""]}))

    def test_a_program_that_would_be_found_first(self):
        """Whoever looks for a program looks in every folder of PATH: Proof Harness, env, a shell and the first line of a script."""
        tool = "#!" + sys.executable + "\nimport sys\nprint(int(sys.argv[1]) + %d)\n"
        python = f"#!/bin/sh\nexec {sys.executable} -c 'print(9)'\n"
        files = {"src/one/x": "", "src/two/tool": tool % 0, "src/two/script": "#!/usr/bin/env mypy\n" + tool % 0, 
                 "src/two/mypy": "->" + sys.executable}
        first, second = {"src/one/tool": tool % 1}, {"src/one/mypy": python}
        path = {"PATH": "{project}/src/one:{project}/src/two:/usr/bin:/bin"}
        self.way = {"scenario": "steps.json"}
        shell = PROTECTED and "started /bin/sh, which .* cannot follow"
        for run, change, unstored in (
            (["tool", "$0"], first, ""), (["tool", "$0"], {"src/two/tool": tool % 1}, ""), (["env", "tool", "$0"], first, ""),
            (["/usr/bin/env", "PATH={project}/src/one:{project}/src/two", "tool", "$0"], first, ""),
            (["/bin/sh", "-c", "tool 0"], first, ""), (["/bin/sh", "-c", 'tool "$0"', "$0"], first, shell),
            (["script", "$0"], second, ""), (["{project}/src/two/script", "$0"], second, ""),
        ):
            self.case("", change, {**files, **self.steps({"run": run, "env": path, "take": [""]}), "r.rf": RULE.replace("0..5", "0..0")},
                      resident=(False,), unstored=unstored)

    @unittest.skipUnless(PROTECTED, "only macOS protects programs")
    def test_a_program_that_cannot_be_followed(self):
        self.way = {"scenario": "steps.json"}
        self.case("", None, self.steps({"run": ["/bin/echo", "$0"], "take": [""]}), unstored="started /bin/echo, which Proof Harness cannot follow")


@unittest.skipIf(missing("node"), "requires Node")
class Node(Case):
    def test_node_notices_what_was_missing_or_there(self):
        add = Case.add
        for app, name in (
            ("exports.f = n => { try { return n + +fs.readFileSync(D + '/x', 'utf8'); } catch { return n; } };\n", "src/x"),
            ("exports.f = n => n + fs.existsSync(D + '/x');\n", "src/x"),
            ("exports.f = n => n + !!fs.statSync(D + '/x', { throwIfNoEntry: false });\n", "src/x"),
            ("exports.f = async n => n + await fs.promises.access(D + '/x').then(() => 1, () => 0);\n", "src/x"),
            ("exports.f = n => new Promise(done => fs.stat(D + '/x', e => done(n + !e)));\n", "src/x"),
            ("exports.f = n => n + fs.readdirSync(D).length - 1;\n", "src/x"),
            ("exports.f = async n => n + (await fs.promises.readdir(D)).length - 1;\n", "src/x"),
            ("let off = 0; try { off = require('./local'); } catch {}\nexports.f = n => n + off;\n", "src/local.js"),
            ("let off = 0; try { off = require('./local'); } catch {}\nexports.f = n => n + off;\n", "src/local/index.js"),
            ("exports.f = n => import('./local.mjs').then(m => n + m.default, () => n);\n", "src/local.mjs"),
        ):
            def change(root, name=name):
                (root / name).parent.mkdir(exist_ok=True)
                text = "export default 1;" if name.endswith("mjs") else "module.exports = 1;" if name.endswith("js") else "1"
                (root / name).write_text(text)
            self.case(app, change, language="cjs")
        self.case("exports.f = n => n + !fs.existsSync(D + '/x');\n", Case.drop("src/x"), {"src/x": "1"}, language="cjs")

    def test_node_follows_what_it_starts(self):
        self.case("exports.f = n => n + +require('node:child_process').execFileSync(process.execPath, [D + '/x']);\n",
                  Case.add("src/x", "console.log(1)"), {"src/x": "console.log(0)"}, language="cjs")
        self.case("const { Worker } = require('node:worker_threads');\nexports.f = n => new Promise(done => new Worker("
                  "`require('node:worker_threads').parentPort.postMessage(+require('node:fs').readFileSync('src/x'))`, { eval: true })"
                  ".on('message', x => done(n + x)));\n", Case.add("src/x"), {"src/x": "0"}, language="cjs")
        for run in ("require('node:child_process').execFileSync('cat', [D + '/x'])",
                    "require('node:child_process').execSync('cat ' + D + '/x')"):
            app = f"exports.f = n => n + +{run};\n"
            self.case(app, Case.add("src/x"), {"src/x": "0"}, language="cjs", unstored=PROTECTED and "started /bin/.* cannot follow")
        self.case("const net = require('node:net');\nexports.f = n => new Promise(done => { const s = net.createServer(c => c.end())"
                  ".listen(0, '127.0.0.1', () => net.connect(s.address().port, '127.0.0.1')"
                  ".on('close', () => s.close(() => done(n))).resume()); });\n", None, language="cjs", unstored=NETWORK)


@unittest.skipIf(missing("ruby"), "requires Ruby")
class Ruby(Case):
    def test_ruby_notices_what_was_missing_or_there(self):
        for app, name in (
            ("def f(n)\n  n + File.read(D + '/x').to_i\nrescue Errno::ENOENT\n  n\nend\n", "src/x"),
            ("def f(n)\n  n + IO.read(D + '/x').to_i\nrescue Errno::ENOENT\n  n\nend\n", "src/x"),
            ("def f(n)\n  n + open(D + '/x').read.to_i\nrescue Errno::ENOENT\n  n\nend\n", "src/x"),
            ("def f(n) = n + (File.exist?(D + '/x') ? 1 : 0)\n", "src/x"),
            ("def f(n) = n + (test(?f, D + '/x') ? 1 : 0)\n", "src/x"),
            ("require 'pathname'\ndef f(n) = n + (Pathname(D + '/x').exist? ? 1 : 0)\n", "src/x"),
            ("def f(n) = n + Dir.children(D).size - 1\n", "src/x"),
            ("def f(n) = n + Dir[D + '/*.txt'].size\n", "src/x.txt"),
            ("def f(n) = n + Dir.glob('*.txt', base: D).size\n", "src/x.txt"),
            ("begin\n  require_relative 'local'\nrescue LoadError\n  OFF = 0\nend\ndef f(n) = n + OFF\n", "src/local.rb"),
        ):
            self.case(app, Case.add(name, "OFF = 1\n" if name.endswith(".rb") else "1"), language="rb")
        self.case("def f(n) = n + (File.exist?(D + '/x') ? 0 : 1)\n", Case.drop("src/x"), {"src/x": "1"}, language="rb")

    def test_ruby_refuses_what_it_cannot_follow(self):
        for run in ("`cat #{D}/x`", "IO.popen(['cat', D + '/x'], &:read)", "Open3.capture2('cat', D + '/x')[0]"):
            app = f"require 'open3'\ndef f(n) = n + {run}.to_i\n"
            self.case(app, Case.add("src/x"), {"src/x": "0"}, language="rb", unstored=PROTECTED and "started /bin/.* cannot follow")
        self.case("require 'socket'\nS = TCPServer.new('127.0.0.1', 0)\ndef f(n)\n"
                  "  TCPSocket.new('127.0.0.1', S.addr[1]).close\n  n\nend\n", None, language="rb", unstored=NETWORK)


@unittest.skipIf(missing("php"), "requires PHP")
class Php(Case):
    def test_php_notices_what_was_missing_or_there(self):
        for app, name in (
            ("function f(int $n): int { return $n + (int) file_exists(__DIR__ . '/x'); }\n", "src/x"),
            ("function f(int $n): int { return $n + (int) @file_get_contents(__DIR__ . '/x'); }\n", "src/x"),
            ("function f(int $n): int { return $n + count(scandir(__DIR__)) - 3; }\n", "src/x"),
            ("function f(int $n): int { return $n + count(glob(__DIR__ . '/*.txt')); }\n", "src/x.txt"),
            ("function f(int $n): int { return $n + (int) @include __DIR__ . '/x.php'; }\n", "src/x.php"),
        ):
            self.case(app, Case.add(name, "<?php return 1;" if name.endswith("php") else "1"), language="php")
        self.case("function f(int $n): int { return $n + (int) file_get_contents(__DIR__ . '/x'); }\n",
                  Case.add("src/x"), {"src/x": "0"}, language="php")

    def test_php_follows_only_what_it_can(self):
        self.case("function f(int $n): int { return $n + (int) shell_exec('cat ' . __DIR__ . '/x'); }\n",
                  Case.add("src/x"), {"src/x": "0"}, language="php", unstored=PROTECTED and "started /bin/cat, which .* cannot follow")
        self.case("function f(int $n): int { $t = tempnam(sys_get_temp_dir(), 'q'); file_put_contents($t, $n); "
                  "$n = (int) file_get_contents($t); unlink($t); return $n; }\n", Case.add("src/other"), language="php", stale=False)


# Each of these once kept a pass after its change.
PY, JS, RB, PHP = "def f(n): return n * K\n", "exports.f = n => n * K;\n", "def f(n) = n * K\n", "function f(int $n): int { return $n * K; }\n"
VERSIONS, LINK, TURNED = {"src/v1/k": "1", "src/v2/k": "2"}, {"src/cur": "->v1"}, {"src/cur": "->v2"}
KEPT = {"src/k": "1"}, {"src/k": "2"}
HELPER = {"src/helper.py": "import pathlib\ndef work(n): return n * int(pathlib.Path(__file__).with_name('k').read_text())\n"}
SCRIPT = {"src/run": "#!/usr/bin/env python3\nimport pathlib\nprint(pathlib.Path(__file__).with_name('k').read_text())\n"}
FOUND = {
    "py": {
        "a link to code": ("from plug import mod\ndef f(n): return n * mod.K\n",
                           {"src/v1/mod.py": "K = 1\n", "src/v2/mod.py": "K = 2\n", "src/plug": "->v1"}, {"src/plug": "->v2"}),
        "a link to data": ("K = int((D / 'cur/k').read_text())\n" + PY, {**VERSIONS, **LINK}, TURNED),
        "realpath": ("K = int(os.path.realpath(D / 'cur')[-1])\n" + PY, {**VERSIONS, **LINK}, TURNED),
        "a process pool": ("from concurrent.futures import ProcessPoolExecutor\nfrom helper import work\nP = None\n"
                           "def f(n):\n    global P\n    P = P or ProcessPoolExecutor(1)\n    return P.submit(work, n).result()\n",
                           {**KEPT[0], **HELPER}, KEPT[1]),
        "multiprocessing": ("import multiprocessing as mp\nfrom helper import work\ndef f(n):\n"
                            "    with mp.get_context('spawn').Pool(1) as p: return p.apply(work, (n,))\n",
                            {**KEPT[0], **HELPER}, KEPT[1]),
        "a fork server": ("import multiprocessing as mp\nfrom helper import work\ndef f(n):\n"
                          "    with mp.get_context('forkserver').Pool(1) as p: return p.apply(work, (n,))\n",
                          {**KEPT[0], **HELPER}, KEPT[1]),
        "a script that env runs": ("import subprocess\ndef f(n): return n * int(subprocess.check_output([D / 'run']))\n",
                                   {**KEPT[0], **SCRIPT}, KEPT[1]),
        "a plain line for the shell": ("def f(n): return n * int(os.popen(f\"env A=1 '{D}/run'\").read())\n",
                                       {**KEPT[0], **SCRIPT}, KEPT[1]),
        "find_spec": ("import importlib.util\nK = 1 if importlib.util.find_spec('plugin') is None else 2\n" + PY, {},
                      {"src/plugin.py": ""}),
        "dir_fd": ("d = os.open(D / 'data', os.O_RDONLY)\nK = int(os.read(os.open('k', os.O_RDONLY, dir_fd=d), 9))\n" + PY,
                   {"src/data/k": "1"}, {"src/data/k": "2"}),
        "a link from a temporary folder": ("import tempfile, shutil\nt = tempfile.mkdtemp()\nos.symlink(D / 'data', t + '/d')\n"
                                           "K = int(open(t + '/d/k').read())\nshutil.rmtree(t)\n" + PY,
                                           {"src/data/k": "1"}, {"src/data/k": "2"}),
        "a package in a virtual environment": ("import sys; sys.path.append(str(D / 'env/lib/python3/site-packages'))\nfrom lib import K\n" + PY,
                                               {"src/env/lib/python3/site-packages/lib.py": "K = 1"},
                                               {"src/env/lib/python3/site-packages/lib.py": "K = 2"}),
        "sqlite attach": ("import sqlite3\nd = sqlite3.connect(':memory:')\nd.execute('attach ? as o', (str(D / 'o.db'),))\n"
                          "K = 1 + d.execute('select count(*) from o.sqlite_master').fetchone()[0]\n" + PY,
                          {"src/o.db": ""}, {"src/o.db": "a database"}),
    },
    "cjs": {
        "a link to data": ("const K = +fs.readFileSync(D + '/cur/k');\n" + JS, {**VERSIONS, **LINK}, TURNED),
        "readlink": ("const K = +fs.readlinkSync(D + '/cur').slice(-1);\n" + JS, {**VERSIONS, **LINK}, TURNED),
        "a package's main": ("const { K } = require('./lib');\n" + JS,
                             {"src/lib/package.json": '{"main":"a.js"}', "src/lib/a.js": "exports.K = 1", "src/lib/b.js": "exports.K = 2"},
                             {"src/lib/package.json": '{"main":"b.js"}'}),
        "a package's imports": ("const { K } = require('#c');\n" + JS,
                                {"src/package.json": '{"imports":{"#c":"./a.js"}}', "src/a.js": "exports.K = 1", "src/b.js": "exports.K = 2"},
                                {"src/package.json": '{"imports":{"#c":"./b.js"}}'}),
        "a linked package": ("const { K } = require('lib');\n" + JS,
                             {"a/index.js": "exports.K = 1", "b/index.js": "exports.K = 2", "src/node_modules/lib": "->../../a"},
                             {"src/node_modules/lib": "->../../b"}),
        "a generated package": ("const { K } = require('lib');\n" + JS,
                                {"src/node_modules/lib/index.js": "exports.K = require('.gen/client').K", "src/node_modules/.gen/client.js": "exports.K = 1"},
                                {"src/node_modules/.gen/client.js": "exports.K = 2"}),
        "require.resolve": ("let K = 2; try { require.resolve('./plug'); } catch { K = 1; }\n" + JS, {}, {"src/plug.js": ""}),
        "loadEnvFile": ("process.loadEnvFile(D + '/.env'); const K = +process.env.KK;\n" + JS, {"src/.env": "KK=1\n"}, {"src/.env": "KK=2\n"}),
        "cpSync": ("const t = fs.mkdtempSync(require('node:os').tmpdir() + '/q'); fs.cpSync(D + '/data', t + '/d', { recursive: true });\n"
                   "const K = +fs.readFileSync(t + '/d/k'); fs.rmSync(t, { recursive: true });\n" + JS,
                   {"src/data/k": "1"}, {"src/data/k": "2"}),
        "openAsBlob": ("exports.f = async n => n * +(await (await fs.openAsBlob(D + '/k')).text());\n", *KEPT),
        "node:sqlite": ("const { DatabaseSync } = require('node:sqlite'); const d = new DatabaseSync(D + '/o.db');\n"
                        "const K = 1 + d.prepare('select count(*) c from sqlite_master').get().c;\n" + JS,
                        {"src/o.db": ""}, {"src/o.db": "a database"}),
    },
    "rb": {
        "a link to data": ("K = File.read(D + '/cur/k').to_i\n" + RB, {**VERSIONS, **LINK}, TURNED),
        "readlink": ("K = File.readlink(D + '/cur')[-1].to_i\n" + RB, {**VERSIONS, **LINK}, TURNED),
        "an earlier folder on the load path": ("$LOAD_PATH.unshift(D + '/a', D + '/b'); require 'conf'\n" + RB,
                                               {"src/a/x": "", "src/b/conf.rb": "K = 1"}, {"src/a/conf.rb": "K = 2"}),
        "copy_stream": ("require 'stringio'; s = StringIO.new; IO.copy_stream(D + '/k', s); K = s.string.to_i\n" + RB, *KEPT),
        "sysopen": ("K = IO.new(IO.sysopen(D + '/k')).read.to_i\n" + RB, *KEPT),
        "File::Stat": ("K = File::Stat.new(D + '/k').size\n" + RB, KEPT[0], {"src/k": "12"}),
        "an installed gem": ("$LOAD_PATH.unshift(D + '/vendor/bundle/ruby/3.4.0/gems/lib-1.0/lib'); require 'lib'\n" + RB,
                             {"src/vendor/bundle/ruby/3.4.0/gems/lib-1.0/lib/lib.rb": "K = 1"},
                             {"src/vendor/bundle/ruby/3.4.0/gems/lib-1.0/lib/lib.rb": "K = 2"}),
    },
    "php": {
        "a folder that Composer maps": ("define('K', (require __DIR__ . '/vendor/autoload.php')());\n" + PHP,
                                        {"src/vendor/autoload.php": "<?php return fn() => require __DIR__ . '/' . require __DIR__ . '/composer/map.php';",
                                         "src/vendor/composer/map.php": "<?php return '../a/k.php';",
                                         "src/a/k.php": "<?php return 1;", "src/b/k.php": "<?php return 2;"},
                                        {"src/vendor/composer/map.php": "<?php return '../b/k.php';"}),
        "a compiled template": ("const T = __DIR__ . '/t', C = __DIR__ . '/c';\ndefine('K', (int) file_get_contents(filemtime(T) > filemtime(C) ? T : C));\n" + PHP,
                                {"src/t": "1", "src/c": "1"}, lambda root: ((root / "src/t").write_text("2"), os.utime(root / "src/t", (2**31, 2**31)))),
    },
}


class Found(Case):
    def each(self, language, command):
        if missing(command):
            self.skipTest(f"requires {command}")
        for name, (app, files, change) in FOUND[language].items():
            with self.subTest(name):
                if name == "node:sqlite" and subprocess.run(["node", "-e", "require('node:sqlite')"], capture_output=True).returncode:
                    self.skipTest("requires a newer Node")
                self.case(app, change, files, language=language, resident=(False,))

    def test_python(self):
        self.each("py", "python3")

    def test_node(self):
        self.each("cjs", "node")

    def test_ruby(self):
        self.each("rb", "ruby")

    def test_php(self):
        self.each("php", "php")


class Beside(Case):
    """An application can make files of its own beside its code and remove them again."""

    def test_a_temporary_file_is_not_a_change(self):
        app = "import tempfile\nK = len(list(D.glob('*.txt'))) + 1\ndef f(n):\n    with tempfile.NamedTemporaryFile(dir=D): return n * K\n"
        self.case(app, Case.add("src/x.txt"))
        self.case(app, Case.add("src/x"), stale=None)

    def test_a_database_that_keeps_a_log_beside_it(self):
        def prepare(root):
            with closing(sqlite3.connect(root / "src/o.db")) as db:
                db.executescript("pragma journal_mode=wal; create table t(k); insert into t values (1)")

        def change(root):
            with closing(sqlite3.connect(root / "src/o.db")) as db, db:
                db.execute("update t set k = 2")
        self.case("import sqlite3\ndef f(n):\n    db = sqlite3.connect(D / 'o.db')\n    K = db.execute('select k from t').fetchone()[0]\n"
                  "    db.close()\n    return n * K\n", change, prepare=prepare)

    def test_a_file_of_somebody_else_is_a_change(self):
        def prepare(root):
            def add():
                while not (root / "src/own").exists():
                    sleep(0.01)
                (root / "src/x.txt").write_text("")
            Thread(target=add, daemon=True).start()
        for later in "", "[p.read_text() for p in D.glob('*.txt')]\n":  # The application can also open that file itself.
            self.case("import time\nK = len(list(D.glob('*.txt'))) + 1\n"
                      "(D / 'own').write_text(''); time.sleep(0.5); (D / 'own').unlink()\n" + later + PY,
                      None, prepare=prepare, resident=(False,), once=True, unstored="/src changed while")


S = "import shutil, tempfile\nS = str(D / 's')\ndef rd(p): return int(open(p).read())\n"
TEMPORARY = S + "t = tempfile.mkdtemp()\n"
SETS = {"src/s/v1/k": "0", "src/s/v2/k": "1"}, {"src/s/v2/k": "2"}
ONE = {"src/s/k": "1"}, {"src/s/k": "2"}
FOLDER = {"src/s/data/k": "1"}
LEFT = "left .* behind|led elsewhere|changed while"
WHOLE = "moved or copied the folder"


class Names(Case):
    """A name can lead somewhere else while the application runs."""

    def test_a_link_that_changes_is_followed_again(self):
        for app, files, change in (
            (TEMPORARY + "K = 0\nfor v in 'v1', 'v2':\n    os.symlink(S + '/' + v, t + '/c'); K += rd(t + '/c/k'); os.unlink(t + '/c')\n"
             "shutil.rmtree(t)\n", *SETS),
            (TEMPORARY + "p = t + '/c/k'\ntry: rd(p)\nexcept OSError: os.symlink(S, t + '/c')\nK = rd(p)\nshutil.rmtree(t)\n", *ONE),
            (TEMPORARY + "os.mkdir(t + '/c'); open(t + '/c/x', 'w').close(); shutil.rmtree(t + '/c'); os.symlink(S, t + '/c')\n"
             "K = rd(t + '/c/k')\nshutil.rmtree(t)\n", *ONE),
            # Another process changes the link. Then a link is renamed, and moved with its folder.
            (TEMPORARY + "import subprocess, sys\nos.symlink(S + '/v1', t + '/c'); K = rd(t + '/c/k')\n"
             "subprocess.run([sys.executable, '-c', 'import os, sys; os.unlink(sys.argv[2]); os.symlink(*sys.argv[1:])', "
             "S + '/v2', t + '/c'], check=True)\nK += rd(t + '/c/k')\nshutil.rmtree(t)\n", *SETS),
            (TEMPORARY + "for v in 'v1', 'v2': os.mkdir(t + '/' + v); os.symlink(S + '/' + v, t + '/' + v + '/c')\n"
             "K = rd(t + '/v1/c/k'); shutil.rmtree(t + '/v1'); os.rename(t + '/v2', t + '/v1'); K += rd(t + '/v1/c/k')\nshutil.rmtree(t)\n", *SETS),
        ):
            self.case(app + PY, change, files, resident=(False,))

        self.case(S + "def cur(v): os.unlink(S + '/cur'); os.symlink(v, S + '/cur')\n"
                  "K = rd(S + '/cur/k'); cur('v2'); K += rd(S + '/cur/k'); cur('v1')\n" + PY, SETS[1], {**SETS[0], "src/s/cur": "->v1"},
                  resident=(False,), unstored="cur changed while the proof ran")

    def test_files_that_change_places_are_followed(self):
        """Each file is read under the other's name."""
        call = "renamex_np(a, b, 2)" if sys.platform == "darwin" else "renameat2(-100, a, -100, b, 2)"
        self.case(S + "import ctypes\nlibc = ctypes.CDLL(None)\na, b = ((S + '/' + v + '/k').encode() for v in ('v1', 'v2'))\n"
                  f"assert not libc.{call}\nK = rd(a)\nassert not libc.{call}\n" + PY, SETS[1], SETS[0], resident=(False,), unstored=None)

    def test_a_missing_folder_says_nothing_about_a_file(self):
        self.case(S + "try: rd(S + '/none/../k')\nexcept OSError: pass\ntry: K = rd(S + '/k'); os.remove(S + '/k')\nexcept OSError: K = 9\n" + PY,
                  None, ONE[0], unstored=LEFT, once=True, resident=(False,))

    def test_a_dangling_link_is_there(self):
        for app, files in (
            ("K = 1 if os.path.islink(S + '/lock') else 2\nif K == 1: os.unlink(S + '/lock')\n", {"src/s/lock": "->host.123"}),
            ("K = 1 if os.readlink(S + '/cur') == 'gone1' else 2\nos.unlink(S + '/cur'); os.symlink('gone2', S + '/cur')\n",
             {"src/s/cur": "->gone1"}),
            ("K = 2 if os.path.lexists(S + '/cur') else 1\nif K == 1: os.symlink(S + '/k', S + '/cur'); rd(S + '/cur')\n", ONE[0]),
        ):
            self.case(S + app + PY, None, files, unstored=LEFT, once=True, resident=(False,))

    def test_a_folder_that_moves_is_never_followed(self):
        for app in ("t = tempfile.mkdtemp(); shutil.move(S + '/data', t + '/d'); K = rd(t + '/d/k'); shutil.move(t + '/d', S + '/data'); os.rmdir(t)",
                    "os.rename(S + '/data', S + '/busy'); K = rd(S + '/busy/k'); os.rename(S + '/busy', S + '/data')"):
            self.case(S + f"if os.path.isdir(S + '/data'):\n    {app}\n" + PY, None, FOLDER, unstored=WHOLE, resident=(False,))
        if sys.platform == "darwin":
            self.case(S + "import ctypes\nif os.path.isdir(S + '/data'):\n    t = tempfile.mkdtemp()\n"
                      "    ctypes.CDLL(None).clonefile((S + '/data').encode(), (t + '/d').encode(), 0); K = rd(t + '/d/k'); shutil.rmtree(t)\n" + PY,
                      None, FOLDER, unstored=WHOLE, resident=(False,))

    def test_a_file_that_is_only_asked_about(self):
        both = lambda root: (root / "src/s/b").hardlink_to(root / "src/s/k")
        apart = lambda root: ((root / "src/s/b").unlink(), (root / "src/s/b").write_text("1"))
        self.case(S + "K = os.stat(S + '/k').st_nlink\n" + PY, both, ONE[0], resident=(False,))
        self.case(S + "K = 1 if os.path.samefile(S + '/k', S + '/b') else 2\n" + PY, apart, ONE[0], resident=(False,), prepare=both)
        if sys.platform == "darwin":
            run = lambda *words: lambda root: subprocess.run([*words, root / "src/s/k"], check=True)
            self.case(S + "K = 1 if os.access(S + '/k', os.R_OK) else 2\n" + PY, run("chmod", "+a", "everyone deny read"), ONE[0], resident=(False,))
            self.case(S + "K = 1 if os.access(S + '/k', os.W_OK) else 2\n" + PY, run("chflags", "uchg"), ONE[0], resident=(False,))
            many = {f"src/s/f{i}": "" for i in range(9)}
            self.case(S + "K = 1 if os.path.getsize(S) < 200 else 2\n" + PY, many, ONE[0], resident=(False,))
            self.case("const K = fs.realpathSync.native(D + '/S').endsWith('s') ? 1 : 2;\n" + JS,
                      lambda root: (root / "src/s").rename(root / "src/S"), ONE[0], language="cjs", resident=(False,))

    def test_the_source_of_old_bytecode_counts_as_read(self):
        def prepare(root):
            os.utime(root / "src/s/helper.py", (1, 1))
            subprocess.run(["python3", "-m", "py_compile", root / "src/s/helper.py"], check=True)

        self.case("import subprocess, sys\nK = int(subprocess.check_output([sys.executable, '-E', D / 's/m.py']))\n" + PY, {"src/s/helper.py": "K = 2\n"},
                  {"src/s/m.py": "import helper\nprint(helper.K)\n", "src/s/helper.py": "K = 1\n"}, resident=(False,), prepare=prepare)

    def test_a_project_among_installed_packages_is_followed(self):
        self.case("K = int((D / 'k').read_text())\n" + PY, KEPT[1], KEPT[0], resident=(False,), place="lib/python3/site-packages/mine")

    def test_a_host_name(self):
        self.case("import socket\ndef f(n): return n * len(socket.getaddrinfo('localhost', 80)) ** 0\n", None, resident=(False,),
                  unstored="" if sys.platform == "linux" else "connected to .*mDNSResponder, which it did not open|" + NETWORK)

    @unittest.skipIf(sys.platform != "linux" or os.geteuid(), "requires root on Linux")
    def test_the_users_own_files_in_a_folder_of_the_system(self):
        for name in "/etc/proof-harness-test.conf", "/usr/share/proof-harness-test.conf":
            file = Path(name)
            self.addCleanup(file.unlink, missing_ok=True)
            file.write_text("1")
            self.case(f"K = int(open({name!r}).read())\n" + PY, lambda root, file=file: file.write_text("2"), resident=(False,))


C_LIBRARY = "libk.dylib" if sys.platform == "darwin" else "libk.so"
ORIGIN = "@loader_path" if sys.platform == "darwin" else "$ORIGIN"
OPEN = f"import ctypes\nl = ctypes.CDLL(str(D / 'libg.so')); K = l.g()\n"


@unittest.skipIf(missing("cc"), "requires a C compiler")
class Libraries(Case):
    def build(self, source, out, *options):
        shared = "-dynamiclib" if sys.platform == "darwin" else "-shared"
        subprocess.run(["cc", *([shared, "-fPIC"] if out.suffix else []), "-w", "-xc", "-", "-o", out, *options],
                       input=source, text=True, check=True)

    def libraries(self, *places, link=None, needs=True):
        """libg needs libk, which exists in v1 and v2."""
        def prepare(root):
            for name in "v1", "v2", "x":
                (root / "src" / name).mkdir()
            for name in "12":
                self.build(f"int k(void) {{ return {name}; }}", root / f"src/v{name}" / C_LIBRARY,
                           *(["-install_name", "@rpath/libk.dylib"] if sys.platform == "darwin" else []))
            if link:
                (root / "src/cur").symlink_to(link)
            self.build("int k(void); int g(void) { return k(); }", root / "src/libg.so", f"-L{root}/src/v1", "-lk",
                       *(f"-Wl,-rpath,{ORIGIN}/{place}" for place in places))
        return prepare

    def test_a_library_that_another_library_needs(self):
        copy = lambda to: lambda root: shutil.copy(root / "src/v2" / C_LIBRARY, root / "src" / to / C_LIBRARY)
        self.case(OPEN + PY, copy("x"), prepare=self.libraries("x", "v1"), resident=(False,))
        self.case(OPEN + PY, copy("v1"), prepare=self.libraries("v1"), resident=(False,))
        self.case(OPEN + PY, TURNED, prepare=self.libraries("cur", link="v1"), resident=(False,))
        self.case(OPEN + "import _ctypes; _ctypes.dlclose(l._handle)\n" + PY, copy("v1"), prepare=self.libraries("v1"), resident=(False,))

    def test_a_library_that_does_not_load_stores_nothing(self):
        self.case("import ctypes\ntry: K = ctypes.CDLL(str(D / 'libg.so')).g()\nexcept OSError: K = 1\n" + PY, None,
                  prepare=lambda root: (self.libraries("v1")(root), (root / "src/v1" / C_LIBRARY).unlink()),
                  unstored="could not load .*libg.so", resident=(False,))

    @unittest.skipUnless(sys.platform == "linux", "only Linux lets code call the kernel itself")
    def test_a_library_that_calls_the_kernel_itself_stores_nothing(self):
        for code, mark in tracking.DIRECT.items():
            for held in mark, mark[1:]:
                text = "".join(f"\\{byte:03o}" for byte in held)
                with self.subTest(code=code, held=held):
                    self.case(OPEN + PY, None, resident=(False,), unstored=code + " calls the kernel itself" if held == mark else "",
                              prepare=lambda root: self.build(f'const char mark[] = "{text}"; int g(void) {{ return 1; }}', root / "src/libg.so"))

    def test_the_program_of_a_script(self):
        def prepare(root):
            for name in "12":
                self.build(f'#include <stdio.h>\nint main(void) {{ puts("{name}"); }}', root / f"src/i{name}")
            self.write(root, {"src/cur": "->i1", "src/tool": f"#!{root}/src/cur\n"})

        app = "import subprocess\nK = int(subprocess.check_output([D / 'tool']))\n" + PY
        self.case(app, lambda root: (root / "src/i2").replace(root / "src/i1"), prepare=prepare, resident=(False,))
        self.case(app, {"src/cur": "->i2"}, prepare=prepare, resident=(False,))


# Signals on a small stack, threads and forks, with every errno checked. The tracker must not show.
QUIET = r"""
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <unistd.h>
static volatile int hits, bad;
static void check(int ok) { if (!ok) bad = 1; }
static void ask(const char *there, const char *none) {
    struct stat at;
    errno = 77; check(stat(there, &at) == 0 && errno == 77);
    errno = 77; check(stat(none, &at) == -1 && errno == ENOENT);
    errno = 77; int file = open(there, O_RDONLY); check(file >= 0 && errno == 77); close(file);
    errno = 77; check(access(none, F_OK) == -1 && errno == ENOENT);
}
static void handle(int number) {
    int kept = errno; char name[32] = "none/a"; name[5] += hits++ % 26;
    ask("k", name); errno = kept;
}
static void *work(void *id) {
    for (int i = 0; i < ROUNDS; i++) {
        char name[64]; snprintf(name, sizeof name, "none/%d-%d", (int)(long)id, i);
        ask("k", name);
        if (i % 40 == 0) {
            pid_t child = i % 80 ? fork() : vfork();
            if (!child) {
                if (i % 80) { ask("k", name); _exit(bad); }
                execl("child", "child", "child", (char *)0); _exit(9);
            }
            int state; while (waitpid(child, &state, 0) < 0 && errno == EINTR); check(state == 0);
        }
    }
    return 0;
}
int main(int count, char **words) {
    if (count > 1 && !strcmp(words[1], "child")) { ask("k", "none/child"); return bad; }
    size_t size = atoi(words[1]), page = getpagesize();
    char *low = mmap(0, page + (1 << 20), PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    mprotect(low, page, PROT_NONE);
    stack_t stack = {.ss_sp = low + page, .ss_size = size};
    if (sigaltstack(&stack, 0)) { puts("refused"); return 0; }
    struct sigaction action = {.sa_handler = handle, .sa_flags = SA_ONSTACK | SA_RESTART};
    sigaction(SIGUSR1, &action, 0); sigaction(SIGALRM, &action, 0);
    raise(SIGUSR1);
    struct itimerval every = {{0, 300}, {0, 300}}; setitimer(ITIMER_REAL, &every, 0);
    pthread_t threads[4]; pthread_attr_t small; pthread_attr_init(&small); pthread_attr_setstacksize(&small, 65536);
    sigset_t alarm; sigemptyset(&alarm); sigaddset(&alarm, SIGALRM); pthread_sigmask(SIG_BLOCK, &alarm, 0);
    for (long i = 0; i < 4; i++) pthread_create(threads + i, &small, work, (void *)i);
    pthread_sigmask(SIG_UNBLOCK, &alarm, 0);
    work((void *)9);
    for (int i = 0; i < 4; i++) pthread_join(threads[i], 0);
    memset(&every, 0, sizeof every); setitimer(ITIMER_REAL, &every, 0);
    puts(bad ? "2" : hits > 1 ? "1" : "3");
}
"""


CPU = Path("/proc/cpuinfo").read_text(errors="replace") if sys.platform == "linux" else ""


@unittest.skipIf(missing("cc"), "requires a C compiler")
class Quiet(Case):
    @unittest.skipIf("VirtualApple" in CPU, "Apple's emulator crashes this program on its own, also without Proof Harness")
    def test_signals_threads_and_forks_see_no_difference(self):
        def prepare(root):
            (root / "src/k").write_text("1")
            subprocess.run(["cc", "-O1", "-w", "-pthread", "-DROUNDS=400", "-xc", "-", "-o", root / "src/child"], input=QUIET, text=True, check=True)

        # The smallest stacks that the C library offers.
        sizes = (32768,) if sys.platform == "darwin" else (16384, 8192)
        for size in sizes:
            app = f"import subprocess\nK = int(subprocess.check_output(['./child', '{size}'], cwd=D))\n" + PY
            self.case(app, {"src/k": "12"}, prepare=prepare, resident=(False,), stale=None)

    def test_a_full_log_stores_nothing(self):
        self.case("import mmap, struct\nwith open(os.environ['PROOF_HARNESS_FILES'], 'r+b') as log, mmap.mmap(log.fileno(), 0) as page:\n"
                  "    struct.pack_into('<Q', page, 8, len(page) - 300)\nfor i in range(99): os.path.exists(D / str(i))\ndef f(n): return n\n",
                  None, unstored="too many files")

    def test_a_pipe_is_never_opened(self):
        """Reading a pipe for the log would wait for ever."""
        self.case("import tempfile, shutil, threading\nt = tempfile.mkdtemp(); p = t + '/p'; os.mkfifo(p)\n"
                  "w = threading.Thread(target=lambda: open(p, 'w').write('1')); w.start(); K = int(open(p).read()); w.join()\nshutil.rmtree(t)\n" + PY,
                  Case.add("other.py"), stale=False, resident=(False,))
        self.case("import subprocess\nK = 1\ntry: subprocess.run([D / 'p'])\nexcept OSError: pass\nassert os.path.exists(D / 'p')\n" + PY, None,
                  prepare=lambda root: (os.mkfifo(root / "src/p"), (root / "src/p").chmod(0o755)), resident=(False,),
                  unstored="which is not a file|which Proof Harness cannot follow")  # An emulator can start it.

    def test_a_file_that_is_read_in_the_background(self):
        source = ("#include <aio.h>\n#include <fcntl.h>\n#include <stdio.h>\nint main(void) {\n    char text[9] = {0};\n"
                  "    struct aiocb read = {.aio_fildes = open(\"k\", O_RDONLY), .aio_buf = text, .aio_nbytes = 8};\n"
                  "    const struct aiocb *all[] = {&read};\n    if (!aio_read(&read)) aio_suspend(all, 1, 0);\n    puts(text);\n}\n")
        build = lambda root: subprocess.run(["cc", "-w", "-xc", "-", "-o", root / "src/child"], input=source, text=True, check=True)
        self.case("import subprocess\nK = int(subprocess.check_output(['./child'], cwd=D))\n" + PY, {"src/k": "2"}, {"src/k": "1"},
                  prepare=build, resident=(False,))


if __name__ == "__main__":
    unittest.main()
