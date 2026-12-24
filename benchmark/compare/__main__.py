"""Time the same checks in Proof Harness, pytest and Node's test runner, on a private copy of the examples.

    python3 -m benchmark.compare [--rounds N] [--out FILE]

Every runner has to pass on the correct applications and to fail on the same planted bug before anything is timed.
"""
import argparse
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import shutil
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, sleep

ROOT = Path(__file__).resolve().parents[2]
TESTS = "benchmark/compare"
PYTEST = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
NODE = ["node", "--test", "--test-reporter=dot"]
LOOP = [sys.executable, "-B", "-m", "unittest", "-q", "benchmark.stock"]
FEE, STOCK, PAYMENTS = (f"{TESTS}/test_{name}.py" for name in ("fee", "stock", "payments"))
STOCK_NODE = f"{TESTS}/stock.test.mjs"
# The flow, what runs the same checks, how many inputs they have, and one bug that everything must notice.
CHECKS = {
    "fee": ({"pytest": PYTEST + [FEE]}, 1506, ("price/shop.py", "amount >= 2", "amount > 2")),
    "stock": ({"pytest": PYTEST + [STOCK], "one loop": LOOP}, 31209,
              ("stock/service.py", "units > self.available", "units >= self.available")),
    "stock-node": ({"node --test": NODE + [STOCK_NODE]}, 31209,
                   ("stock/js/inventory.mjs", "units > this.available", "units >= this.available")),
    "payments": ({"pytest": PYTEST + [PAYMENTS]}, 27, ("payments/server.mjs", "changes ? 200 : 412", "200")),
}
# A whole suite as a team would run it: both runners, one after the other.
SUITE = [PYTEST + [FEE, STOCK, PAYMENTS], NODE + [STOCK_NODE]]


def run(place, *commands):
    """How long the commands take in seconds, whether all passed, and the last output."""
    start = perf_counter()
    done = [subprocess.run(list(map(str, command)), cwd=place, capture_output=True, text=True, timeout=600,
                           env=os.environ | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "NODE_NO_WARNINGS": "1"})
            for command in commands]
    return perf_counter() - start, all(each.returncode == 0 for each in done), done[-1].stdout + done[-1].stderr


def need(condition, reason):
    if not condition:
        raise SystemExit(f"not measured: {reason}")


