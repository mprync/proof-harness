"""Always right. KEEP plants global data that a call leaves behind, or that nobody can read."""
import os
from functools import cache

KEEP = os.environ.get("KEEP")
RATES = {"a": 8, "b": 1}
rows = (row for row in iter(int, 1))


class Totals:
    calls = 0


@cache
def rate(name):
    return RATES[name]


def square(a, b, seen=[]):
    global last
    if KEEP == "global":
        last = a
    elif KEEP == "class":
        Totals.calls += 1
    elif KEEP == "default":
        seen.append(a)
    elif KEEP == "cache":
        return a * rate("a") + b * rate("b")
    elif KEEP == "unreadable":
        next(rows)
    return a * RATES["a"] + b * RATES["b"]


if KEEP != "unreadable":
    del rows
