"""Answers that depend on earlier calls. Every planted fault answers each row correctly the first time."""
from itertools import pairwise
import json
import subprocess
import sys

from .project import Project
from .test_direct import Direct
from .test_values import ENGINE

SQUARE = "flow square\nin a 0..7\nin b 0..7\nout y = a * 8 + b\n"
SMALL = "flow square\nin a 0..1\nin b 0..1\nout y = a * 8 + b\n"
WIDE = "flow square\nin a 0..29\nin b 0..9\nout y = a * 8 + b\n"
# WRONG sees the row, the row before it and the number of calls so far.
APPS = {
    ".py": "last, calls = None, 0\ndef f(a, b):\n    global last, calls\n    now, before, calls = a * 8 + b, last, calls + 1\n"
           "    last = now\n    return now + (1 if WRONG else 0)\n",
    ".mjs": "let last = null, calls = 0;\nexport function f(a, b) {\n  const now = a * 8 + b, before = last; calls++;\n"
            "  last = now;\n  return now + (WRONG ? 1 : 0);\n}\n",
    ".rb": "$calls = 0\ndef f(a, b)\n  now, before = a * 8 + b, $last\n  $calls += 1\n  calls = $calls\n  $last = now\n"
           "  now + (WRONG ? 1 : 0)\nend\n",
    ".php": "<?php function f($a, $b) {\n  static $last = null, $calls = 0;\n  $now = $a * 8 + $b; $before = $last; $calls++;\n"
            "  $last = $now;\n  return $now + (WRONG ? 1 : 0);\n}\n",
}
JOINED = {".py": "and", ".rb": "&&", ".mjs": "&&", ".php": "&&"}


def planted(suffix, *conditions):
    text = f" {JOINED[suffix]} ".join(conditions)
    if suffix == ".php":
        for name in ("now", "before", "calls"):
            text = text.replace(name, "$" + name)
    return APPS[suffix].replace("WRONG", text)


