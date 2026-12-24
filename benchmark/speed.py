"""Speed limits for what each figure does and for how long it takes.

Work is counted in instructions, which are the same on a slower or busier machine. Time shows waiting, which executes
nothing. It is compared with a loop that another program runs at the same moment, and the shortest of many short samples
hardly changes when other programs are busy. A figure passes as soon as it is within both limits. If its shortest time
is never within the limit and never certain either, nobody can tell, which is an error.
"""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import platform
from pathlib import Path
from statistics import median
import subprocess
import sys
from threading import Lock
from time import monotonic, perf_counter, sleep

from . import schedule, work
from .units import HOOKS

FILE = "benchmark/speed.json"
WORK = 1.10       # How much of its budget a figure may use. Repeated counts differ by about 2 %,
TIME = 1.20       # and repeated times by up to 10 %. A slowdown of 25 % must always be outside.
ALIKE = 1.03      # Times this close together are the same.
PATIENCE = 20     # Seconds before a figure that was never within its limits is given up.
HURRY = 2         # The same for a figure that nobody can judge, once the machine was too busy for another one.
SESSIONS = 3      # A budget is measured in this many sessions, and the two fastest must differ
AGREED = 1.10     # by no more than this.
LOOP = """import json, sys
for line in sys.stdin:
    print(sum(a * b % 7 for a, b in map(json.loads, line.split(";"))), flush=True)
"""
ONE = Lock()  # Two figures at the same time would disturb each other.


@dataclass(frozen=True)
class Rule:
    """A rule of an example with another input range. A sample of a few milliseconds is the least disturbed."""
    file: str
    find: str
    replace: str
    rows: int


WHOLE = Rule("examples/price/price.rf", "0..1000", "0..3999", 4000)
FEE = Rule("examples/price/fee.rf", "0.00..2.50", "1.67..2.33", 402)
LABEL = Rule("benchmark/cases/call-node/label.rf", "0.00..2.50", "1.67..2.33", 402)
PARCEL = Rule("benchmark/apps/parcel/parcel.rf", "0..1999", "0..1999", 4000)
POSTAGE = Rule("examples/postage/postage.rf", "0.1..30.0", "0.1..200.0", 4000)
LIGHT = Rule("examples/postage/postage.rf", "0.1..30.0", "17.6..22.5", 100)
SAME = Rule("benchmark/apps/pairs/same.rf", "0..59", "0..59", 60)
REQUESTS = Rule("examples/price/price.rf", "0..1000", "1..5", 5)
LATE = Rule("examples/price/price.rf", "0..1000", "1..10", 10)


def call(runtime, module, name, init=None):
    return dict(worker=[runtime, module], call=dict(name=name) | (dict(init=init) if init else {}))


