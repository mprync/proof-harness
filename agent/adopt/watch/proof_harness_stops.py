"""Stop a caller between two steps of the application, where Proof Harness says. agent/inside.py is the other side of this."""
from importlib.util import module_from_spec, spec_from_file_location
import mmap
import os
from pathlib import Path
import sys
import threading
from zlib import crc32

LOADED, ALONE, TURN, STOP, MADE, PROCESS, THREAD, STEPS = range(8)
OFTEN = 100  # A step in a loop is not a place to stop after so many times, or a loop would take many times as long.


def explorer():
    """What tells the steps of the application from those of Python and of packages, as in a rule for one Python object."""
    spec = spec_from_file_location("proof_harness_schedules", Path(__file__).resolve().parents[2] / "schedules.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.EXPLORER, module._FIXED


def start(folder):
    if not hasattr(sys, "monitoring"):
        return
    watch, events = sys.monitoring, sys.monitoring.events
    explore, fixed = explorer()
    with open(os.path.join(folder, "page"), "rb+") as file:
        page = memoryview(mmap.mmap(file.fileno(), 0)).cast("q")
    held = os.open(os.path.join(folder, "held"), os.O_RDWR)
    gates = [os.open(os.path.join(folder, name), os.O_RDWR) for name in "01"]
    room = len(page) - STEPS
    tool = next(tool for tool in (4, 3, 1, 0, 2, 5) if not watch.get_tool(tool))
    codes, times, turn = {}, {}, None

    def points(code, frame):
        if code not in codes:
            codes[code] = {offset: (place, crc32(repr((place, code.co_qualname, offset)).encode()), name)
                           for offset, (place, _, name) in explore.points(code, frame).items()
                           } if explore.inside(explore.maker(code.co_filename, frame)) else {}
            if codes[code]:
                watch.set_local_events(tool, code, events.INSTRUCTION)
        return codes[code]

    def begins(code, _):
        nonlocal turn
        if not points(code, sys._getframe(1)):
            return watch.DISABLE
        if page[TURN] != turn:  # Steps that were not reported any more are reported again.
            turn = page[TURN]
            times.clear()
            watch.restart_events()

    def step(code, offset):
        frame = sys._getframe(1)
        point = points(code, frame).get(offset)
        caller = page[ALONE]
        if point is None or not caller:
            return watch.DISABLE
        place, name, variable = point
        if variable and variable not in explore.assigned and isinstance(frame.f_globals.get(variable, len), fixed):
            return watch.DISABLE
        times[name] = times.get(name, 0) + 1
        if times[name] > OFTEN:
            return watch.DISABLE
        page[PROCESS], page[THREAD] = os.getpid(), threading.get_native_id()
        made = page[MADE]
        if made < room:
            page[STEPS + made] = name
        page[MADE] = made + 1
        if made + 1 == page[STOP]:
            os.write(held, f"{caller - 1} {page[TURN]} {place}\n".encode())
            os.read(gates[caller - 1], 1)

    watch.use_tool_id(tool, "proof-harness stops")
    watch.register_callback(tool, events.PY_START, begins)
    watch.register_callback(tool, events.INSTRUCTION, step)
    watch.set_events(tool, events.PY_START)
    page[LOADED] = 1
