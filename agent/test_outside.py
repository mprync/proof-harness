"""Other services, programs, files and eventual results, each checked with a planted defect."""
from contextlib import nullcontext
from email.message import Message
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import http_steps, observe, outside
from .observe import Body, Number, Row, comparable, look, route, same, text
from .test_values import Case

SERVER = '''import json, os, sys, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
jobs, sessions = {}, {}

def call(method, url, body=None, timeout=1):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, {"X-Key": "k1", "Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return json.loads(reply.read() or b"null")

def quote(currency):
    for attempt in range(2):
        try:
            return call("GET", os.environ["RATES_URL"] + "/rate/" + currency + "?day=mon&day=tue")["rate"]
        except (urllib.error.URLError, OSError):
            continue
    return None

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *_): pass
    def reply(self, status, body=b"", **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/me":
            who = sessions.get(self.headers.get("Cookie", "").removeprefix("session="))
            return self.reply(200, json.dumps({"who": who, "bearer": self.headers.get("Authorization")}).encode())
        if url.path.startswith("/jobs/"):
            job = jobs[int(url.path[6:])]
            return self.reply(200, json.dumps(job).encode())
        if url.path == "/text":
            return self.reply(200, "caf\\u00e9".encode("latin-1"), Content_Type="text/plain; charset=latin-1", X_Id="007")
        self.reply(404)
    def do_POST(self):
        raw = self.body()
        if self.path == "/login":
            sessions["s1"] = json.loads(raw)["user"]
            return self.reply(200, b'{"token": "t1"}', Set_Cookie="session=s1; Path=/; HttpOnly")
        if self.path == "/form":
            return self.reply(200, json.dumps([self.headers["Content-Type"], parse_qs(raw.decode())]).encode())
        if self.path == "/raw":
            return self.reply(200, raw[::-1], Content_Type="application/octet-stream")
        if self.path == "/jobs":
            key = len(jobs)
            jobs[key] = {"state": "queued", "lines": []}
            def work():
                time.sleep(0.05)
                jobs[key].update(state="done", lines=[1, {"n": 2.50}])
                with open(os.path.join(sys.argv[1], "done.txt"), "w") as out:
                    out.write("finished")
            threading.Thread(target=work).start()
            return self.reply(202, json.dumps({"id": key}).encode())
        order = json.loads(raw)
        rate = quote(order["currency"])
        if rate is None:
            return self.reply(503, b'{"code": "NoRate", "detail": "rates are down"}')
        call("POST", os.environ["LEDGER_URL"] + "/entries", {"total": order["amount"] * rate})
        self.reply(201, json.dumps({"total": order["amount"] * rate}).encode())

server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
'''


class Outside(Case):
    def setUp(self):
        super().setUp()
        self.app = self.root / "server.py"
        self.app.write_text(SERVER)

    def flow(self, rule, *worker, **plan):
        self.rule.write_text(rule)
        (self.root / "steps.json").write_text(json.dumps(plan))
        return self.project(dict(worker=[sys.executable, *(worker or ("server.py", "{dir}"))], scenario="steps.json"))

    def error(self, project):
        self.prove(project, "error")

    def reason(self, project, words):
        self.assertIn(words, self.said(project))

    def said(self, project):
        """The driver explains itself on standard error, which a person sees in the terminal."""
        with tempfile.TemporaryFile() as log:
            kept = os.dup(2)
            os.dup2(log.fileno(), 2)
            try:
                self.error(project)
            finally:
                os.dup2(kept, 2)
                os.close(kept)
            log.seek(0)
            return log.read().decode()


