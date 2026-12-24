"""What desk.py does not have: time limits, a start that only later objects need and a global that somebody replaces."""
import threading

made, line, STARTING = 0, "open", threading.Lock()


def ring():
    return 1


bell = ring


class Shop:
    def __init__(self):
        global made, line, bell
        made, bell = (made + 1) % 3, ring
        if not made:
            line = None  # Every third shop finds the line closed.
        self.counts, self.started, self.lock, self.opened = 0, 0, threading.Lock(), threading.Event()

    def count(self):
        self.opened.wait(0.05)  # Nobody opens it.
        with self.lock:  # Both may give up at the same time.
            self.counts += 1
            return self.counts

    def quick(self):
        if not self.lock.acquire(timeout=0):
            self.lock.acquire()  # A caller who comes second waits after all.
        try:
            self.counts += 1
            return self.counts
        finally:
            self.lock.release()

    def connect(self):
        global line
        with STARTING:  # Only one line, whoever finds it closed.
            if line is None:
                self.started += 1
                line = "open"
        return int(self.started < 2)

    def call(self):
        rings = bell  # Somebody may take it away after the check.
        return rings() if rings else 1

    def mute(self):
        globals()["bell"] = None
        return 1

    def total(self):
        return self.counts
