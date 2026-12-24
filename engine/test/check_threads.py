"""Two callers at once through the public commands: runs, repeats, replay, shrinking and the audit."""
import sys
import unittest

from check_rich import Case

RULE = """flow counter
in start 0..1
steps 0..2
threads 2
state n = start
do add by 1..2
  set n = n + by
  out n = n
do read
  out n = n
"""
# A scheduler in miniature. `load` and `store` of one addition are separate moves.
APP = """
import itertools, os, sys
SAFE, SAMPLED, LUCK = %r, %r, %r
runs = 0
def play(start, steps, order):
    n, replies, history, held, at = start, [[], []], '', [None, None], [0, 0]
    for who in order:
        name, *args = steps[who][at[who]]
        if held[who] is None:
            history += 'AB'[who]
            held[who] = n
            if SAFE and args: n += args[0]
        else:
            history += 'ab'[who]
            if args and not SAFE: n = held[who] + args[0]
            replies[who].append([held[who] + sum(args)])
            held[who] = None
            at[who] += 1
    return dict(history=history, replies=replies, after=[[n]])
def reply(row):
    global runs
    runs += 1
    start, *steps = row
    moves = 'A' * 2 * len(steps[0]) + 'B' * 2 * len(steps[1])
    orders = sorted(set(itertools.permutations(moves))) if len(moves) < 8 else [tuple(moves), tuple(moves[::-1])]
    if SAMPLED and runs %% LUCK: orders = orders[:1]
    found = [dict(order=''.join(o) or 'none', **play(start, steps, ['AB'.index(c) for c in o])) for o in orders]
    if not steps[0] or not steps[1]: found[0]['times'] = 2
    return {'$threads': dict(schedules=found, **({'sampled': True} if SAMPLED else {'switches': 2}))}
"""
ROWS = 2 * 13 * 13


class Threads(Case):
    def source(self, safe=False, sampled=False, luck=1):
        return APP % (safe, sampled, luck)

    def test_a_correct_counter_passes_and_says_what_ran(self):
        for sampled in (False, True):
            report = self.prove(RULE, self.source(True, sampled))
            self.assertEqual((report["executed"], report["repeated"], "orders" in report), (ROWS, 69, False))
            self.assertGreater(report["schedules"]["count"], 2 * ROWS)
            self.assertEqual(report["schedules"].get("switches"), None if sampled else 2)
            self.assertEqual(report["request"]["batch"], 1)
            self.assertGreater(report["checks"], report["schedules"]["count"])
        self.assertEqual(self.exchange(RULE, self.source(True))["schedules"]["switches"], 2)
        saved = self.root / "saved.json"
        first = self.prove(RULE, self.source(True), 0, "--save", saved)
        self.assertEqual(self.engine("replay", self.rule, saved, "--protocol", "json-values", "--",
                                     *self.worker())["observations"], first["observations"])
        self.assertIn("replay this record", self.engine("audit", self.rule, saved, code=2)["reason"])

    def worker(self):
        return sys.executable, self.app

    def test_a_lost_update_fails_replays_and_shrinks(self):
        saved, small = self.root / "saved.json", self.root / "small.json"
        first = self.prove(RULE, self.source(), 1, "--save", saved)["first"]
        self.assertEqual(sorted(first["values"]["returned"]), ["A", "B", "after"])
        self.assertIn(first.get("thread"), ("A", "B", None))
        wire = "--protocol", "json-values", "--", *self.worker()
        self.engine("replay", self.rule, saved, *wire, code=1)
        shrunk = self.engine("shrink", self.rule, saved, "--save", small, *wire, code=1)
        self.assertEqual(shrunk["values"]["input"],
                         {"start": 0, "thread A": [["add", 1]], "thread B": [["add", 1]]})
        self.assertRegex(shrunk["order"], "ABAB|ABBA|BAAB|BABA")
        self.engine("replay", self.rule, small, *wire, code=1)

    def test_a_race_that_only_shows_in_the_repeat_is_a_failure(self):
        late = self.source(False, True).replace("runs %", "runs <= 338 or runs %")
        report = self.prove(RULE, late, 1)
        self.assertEqual((report["status"], report["failed"] > 0, "repeated" in report, "pairs" in report),
                         ("fail", True, False, False))
        self.assertIsNotNone(report["first"])

    def test_a_sampled_race_may_need_several_runs(self):
        saved, small = self.root / "saved.json", self.root / "small.json"
        self.prove(RULE, self.source(False, True, 3), 1, "--save", saved)
        wire = "--protocol", "json-values", "--", *self.worker()
        self.engine("replay", self.rule, saved, *wire, code=1)
        shrunk = self.engine("shrink", self.rule, saved, "--save", small, *wire, code=1)
        self.assertEqual(shrunk["values"]["input"]["thread A"], [["add", 1]])
        self.engine("replay", self.rule, small, *wire, code=1)
        # The application is fixed now, so the failure must not be reported as gone without saying why.
        self.app.write_text(self.app.read_text().replace("SAFE, SAMPLED, LUCK = False", "SAFE, SAMPLED, LUCK = True"))
        self.assertIn("worker", self.engine("replay", self.rule, small, *wire, code=2)["reason"])


del Case
if __name__ == "__main__":
    unittest.main()
