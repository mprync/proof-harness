"""Right the first time for every row. FAULT plants state that changes a later answer."""
import os
import time

FAULT = os.environ.get("FAULT")
last, calls = None, 0


def square(a, b):
    global last, calls
    now, before = a * 8 + b, last
    last, calls = now, calls + 1
    if FAULT == "edge":
        time.sleep(.001)  # Slow enough for copies, the first of which starts with this pair.
    wrong = {"pair": (before, now) == (37, 12), "edge": (before, now) == (51, 7), "itself": before == now == 5, "late": calls == 138, "very late": calls == 1500}
    return now + wrong.get(FAULT, False)
