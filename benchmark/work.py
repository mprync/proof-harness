"""How many instructions a program has executed. Other programs on the machine do not change that number."""
import ctypes
from functools import cache
import os
import struct
import subprocess

VERSION, SIZE, INSTRUCTIONS = 4, 296, 248  # rusage_info_v4 in <sys/resource.h>


@cache
def library():
    return ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)


def executed(pid):
    """Millions of instructions of one process so far, also when it has ended and nobody has waited for it yet."""
    found = ctypes.create_string_buffer(SIZE)
    if library().proc_pid_rusage(pid, VERSION, found):
        raise ProcessLookupError(ctypes.get_errno(), f"process {pid} cannot be measured")
    return struct.unpack_from("<Q", found, INSTRUCTIONS)[0] / 10**6


def family(root):
    """This process and everything it started that still runs."""
    lines = subprocess.run(["ps", "-Ao", "pid=,ppid="], capture_output=True, text=True, check=True).stdout.splitlines()
    children = {}
    for pid, parent in (map(int, line.split()) for line in lines):
        children.setdefault(parent, []).append(pid)
    found = [root]
    for pid in found:
        found += children.get(pid, ())
    return sorted(found)


def after(process):
    """The instructions of a program that is about to end. Everything it started is not included."""
    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
    return executed(process.pid)
