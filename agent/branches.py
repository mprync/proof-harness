"""Say which rows took a branch that no earlier row had taken, and which branches nothing took."""
from _proof_harness_kept import own
from decimal import Decimal
import dis
import json
import os
import sys

LONGEST = 60  # Characters of source in one description.
LIMITS = ["a comparison whose value is kept or returned", "a default value"]  # What this never names.
MATCHES = ("CHECK_EXC_MATCH", "CHECK_EG_MATCH")
ENDS = ("RETURN_VALUE", "RETURN_CONST", "RAISE_VARARGS", "RERAISE", "JUMP_FORWARD", "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT")
GLUE = ("RERAISE", "CALL_INTRINSIC_1", "COPY", "POP_EXCEPT")  # What the compiler adds for an error that goes on.
JUMPS = {"TRUE": True, "FALSE": False, "NONE": True, "NOT_NONE": False}


class Branches:
    """The ways out of every condition in one function, its error handlers, and the rest of its code.
    A copy that the compiler made of a condition or a statement is the same one."""

    def __init__(self, code):
        self.name = f"{code.co_filename}:{code.co_firstlineno}:{code.co_qualname}"
        self.file = code.co_filename
        self.seen, self.known, self.at, self.ran = set(), {}, {}, set()
        self.lines = source(code.co_filename)
        # A long jump has a prefix, which stands for the step itself. Python 3.14 can report a way out of a branch at the
        # mark that follows it, or at the end of the loop.
        steps, self.place, self.marks, ends = [], {}, {}, {}
        for step in dis.get_instructions(code):
            if step.opname == "NOT_TAKEN":
                self.marks[step.offset] = steps[-1].offset
            elif step.opname == "FOR_ITER":
                ends[step.argval] = step.offset
            elif step.offset in ends or step.opname == "POP_ITER" and steps[-1].offset in self.marks:
                self.marks[step.offset] = ends.get(step.offset) or self.marks[steps[-1].offset]
            self.place[step.offset] = len(steps)
            if step.opname not in ("NOT_TAKEN", "EXTENDED_ARG"):
                steps.append(step)
        self.steps = steps
        self.exits = {step.positions for step in steps if step.opname == "WITH_EXCEPT_START"}
        self.inlined = set()  # Where a call of `any` or `all` starts. Python 3.14 has code for another function of that name.
        for i, step in enumerate(steps):
            loop = step.opname == "FOR_ITER"
            if not loop and ("JUMP" not in step.opname or "_IF_" not in step.opname):
                continue
            # Every condition in `a and b` can have the place of the whole. The value it tests has its own.
            tested = i if loop else next(at for at in range(i - 1, -1, -1) if steps[at].opname not in ("COPY", "TO_BOOL"))
            value, spot = steps[tested], steps[tested].positions
            text, last = excerpt(self.lines, spot), None
            if value.opname == "COMPARE_OP":  # In `a < b < c` only the value on the right tells one comparison from the other.
                last = next(steps[at].positions for at in range(tested - 1, -1, -1) if steps[at].opname not in ("COPY", "SWAP"))
                if steps[tested - 1].opname == "COPY" and last.lineno:
                    text = excerpt(self.lines, spot._replace(end_lineno=last.end_lineno, end_col_offset=last.end_col_offset))
            # Whether a `with` keeps an error for itself, and whether `any` is still the function of that name, is no question
            # about the inputs.
            inlined = value.opname == "IS_OP" and steps[tested - 1].opname == "LOAD_COMMON_CONSTANT"
            unasked = spot.lineno is None or spot in self.exits or inlined
            if inlined:
                self.inlined.add(spot[::2])
            jumped = not loop and JUMPS[step.opname.partition("_IF_")[2].removesuffix("_OR_POP")]
            ways = {}
            for target, way in ((steps[i + 1].offset, not jumped), (self.home(step.argval), jumped)):
                ways[target] = key = (step.offset, way) if unasked else (*spot, last, way)
                if unasked or fails(self.step(target)):
                    continue
                if value.opname in MATCHES:
                    if way == (value.opname == "CHECK_EG_MATCH"):
                        continue  # Another error passes.
                    said = f"`{text}` never ran"
                elif loop:
                    said = f"the loop over `{text}` never {'ran' if way else 'came to its end'}"
                elif step.opname.endswith("NONE"):
                    said = f"`{text}` was {'never' if way else 'always'} None"
                else:
                    said = f"`{text}` was never {'true' if way else 'false'}"
                self.known[key] = [self.name, self.file, spot.lineno, said]
            self.at[step.offset] = steps[i + 1].offset, ways[steps[i + 1].offset], ways[self.home(step.argval)]
        # A function in this one that nobody calls. Nothing but a tool asks for annotations.
        self.inner = {step.offset: step.argval for step in steps if isinstance(step.argval, type(code)) and step.argval.co_name != "__annotate__"}

    def step(self, offset):
        return self.steps[self.place[offset]]

    def home(self, offset):
        return self.step(offset).offset

    def took(self, offset, fell):
        """Note one way out. True if it is new."""
        key = self.at[offset][1 if fell else 2]
        if key in self.seen:
            return False
        self.seen.add(key)
        return key in self.known

    def done(self, offset):
        return self.seen.issuperset(self.at[offset][1:])

    def left(self, entered):
        """What no row reached: the function, the file, the line, what to say of it, and what it is. Code behind something
        that is already named has nothing to say, but another flow may reach the one and not the other."""
        found = [[*said, repr(key)] for key, said in self.known.items() if key not in self.seen]
        for offset, code in self.inner.items():
            if code not in entered:
                spot = self.step(offset).positions
                said = f"`{excerpt(self.lines, spot)}` was never called" if offset in self.ran else ""
                found.append([self.name, self.file, spot.lineno, said, f"{offset} called"])
        behind = set()
        for offset, (after, fell, jumped) in self.at.items():
            step = self.step(offset)
            if step.positions in self.exits:
                continue  # What follows only runs if the error is kept, so it is named by itself.
            for target, key in ((after, fell), (step.argval, jumped)):
                if key not in self.seen:
                    self.follow(target, behind)
        first = next(at for at, step in enumerate(self.steps) if step.opname == "RESUME")  # The watch begins after it.
        idle = [step for step in self.steps[first + 1:] if step.offset not in self.ran and step.opname not in GLUE]
        for step in idle:
            if step.opname == "PUSH_EXC_INFO" and self.matches(step):
                self.follow(step.offset, behind)
        spots = {step.positions for step in self.steps if step.offset in self.ran}
        for step in idle:
            spot = step.positions
            if spot.lineno is None or spot in spots or spot[::2] in self.inlined:
                continue
            said = ""
            if step.offset not in behind:
                self.follow(step.offset, behind)
                said = f"`{excerpt(self.lines, spot, whole=True)}` never ran"
            found.append([self.name, self.file, spot.lineno, said, repr(tuple(spot))])
        return found

    def follow(self, offset, reached):
        """Add every step that can come after this one without an error, up to those that ran."""
        waiting = [offset]
        while waiting:
            at = self.home(waiting.pop())
            if at in reached or at in self.ran:
                continue
            reached.add(at)
            step = self.step(at)
            if "JUMP" in step.opname or step.opname in ("FOR_ITER", "SEND"):
                waiting.append(step.argval)
            if step.opname not in ENDS and self.place[at] + 1 < len(self.steps):
                waiting.append(self.steps[self.place[at] + 1].offset)

    def matches(self, step):
        """Whether this is where `except` clauses that name their errors begin. Each clause is then named by itself."""
        rest = self.steps[self.place[step.offset]:]
        return next((one.opname in MATCHES for one in rest if one.opname in MATCHES or "JUMP" in one.opname or one.opname in ENDS), False)