class Services(Outside):
    def order(self, **changes):
        script = {"env": "RATES_URL", "replies": [
            {"on": "GET /rate/$1", "status": 500, "times": 1},
            {"on": "GET /rate/*", "json": {"rate": 2}}]}
        plan = dict(reuse=True, services={"rates": script, "ledger": {"env": "LEDGER_URL", "replies": [
            {"on": "POST /entries", "json": {}}]}}, steps=[
            {"http": "POST /orders", "json": {"amount": "$0", "currency": "$1"}, "take": ["status", "/total"]},
            {"service": "rates", "take": ["count", "/0/path", "/0/headers/X-Key", "/-1/query/day", "/*/method"]},
            {"service": "ledger", "take": ["count", "/0/json/total", "/0/order", "?/0/headers/authorization"]}])
        return self.flow('''flow order
in amount 1..3
in currency "EUR" "USD"
out status = 201
out total = amount * 2
out calls = 2
out path = if(currency == "EUR", "/rate/EUR", "/rate/USD")
out key = "k1"
out days = ["mon","tue"]
out methods = ["GET","GET"]
out entries = 1
out posted = amount * 2
out order = 3
out auth = null
''', **{**plan, **changes})

    def test_requests_are_scripted_and_observed(self):
        self.assertEqual(self.prove(self.order())["rows"], 6)
        for old, new, field in (("range(2)", "range(1)", "status"), ('"k1"', '"k2"', "key"),
                                ('{"total": order["amount"] * rate})\n        self', '{"total": 1 + order["amount"] * rate})\n        self', "posted"),
                                ("day=mon&day=tue", "day=tue&day=mon", "days")):
            with self.subTest(field):
                self.app.write_text(SERVER)
                self.edit(self.app, old, new)
                project = self.order()
                if field == "status":
                    self.reason(project, "no JSON value at '/total'")
                else:
                    self.assertEqual(self.first(project)["field"], field)

    def test_failures_delays_and_dropped_connections(self):
        rule = '''flow order
in amount 1..2
out status = 503
out code = "NoRate"
out calls = 2
'''
        for reply in ({"status": 502}, {"drop": True}, {"delay": 30}):
            with self.subTest(reply):
                self.edit(self.app, "timeout=1", "timeout=0.2") if "delay" in reply else None
                self.prove(self.flow(rule, reuse=True, services={
                    "rates": {"env": "RATES_URL", "replies": [{"on": "GET /rate/EUR", **reply}]}}, env={"LEDGER_URL": "http://127.0.0.1:1"}, steps=[
                    {"http": "POST /orders", "json": {"amount": "$0", "currency": "EUR"}, "take": ["status", "/code"]},
                    {"service": "rates", "take": ["count"]}]))

    def test_an_unexpected_request_is_an_error_even_if_the_application_hides_it(self):
        plan = dict(services={"rates": {"env": "RATES_URL", "replies": []}}, env={"LEDGER_URL": "http://127.0.0.1:1"}, steps=[
            {"http": "POST /orders", "json": {"amount": 1, "currency": "EUR"}, "take": ["status"]},
            {"service": "rates", "take": ["count"]}])
        for reuse in (False, True):
            with self.subTest(reuse):
                self.reason(self.flow("flow o\nin n 0..1\nout status = 503\nout calls = 2\n", reuse=reuse, **plan),
                            "unexpected request GET /rate/EUR")

    def test_an_unobserved_request_is_an_error(self):
        self.edit(self.app, "        self.reply(201", '        call("POST", os.environ["LEDGER_URL"] + "/entries", {})\n        self.reply(201')
        steps = [{"http": "POST /orders", "json": {"amount": 1, "currency": "EUR"}, "take": ["status"]},
                 {"service": "rates", "take": ["count"]},
                 {"service": "ledger", "on": "POST /entries?audit=1", "take": ["count"]}]
        rule = "flow o\nin n 0..1\nout status = 201\nout calls = 2\nout audits = 0\n"
        for reuse in (False, True):
            with self.subTest(reuse):
                self.reason(self.flow(
                    rule, reuse=reuse, steps=steps, services={
                        "rates": {"env": "RATES_URL", "replies": [{"on": "GET /rate/EUR", "json": {"rate": 2}}]},
                        "ledger": {"env": "LEDGER_URL", "replies": [{"on": "POST /entries", "json": {}}]}}),
                    "no step observed POST /entries")
        self.reason(self.flow(rule, steps=steps[:2], services={
            "rates": {"env": "RATES_URL"}, "ledger": {"env": "LEDGER_URL"}}), "no step observes service ledger")

    def test_a_repeated_request_is_an_error_unless_a_step_counts_or_reads_it(self):
        self.edit(self.app, "        self.reply(201", '''        call("POST", os.environ["LEDGER_URL"] + "/entries", {"total": 2})
        self.reply(201''')
        rule = "flow o\nin n 1..2\nout status = 201\nout calls = 2\nout posted = n * 2\n"
        steps = [{"http": "POST /orders", "json": {"amount": "$0", "currency": "EUR"}, "take": ["status"]},
                 {"service": "rates", "take": ["count"]}, {"service": "ledger", "take": ["/0/json/total"]}]
        services = {"rates": {"env": "RATES_URL", "replies": [{"on": "GET /rate/EUR", "json": {"rate": 2}}]},
                    "ledger": {"env": "LEDGER_URL", "replies": [{"on": "POST /entries", "json": {}}]}}
        self.reason(self.flow(rule, steps=steps, services=services), "no step observed POST /entries")

    def test_a_request_after_the_last_observation_is_an_error(self):
        self.edit(self.app, "        self.reply(201", '''        threading.Timer(0.1, call, ("POST", os.environ["LEDGER_URL"] + "/entries", {})).start()
        self.reply(201''')
        self.edit(self.app, "server.serve_forever()", '''import signal
signal.signal(signal.SIGTERM, lambda *_: (time.sleep(0.3), os._exit(0)))
server.serve_forever()''')
        project = self.order(reuse=False)
        self.reason(project, "no step observed POST /entries")

    def test_work_after_the_last_observation_is_looked_for(self):
        late = """        threading.Timer(DELAY, WORK).start()
        self.reply(201"""
        charge = 'lambda: call("POST", os.environ["LEDGER_URL"] + "/entries", {})'
        app = self.app.read_text()
        for work, delay, words, plan in (
                (charge, 0.03, "no step observed POST /entries", {}),
                (charge, 0.03, "no step observed POST /entries", dict(reuse=False)),
                (charge, 0.25, "no step observed POST /entries", dict(quiet=0.5, late=0)),
                (charge, 0.25, "no step observed POST /entries", dict(quiet=0.5, late=0, reuse=False)),
                ("lambda: os._exit(7)", 0.25, "server stopped before shutdown", dict(quiet=0.5, late=0, reuse=False))):
            with self.subTest(work=work, delay=delay, **plan):
                self.app.write_text(app)
                self.edit(self.app, "        self.reply(201", late.replace("DELAY", str(delay)).replace("WORK", work))
                self.reason(self.order(**plan), words)
        self.app.write_text(app)
        self.edit(self.app, "        self.reply(201", "        os._exit(7)\n        self.reply(201")
        for reuse in True, False:
            self.reason(self.order(reuse=reuse), "the application stopped by itself with exit 7")
        self.app.write_text(app)
        self.prove(self.order(quiet=0.01))
        for wrong in (-1, "1", True, 601):
            self.reason(self.order(quiet=wrong), "seconds")

    def test_a_program_that_outlives_the_application_is_an_error(self):
        """It holds the output of the application, which would otherwise never end."""
        self.edit(self.app, "        self.reply(201", """        import subprocess
        subprocess.Popen(["sleep", "60"])
        self.reply(201""")
        start = time.monotonic()
        self.reason(self.order(late=0), "a program that the application started still ran after it")
        self.assertLess(time.monotonic() - start, 30)


