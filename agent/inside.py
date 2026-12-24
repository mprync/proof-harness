"""Stop a caller inside the application too, between two steps of its own code.

An application in Python 3.12 or Ruby 3.1, or later, loads adopt/watch/proof_harness_stops when it starts. That counts the steps
of the caller that goes on alone and holds it at the one that is asked for. Everything it needs is in one shared page."""
import ctypes
import mmap
import os
from pathlib import Path
import sys
from threading import Thread
import time

WATCH = Path(__file__).resolve().parent / "adopt/watch"
VARIABLE = "PROOF_HARNESS_STOPS"
# Words of the page: whether the application has loaded the other part, the caller that goes on alone (from 1) or 0, the number
# of that turn, the step to stop it at or 0, how many steps it made, the process and thread that made the last one, and from
# STEPS on what tells each step from all others. proof_harness_stops uses the same places.
LOADED, ALONE, TURN, STOP, MADE, PROCESS, THREAD, STEPS = range(8)
ROOM = 1 << 15
REST = 0.005  # Seconds that a caller has to do what comes after its answer.


_library = ctypes.CDLL(None)


def waits(process, thread):
    """Whether the system says that this thread waits for something."""
    if sys.platform == "linux":
        try:
            with open(f"/proc/{process}/task/{thread}/stat", encoding="ascii", errors="replace") as file:
                return file.read().rpartition(") ")[2][:1] == "S"
        except OSError:
            return False
    out = (ctypes.c_uint32 * 28)()  # A proc_threadinfo, whose pth_run_state is 3 for a thread that waits.
    return _library.proc_pidinfo(process, 15, ctypes.c_uint64(thread), out, 112) == 112 and out[6] == 3


class Inside:
    """The application's own steps. It may never load the other part, and then there are none."""

    def __init__(self, folder, held):
        self.path, self.held = Path(folder) / "stops", held
        self.path.mkdir()
        with open(self.path / "page", "xb+") as file:
            file.truncate(8 * (STEPS + ROOM))
            self.map = mmap.mmap(file.fileno(), 0)
        self.page = memoryview(self.map).cast("q")
        for name in ("held", "0", "1"):
            os.mkfifo(self.path / name)
        self.pipes = {name: os.open(self.path / name, os.O_RDWR) for name in ("held", "0", "1")}
        self.reader = Thread(target=self.read, daemon=True)
        self.reader.start()

    def environment(self, env):
        python = os.pathsep.join(filter(None, (str(WATCH), env.get("PYTHONPATH"))))
        ruby = " ".join(filter(None, (env.get("RUBYOPT"), f"-r{WATCH / 'proof_harness_stops.rb'}")))
        return dict(env, PYTHONPATH=python, RUBYOPT=ruby, **{VARIABLE: str(self.path)})

    def read(self):
        with open(self.pipes["held"], encoding="utf-8", closefd=False) as lines:
            for line in lines:
                if line == "\n":
                    return
                caller, turn, place = line.rstrip("\n").split(" ", 2)
                if not self.held(int(caller), int(turn), place):
                    self.release(int(caller))

    def close(self):
        os.write(self.pipes["held"], b"\n")
        self.reader.join()
        for pipe in self.pipes.values():
            os.close(pipe)
        self.page.release()
        self.map.close()

    def loaded(self):
        return self.page[LOADED]

    def lead(self, caller, stop):
        """Count the steps from now on, all for this caller, and stop it before one of them."""
        until = time.monotonic() + REST
        while self.page[THREAD] and not self.waits() and time.monotonic() < until:
            time.sleep(0.0001)  # What the caller before did last may still end.
        self.page[MADE], self.page[STOP] = 0, stop
        self.page[TURN] += 1
        self.page[ALONE] = caller + 1

    def now(self, turn):
        return turn == self.page[TURN]

    def rest(self):
        self.page[ALONE] = 0
        return self.page[STEPS:STEPS + min(self.made(), ROOM)].tolist()

    def release(self, caller):
        os.write(self.pipes[str(caller)], b"\0")

    def made(self):
        return self.page[MADE]

    def step(self):
        """What tells the last step from all others, or 0."""
        return self.page[STEPS + made - 1] if 0 < (made := self.made()) <= ROOM else 0

    def waits(self):
        return waits(self.page[PROCESS], self.page[THREAD])
