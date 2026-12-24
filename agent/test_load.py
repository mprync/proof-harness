"""A load step measures an application whose speed and mistakes are known, so what it says can be checked."""
from decimal import Decimal
import json
import signal
import subprocess
import sys
import time
import unittest

from . import load
from .test_values import ENGINE, ROOT, Case

APP = r'''
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
import json, os, sys, threading, time

fault, seen, lock = sys.argv[1] if len(sys.argv) > 1 else "", count(), threading.Lock()

class App(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *args): pass
    def do_GET(self):
        self.answer(200, {"engine": "PROOF_HARNESS_ENGINE" in os.environ})
    def do_POST(self):
        sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with lock:
            turn = next(seen)
        if fault == "slow":
            time.sleep(0.06)
        if fault == "sometimes slow" and turn % 10 == 9:
            time.sleep(0.06)
        if fault == "drops" and turn % 50 == 0:
            self.close_connection = True
            return
        total = sent["quantity"] * 3
        if fault == "wrong" and turn % 100 == 99:
            total += 1
        self.answer(500 if fault == "fails" else 201, {"id": sent.get("id"), "total": total})
    def answer(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Who", self.headers.get("X-Who", ""))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

class Server(ThreadingHTTPServer):
    request_queue_size = 100

server = Server(("127.0.0.1", 0), App)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
'''
RULE = """flow pay
in quantity 1..2
out count = 200
out wrong = 0
out errors = 0
see p95 decimal(3)
check fast = p95 < 40
"""
STEP = {"load": {"http": "POST /pay", "json": {"quantity": "$0"}, "users": 20, "rate": 200, "seconds": 1,
                 "expect": {"status": 201, "/total": "$0"}},
        "take": ["count", "wrong", "errors", "p95"]}


class Load(Case):
    def setUp(self):
        super().setUp()
        self.app = self.root / "app.py"
        self.app.write_text(APP)
        self.write(RULE.replace("quantity 1..2", "quantity 1..2\nin total 3..6"), STEP)

    def write(self, rule, *steps, **settings):
        self.rule.write_text(rule)
        (self.root / "steps.json").write_text(json.dumps(dict(settings, steps=steps)))

    def flow(self, *faults, **settings):
        return self.project(dict(scenario="steps.json", worker=[sys.executable, str(self.app), *faults], **settings))

    def observed(self, load, take, *faults, status="pass"):
        """The result of a rule that takes these and asks nothing of them."""
        names = [name.replace(".", "_") for name in take]
        kind = {"count": "int", "errors": "int", "wrong": "int"}
        lines = [f"see {name} {kind.get(name, 'decimal(3)')}\ncheck c{name} = {name} >= 0" for name in names]
        self.write("flow pay\nin quantity 1..1\n" + "\n".join(lines) + "\n", {"load": load, "take": take})
        reply = self.flow(*faults).dispatch(dict(op="prove"))
        self.assertEqual(reply["status"], status, reply)
        return reply


class Steps(Load):
    PAY = {"http": "POST /pay", "json": {"quantity": 1}, "users": 10, "rate": 200, "seconds": 0.5}

    def reason(self, load, take=("count",), *faults):
        return self.observed({**self.PAY, **load}, list(take), *faults, status="error")["reports"]["F0"]["reason"]

    def test_what_nobody_asked_about_is_an_error(self):
        self.assertIn("1 of 100 answers were wrong: request ", self.reason({"expect": {"/total": 3}}, ["p95"], "wrong"))
        self.assertIn("2 of 100 requests got no answer: the application closed the connection without an answer (2)",
                      self.reason({}, ["p95"], "drops"))
        # Without an expectation, a right answer is at least a successful one.
        self.assertIn("got status 500", self.reason({}, ["p95"], "fails"))
        self.observed({**self.PAY, "expect": {"status": 500}}, ["p95"], "fails")

    def test_each_answer_can_depend_on_the_number_of_its_request(self):
        step = {**self.PAY, "json": {"quantity": 1, "id": "$n"}, "headers": {"X-Who": "$n"}}
        self.observed({**step, "expect": {"/id": "$n", "/total": 3, "@X-Who": "$n"}}, ["count"])
        self.assertIn("request 1 got /id 1 instead of 0", self.reason({**step, "expect": {"/id": 0}}))

    def test_a_step_that_cannot_measure_says_why(self):
        for load, take, reason in (
                ({"rate": 20}, ["p95"], "p95 needs at least 20 requests, and there were 10"),
                ({"users": 0}, ["count"], "expected 1 to 1000 users"), ({"rate": 0}, ["count"], "expected a rate"),
                ({"seconds": 0}, ["count"], "needs some seconds"), ({"color": 1}, ["count"], "invalid load step"),
                ({}, ["p100"], "takes count"),
                ({"raw": ["aaaa", "$n"], "json": None}, ["count"], "choose one of json"),
                ({"headers": {"x": "$n-1"}}, ["count"], "$n stands alone")):
            with self.subTest(reason):
                self.assertIn(reason, self.reason(load, take))

    def test_an_application_that_is_gone_is_an_error(self):
        self.app.write_text(APP.replace('        sent = json', '        os._exit(1)\n        sent = json'))
        self.assertIn("no request got an answer", self.reason({}, ["errors"]))