class Requests(Outside):
    def test_bodies_other_than_json_and_exact_headers(self):
        plan = dict(reuse=True, steps=[
            {"http": "GET /text", "take": ["text", "@X-Id", "?@X-Missing", "@Content-Length"]},
            {"http": "POST /form", "form": {"a": "$0", "b": ["x y", "&"]}, "take": [""]},
            {"http": "POST /raw", "raw": "AQID", "take": ["raw"]},
            {"http": "POST /raw", "text": ["n=", "$0"], "take": ["text"]}])
        rule = '''flow bodies
in n 1..2
out text = "caf\u00e9"
out id = "007"
out missing = null
out length = 4
out form = if(n == 1, ["application/x-www-form-urlencoded",{"a":["1"],"b":["x y","&"]}], ["application/x-www-form-urlencoded",{"a":["2"],"b":["x y","&"]}])
out raw = "AwIB"
out reversed = if(n == 1, "1=n", "2=n")
'''
        rule = rule.replace("\\u00e9", "\u00e9")
        self.prove(self.flow(rule, **plan))
        self.edit(self.app, 'X_Id="007"', 'X_Id="7", X_Missing="here"')
        first = self.first(self.flow(rule, **plan))
        self.assertEqual((first["field"], first["values"]["actual"]["missing"]), ("id", "here"))

    def test_a_session_and_a_token_reach_later_requests(self):
        plan = dict(steps=[
            {"http": "POST /login", "json": {"user": "$0"}, "id": "login"},
            {"http": "GET /me", "cookies": "login", "headers": {"Authorization": ["Bearer ", "@login/token"]},
             "take": ["/who", "/bearer"]}])
        rule = 'flow me\nin user "ann" "bob"\nout who = user\nout bearer = "Bearer t1"\n'
        self.prove(self.flow(rule, **plan))
        self.edit(self.app, 'json.loads(raw)["user"]', '"ann"')
        self.assertEqual(self.first(self.flow(rule, **plan))["field"], "who")
        self.edit(self.app, ', Set_Cookie="session=s1; Path=/; HttpOnly"', "")
        self.reason(self.flow(rule, **plan), "set no cookie")

    def test_eventual_results_are_awaited_and_never_assumed(self):
        plan = dict(reuse=True, steps=[
            {"http": "POST /jobs", "json": {"n": "$0"}, "id": "job", "take": ["status"]},
            {"http": ["GET /jobs/", "@job/id"], "until": {"/state": "done"}, "take": ["/state", "/lines"]},
            {"file": "done.txt", "until": {"text": "finished"}, "take": ["text"]}])
        rule = 'flow job\nin n 0..2\nout status = 202\nout state = "done"\nout lines = [1,{"n":2.5}]\nout file = "finished"\n'
        self.prove(self.flow(rule, **plan))
        self.edit(self.app, "2.50", "2.51")
        self.assertEqual(self.first(self.flow(rule, **plan))["field"], "lines")
        plan["steps"][1]["until"] = {"/lines/0": True}
        plan["steps"][1]["within"] = 0.1
        self.reason(self.flow(rule, **plan), "not reached")
        plan["steps"][1]["until"] = {"/lines": [True, {"n": 2.51}]}
        self.reason(self.flow(rule, **plan), "not reached")
        plan["steps"][1]["until"] = {"/state": "done"}
        self.edit(self.app, 'state="done"', 'state="stuck"')
        plan["steps"][1]["within"] = 0.3
        self.reason(self.flow(rule, **plan), "not reached within 0.3 seconds: /state was 'stuck'")

    def test_until_never_repeats_a_write(self):
        self.reason(self.flow("flow j\nin n 0..1\nout status = 202\n", steps=[
            {"http": "POST /jobs", "until": {"status": 202}, "take": ["status"]}]), "must be a GET or HEAD")

    def test_a_named_error_answers_a_rule_that_expects_one(self):
        plan = dict(reuse=True, services={"rates": {"env": "RATES_URL", "replies": [
            {"on": "GET /rate/BAD", "status": 500}, {"on": "GET /rate/EUR", "json": {"rate": 3}}]}},
            env={"LEDGER_URL": None}, steps=[
            {"http": "POST /orders", "json": {"amount": 1, "currency": "$0"}, "error": "/code", "take": ["/total"]},
            {"service": "rates", "take": ["count"]}])
        # Requests made before the error stay unobserved, so the rule must observe the status instead.
        rule = 'flow o\nin c "BAD"\nfails c == "BAD" "NoRate"\nout total = 3\nout calls = 1\n'
        self.reason(self.flow(rule, **plan), "no step observed GET /rate/BAD")

    def test_an_application_that_does_not_start_or_stops_says_why(self):
        for name, app, words in (
            ("no start", "raise RuntimeError('the table orders is missing')", "startup line. It reported: .*the table orders is missing"),
            ("a stop", SERVER.replace("def do_POST(self):", "def do_POST(self):\n        sys.exit(os.write(2, b'no disk') and os._exit(5))"),
             "stopped by itself with exit 5. It reported: .*no disk")):
            with self.subTest(name):
                self.app.write_text(app)
                self.rule.write_text("flow f\nin n 1..1\nout status = 200\n")
                (self.root / "steps.json").write_text(json.dumps({"steps": [{"http": "POST /form", "form": {"a": "$0"}, "take": ["status"]}]}))
                project = self.project(dict(worker=[sys.executable, "server.py", "{dir}"], scenario="steps.json"))
                self.assertRegex(re.sub(r"\s+", " ", json.dumps(self.prove(project, "error"))), words)

    def test_an_application_that_never_announces_is_stopped(self):
        self.app.write_text("import time\ntime.sleep(60)\n")
        with patch.object(http_steps, "STARTUP", 0.3), self.assertRaises(ValueError):
            with http_steps.server(dict(args=[sys.executable, str(self.app)])):
                pass


