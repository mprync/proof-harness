"""Every run of simultaneous requests is judged, without a database."""
from functools import partial
from itertools import cycle
import json
from pathlib import Path
import subprocess
import sys
from threading import Lock, Timer
import unittest
from unittest.mock import patch

from . import http_steps, test_outside, together
from .together import every_order

# A purse in the memory of an application that tells a bank about every payment.
PURSE = '''import json, os, threading, urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
purse, lock, pool = {}, threading.Lock(), ThreadPoolExecutor()

def tell(amount, name="BANK"):
    request = urllib.request.Request(os.environ[name] + "/paid", json.dumps(amount).encode(), method="POST")
    with urllib.request.urlopen(request) as reply:
        return json.loads(reply.read())

def pay(amount):
    held = purse["held"]
    if amount > held:
        return 402
    purse["held"] = held - amount
    tell(amount)
    return 200

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *_): pass
    def reply(self, status):
        body = json.dumps(purse).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        self.reply(200)
    def do_POST(self):
        amount = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/open":
            purse["held"] = amount
            return self.reply(200)
        self.reply(pay(amount))

server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
'''
PAYS = """    purse["held"] = held - amount
    tell(amount)
"""


class Orders(unittest.TestCase):
    def app(self, *odd, wrong="wrong"):
        """Two groups of two round trips. Each odd run sends one more first and may answer differently."""
        runs = []

        def run(choose):
            n = len(runs)
            left = {0: 2 + (n in odd), 1: 2}
            history = ()
            while any(left.values()):
                ready = tuple(g for g in left if left[g])
                pick = choose(ready, history)
                left[pick] -= 1
                history += (("extra" if n in odd else "trip", pick),)
            runs.append(n)
            return wrong if n in odd else "right"
        return run, runs

    def test_every_order_runs_once(self):
        run, runs = self.app()
        found = every_order(run, 100)
        self.assertEqual({f["order"] for f in found}, {"AABB", "ABAB", "ABBA", "BAAB", "BABA", "BBAA"})
        self.assertEqual((len(found), len(runs), {f["result"] for f in found}), (6, 6, {"right"}))

    def test_a_wrong_result_is_kept_when_the_application_then_changes_its_round_trips(self):
        for odd in ((0,), (3,), (5,), (0, 4)):
            with self.subTest(odd):
                found = every_order(self.app(*odd)[0], 100)
                self.assertEqual([f["result"] for f in found].count("wrong"), 1)
                self.assertEqual(len({f["order"] for f in found if f["result"] == "right"}), 6)

    def test_a_right_result_from_a_first_run_changes_nothing(self):
        self.assertEqual(every_order(self.app(0, wrong="right")[0], 100), every_order(self.app()[0], 100))

    def test_true_and_1_are_different_results(self):
        run, _ = self.app(0, wrong=True)
        found = every_order(lambda choose: 1 if run(choose) == "right" else True, 100)
        self.assertEqual([type(f["result"]) for f in found].count(bool), 1)

    def test_an_application_that_never_repeats_itself_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "did not repeat"):
            every_order(self.app(*range(0, 99, 2))[0], 100)