class Proofs(Load):
    def total(self):
        """The right answer comes from the rule's own inputs."""
        self.write(RULE.replace("in quantity 1..2", 'in quantity 2..2\nin total 6..6'), {
            **STEP, "load": {**STEP["load"], "expect": {"status": 201, "/total": "$1"}}})

    def test_a_pass_is_measured_and_names_the_machine(self):
        self.total()
        reply = self.flow().dispatch(dict(op="prove"))
        self.assertEqual((reply["status"], reply["coverage"], reply["measured"]), ("pass", "measured", ["F0"]), reply)
        self.assertNotIn("proof_sha256", reply)
        self.assertEqual(reply["machine"].keys(), {"system", "processor", "cores"})
        self.assertTrue(all(reply["machine"].values()))
        done = subprocess.run([ROOT / "ph", "prove", "charge.rf", "--http", "steps.json", sys.executable, "app.py"],
                              cwd=self.root, capture_output=True, text=True, timeout=120)
        said = json.loads(done.stdout)
        self.assertEqual((done.returncode, said["status"], said["coverage"]), (0, "pass", "measured"), said)

    def test_a_slow_answer_and_a_wrong_one_in_a_hundred_fail(self):
        self.total()
        for fault, field, note in (("slow", "fast", None), ("sometimes slow", "fast", None),
                                   ("wrong", "wrong", "2 of 200 answers were wrong"),
                                   ("drops", "errors", "4 of 200 requests got no answer")):
            with self.subTest(fault):
                project = self.flow(fault)
                reply = project.dispatch(dict(op="prove"))
                self.assertEqual((reply["status"], reply["coverage"]), ("fail", "measured"), reply)
                self.assertEqual(reply["reports"]["F0"]["first"]["field"], field, reply)
                if note:
                    self.assertIn(note, "\n".join(reply["notes"]["F0"]))
                again = project.dispatch(dict(op="replay", id="F0"))
                self.assertEqual((again["status"], again["field"]), ("fail", field))

    def test_a_measurement_is_never_stored_or_shared(self):
        self.total()
        with self.assertRaisesRegex(ValueError, "a scenario with a load step cannot use checkpoint"):
            self.flow(checkpoint=True).dispatch(dict(op="prove"))
        with self.assertRaisesRegex(ValueError, "needs this machine to itself"):
            self.flow(jobs=2).dispatch(dict(op="prove"))

    def test_the_application_does_not_see_the_engine(self):
        self.write("flow env\nin n 1..1\nout engine = false\n", {"http": "GET /", "take": ["/engine"]})
        self.prove(self.flow())


class Units(unittest.TestCase):
    def test_a_machine_that_cannot_keep_the_rate_is_an_error(self):
        app = self.enterContext(subprocess.Popen([sys.executable, "-c", APP], stdout=subprocess.PIPE, text=True))
        self.addCleanup(app.kill)
        port = int(app.stdout.readline().rpartition(":")[2])
        plan = dict(port=port, head=[b"GET / HTTP/1.1\r\nHost: a".hex()], body=None, users=50, seconds=1, rate=100,
                    within=5, headers=[], bodies=False, each=False)
        with subprocess.Popen([ENGINE, "load"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as engine:
            engine.stdin.write(json.dumps(plan).encode())
            engine.stdin.close()
            time.sleep(0.4)
            engine.send_signal(signal.SIGSTOP)
            time.sleep(0.5)
            engine.send_signal(signal.SIGCONT)
            said = json.loads(engine.stdout.read())
        self.assertEqual((engine.returncode, said["reason"]), (2, "this machine is too busy to send the requests at their time"))

    def test_a_percentile_is_one_of_the_times_and_needs_enough_of_them(self):
        times = list(range(1, 1001))
        for share, value in (("50", 500), ("95", 950), ("99", 990), ("99.9", 999), ("1", 10)):
            self.assertEqual(load.percentile(times, Decimal(share)), value)
        self.assertEqual(load.percentile([1, 2, 3], Decimal(50)), 2)
        with self.assertRaisesRegex(ValueError, "p99.9 needs at least 1000 requests, and there were 999"):
            load.percentile(times[1:], Decimal("99.9"))

    def test_a_time_is_never_rounded_down(self):
        self.assertEqual([str(load.milliseconds(ns)) for ns in (1, 1000, 1001, 12_000_000)], ["0.001", "0.001", "0.002", "12.000"])