def fails(step):
    """An assertion is there to hold."""
    return step.opname == "LOAD_ASSERTION_ERROR" or step.opname == "LOAD_COMMON_CONSTANT" and "Assertion" in step.argrepr


def source(file):
    try:
        with open(file, "rb") as text:
            return text.read().split(b"\n")
    except OSError:
        return []


def excerpt(lines, spot, whole=False):
    """The code in one place, or from there to the end of its line."""
    if spot.lineno is None or spot.end_lineno > len(lines):
        return "?"
    part = lines[spot.lineno - 1:spot.lineno if whole else spot.end_lineno]
    part[-1] = part[-1] if whole else part[-1][:spot.end_col_offset]
    part[0] = part[0][spot.col_offset:]
    text = " ".join(b"\n".join(part).decode("utf-8", "replace").split())
    return text if len(text) <= LONGEST else text[:LONGEST] + "…"


class Look:
    """Watch the application's own functions from their first call."""

    def __init__(self):
        self.new = False
        self.entered = {}
        self.monitor() if hasattr(sys, "monitoring") else self.trace()

    def enter(self, code):
        if code.co_name == "<module>" or code.co_filename.startswith("<") or not own(code.co_filename):
            return None
        found = self.entered[code] = Branches(code)
        self.new = True
        return found

    def took(self, found, offset, fell):
        self.new |= found.took(offset, fell)

    def ran(self, found, offset):
        offset = found.home(offset)
        self.new |= offset not in found.ran
        found.ran.add(offset)

    def monitor(self):
        watch, events = sys.monitoring, sys.monitoring.events
        tool = next(at for at in (3, 4, 1, 0, 2) if watch.get_tool(at) is None)
        watch.use_tool_id(tool, "proof-harness")
        sided = hasattr(events, "BRANCH_LEFT")

        def start(code, offset):
            if code not in self.entered and self.enter(code):
                watch.set_local_events(tool, code, events.INSTRUCTION | (events.BRANCH_LEFT | events.BRANCH_RIGHT if sided else events.BRANCH))
            return watch.DISABLE

        def step(code, offset):
            found = self.entered[code]
            self.ran(found, offset)
            return None if offset in found.at or offset in found.marks else watch.DISABLE  # That would end the report of the branch, too.

        def way(fell):
            def branch(code, offset, target):
                found = self.entered[code]
                offset = found.marks.get(offset, offset)
                if offset not in found.at:
                    return watch.DISABLE
                straight = found.home(target) == found.at[offset][0] if fell is None else fell
                self.took(found, offset, straight)
                # One event stands for both ways out until Python 3.14.
                return watch.DISABLE if fell is not None or found.done(offset) else None
            return branch

        watch.register_callback(tool, events.PY_START, start)
        watch.register_callback(tool, events.INSTRUCTION, step)
        if sided:
            watch.register_callback(tool, events.BRANCH_LEFT, way(True))
            watch.register_callback(tool, events.BRANCH_RIGHT, way(False))
        else:
            watch.register_callback(tool, events.BRANCH, way(None))
        watch.set_events(tool, events.PY_START)

    def trace(self):
        """Python 3.11 can only stop at every instruction."""
        import threading

        def call(frame, event, arg):
            code = frame.f_code
            found = self.entered.get(code) or self.enter(code)
            if not found:
                return None
            frame.f_trace_opcodes, frame.f_trace_lines = True, False
            last = None

            def step(frame, event, arg):
                nonlocal last
                if event == "opcode":
                    offset = found.home(frame.f_lasti)
                    self.ran(found, offset)
                    if last is not None:
                        self.took(found, last, offset == found.at[last][0])
                    last = offset if offset in found.at else None
                return step
            return step

        threading.settrace(call)
        sys.settrace(call)

    def files(self):
        found = [getattr(module, "__file__", None) for module in [*sys.modules.values()]]
        return {os.path.abspath(file) for file in found if isinstance(file, str) and own(file)}

    def left(self):
        return [said for found in [*self.entered.values()] for said in found.left(self.entered)]


def explore(reply, source, sink):
    """Each line is a batch of rows. The last line says what the rows reached together."""
    look, known = Look(), set()

    def write(value):
        sink.write(json.dumps(value).encode() + b"\n")
        sink.flush()

    for line in source:
        found = []
        for at, row in enumerate(json.loads(line, parse_float=Decimal)):
            look.new = False
            reply(row)
            if look.new:
                found.append(at)
        files = look.files() - known
        known |= files
        left = {(os.path.realpath(file), line) for _, file, line, said, _ in look.left() if said}
        write({"new": found, "left": sorted(left), "files": sorted(files)})
    write({"entered": sorted({found.name for found in look.entered.values()}), "unreached": look.left(), "limits": LIMITS})