TOOL = '''import json, os, sys
mode, *names = sys.argv[1:]
if mode == "":
    sys.exit("usage")
data = sys.stdin.read()
total = sum(int(line.split(",")[1]) for name in names for line in open(name)) + len(data)
print(json.dumps({"total": total, "mode": mode, "level": os.environ["LEVEL"]}))
print("note", file=sys.stderr)
if total > 3:
    os.makedirs("out", exist_ok=True)
    with open("out/big.json", "w") as out:
        json.dump({"total": total}, out)
'''


class Programs(Outside):
    RULE = '''flow tool
in n 1..4
in mode "a" "a b" ""
let bad = mode == ""
let total = n + 2
out exit = if(bad, 1, 0)
out errors = if(bad, "usage\\n", "note\\n")
out big = if(bad || total <= 3, null, if(n == 2, "{\\"total\\": 4}", if(n == 3, "{\\"total\\": 5}", "{\\"total\\": 6}")))
out files = if(bad || total <= 3, ["in.csv"], ["in.csv","out/big.json"])
'''
    STEPS = [{"run": ["{app}", "$1", "in.csv"], "stdin": "hi", "env": {"LEVEL": ["v", "$0"]},
              "files": {"in.csv": ["x,", "$0", "\n"]}, "take": ["exit", "stderr", "file:out/big.json", "files"]}]

    def setUp(self):
        super().setUp()
        self.app = self.root / "tool.py"
        self.app.write_text(TOOL)

    def test_a_python_program_is_compiled_once(self):
        """The engine forbids bytecode to its drivers, so the cache of a driver stayed empty and every start compiled again."""
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPYCACHEPREFIX=__file__)
        cache = self.root / "cache"
        (self.root / "part.py").write_text("")
        (self.root / "main.py").write_text("import part\nprint(part.__cached__)")
        start = outside.isolated(dict(args=[sys.executable, "main.py"], env=env), cache)
        place = Path(subprocess.check_output(**start, cwd=self.root, text=True).strip())
        self.assertTrue(place.is_relative_to(cache) and place.is_file(), place)
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")

    def test_a_program_is_observed_in_its_own_folder(self):
        self.prove(self.flow(self.RULE, "tool.py", steps=self.STEPS))
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         ["charge.rf", "proof.json", "server.py", "steps.json", "tool.py"])
        steps = [{**self.STEPS[0], "take": ["?file:out/big.json#/total", "exit"]}]
        self.assertEqual(self.first(self.flow('flow t\nin n 1..1\nin mode "a"\nout big = "none"\nout exit = 0\n', "tool.py",
                                              steps=steps))["values"]["actual"]["big"], None)
        for old, new, field in (('sys.exit("usage")', 'sys.exit(2)', "exit"), ('"note"', '"notes"', "errors"),
                                ("total > 3", "total > 2", "big"), ('"out/big.json"', '"out/other.json"', "big")):
            with self.subTest(new):
                self.app.write_text(TOOL)
                self.edit(self.app, old, new)
                self.assertEqual(self.first(self.flow(self.RULE, "tool.py", steps=self.STEPS))["field"], field)

    def test_the_quote_example_and_planted_defects(self):
        example = Path(__file__).parents[1] / "examples" / "quote"
        for name in ("quote.py", "quote.rf", "steps.json"):
            (self.root / name).write_bytes((example / name).read_bytes())
        self.edit(self.root / "quote.rf", "0..4", "1..1")
        project = self.project(dict(worker=[sys.executable, "quote.py"], scenario="steps.json", contract="quote.rf"))
        self.assertEqual(self.prove(project)["rows"], 16)
        path = self.root / "quote.py"
        self.edit(path, ">= 5", "> 5")
        self.assertEqual(self.first(project)["field"], "total")
        self.edit(path, "> 5", ">= 5")
        self.edit(path, "= 4, True", "= 4, False")
        self.assertEqual(self.first(project)["field"], "estimate")

    def test_output_is_read_as_json_and_later_steps_can_use_it(self):
        steps = [{"run": ["{app}", "x"], "env": {"LEVEL": "$0"}, "id": "first", "take": ["/total", "/level"]},
                 {"run": ["{app}", "@first/level", "{dir}/a.csv"], "env": {"LEVEL": "-"}, "files": {"a.csv": "x,$0\n"},
                  "take": ["/mode"]}]
        rule = 'flow tool\nin n 1.50..1.51\nout total = 0\nout level = if(n == 1.5, "1.50", "1.51")\nout mode = level\n'
        # "$0" inside longer text is literal, so the file does not hold a number.
        self.error(self.flow(rule, "tool.py", steps=steps))
        steps[1]["files"]["a.csv"] = "x,1\n"
        self.prove(self.flow(rule, "tool.py", steps=steps))

    def test_a_module_written_for_each_case_is_never_stale(self):
        self.app.write_text("import json, sys\nsys.path.insert(0, '.')\nimport rate\nprint(rate.value, end='')\n")
        self.prove(self.flow('flow m\nin value "1" "2" "3" "4" "5" "6"\nout text = value\n', "tool.py", steps=[
            {"run": ["{app}"], "files": {"rate.py": "value = 0\n"}, "id": "first"},
            {"run": ["{app}"], "files": {"rate.py": ["value = ", "$0", "\n"]}, "take": ["stdout"]}]))

    def test_an_unobserved_failure_or_a_program_that_hangs_is_an_error(self):
        steps = [{"run": ["{app}", ""], "take": ["stdout"]}]
        rule = 'flow tool\nin n 0..1\nout text = ""\n'
        self.reason(self.flow(rule, "tool.py", steps=steps), "ended with exit 1")
        self.app.write_text("import time\ntime.sleep(60)\n")
        steps[0]["within"] = 0.3
        self.reason(self.flow(rule, "tool.py", steps=steps), "did not finish within 0.3 seconds")

    def test_a_failed_program_can_name_its_error(self):
        steps = [{"run": ["{app}", "$0"], "env": {"LEVEL": "x"}, "error": "stderr", "take": ["/mode"]}]
        rule = 'flow tool\nin mode "a" ""\nfails mode == "" "usage"\nout shown = mode\n'
        self.prove(self.flow(rule, "tool.py", steps=steps))
        self.edit(self.app, '"usage"', '"wrong"')
        self.assertEqual(self.first(self.flow(rule, "tool.py", steps=steps))["field"], "error")

    def test_a_file_changed_after_its_observation_is_an_error(self):
        self.app.write_text("""import os, subprocess, sys
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3); open('late.txt', 'w').write('2')"],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
open("late.txt", "w").write("1")
""")
        steps = [{"run": ["{app}"], "take": ["file:late.txt"]},
                 {"file": "other.txt", "until": {"text": "x"}, "within": 1}]
        self.error(self.flow('flow late\nin n 0..0\nout late = "1"\nout other = "x"\n', "tool.py", steps=steps))
        steps[1] = {"service": "s", "until": {"count": 0}, "take": ["count"]}
        self.app.write_text(self.app.read_text() + "import time; time.sleep(0)\n")
        self.prove(self.flow('flow late\nin n 0..0\nout late = "1"\nout calls = 0\n', "tool.py", steps=steps,
                             services={"s": {"env": "S"}}))

    def test_a_link_never_leads_out_of_the_private_folder(self):
        self.app.write_text("import os\nos.symlink('/etc/hosts', 'link')\nos.symlink('/etc', 'dir')\n")
        for name in ("link", "dir/hosts", "../x", "/etc/hosts"):
            with self.subTest(name):
                self.error(self.flow('flow l\nin n 0..0\nout f = null\n', "tool.py",
                                     steps=[{"run": ["{app}"], "take": ["file:" + name]}]))


