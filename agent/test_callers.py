"""Two callers at once of an application in another process: how their requests meet and what is judged."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from itertools import cycle
import os
from pathlib import Path
from queue import Queue
import re
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time
import unittest
from unittest.mock import patch

from . import callers, http_steps, inside, test_outside

# A counter in the memory of an application, which tells a log about every change.
COUNTER = '''import json, os, threading, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
lock = threading.Lock()
count = 0

def tell():
    with urllib.request.urlopen(os.environ["LOG"] + "/changed") as reply:
        reply.read()

def add():
    global count
    with lock:  # adds
        before = count
        tell()
        count = before + 1
        return count

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *_): pass
    def reply(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self): self.reply(count)
    def do_POST(self):
        global count
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/open":
            count = 0
        self.reply(add() if self.path == "/add" else 0)

server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
'''


class Answers(BaseHTTPRequestHandler):
    """It sends an answer in two parts and keeps the connection."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("content-length", "1")
        self.end_headers()
        self.wfile.write(b"0")


class Requests(unittest.TestCase):
    """One application in this process, which notes when it had each whole request."""

    def meet(self, server, first, places, gap, works):
        got = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                got.append((self.path[1:], time.perf_counter()))
                self.send_response(204)
                self.end_headers()

        app = server(("127.0.0.1", 0), Handler)
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        Thread(target=app.serve_forever, daemon=True).start()
        with closing(callers.Clients(app.server_port)) as clients, closing(callers.Stops()) as stops:
            def call(name):
                with clients.one() as client:
                    client.timeout = 5
                    client.request("POST", "/" + name, b"12345")
                    return client.getresponse().read()

            both = callers.Callers(stops, [[(name, lambda name=name: call(name)) for name in work] for work in works], list)
            order = both.meet(first, {}, (*places, gap))
            both.result(order)
        return order, dict(got)

    def test_the_ends_of_two_requests_come_together(self):
        order, got = self.meet(ThreadingHTTPServer, 1, (0.9, 0), 0.05, [["a1", "a2"], ["b1", "b2"]])
        self.assertEqual(order, "call 2 of A comes 50000 µs after call 1 of B")
        self.assertGreaterEqual(got["a2"] - got["b1"], 0.03)
        self.assertLess(got["a1"], got["b1"])
        self.assertLess(got["b1"], got["b2"])

    def test_an_application_that_takes_one_connection_at_a_time_is_not_called_stuck(self):
        for places in ((0, 0), (0, 0.9), (0.9, 0)):
            with self.subTest(places):
                self.assertEqual(len(self.meet(HTTPServer, 0, places, 0, [["a1", "a2"], ["b1", "b2"]])[1]), 4)

    def test_a_connection_that_the_application_closed_is_not_used_again(self):
        class Short(Answers):
            timeout = 0.05  # Without a word to the client, as a Node server does after 5 s.

        with ThreadingHTTPServer(("127.0.0.1", 0), Short) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            with closing(callers.Clients(server.server_port)) as clients:
                for _ in range(3):
                    with clients.one() as one:
                        one.request("GET", "/")
                        self.assertEqual(one.getresponse().read(), b"0")
                    time.sleep(0.2)
            server.shutdown()

    def test_an_answer_in_two_parts_does_not_wait_for_a_confirmation(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), Answers) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            with closing(callers.Clients(server.server_port)) as clients:
                took = []
                for _ in range(50):
                    with clients.one() as one:
                        one.timeout, began = 5, time.monotonic()
                        one.request("GET", "/")
                        one.getresponse().read()
                        took.append(time.monotonic() - began)
            server.shutdown()
        self.assertLess(sorted(took)[25], 0.03)  # Linux would take 40 ms for each but the first ones.

    def test_a_caller_without_a_request_keeps_nobody_waiting(self):
        for works in (["a1"], []), ([], ["b1"]):
            with self.subTest(works):
                self.meet(ThreadingHTTPServer, 0, (0, 0), 0, works)


