"""Two pure functions with the same answers. One takes a millisecond."""
from time import perf_counter


def quick(n):
    return n


def slow(n):
    end = perf_counter() + .001
    while perf_counter() < end:
        pass
    return n
