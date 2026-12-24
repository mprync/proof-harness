"""What account.py does not have: data that the module starts once, an order that a sleep gives and code made from text."""
import threading
import time
from weakref import WeakKeyDictionary

REGISTER, STARTING = None, threading.Lock()


def register():
    global REGISTER
    with STARTING:  # Only one register for the whole application.
        if REGISTER is None:
            REGISTER = WeakKeyDictionary()
        return REGISTER


class Desk:
    def __init__(self):
        self.lock, self.counts, self.opened, self.version = threading.Lock(), 0, 0, 0

    def number(self):
        numbers = register()
        with self.lock:
            numbers[self] = number = numbers.get(self, 0) + 1
            return number

    def open(self):
        with self.lock:
            self.opened = 1
            seen = self.version  # Before anyone sees that it is open.
        return seen

    def upgrade(self):
        with self.lock:
            if not self.opened:
                self.version = 1
                return 0
        time.sleep(0.001)
        self.version = 1
        return 1

    def latest(self):
        return self.version


exec("""
def count(self):
    with self.lock:  # Also in code made from text.
        self.counts += 1
        return self.counts
Desk.count = count
""")