class Order(Direct):
    def judge(self, suffix, rule, status, *conditions, **options):
        app = self.root / f"app{suffix}"
        app.write_text(planted(suffix, *conditions))
        self.rule.write_text(rule)
        reply = self.project(self.flow(app), **options).dispatch({"op": "prove"})
        self.assertEqual(reply["status"], status, reply)
        report, = reply["reports"].values()
        return reply if status == "pass" else report["reason"]

    def test_a_fault_of_one_pair_of_rows_is_always_found(self):
        for app in self.each(APPS):
            # Neither row follows the other in the ordinary order.
            for before, now in ((37, 12), (12, 37), (63, 0), (5, 5)):
                with self.subTest(app.suffix, before=before, now=now):
                    reason = self.judge(app.suffix, SQUARE, "error", f"now == {now}", f"before == {before}")
                    self.assertIn("depends on earlier inputs", reason)
                    row = '{"a":%d,"b":%d}'
                    self.assertIn(row % divmod(now, 8) + " matched the first time", reason)
                    self.assertIn(f"the last with {row % divmod(before, 8)}", reason)

    def test_a_fault_that_starts_late_is_found_within_the_calls(self):
        for app in self.each(APPS):
            for rule, start in ((SQUARE, 137), (SMALL, 137), (SMALL, 999), (WIDE, 999)):
                with self.subTest(app.suffix, start=start, rule=rule):
                    self.assertIn(f"after {start} earlier calls", self.judge(app.suffix, rule, "error", f"calls > {start}"))
            with self.subTest(app.suffix):
                self.judge(app.suffix, SMALL, "pass", "calls > 1000")
                self.assertIn("after 1500", self.judge(app.suffix, SMALL, "error", "calls > 1500", calls=1501))

    def test_the_result_says_how_many_pairs_ran(self):
        # On a busy machine a copy may take some of the first rows, and the process then repeats as many more. One job has no copy.
        for rule, options, repeated, pairs in (
                (SMALL, {}, 996, "every"), (SQUARE, {}, 4097, "every"), (WIDE, {"jobs": 1}, 700, "sampled"),
                (WIDE, {"calls": 90_301, "jobs": 1}, 90_001, "every"), (SQUARE, {"calls": 100}, 64, "sampled"),
                (SMALL, {"calls": 21}, 17, "every"), (SMALL, {"calls": 1}, 4, "sampled")):
            with self.subTest(rule=rule, **options):
                reply = self.judge(".py", rule, "pass", "0", **options)
                report, = reply["reports"].values()
                self.assertEqual((report["repeated"], report["pairs"], reply["pairs"]), (repeated, pairs, {pairs: 1}))

    def test_copies_of_a_slow_function_cover_every_pair_once(self):
        slow = {
            ".py": "import os, time\nlast = None\ndef f(n):\n    global last\n    before, last = last, n\n    time.sleep(.001)\n"
                   "    with open(f'calls-{os.getpid()}', 'a') as log: log.write(f'{n}\\n')\n    return n + ((before, n) == (%s))\n",
            ".mjs": "import { appendFileSync } from 'fs';\nlet last = null;\nexport function f(n) {\n  const before = last; last = n;\n"
                    "  const end = performance.now() + 1; while (performance.now() < end);\n"
                    "  appendFileSync(`calls-${process.pid}`, n + '\\n');\n  return n + (`${before}, ${n}` === '%s');\n}\n",
        }
        self.rule.write_text("flow slow\nin n 0..59\nout y = n\n")
        for app in self.each(slow):
            # `jobs` keeps the result the same on a machine with few cores.
            flow = dict(self.flow(app), jobs=4)
            for log in self.root.glob("calls-*"):
                log.unlink()
            app.write_text(slow[app.suffix] % "-1, -1")
            report = self.prove(self.project(flow))["reports"]["F0"]
            self.assertEqual((report["repeated"], report["pairs"]), (3601, "every"))
            runs = {int(log.name[6:]): [int(row) for row in log.read_text().split()] for log in self.root.glob("calls-*")}
            # The first process answers every row once and then its part, which brings it to 1,000 calls.
            first = runs.pop(report["pid"])
            self.assertGreaterEqual(len(first), 1000)
            # On a busy machine other copies take some of the first 60 rows. They end before the pairs begin.
            early = [row for pid in [*runs] if len(runs[pid]) <= 60 for row in runs.pop(pid)]
            alone = 60 - len(early)
            self.assertEqual(sorted(early + first[:alone]), [*range(60)])
            self.assertIn(len(runs), (1, 2, 3))
            pairs = [pair for calls in (first[alone:], *runs.values()) for pair in pairwise(calls)]
            self.assertEqual((len(pairs), len({*pairs})), (3600, 3600))
            # Every copy starts with the pair on the edge to the part before it.
            for before, now, *_ in runs.values():
                with self.subTest(app.suffix, before=before, now=now):
                    app.write_text(slow[app.suffix] % f"{before}, {now}")
                    reason = self.prove(self.project(flow), "error")["reports"]["F0"]["reason"]
                    self.assertIn(f'{{"n":{now}}} matched the first time', reason)
                    self.assertIn(f'the last with {{"n":{before}}}', reason)

    def test_a_group_shares_the_calls_of_its_process(self):
        app = self.root / "app.py"
        flows = []
        for i in range(12):
            (self.root / f"r{i}.rf").write_text(SMALL.replace("square", f"r{i}"))
            flows.append(dict(id=f"r{i}", contract=f"r{i}.rf", group="g", dependencies=[], watch=["app.py"], count=1, seed=1,
                              **self.flow(app)))
        (self.root / "rules.json").write_text(json.dumps({"version": 1, "flows": flows, "global": []}))
        def prove(condition):
            app.write_text(planted(".py", condition))
            return Project(ENGINE, self.root / "rules.json").dispatch({"op": "prove"})
        reply = prove("0")
        self.assertEqual((reply["status"], reply["pairs"]), ("pass", {"every": 12}))
        # The rules sent together reach 1,000 calls. The others add only their own 4 rows and 17 repeats.
        total = sum(report["repeated"] + 4 for report in reply["reports"].values())
        self.assertIn(total, range(1000, 1000 + 12 * 21))
        self.assertEqual(prove(f"calls > {total}")["status"], "pass")
        self.assertNotEqual(prove(f"calls > {total - 1}")["status"], "pass")
        self.assertEqual(prove("calls > 999")["status"], "error")

    def test_slow_rows_have_as_long_as_they_had_the_first_time(self):
        app = self.root / "app.py"
        app.write_text("import time\ndef f(a, b):\n    time.sleep(0.04)\n    return a * 8 + b\n")
        for size in (1, 2):
            flows = []
            for i in range(size):
                (self.root / f"r{i}.rf").write_text(SMALL.replace("square", f"r{i}"))
                flows.append(dict(id=f"r{i}", contract=f"r{i}.rf", dependencies=[], watch=["app.py"], count=1, seed=1,
                                  **self.flow(app), calls=60, **({"group": "g"} if size > 1 else {})))
            (self.root / "rules.json").write_text(json.dumps({"version": 1, "flows": flows, "global": []}))
            with self.subTest(size):
                project = Project(ENGINE, self.root / "rules.json")
                project.timeout_ms = 600
                self.assertEqual((reply := project.dispatch({"op": "prove"}))["status"], "pass", reply)

    def test_calls_must_have_a_process_to_count(self):
        for calls in (0, True, "9", 10**9):
            with self.subTest(calls), self.assertRaisesRegex(ValueError, "calls must be"):
                self.judge(".py", SMALL, "pass", "0", calls=calls)
        scenario = self.root / "steps.json"
        scenario.write_text(json.dumps({"steps": [{"http": "GET /", "observe": ["status"]}]}))
        self.rule.write_text(SMALL)
        flow = dict(worker=["python3", "app.py"], scenario="steps.json", calls=5)
        with self.assertRaisesRegex(ValueError, "reuse"):
            self.project(flow).dispatch({"op": "prove"})