class Sequences(Outside):
    """The driver's half of a sequence flow: one entry for each action, in the documented wire format."""
    PLAN = {"reuse": True, "steps": [{"http": "POST /login", "json": {"user": "$0"}, "id": "in"}], "actions": {
        "show": [{"http": "GET /me", "cookies": "in", "take": ["/who"]}],
        "find": [{"http": "GET /me", "cookies": "in", "headers": {"Authorization": ["$in.0", "-", "$0"]}, "id": "last",
                  "take": ["/bearer"]}],
        "order": [{"http": "POST /orders", "json": {"amount": "$0", "currency": "EUR"}, "error": "/code",
                   "take": ["status"]}]}}

    def run_rows(self, plan, *batches):
        (self.root / "steps.json").write_text(json.dumps(plan))
        driver = Path(__file__).with_name("http_steps.py")
        return subprocess.run([sys.executable, "-B", str(driver), "", "steps.json", sys.executable, "server.py", "{dir}"],
                              cwd=self.root, input="".join(json.dumps(batch) + "\n" for batch in batches),
                              env=dict(os.environ, RATES_URL="http://127.0.0.1:1", LEDGER_URL="http://127.0.0.1:1"),
                              text=True, capture_output=True, timeout=30)

    def test_each_action_replies_with_its_own_entry(self):
        for reuse in (True, False):
            with self.subTest(reuse):
                ran = self.run_rows(dict(self.PLAN, reuse=reuse), [["ann", [["show"], ["find", 7]]], ["bob", []]],
                                    [["bob", [["order", 1], ["show"]]]])
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertEqual([json.loads(line) for line in ran.stdout.splitlines()], [
                    [[["ann"], ["ann-7"]], []],
                    [[{"$raised": "NoRate", "message": '{"code": "NoRate", "detail": "rates are down"}'}, ["bob"]]]])

    def test_an_action_without_steps_or_an_observed_preparation_is_an_error(self):
        ran = self.run_rows(self.PLAN, [["ann", [["missing"]]]])
        self.assertIn("no steps for action missing", ran.stderr)
        self.assertNotEqual(ran.returncode, 0)
        ran = self.run_rows(dict(self.PLAN, steps=[{"http": "GET /me", "take": ["/who"]}]), [["ann", []]])
        self.assertIn("cannot be observed", ran.stderr)
        self.assertNotEqual(ran.returncode, 0)

    BANK = '''import json, os, sqlite3, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

def act(name, amount):
    with sqlite3.connect(os.environ["BANK"]) as db:
        held, = db.execute("SELECT balance FROM account").fetchone()
        if name == "withdraw" and amount > held:
            raise ValueError("Short")
        change = amount if name == "deposit" else -amount
        held, = db.execute("UPDATE account SET balance = balance + ? RETURNING balance", (change,)).fetchone()
        return held

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_POST(self):
        try:
            status, body = 200, {"balance": act(self.path[1:], json.loads(self.rfile.read(int(self.headers["Content-Length"]))))}
        except ValueError as exc:
            status, body = 409, {"code": str(exc)}
        body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

if len(sys.argv) > 1:
    try:
        print(json.dumps({"balance": act(sys.argv[1], int(sys.argv[2]))}))
    except ValueError as exc:
        print(exc, file=sys.stderr, end="")
        sys.exit(3)
else:
    server = HTTPServer(("127.0.0.1", 0), Handler)
    print(f"http://127.0.0.1:{server.server_port}", flush=True)
    server.serve_forever()
'''
    RULE = '''flow account
in opening 0..1
steps 0..2
state balance = opening
do deposit amount 1..2
  set balance = balance + amount
  out balance = balance
  out stored = balance
do withdraw amount 1..2
  fails amount > balance "Short"
  set balance = balance - amount
  out balance = balance
  out stored = balance
'''

    def test_every_sequence_reaches_a_server_or_a_program_and_its_database(self):
        stored = {"read": "SELECT balance FROM account"}
        plans = {name: {action: [{**step(action), "take": ["/balance"]}, stored] for action in ("deposit", "withdraw")}
                 for name, step in {
                     "server": lambda action: {"http": "POST /" + action, "json": "$0", "error": "/code"},
                     "program": lambda action: {"run": ["{app}", action, "$0"], "error": "stderr"}}.items()}
        bank = self.root / "bank.py"
        for name, actions in plans.items():
            with self.subTest(name):
                bank.write_text(self.BANK)
                project = self.flow(self.RULE if name == "server" else self.RULE.replace("1..2", "1..1"), "bank.py",
                                    reuse=True, actions=actions, reset=[["UPDATE account SET balance = ?", "$0"]],
                                    database={"engine": "sqlite", "env": {"BANK": "{path}"}, "schema": [
                                        "CREATE TABLE account(balance INTEGER)", "INSERT INTO account VALUES(0)"]})
                self.prove(project)
                # A refusal that still moves money shows only in a later action.
                self.edit(bank, '            raise ValueError("Short")',
                          '            db.execute("UPDATE account SET balance = balance + 1")\n'
                          '            db.commit()\n            raise ValueError("Short")')
                self.assertIn(self.first(project)["field"], ("deposit.balance", "withdraw.balance"))

    def test_a_sequence_never_runs_groups_together(self):
        ran = self.run_rows(dict(self.PLAN, actions={"show": [{"together": [[{"http": "GET /me"}]] * 2}]}), [["ann", []]])
        self.assertIn("a sequence cannot use together", ran.stderr)
        self.assertNotEqual(ran.returncode, 0)