class Services(test_outside.Outside):
    """Groups take turns at each call to a service, so what the application holds in memory meanwhile is judged."""
    RULE = """flow pay
in opening 1..3
in first 1..2
in second 1..1
see first_status int
see second_status int
see calls int
see held int
check paid = held == opening - if(first_status == 200, first, 0) - if(second_status == 200, second, 0)
check covered = held >= 0
check told = calls == if(first_status == 200, 1, 0) + if(second_status == 200, 1, 0)
check refused = if(first + second <= opening, first_status + second_status == 400, first_status + second_status != 400)
"""
    BANK = {"env": "BANK", "replies": [{"on": "POST /paid", "json": {}}]}

    GROUPS = [[{"http": "POST /pay", "json": name, "take": ["status"]}] for name in ("$1", "$2")]
    OPEN, READ = {"http": "POST /open", "json": "$0", "id": "opened"}, {"http": "GET /", "take": ["/held"]}

    def purse(self, planted=PAYS, groups=GROUPS, **changes):
        self.app.write_text(PURSE)
        if planted != PAYS:
            self.edit(self.app, PAYS, planted)
        return self.flow(self.RULE, "server.py", **{"reuse": True, "services": {"bank": self.BANK}, "steps": [
            self.OPEN, {"together": groups}, {"service": "bank", "take": ["count"]}, self.READ], **changes})

    def orders(self, row, planted=PAYS, groups=GROUPS, **changes):
        """What each order gives for one row."""
        self.purse(planted, groups, **changes)
        driver = str(Path(http_steps.__file__))
        ran = subprocess.run([sys.executable, "-B", driver, "", "steps.json", sys.executable, "server.py"], cwd=self.root,
                             input=json.dumps([row]) + "\n", text=True, capture_output=True, timeout=60)
        if ran.returncode:
            return ran.stderr
        (found,), = map(json.loads, ran.stdout.splitlines())
        self.assertEqual(len({entry["order"] for entry in found["$orders"]}), len(found["$orders"]))
        return {entry["order"]: entry["result"] for entry in found["$orders"]}

    def test_a_call_waits_for_a_turn_before_it_is_served_and_before_it_is_answered(self):
        found = self.orders([3, 1, 2])
        # The other group's code never runs right after a call was served, because that is the same as before it.
        half = ["AAABBB", "ABAABB", "ABABBA", "ABBAAB", "ABBBAA"]
        self.assertEqual(sorted(found), half + sorted(order.translate({65: 66, 66: 65}) for order in half))
        self.assertEqual(list(found.values()), [[200, 200, 2, 0]] * 10)

    def test_what_changes_during_a_call_is_judged(self):
        self.prove(self.purse())
        for name, planted in ("a payment is lost", """    tell(amount)
    purse["held"] = held - amount
"""), ("a payment is spent twice", """    tell(amount)
    purse["held"] -= amount
"""):
            with self.subTest(name):
                self.first(self.purse(planted))

    def test_answers_may_arrive_in_another_order_than_the_calls_were_served(self):
        """The bank numbers its receipts. The last one that the application stores must be the latest."""
        replies = [{"on": "POST /paid", "json": n, "times": 1} for n in (1, 2)]
        found = self.orders([3, 1, 2], """    purse["held"] = tell(amount)
""", services={"bank": {"env": "BANK", "replies": replies}})
        self.assertEqual({result[3] for result in found.values()}, {1, 2}, found)


    def test_a_group_can_be_interrupted_between_its_requests(self):
        groups = [[self.GROUPS[0][0], {"http": "GET /", "take": ["/held"]}], self.GROUPS[1]]
        found = self.orders([3, 1, 2], groups=groups)
        self.assertEqual({tuple(result) for result in found.values()}, {(200, 2, 200, 2, 0), (200, 0, 200, 2, 0)})

    def test_calls_with_and_without_a_database_are_ordered_or_refused_by_name(self):
        twice = """    purse["held"] = held - amount
    list(pool.map(tell, [amount, amount]))
"""
        never = """    purse["held"] = held - amount
"""
        for words, planted, groups, changes in (
                ("two round trips at once", twice, self.GROUPS, {}),
                ("no group reached a service", never, self.GROUPS, {}),
                ("more than 5 orders", PAYS, self.GROUPS, {"steps": [
                    self.OPEN, {"together": self.GROUPS, "bound": 5}, {"service": "bank", "take": ["count"]}]}),
                ("retries is for a database", PAYS, self.GROUPS, {"steps": [{"together": self.GROUPS, "retries": 1}]}),
                ("cannot order the round trips to SQLite", PAYS, self.GROUPS, {"schema": "CREATE TABLE a(b)"}),
                ("it needs one of them", PAYS, self.GROUPS, {"services": {}})):
            with self.subTest(words):
                self.assertIn(words, self.orders([3, 1, 2], planted, groups, **changes))

    def test_a_lock_held_during_a_call_is_an_error(self):
        turns, lock = together.Turns(), Lock()

        def work():
            with lock:
                turns.call("paid", lambda: None)

        with patch.object(together, "STALLED", 0.1), self.assertRaisesRegex(ValueError, "stopped inside the application"):
            together.every_order(lambda choose: turns.run([work, work], choose), 100)

    def test_two_groups_that_go_on_together_may_come_back_in_any_order(self):
        """As after a deadlock, when a server turns one request down and serves the other at the same moment."""
        first = cycle((0, 1))

        class Locks(together.Turns):
            waiting = ()

            def locked(self):
                """The second of two requests for a lock ends the wait of both, but one answer comes a little later."""
                if len(self.waiting) == 2 == len(self.blocked()):
                    groups, self.waiting = self.waiting, ()
                    turn = next(first)
                    self.answer(groups[turn])
                    Timer(0.02, self.answer, [groups[1 - turn]]).start()
                return len(self.waiting)

            def answer(self, group):
                with self.turn:
                    group.answered = True
                    self.moved()

        turns = Locks()

        def work(n):
            turns.call("update", lambda: None)
            with turns.turn:
                group = turns.groups[n]
                turns.waiting += group,
                turns.turn.wait_for(lambda: group.answered and not group.waiting)
            turns.call(("commit", "rollback")[n], lambda: None)
            return n

        found, repeated = together.explore(lambda choose: turns.run([partial(work, 0), partial(work, 1)], choose), 200)
        self.assertTrue(repeated)
        self.assertEqual({str(entry["result"]) for entry in found}, {"[0, 1]"})
        self.assertGreater(len(found), 2)


if __name__ == "__main__":
    unittest.main()