# Each part: the tools and files it needs, and a flow for every figure. A list of flows is a project that is proved as a
# whole, with every pair of rows. A sample over HTTP uses 30 connections, and the system keeps the address of each for half
# a minute, so without a pause it runs out of them.
PARTS = {
    "python": dict(files=["examples/price"], figures={
        "whole numbers": (WHOLE, call("python3", "examples/price/shop.py", "total")),
        "decimals and text": (FEE, call("python3", "examples/price/shop.py", "fee"))}),
    "node": dict(needs=["node"], files=["examples/price", "benchmark/cases/call-node"], figures={
        "whole numbers": (WHOLE, call("node", "benchmark/cases/call-node/shop.mjs", "total")),
        "decimals and text": (LABEL, call("node", "benchmark/cases/call-node/shop.mjs", "label"))}),
    "ruby": dict(needs=["ruby"], files=["examples/price"], figures={
        "whole numbers": (WHOLE, call("ruby", "examples/price/shop.rb", "total")),
        "decimals and text": (FEE, call("ruby", "examples/price/shop.rb", "fee"))}),
    "php": dict(needs=["php"], files=["plugins/php", "examples/price", "benchmark/cases/call-php"], figures={
        "whole numbers": (WHOLE, call("php", "examples/price/shop.php", "total", "Shop")),
        "decimals and text": (FEE, call("php", "benchmark/cases/call-php/fees.php", "fee", "Fees"))}),
    "dotnet": dict(needs=["dotnet"], files=["benchmark/apps/parcel", *HOOKS], figures={
        "whole numbers and text": (PARCEL, dict(hook="benchmark/apps/parcel/Parcel.csproj:Shop.Parcel.Quote"))}),
    "go": dict(needs=["go"], files=["benchmark/apps/parcel", *HOOKS], figures={
        "whole numbers and text": (PARCEL, dict(hook="benchmark/apps/parcel/parcel.go:quote"))}),
    "java": dict(needs=["java"], files=["benchmark/apps/parcel", *HOOKS], figures={
        "whole numbers and text": (PARCEL, dict(hook="benchmark/apps/parcel/Parcel.java:quote"))}),
    "rust": dict(needs=["rust"], files=["benchmark/apps/parcel", *HOOKS], figures={
        "whole numbers and text": (PARCEL, dict(hook="benchmark/apps/parcel/parcel.rs:quote"))}),
    "kotlin": dict(needs=["kotlin", "java"], files=["examples/postage", "benchmark/cases/hook-kotlin", *HOOKS],
                   build="benchmark/cases/hook-kotlin", figures={"decimals and text": (POSTAGE, dict(
                       hook="benchmark/cases/hook-kotlin/classes,benchmark/cases/hook-kotlin/stdlib.jar:shop.PricesKt.postage"))}),
    "c": dict(needs=["c"], files=["examples/postage", *HOOKS], figures={
        "decimals and text": (POSTAGE, dict(hook="examples/postage/postage.c:postage"))}),
    "cpp": dict(needs=["c++"], files=["examples/postage", *HOOKS], figures={
        "decimals and text": (POSTAGE, dict(hook="examples/postage/postage.cpp:postage.quote"))}),
    "swift": dict(needs=["swift"], files=["examples/postage", *HOOKS], figures={
        "decimals and text": (LIGHT, dict(hook="examples/postage/Postage.swift:postage"))}),
    "pairs": dict(needs=["node"], files=["benchmark/apps/pairs"], figures={
        f"{language}, {what}": (SAME, flows) for language, *module in (
            ("Python", "python3", "benchmark/apps/pairs/app.py"), ("Node", "node", "benchmark/apps/pairs/app.mjs"))
        for what, flows in (("a slow function", [call(*module, "slow") | dict(jobs=4)]),
                            ("300 rules", [call(*module, "quick") | dict(group="all")] * 300))}),
    "http": dict(needs=["node"], pause=0.1, files=["examples/price", "benchmark/apps/price"], figures={
        "requests": (REQUESTS, dict(worker=["node", "benchmark/apps/price/server.mjs"], scenario="benchmark/apps/price/http.json"))}),
    "late": dict(pause=0.1, files=["examples/price", "benchmark/apps/price"], figures={
        "a server that polls": (LATE, dict(worker=["python3", "benchmark/apps/price/polling.py"], scenario="benchmark/apps/price/late.json"))}),
    "reuse": dict(files=["examples/price"], figures={
        "unchanged project": (WHOLE, call("python3", "examples/price/shop.py", "total"))}),
    "start": dict(files=["examples/price"], figures={"one row": (Rule(WHOLE.file, "0..1000", "7..7", 1), None)}),
}


@contextmanager
def reference(place):
    """The loop that every figure is compared with: another program that parses and adds for about a millisecond."""
    numbers = ";".join(f"[{i}, {i + 7}]" for i in range(1500)) + "\n"
    with place.group([sys.executable, "-c", LOOP], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        def loop():
            started = perf_counter()
            process.stdin.write(numbers)
            process.stdin.flush()
            process.stdout.readline()
            return perf_counter() - started
        yield loop


def machine():
    """The processor, because the same code is relatively faster or slower on another one."""
    if sys.platform == "darwin":
        return subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True,
                              check=True).stdout.strip()
    cpus = Path("/proc/cpuinfo").read_text().splitlines()
    return next((line.partition(":")[2].strip() for line in cpus if line.startswith("model name")),
                f"{platform.system()} {platform.machine()}")


def recorded(limits, name):
    """The budget of each figure of this part, or why it has none."""
    own = limits.get(machine(), {})
    if own.get("python") not in (None, platform.python_version()):
        return None, f"the limits were recorded with Python {own['python']}, run ./ph gate --record"
    budgets = {f: own.get("figures", {}).get(f"{name}: {f}") for f in PARTS[name]["figures"]}
    if None in budgets.values():
        return None, f"no speed limit is recorded for {machine()}, run ./ph gate --record"
    return budgets, None