class Runs(unittest.TestCase):
    """Every stop has its turn, in an application that is nothing but a function."""

    def search(self, add, rows, stays=False, begin=0, ran=None):
        """What each row gave, with the runs that it took. `add` is the only action, and its value the row's word for it."""
        search, state, plans = callers.Search(stays), {"count": begin}, []
        meet = callers.Callers.meet
        self.enterContext(patch.object(callers.Callers, "meet", lambda self, first, plan, ends=None: (
            plans.append((first, tuple(sorted(plan.items())), ends is None)), meet(self, first, plan, ends))[1]))

        def row(one, two):
            def run(meet, afresh):
                if ran is not None:
                    ran.append(afresh)
                stops = callers.Stops()
                state["count"] = begin
                if afresh:
                    state.pop("made", None)
                with closing(stops):
                    works = [[("add", lambda word=word: add(stops, state, word)) for word in words] for words in (one, two)]
                    return meet(callers.Callers(stops, works, lambda: [state["count"]]))

            plans.clear()
            return *search.row(run, [one, two], stays), list(plans)

        return [row(*words) for words in rows]

    def explore(self, add):
        return self.search(lambda stops, state, _: add(stops, state), [(["add"], ["add"])])[0][0]

    def test_a_caller_is_held_at_each_call_and_each_answer(self):
        def add(stops, state):
            before = state["count"]
            stops.call(("log", "tell"), int)
            state["count"] = before + 1
            return before + 1

        found = self.explore(add)
        self.assertEqual({tuple(entry["after"]) for entry in found}, {(1,), (2,)})
        self.assertGreaterEqual(sum(entry["times"] for entry in found), callers.MORE[1])
        orders = " ".join(entry["order"] for entry in found)
        self.assertRegex(orders, "stops at the (call|answer)")

    def test_the_database_says_that_a_caller_waits_for_a_lock_where_it_waited_before(self):
        class Steps:
            """An application whose thread waits at one step, where it asks the database."""
            loaded = waits = made = lambda self: True
            step = lambda self: 7
            rest = list
            lead = lambda *_: None

        for name, answers, soon in ("nobody can say", None, False), ("it waits", (0, 1), True), ("only another waits", (1, 1), False):
            with self.subTest(name), closing(callers.Stops()) as stops:
                counts, freed = cycle(answers or ()), Event()
                stops.locked = answers and (lambda counts=counts: next(counts))
                stops.waited, stops.asked = set(), set()
                self.addCleanup(freed.set)
                took = []
                for _ in range(5):
                    stops.inside = None
                    stops.begin({})
                    stops.inside = Steps()
                    began = time.monotonic()
                    stops.lead(0, Thread(target=lambda: (stops.pass_by("a request to the database"), freed.wait()), daemon=True).start, False)
                    took.append(time.monotonic() - began)
                stops.inside = None
                self.assertGreaterEqual(took[0], callers.STILL)  # Whatever ends its wait by itself has the time to do so.
                (self.assertLess if soon else self.assertGreaterEqual)(min(took[1:]), callers.STILL)

    def test_every_stop_and_every_pair_of_stops_has_one_turn(self):
        def add(stops, state, word):
            for _ in range(int(word)):
                stops.call(("log", "tell"), int)

        (found, tried, plans), = self.search(add, [(["2"], ["3"])])
        self.assertEqual(tried, {"stops": [10, 10], "pairs": [48, 48], "starts": [0, 0]})
        stopped = [(first, plan) for first, plan, directed in plans if directed]
        self.assertEqual(len(stopped), 2 + 10 + 48)
        self.assertEqual(len(set(stopped)), len(stopped))
        self.assertEqual(sum(entry["times"] for entry in found), len(plans))

    def test_too_many_stops_are_spread_evenly_and_the_same_in_every_proof(self):
        def add(stops, state, word):
            for _ in range(int(word)):
                stops.pass_by("a step")

        one, two = (self.search(add, [(["200"], ["120"])])[0] for _ in range(2))
        self.assertEqual((one[1], one[2]), (two[1], two[2]))
        self.assertEqual(one[1]["stops"], [250, 320])
        self.assertEqual(one[1]["pairs"][0], 250)
        self.assertGreater(one[1]["pairs"][1], 250)
        places = sorted((first, *plan[0]) for first, plan, _ in one[2] if len(plan) == 1)
        self.assertEqual(len(set(places)), 250)
        for first, most in ((0, 200), (1, 120)):
            at = [0, *(place for one, _, place in places if one == first), most + 1]
            self.assertLessEqual(max(b - a for a, b in zip(at, at[1:])), 3)

    def test_a_row_that_comes_back_is_explored_again_only_if_the_application_changed(self):
        def add(stops, state, word):
            stops.call(("log", "tell"), int)
            state["count"] += int(word) + state.get("more", 0)
            if word == "9":
                state["more"] = 1
            return state["count"]

        rows = [(["1"], ["2"]), (["1"], ["2"]), (["2"], ["1"]), (["2"], ["1"]), (["9"], []), (["1"], ["2"])]
        first, again, mirror, both, one, changed = self.search(add, rows)
        self.assertEqual(first[1]["stops"], [4, 4])
        for name, (_, tried, plans), most in (("again", again, 2), ("mirror", mirror, 2 + callers.MORE[1]), ("both", both, 2), ("one", one, 1)):
            with self.subTest(name):
                self.assertEqual((tried["stops"], len(plans)), ([0, 0], most))
        self.assertEqual((changed[1]["stops"], len(changed[2])), ([4, 4], len(first[2])))

    def test_a_row_whose_requests_go_another_way_is_explored_again(self):
        def add(stops, state, word):
            state["times"] = state.get("times", 0) + 1
            for _ in range(1 + (word == "1" and state["times"] > 32)):
                stops.pass_by("a step")

        first, again = self.search(add, [(["1"], ["2"])] * 2)
        self.assertEqual((first[1]["stops"], again[1]["stops"]), ([2, 2], [3, 3]))

    def test_two_equal_callers_stand_for_each_other(self):
        def add(stops, state, word):
            stops.call(("log", "tell"), int)

        (_, tried, _), = self.search(add, [(["1"], ["1"])])
        self.assertEqual(tried["stops"], [2, 2])

    def test_a_new_application_is_stopped_first_where_only_a_first_request_comes(self):
        def add(stops, state, word):
            for _ in range(20):
                stops.pass_by("a usual step")
            if "made" not in state:
                for _ in range(9):
                    stops.pass_by("a first step")
                state["made"] = [0]  # Two requests can both make one.
            state["made"][0] += 1
            state["count"] = state["made"][0]
            return state["count"]

        (found, tried, plans), = self.search(add, [(["1"], ["1"])], stays=True)
        self.assertEqual(tried["starts"], [9 + callers.AFRESH, 29])
        lost = [entry for entry in found if entry["after"] == [1]]
        self.assertRegex(" ".join(entry["order"] for entry in lost), "A stops at a first step, in a new application")

    def test_callers_that_wait_for_each_other_are_stuck(self):
        lock = Lock()

        def add(stops, state):
            if not lock.acquire(timeout=0.5):
                raise TimeoutError
            stops.call(("log", "tell"), int)  # The lock is never given back.
            return 0

        self.addCleanup(setattr, callers.Clients, "stuck", False)
        self.assertRegex(self.explore(add)[-1]["deadlock"], "B does not end add")

    def test_two_threads_at_one_stop_do_not_both_wait_for_one_release(self):
        with tempfile.TemporaryDirectory() as folder, closing(callers.Stops(folder)) as stops:
            stops.inside.lead(0, 1)
            stops.alone = 0
            turn = stops.inside.page[inside.TURN]
            self.assertTrue(stops.hold(0, turn, "app.py:1"))
            self.assertFalse(stops.hold(0, turn, "app.py:1"))

    @unittest.skipUnless(shutil.which("ruby"), "needs Ruby")
    def test_a_turn_that_ends_at_a_stop_in_ruby_still_names_its_caller(self):
        ends = """ProofHarnessStops.singleton_class.prepend(Module.new do
  def get(word) = super.tap { put(ProofHarnessStops::ALONE, 0) if word == ProofHarnessStops::STOP }
end)
def one = 1
ProofHarnessStops.watch
one
"""
        said = Queue()
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder, "app.rb")
            app.write_text(ends)
            # Nobody waits for the stop any more, so the application goes on.
            with closing(inside.Inside(folder, lambda *stop: said.put(stop))) as stops:
                stops.lead(1, 1)
                turn = stops.page[inside.TURN]
                subprocess.run(["ruby", app], env=stops.environment(os.environ), check=True, timeout=10)
                self.assertEqual(said.get(timeout=5)[:2], (1, turn))

    def test_a_failure_in_a_caller_is_an_error_with_its_order(self):
        def add(stops, state):
            raise ValueError("unexpected HTTP error 500")

        with self.assertRaisesRegex(ValueError, "run 1: A before B: unexpected HTTP error 500"):
            self.explore(add)

    def test_a_caller_waits_for_the_other_one_without_a_stop(self):
        lock = Lock()

        def add(stops, state):
            with lock:
                before = state["count"]
                stops.call(("log", "tell"), int)
                state["count"] = before + 1
                return before + 1

        self.assertEqual({tuple(entry["after"]) for entry in self.explore(add)}, {(2,)})