class Outside(Direct):
    """A runner that keeps the application itself sees the same order."""

    def exchange(self, rule, wrong, code, *options, forget=False):
        self.rule.write_text(rule)
        source = {"f": None}
        exec(planted(".py", wrong), source)
        command = [ENGINE, "exchange", self.rule, "--batch", "32", *options]
        sent = 0
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as engine:
            while (message := json.loads(engine.stdout.readline())).get("op") == "cases":
                sent += len(message["rows"])
                rows = [[i, source["f"](a, b)] for i, a, b in message["rows"]]
                engine.stdin.write(json.dumps({"contract": message["contract"], "rows": rows}) + "\n")
                engine.stdin.flush()
                if message["last"]:
                    engine.stdin.close()
            if not engine.stdin.closed:
                engine.stdin.close()
            self.assertEqual(engine.wait(10), code, message)
        return message, sent

    def test_an_outside_runner_repeats_rows_too(self):
        verdict, sent = self.exchange(SQUARE, "0", 0)
        self.assertEqual((verdict["status"], verdict["repeated"], verdict["pairs"], sent), ("verified", 4097, "every", 4161))
        verdict, sent = self.exchange(SMALL, "0", 0, "--calls", "9")
        self.assertEqual((verdict["repeated"], verdict["pairs"], sent), (5, "sampled", 9))
        verdict, sent = self.exchange(SMALL, "0", 0, "--fresh")
        self.assertEqual((verdict.get("repeated"), verdict.get("pairs"), sent), (None, None, 4))
        found, _ = self.exchange(SQUARE, "now == 12 and before == 37", 2)
        self.assertIn('the last with {"a":4,"b":5}', found["reason"])
        found, _ = self.exchange(SMALL, "calls > 999", 2)
        self.assertIn("after 999 earlier calls", found["reason"])

    def test_a_mismatch_ends_the_exchange_without_a_repeat(self):
        found, sent = self.exchange(SQUARE, "now == 63", 1)
        self.assertEqual((found["status"], found["failed"], found["first"]["index"], sent), ("fail", 1, 63, 64))
        self.assertNotIn("repeated", found)


if __name__ == "__main__":
    import unittest
    unittest.main()