class Values(unittest.TestCase):
    def test_a_cookie_is_sent_only_where_a_client_would_send_it(self):
        def reply(path, *lines):
            headers = Message()
            for line in lines:
                headers["Set-Cookie"] = line
            return SimpleNamespace(headers=headers, path=path)

        replies = {"a": reply("/shop/login", "sid=1; Path=/", "cart=2", "admin=3; Path=/admin"),
                   "b": reply("/shop/logout", "sid=; Path=/; Max-Age=0")}
        for names, path, sent in (("a", "/shop", "sid=1; cart=2"), ("a", "/shop/items", "sid=1; cart=2"),
                                  ("a", "/shops", "sid=1"), ("a", "/admin/x", "sid=1; admin=3"),
                                  (["a", "b"], "/shop", "cart=2"), (["a", "b"], "/", "")):
            with self.subTest(names=names, path=path):
                self.assertEqual(observe.cookies(names, replies, path), sent)

    def test_an_object_that_looks_like_a_marker_is_never_read_as_one(self):
        body = Body(b'{"a": {"$decimal": "1.5"}, "b": [{"$text": "x"}], "c": {"$decimal": 1}, "d": {"$text": "x", "y": 1}}')
        self.assertEqual(look(body, "/a"), {"$unsupported": "object: the key $decimal"})
        self.assertEqual(look(body, "/b"), [{"$unsupported": "object: the key $text"}])
        self.assertEqual(look(body, "/c"), {"$decimal": 1})
        self.assertEqual(look(body, "/d"), {"$text": "x", "y": 1})

    def test_every_input_that_varies_must_reach_the_application(self):
        with patch.object(http_steps, "USED", {(None, 0), ("add", 0)}):
            for rows, missed in (([[1, 5], [2, 5]], None), ([[1, 5], [1, 6]], r"\$1,")):
                coverage = http_steps.Coverage(0)
                for row in rows:
                    coverage.note(row)
                self.fails(coverage.check, missed)
            for rows, missed in (([[1, []], [2, [["add", 1], ["add", 2]]]], None),
                                 ([[1, [["add", 1, 1]]], [1, [["add", 1, 2]]]], r"\$1 of add,"),
                                 ([[1, [["take", 1]]], [1, [["take", 2]]]], r"\$0 of take,")):
                coverage = http_steps.Coverage(1)
                for row in rows:
                    coverage.note(row)
                self.fails(coverage.check, missed)
            coverage = http_steps.Coverage(2)
            coverage.note([1, [["add", 1]], [["take", 1]]])
            coverage.note([1, [["add", 2]], [["take", 2]]])
            self.fails(coverage.check, r"\$0 of take,")

    def fails(self, check, missed):
        with self.subTest(missed), self.assertRaisesRegex(ValueError, missed) if missed else nullcontext():
            check()

    def test_templates_and_absence(self):
        row = Row([Number("1.50"), "a/b"])
        row.start = ["s"]
        self.assertEqual(text(["n=", "$0", "$in.0", "$1"], row, {}), "n=1.50sa/b")
        self.assertEqual(text({"json": {"n": "$0"}}, row, {}), '{"n": 1.5}')
        self.assertEqual(route(["/x?q=", "$1"], row), "/x?q=a%2Fb")
        self.assertEqual(route("/$1/x?q=$1&r=$in.0&s=a$1&$1&t=1=2", row), "/a%2Fb/x?q=a%2Fb&r=s&s=a$1&$1&t=1=2")
        body = Body(b'{"a": null, "b": {"c": [1, 2.50]}}')
        self.assertIsNone(look(body, "/a"))
        self.assertIsNone(look(body, "?/z"))
        self.assertEqual(look(body, "/b/c/0"), 1)
        for key in ("?/a", "/z", "?/z/y", "/b/c/9", "/b/c/-1", "/b/~2", "b", "stdout"):
            with self.subTest(key), self.assertRaises(ValueError):
                look(body, key)
        for bad in (["$9"], ["@none/x"], [None], {"text": 1}):
            with self.subTest(bad), self.assertRaises(ValueError):
                text(bad, row, {})
        self.assertFalse(same(True, comparable(1)))
        self.assertTrue(same(look(body, "/b/c"), comparable([1, 2.5])))


if __name__ == "__main__":
    unittest.main()