class Rules(test_outside.Outside):
    RULE = """flow counter
steps 0..1
threads 2
state count = 0
state told = 0
do add
  set count = count + 1
  set told = told + 1
  out count = count
do shown
  out count = count
do told
  out calls = told
"""
    ACTIONS = {"add": [{"http": "POST /add", "take": [""]}], "shown": [{"http": "GET /", "take": [""]}], "told": [{"service": "log", "take": ["count"]}]}

    def counter(self, *edits, rule=RULE, worker=("server.py",), **changes):
        self.app.write_text(COUNTER)
        for old, new in edits:
            self.edit(self.app, old, new)
        plan = {"reuse": True, "services": {"log": {"env": "LOG", "replies": [{"on": "GET /changed", "json": 0}]}},
                "steps": [{"http": "POST /open", "id": "opened"}],
                "actions": self.ACTIONS, **changes}
        return self.flow(rule, *worker, **{name: value for name, value in plan.items() if value})

    def passes(self, project):
        result = project.dispatch({"op": "prove"})
        self.assertEqual((result["status"], result["coverage"]), ("pass", "sampled"), result)
        self.assertNotIn("proof_sha256", result)
        return result

    def test_a_correct_application_passes_and_the_result_says_that_runs_were_sampled(self):
        result = self.passes(self.counter())
        self.assertEqual(result["rows"], 16)
        self.assertGreater(result["schedules"]["count"], 100)

    def test_an_application_can_be_started_again_for_every_run(self):
        rule = self.RULE.replace("do shown\n  out count = count\n", "")
        actions = {name: steps for name, steps in self.ACTIONS.items() if name != "shown"}
        self.assertEqual(self.passes(self.counter(rule=rule, actions=actions, reuse=False))["rows"], 9)

    def test_a_lost_update_names_its_run(self):
        first = self.first(self.counter(("with lock:  # adds", "if True:")))
        self.assertRegex(first["order"], "run [0-9]+: ")

    QUICK = """flow counter
steps 0..1
threads 2
state count = 0
do add
  set count = count + 1
  out count = count
do shown
  out count = count
"""

    def quick(self, *edits, **changes):
        """The counter without its log, so nothing outside the application is asked."""
        actions = {name: self.ACTIONS[name] for name in ("add", "shown")}
        return self.counter(("        tell()\n", ""), *edits, rule=self.QUICK, services=None, actions=actions, **changes)

    @unittest.skipUnless(hasattr(sys, "monitoring"), "needs Python 3.12")
    def test_a_caller_stops_between_two_steps_of_a_python_application(self):
        found = self.passes(self.quick())
        self.assertGreater(found["schedules"]["stops"]["of"], 40)
        self.assertNotIn("not stopped inside", str(found))
        for name, *edits in (("lost", ("with lock:  # adds", "if True:")),
                             ("shown too late", ("        return count\n\nclass", "    return count\n\nclass"))):
            with self.subTest(name):
                self.assertRegex(self.first(self.quick(*edits))["order"], r"stops at server\.py:[0-9]+")

    @unittest.skipUnless(hasattr(sys, "monitoring"), "needs Python 3.12")
    def test_a_start_of_microseconds_is_met_in_a_new_application(self):
        make = ("    global count\n    with lock:  # adds", "    global count, lock\n    if lock is None:\n        lock = threading.Lock()\n        count = 0\n"
                "    with lock:  # adds")
        late = ("lock = threading.Lock()\ncount", "lock = None\ncount")
        self.assertRegex(self.first(self.quick(make, late))["order"], r"stops at server\.py:[0-9]+, in a new application")

    @unittest.skipUnless(hasattr(sys, "monitoring"), "needs Python 3.12")
    def test_an_application_that_serves_one_caller_at_a_time_is_not_stopped_at_every_step(self):
        one = ("server = ThreadingHTTPServer", "server = HTTPServer")
        self.assertLess(self.passes(self.quick(("with lock:  # adds", "if True:"), one))["schedules"]["stops"]["tried"], 10)

    def test_an_application_that_lets_nobody_in_is_named_in_the_result(self):
        self.assertIn("the callers were not stopped inside the application", str(self.passes(self.quick(worker=("-I", "server.py")))))

    def test_a_deadlock_is_named_and_later_rows_still_run(self):
        report = self.prove(self.counter(("with lock:  # adds", "if lock.acquire():")), "fail")["reports"]["F0"]
        self.assertIn("deadlock", str(report["first"]))
        self.assertEqual(report["executed"], 16)

    def test_a_deadlock_in_the_last_row_is_no_error_because_late_work_of_others_was_owed(self):
        waits = ("def do_GET(self): self.reply(count)", """def do_GET(self):
        global shown
        shown += 1
        if shown == 2: time.sleep(600)
        self.reply(count)""")
        project = self.quick(waits, ("import json, os,", "import time, json, os,"), ("count = 0\n\ndef", "count = shown = 0\n\ndef"),
                             ("        global count\n        self.rfile", "        global count, shown\n        self.rfile"),
                             ("            count = 0\n", "            count = shown = 0\n"))
        report = self.prove(project, "fail")["reports"]["F0"]
        self.assertIn("deadlock", str(report["first"]))

    def test_what_cannot_be_two_callers_is_refused(self):
        two = dict(self.ACTIONS, add=[{"http": "POST /add", "id": "added"}, {"http": "GET /", "take": [""]}])
        self.reason(self.counter(actions=two), "between two of them the other caller would come in")

    def test_a_database_that_cannot_be_watched_is_named_in_the_result(self):
        result = self.passes(self.counter(database={"engine": "sqlite", "schema": ["CREATE TABLE t (a)"], "env": "STORE"}))
        self.assertIn("the callers were not stopped at the database", str(result))


if __name__ == "__main__":
    unittest.main()
