"""What a gate started must be gone however it ended, and nothing else may be touched."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from . import keeper
from .keeper import PREFIX, Keeper

ROOT = Path(__file__).resolve().parents[1]


class Leftovers(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def alive(self, pid):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    def test_a_killed_gate_leaves_no_process_container_or_folder(self):
        # The stand-in for Docker keeps one file for each container.
        self.write(self.root / "bin/docker", f'#!/bin/sh\nshift 2\nrm "{self.root}/$1"\n')
        (self.root / "bin/docker").chmod(0o755)
        held, freed, folder = PREFIX + "1", PREFIX + "2", self.root / (PREFIX + "work")
        self.write(folder / "app.py", "import time; time.sleep(60)")
        for name in (held, freed, "other-postgres-1"):
            (self.root / name).touch()
        code = f"""import subprocess, sys, time
sys.path.insert(0, {str(ROOT)!r})
from benchmark.keeper import Keeper
keeper = Keeper()
child = subprocess.Popen(["sleep", "60"], start_new_session=True)
# The application moved this one to a group that nobody named.
moved = subprocess.Popen([sys.executable, "-B", {str(folder / 'app.py')!r}], start_new_session=True, cwd="/")
keeper.hold("group", child.pid)
for name in ({held!r}, {freed!r}, "other-postgres-1"): keeper.hold("container", name)
keeper.hold("folder", {str(folder)!r})
keeper.release("container", {freed!r})
print(child.pid, moved.pid, keeper.process.pid, flush=True)
time.sleep(60)"""
        env = os.environ | {"PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}"}
        with subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, text=True, env=env) as gate:
            child, moved, keeper = map(int, gate.stdout.readline().split())
            self.assertTrue(self.alive(child) and self.alive(moved))
            gate.send_signal(signal.SIGKILL)
        until = time.monotonic() + 20
        while self.alive(keeper) and time.monotonic() < until:
            time.sleep(0.05)
        self.assertFalse(self.alive(keeper))
        self.assertFalse(self.alive(child) or self.alive(moved))
        self.assertFalse(folder.exists())
        self.assertEqual([(self.root / name).exists() for name in (held, freed, "other-postgres-1")], [False, True, True])

    def test_the_gate_clears_up_itself_if_its_keeper_was_killed(self):
        keeper, folder = Keeper(), self.root / (PREFIX + "work")
        folder.mkdir()
        keeper.hold("folder", str(folder))
        child = subprocess.Popen(["sleep", "60"], start_new_session=True)
        keeper.hold("group", child.pid)
        keeper.process.kill()
        keeper.process.wait()
        with self.assertRaisesRegex(ValueError, "the process that clears up after the gate was killed"):
            keeper.hold("container", PREFIX + "1")
        keeper.close()
        self.assertEqual(child.wait(5), -signal.SIGKILL)
        self.assertFalse(folder.exists())

    @contextmanager
    def unsent(self):
        """What would be signalled. Nothing is, so a mistake here cannot stop a program of somebody else."""
        sent = []
        with patch.object(os, "kill", lambda *a: sent.append(("process", *a))), patch.object(os, "killpg", lambda *a: sent.append(("group", *a))):
            yield sent

    def program(self, *command, cwd="/"):
        """A real process that has started, which this test ends by its own handle."""
        child = subprocess.Popen(list(map(str, command)), cwd=cwd, stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline(), "on\n")
        return child.pid

    def test_only_what_runs_from_the_folder_is_stopped(self):
        folder, other = self.root / (PREFIX + "work"), self.root / (PREFIX + "work2")
        code = "import time; print('on', flush=True); time.sleep(60)"
        for place in folder, other:
            self.write(place / "app.py", code)
        shutil.copy(os.path.realpath(sys.executable), folder / "tool")
        self.enterContext(patch.dict(os.environ, PYTHONHOME=sys.base_prefix))
        python = [sys.executable, "-B"]
        inside = {self.program(*python, folder / "app.py"), self.program(*python, "-c", code, cwd=folder),
                  self.program(*python, "../" * 20 + str(folder)[1:] + "/app.py", cwd=self.root), self.program(folder / "tool", "-c", code)}
        for command in ([*python, "-c", code, folder / "app.py"], [*python, "-c", code, f"{folder}/"], ["/bin/sh", "-c", f"echo on; sleep 60; : {folder}"],
                        [*python, other / "app.py"], [*python, other / "app.py", folder / "app.py"], [*python, folder / "../proof-harness-gate-work2/app.py"]):
            self.program(*command)
        self.program(*python, "-c", code, cwd=other)
        with self.unsent() as sent:
            keeper.remove("folder", str(folder))
        self.assertEqual({(kind, sign) for kind, _, sign in sent}, {("process", signal.SIGKILL)})
        self.assertEqual({pid for _, pid, _ in sent}, inside)
        self.assertFalse(folder.exists())
        self.assertTrue(other.exists())

    def test_this_process_and_the_ones_that_started_it_are_never_stopped(self):
        folder = (self.root / (PREFIX + "work")).resolve()
        folder.mkdir()
        table = {number: keeper.Process(parent, os.getuid(), [], [str(folder)]) for number, parent in {
            1: 0, 0: 0, -1: 1, 50: 1, 60: 50, 70: 60, 80: 1}.items()}
        table[90] = keeper.Process(1, os.getuid() + 1, [], [str(folder)])
        with patch.object(keeper, "processes", lambda: table), patch.object(os, "getpid", lambda: 70):
            self.assertEqual(keeper.running(folder), [80])

    def test_a_name_that_is_no_folder_of_a_gate_stops_and_removes_nothing(self):
        link = self.root / (PREFIX + "link")
        link.symlink_to("/")
        with self.unsent() as sent, patch.object(keeper, "processes", side_effect=AssertionError), \
                patch.object(shutil, "rmtree", side_effect=AssertionError):
            for name in "", "/", ".", "..", str(self.root), PREFIX + "work", str(link), str(self.root / (PREFIX + "work") / ".."):
                with self.subTest(name), self.assertRaisesRegex(ValueError, "refused"):
                    keeper.remove("folder", name)
        self.assertEqual(sent, [])

    def test_only_a_group_of_its_own_is_stopped(self):
        with self.unsent() as sent:
            for number in 0, 1, -1, -500, True, None, "", "500", 500.0, os.getpgrp(), os.getpid():
                with self.subTest(number), self.assertRaisesRegex(ValueError, "refused"):
                    keeper.remove("group", number)
            self.assertEqual(sent, [])
            # The rest still goes, and the refusal is told.
            with self.assertRaisesRegex(ValueError, "refused to stop -1"):
                keeper.clear([["group", -1], ["group", 2**30]])
        self.assertEqual(sent, [("group", 2**30, signal.SIGKILL)])

    def test_nothing_starts_after_the_keeper_stopped(self):
        keeper = Keeper()
        keeper.close()
        keeper.release("group", 1)
        with self.assertRaisesRegex(ValueError, "stopped"):
            keeper.hold("group", 1)


if __name__ == "__main__":
    unittest.main()
