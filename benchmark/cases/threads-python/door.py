"""An application that leaves its counting to an installed package."""
from pathlib import Path
import sys
import threading

sys.path.insert(0, str(Path(__file__).parent / "site-packages"))
import tally


class Door:
    def __init__(self):
        self.tally, self.lock = tally.Tally(), threading.Lock()

    def count(self):
        with self.lock:  # The package does not do it.
            return self.tally.count()

    def total(self):
        return self.tally.counts

    @property
    def counts(self):
        return self.tally.counts
