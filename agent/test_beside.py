"""Small independent flows run at the same time. Their results must be those of one flow after another."""
import json
import sys
import unittest

from .test_values import Case

APP = """import os, pathlib, time
HERE = pathlib.Path(__file__).parent
def meet(n, want):
    # Wait for the other flows. Without them this gives up and says how many came.
    here = HERE / "here"
    if n == 0:
        (here / str(os.getpid())).touch()
        end = time.monotonic() + (5 if want > 1 else 0.3)
        while len(list(here.iterdir())) < want and time.monotonic() < end: time.sleep(0.01)
        if want == 1: (here / str(os.getpid())).unlink()
        return len(list(here.iterdir())) >= want if want > 1 else not list(here.iterdir())
    return True
def together(n): return n if meet(n, 3) else -1
def alone(n): return n if meet(n, 1) else -1
def right(n): return n
def wrong(n): return n + (n == 2)
def crash(n): os._exit(3)
def reads(n): return n + int((HERE / "extra").read_text())
"""


class Beside(Case):
    def setUp(self):
        super().setUp()
        (self.root / "here").mkdir()
        (self.root / "extra").write_text("0")
        (self.root / "app.py").write_text(APP)
        self.rule.write_text("flow f\nin n 0..3\nout y = n\n")

    def flows(self, *names, **fields):
        return [dict(worker=[sys.executable, "app.py"], watch=["app.py"], call=dict(name=name), **fields) for name in names]

    def test_small_flows_meet(self):
        self.prove(self.project(*self.flows(*["together"] * 3)))

    def test_flows_that_share_something_run_one_by_one(self):
        self.prove(self.project(*self.flows(*["alone"] * 3, jobs=1)))

    def test_each_flow_keeps_its_own_verdict(self):
        names = ["right", "wrong", "crash", "right", "wrong"]
        kept = ("status", "inputs", "observations", "first", "reason", "checks", "worker")
        both = []
        for jobs in ({}, {"jobs": 1}):
            project = self.project(*self.flows(*names, **jobs))
            reports = self.prove(project, "error")["reports"]
            self.assertEqual([reports[f"F{i}"]["status"] for i in range(5)], ["pass", "fail", "error", "pass", "fail"])
            both.append([{k: r.get(k) for k in kept} for r in reports.values()])
        self.assertEqual(json.dumps(both[0]), json.dumps(both[1]))

    def test_a_failure_replays_and_a_repair_passes(self):
        project = self.project(*self.flows("right", "wrong"))
        first = self.prove(project, "fail")["reports"]["F1"]["first"]
        self.assertEqual(project.dispatch(dict(op="replay", id="F1"))["index"], first["index"])
        self.edit(self.root / "app.py", "n + (n == 2)", "n")
        self.prove(project)

    def test_stored_passes_still_know_their_files(self):
        flows = self.flows("right", "right", "reads", checkpoint=True)
        for count in ("executed", "reused"):
            self.assertEqual(self.prove(self.project(*flows))["checkpoint"][count], 3)
        (self.root / "extra").write_text("1")
        answer = self.prove(self.project(*flows), "fail")
        self.assertEqual(answer["checkpoint"]["reused"], 2)
        self.assertEqual(answer["reports"]["F2"]["status"], "fail")


if __name__ == "__main__":
    unittest.main()