class Bench:
    def __init__(self, place, launcher, rounds):
        self.place, self.launcher, self.rounds, self.examples = place, launcher, rounds, place / "examples"
        suite = json.loads((ROOT / TESTS / "suite.json").read_text())
        (self.examples / "suite.json").write_text(json.dumps(suite))
        for flow in suite["flows"]:
            (self.examples / f"{flow['id']}.json").write_text(json.dumps(suite | {"flows": [flow]}))

    def prove(self, manifest, *options):
        return [self.launcher, "prove", self.examples / f"{manifest}.json", *options]

    def verify(self):
        for name, (others, rows, (file, old, new)) in CHECKS.items():
            commands = {"ph": self.prove(name, "--fresh"), **others}
            source = self.examples / file
            correct = source.read_text()
            need(correct.count(old) == 1, f"{file} has changed")
            for runner, command in commands.items():
                _, passed, output = run(self.place, command)
                need(passed, f"{runner} does not pass {name}: {output[-600:]}")
                if runner == "ph":
                    reply = json.loads(output.splitlines()[0])
                    need((reply["rows"], reply["coverage"]) == (rows, "exhaustive"), f"{name} did not run every input")
            source.write_text(correct.replace(old, new))
            for runner, command in commands.items():
                _, passed, _ = run(self.place, command)
                need(not passed, f"{runner} misses the bug in {file}")
            source.write_text(correct)

    def time(self, commands, before=lambda: None):
        """The median of each command. The order turns every round, so no runner always goes first."""
        times = {name: [] for name in commands}
        for turn in range(self.rounds):
            names = list(commands)
            for name in names[turn % len(names):] + names[:turn % len(names)]:
                before()
                took, passed, output = run(self.place, *commands[name])
                need(passed, f"{name}: {output[-600:]}")
                times[name].append(took)
        return {name: {"median_ms": round(median(found) * 1000, 2), "best_ms": round(min(found) * 1000, 2)}
                for name, found in times.items()}

    def session(self, changed=None):
        """An agent's open session: ask once for everything, then time the same question again."""
        with subprocess.Popen([self.launcher, "project", self.examples / "suite.json"], text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as open_session:
            def ask():
                start = perf_counter()
                open_session.stdin.write('{"op":"prove","summary":true}\n')
                open_session.stdin.flush()
                reply = json.loads(open_session.stdout.readline())
                need(reply["status"] == "pass" and reply["full"], f"the session answers {reply}")
                return (perf_counter() - start) * 1000, reply["checkpoint"]["executed"]
            ask()
            found = []
            for turn in range(self.rounds):
                if changed:
                    changed(turn)
                took, executed = ask()
                need(executed == (1 if changed else 0), f"{executed} flows ran again")
                found.append(took)
            open_session.stdin.close()
        return {"median_ms": round(median(found), 2), "best_ms": round(min(found), 2)}

    def measure(self):
        found = {name: self.time({"ph": [self.prove(name, "--fresh")], **{key: [value] for key, value in others.items()}})
                 for name, (others, *_) in CHECKS.items()}
        found["suite"] = self.time({"ph": [self.prove("suite", "--fresh")], "pytest and node --test": SUITE})
        run(self.place, self.prove("suite"))
        found["unchanged"] = {**self.time({"ph": [self.prove("suite")]}), "ph, open session": self.session()}
        shop = self.examples / "price/shop.py"
        source = shop.read_text()
        def edit(turn):
            shop.write_text(f"{source}\n# Edit {turn}.\n")
        turns = iter(range(1000, 2000))
        found["one file changed"] = {**self.time({"ph": [self.prove("suite")]}, lambda: edit(next(turns))),
                                     "ph, open session": self.session(edit)}
        shop.write_text(source)
        return found


def main():
    parser = argparse.ArgumentParser(prog="python3 -m benchmark.compare", description=__doc__.splitlines()[0])
    parser.add_argument("--rounds", type=int, default=11)
    parser.add_argument("--out", type=Path)
    options = parser.parse_args()
    with TemporaryDirectory(prefix="proof-harness-compare-") as folder:
        place = Path(folder).resolve()
        subprocess.run([sys.executable, "-B", "-m", "agent.bundle", place / "bundle"], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
        skip = shutil.ignore_patterns("__pycache__", ".proof-harness", "native", "target")
        for name in ("price", "stock", "payments"):
            shutil.copytree(ROOT / "examples" / name, place / "examples" / name, ignore=skip)
        shutil.copytree(ROOT / TESTS, place / TESTS, ignore=skip)
        shutil.copy(ROOT / "benchmark/stock.py", place / "benchmark/stock.py")
        bench = Bench(place, place / "bundle/ph", options.rounds)
        bench.verify()
        busy = os.getloadavg()[0] / os.cpu_count()
        if busy > 1:
            print(f"warning: {busy:.1f} programs want each processor, so these times are not worth publishing", file=sys.stderr)
        sleep(1)
        report = {"host": {"processor": processor(), "cores": os.cpu_count(), "system": platform.platform(terse=True),
                           "python": platform.python_version(), "pytest": version("pytest"),
                           "node": subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip(),
                           "programs_per_core": round(busy, 2)},
                  "rounds": options.rounds, "inputs": {name: rows for name, (_, rows, _) in CHECKS.items()},
                  "times": bench.measure()}
    text = json.dumps(report, indent=2) + "\n"
    if options.out:
        options.out.write_text(text)
    print(text, end="")


def processor():
    if sys.platform == "darwin":
        return subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip()
    return platform.processor() or platform.machine()


if __name__ == "__main__":
    main()