class Figure:
    """The usual work and the shortest time of all samples so far, and the shortest loop."""

    def __init__(self, sample, loop):
        self.sample, self.loop, self.started = sample, loop, monotonic()
        self.works, self.times, self.loops = [], [], [loop() for _ in range(50)]

    @property
    def work(self):
        """What a sample needs once its programs are warm.

        The system sometimes counts a part of one sample in the next one, so the least work means nothing.
        """
        return sorted(self.works)[len(self.works) // 5]

    @property
    def seconds(self):
        return monotonic() - self.started

    def again(self):
        started = monotonic()
        for _ in range(5):
            seconds, work = self.sample()
            self.times.append(seconds)
            self.works.append(work)
            self.loops += [self.loop() for _ in range(3)]
            if len(self.works) > 2 and monotonic() - started > 1:
                break


def certain(values):
    """Whether the lowest value cannot be an accident: other programs hardly ever add the same amount so often."""
    return len(values) > 4 and sorted(values)[max(4, len(values) // 20)] <= ALIKE * min(values)


def judge(sample, loop, budget, patience=PATIENCE):
    """Whether the figure is within its budget, and what it used of it."""
    figure = Figure(sample, loop)
    figure.again()
    while True:
        work, taken, unit = figure.work / budget["work"], min(figure.times) / budget["time"], min(figure.loops)
        # A machine is never faster than when its budget was measured, so with that loop no time looks too short.
        within = taken / min(unit, budget["loop"] / 1000) <= TIME
        time, sure = taken / unit, certain(figure.loops)
        used = f"{work:.0%} work, {time:.0%} time"
        if work <= WORK and (within or time <= TIME and sure):
            return "pass", used
        over = work > WORK or time > TIME and sure and certain(figure.times)
        if figure.seconds > (PATIENCE if over else patience):
            return "fail" if over else "error", used
        figure.again()


def measure(sample, loop, seconds=3):
    """The work, the shortest time and the shortest loop of one session."""
    figure = Figure(sample, loop)
    while figure.seconds < seconds or len(figure.times) < 20:
        figure.again()
    return figure.work, min(figure.times), min(figure.loops)


def budget(measured):
    """A new budget. A busy machine would make the limit for the time too wide, so it is refused."""
    works, times, loops = map(sorted, zip(*measured))
    if times[1] > AGREED * times[0] or loops[1] > AGREED * loops[0]:
        raise ValueError("the machine is too busy to record its speed")
    return dict(work=round(median(works), 2), time=round(times[0] / loops[0], 2), loop=round(loops[0] * 1000, 3))


@contextmanager
def session(place, flows, name="speed"):
    """An open project. Its first request builds the application and starts it, outside every sample."""
    manifest = place.project / f"{name}.json"
    manifest.write_text(json.dumps({"version": 1, "global": [], "flows": flows}))
    with place.group([place.launcher, "project", manifest], cwd=place.project, stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as process:
        def ask(**request):
            started = perf_counter()
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            line = process.stdout.readline()
            seconds = perf_counter() - started
            if not line:
                raise ValueError("the project ended without an answer")
            return seconds, json.loads(line)
        yield process.pid, ask


def counted(request, programs, pause=0):
    """The time of a request and its work in these programs, which are known after the first one."""
    request()
    programs = programs()

    def sample():
        before = sum(map(work.executed, programs))
        seconds = request(summary=True)
        done = sum(map(work.executed, programs)) - before
        sleep(pause)
        return seconds, done
    return sample


def samples(place, name, cleanup):
    """A function for every figure that takes one sample and checks that the work really happened."""
    own = PARTS[name]
    figures = own["figures"]
    flows = []
    for number, (rule, flow) in enumerate(figures.values()):
        source = (place.project / rule.file).read_text()
        if source.count(rule.find) != 1:
            raise ValueError(f"{rule.file} holds {source.count(rule.find)} times {rule.find}")
        (place.project / f"rule{number}.rf").write_text(source.replace(rule.find, rule.replace))
        common = dict(contract=f"rule{number}.rf", dependencies=[], watch=[], count=1, seed=1)
        if isinstance(flow, list):
            flows.append([common | dict(id=f"F{index}") | own for index, own in enumerate(flow)])
        elif flow:
            flows.append(common | dict(id=f"F{number}") | flow)
    if name == "start":
        command = ["prove", "rule0.rf", "--call", "examples/price/shop.py:total"]

        def begin():
            started = perf_counter()
            with place.group([place.launcher, *command], cwd=place.project, stdout=subprocess.PIPE, text=True) as process:
                reply = json.loads(process.stdout.read())
                done = work.after(process)
            if reply["rows"] != 1:
                raise ValueError(f"the application does not pass: {json.dumps(reply)[:400]}")
            return perf_counter() - started, done
        return {"one row": begin}
    if name == "reuse":
        flows[0]["checkpoint"] = True
    if name == "pairs":
        def all_pairs(number, own):
            root, ask = cleanup.enter_context(session(place, own, f"pairs{number}"))

            def request(**options):
                seconds, reply = ask(op="prove", **options)
                if (reply["status"], reply.get("pairs"), reply.get("rows")) != ("pass", {"every": len(own)}, SAME.rows * len(own)):
                    raise ValueError(f"the application does not pass: {json.dumps(reply)[:400]}")
                return seconds
            return counted(request, lambda: [root])  # A proof starts its applications again, and they end with it.
        return {figure: all_pairs(number, flows[number]) for number, figure in enumerate(figures)}
    root, ask = cleanup.enter_context(session(place, flows))
    whole = lambda: work.family(root)

    def again(**options):
        seconds, reply = ask(op="prove", **options)
        if reply["status"] != "pass" or options and reply["checkpoint"]["executed_rows"] != 0:
            raise ValueError(f"nothing was reused: {json.dumps(reply)[:400]}")
        return seconds

    def live(number, rule):
        def request(**options):
            seconds, reply = ask(op="recheck", paths=[flows[number]["contract"]], exhaustive=True, **options)
            if reply["status"] not in ("partial", "preview") or reply["rows"] != rule.rows or (
                    not options and reply["reports"][f"F{number}"]["executed"] != rule.rows):
                raise ValueError(f"the application does not pass: {json.dumps(reply)[:400]}")
            return seconds
        return request
    if name == "reuse":
        return {"unchanged project": counted(again, whole)}
    return {figure: counted(live(number, rule), whole, own.get("pause", 0)) for number, (figure, (rule, _)) in enumerate(figures.items())}


@contextmanager
def ready(place, name):
    """The samples of this part and the loop, while no other figure is measured."""
    with ExitStack() as cleanup:
        taken = samples(place, name, cleanup)
        loop = cleanup.enter_context(reference(place))
        cleanup.enter_context(ONE)
        yield taken, loop


def part(name):
    """The work of one part: judge each figure, or measure it for a new budget."""
    def run(place):
        if busy := schedule.crowded(schedule.QUIET):
            return dict(status="error", reason=f"not measured: {busy}")
        budgets, reason = (None, None) if place.gate.record else recorded(json.loads((place.project / FILE).read_text()), name)
        if reason:
            return dict(status="missing", reason=reason)
        own = PARTS[name]
        if "build" in own:
            code, out, err = place.run([sys.executable, "-B", "build.py"], cwd=place.project / own["build"], within=300)
            if code:
                return dict(status="error", reason="the application does not build", output=out + err)
        if place.gate.record:
            measured = {figure: [] for figure in own["figures"]}
            for _ in range(SESSIONS):
                with ready(place, name) as (taken, loop):
                    for figure, sample in taken.items():
                        measured[figure].append(measure(sample, loop))
            figures = {f"{name}: {figure}": budget(sessions) for figure, sessions in measured.items()}
            return dict(status="pass", figures=figures, counts="; ".join(
                f"{figure}: {used['work']} work, {used['time']} time" for figure, used in figures.items()))
        notes = []
        with ready(place, name) as (taken, loop):
            for figure, sample in taken.items():
                status, used = judge(sample, loop, budgets[figure], HURRY if place.gate.busy else PATIENCE)
                place.gate.busy |= status == "error"
                notes.append(f"{figure}: {used}")
                if status == "fail":
                    return dict(status=status, reason=f"{notes[-1]} of its budget, and {WORK:.0%} and {TIME:.0%} are allowed")
                if status == "error":
                    return dict(status=status, reason=f"not measured: the shortest time never came back, at best {notes[-1]} of its budget")
        return dict(status="pass", counts="; ".join(notes))
    return run


def record(path, results):
    """Replace the budgets of this processor by what was just measured."""
    limits = json.loads(path.read_text()) if path.exists() else {}
    own = limits.setdefault(machine(), {})
    if own.get("python") != platform.python_version():
        own.clear()
    own["python"] = platform.python_version()
    figures = own.setdefault("figures", {})
    for result in results:
        figures.update(result.get("figures", {}))
    own["figures"] = dict(sorted(figures.items()))
    path.write_text(json.dumps(limits, indent=2, sort_keys=True) + "\n")
