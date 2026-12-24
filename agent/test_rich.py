"""Generated values, sequences, samples and hidden state through a project. Each planted fault must never pass."""
import itertools
import json
import re
import subprocess
import sys
import unittest

from .manifest import domain, proof_size, typed
from .project import FAILURE_KEYS, repeats, shape, verify, verify_shrink
from .test_values import ENGINE, ROOT, Case

ACCOUNT = """flow account
in opening 0..1 1       # The second 1 is only an example.
steps 0..3
state balance = opening
do deposit amount 1..2 note text(0..1, "a#")
  set balance = balance + amount
  out balance = balance
do withdraw amount 1..2
  fails amount > balance "ValueError"
  set balance = balance - amount
  out balance = balance
  see at int
  check later = at > 0
do close
  out done bool = true
"""
ACCOUNT_APP = """
import random
def reply(row):
    opening, steps = row
    balance, out = opening, []
    for name, *args in steps:
        if name == "deposit":
            balance += args[0]; out.append([balance])
        elif name == "close":
            out.append([True])
        elif args[0] > balance:
            out.append({"$raised": "ValueError", "message": "short"})
        else:
            balance -= args[0]; out.append({"$return": {"balance": balance, "at": random.randrange(1, 10**9)}})
    return out
"""
LOOP = """
import json, sys
for line in sys.stdin: print(json.dumps([reply(row) for row in json.loads(line)]), flush=True)
"""
RULES = [
    ('in w list(0..3, "red" "blue" "")\nin s text(1..1, ",;")\nout y = join(w, s)', 80),
    ('in w list(1..2, list(0..1, 1..3))\nout y = len(w)', 20),
    ('in t text(0..2, "a\\"#é👍")\nout y = t', 31),
    ('in w list( 0 .. 2 , -0.5..0.5 ) [0.1] [] # w\nout y = w', 1 + 11 + 121),
    ('in w list(2..2, null true {"a":[1, 2]} "x)")\nin b bool true\nout y = w', 32),
    ('in n 0..4 3\nin t text(3..3, "z")\nout y = n', 5),
    ("steps 1..3\ndo go\n  out y = 1", 3),
    ("steps 0..2\ndo go a bool b \"x\" null c list(0..1, 1..2)\n  out y = a\ndo stop\n  out n = 1", 1 + 13 + 169),
    (ACCOUNT.partition("\n")[2], 2 * (1 + 9 + 81 + 729)),
]


class Rich(Case):
    def command(self, app, rule, **extra):
        self.rule.write_text(rule)
        (self.root / "app.py").write_text(app + LOOP)
        return self.project(dict(worker=[sys.executable, "app.py"], watch=["app.py"], protocol="json-batch", **extra))

    def test_the_launcher_counts_the_same_domain_as_the_engine(self):
        for body, rows in RULES:
            with self.subTest(body):
                rule = f"flow x\n{body}\n"
                self.rule.write_text(rule)
                self.assertTrue(typed(rule))
                self.assertEqual(proof_size(rule), rows)
                done = subprocess.run([ENGINE, "inventory"], input=json.dumps([str(self.rule)]), capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stdout)
                found, = json.loads(done.stdout)["contracts"]
                name, inputs, outputs, _ = shape(rule)
                self.assertEqual((name, found["rows"], found["inputs"], found["outputs"]), ("x", rows, inputs, len(outputs)))

    def test_large_and_malformed_domains(self):
        for text in ("list(0..1000, list(0..1000, 0..9))", 'text(9..9, "0123456789")', "-9000000000..9000000000"):
            self.assertIsNone(proof_size(f"flow x\nin a {text}\nout y = a\n"), text)
        self.assertEqual(domain("bool tail"), (2, "tail"))
        for text in ("list(2..1, bool)", "list(0..1, bool", 'text(0..1, "")', "text(0..1, 5)", "boolean", "2..1", "1..2x", "1.0..2"):
            with self.subTest(text), self.assertRaises(ValueError):
                domain(text)
        for rule in ("flow x\nin steps 0..1\nout y = steps\n", "flow x\nin a 0..1\nlet text = a\nout list = text\n"):
            self.assertFalse(typed(rule), rule)
            self.assertIsNone(shape(rule).steps)

    def test_a_sequence_is_proved_replayed_and_shrunk(self):
        project = self.command(ACCOUNT_APP, ACCOUNT)
        report = self.prove(project)["reports"]["F0"]
        # An empty sequence, a deposit, a close and a refused withdrawal compare one value, another withdrawal four.
        choices = [("deposit", 1), ("deposit", 2)] * 3 + [("withdraw", 1), ("withdraw", 2), ("close", 0)]
        checks = 0
        for opening, size in itertools.product((0, 1), range(4)):
            for steps in itertools.product(choices, repeat=size):
                balance = opening
                checks += not steps
                for name, amount in steps:
                    taken = name == "withdraw" and amount <= balance
                    checks += 4 if taken else 1
                    balance += amount if name == "deposit" else -amount if taken else 0
        self.assertEqual((report["executed"], report["checks"], report["repeated"]), (1640, checks, 64 + 1640 // 64))
        self.assertEqual(report["pairs"], "sampled")
        entry, = project.dispatch(dict(op="discover", id="F0"))["flows"]
        self.assertEqual((entry["domain_rows"], entry["observations"][:2]), (1640, ["deposit.balance", "withdraw.error"]))
        found = project.dispatch(dict(op="get", id="F0", observation="withdraw.balance"))
        self.assertEqual((found["observation"]["expression"], found["definitions"]), ("balance", ACCOUNT))
        broken = ACCOUNT_APP.replace("balance -= args[0]", "balance = max(0, balance - args[0] - (opening and balance > 3))")
        project = self.command(broken, ACCOUNT)
        first = self.prove(project, "fail")["reports"]["F0"]["first"]
        self.assertEqual((first["field"], first["action"], first["expected"]), ("withdraw.balance", "withdraw", []))
        # A generated value differs in every run, and the failure must still replay.
        self.assertEqual(project.dispatch(dict(op="replay", id="F0"))["index"], first["index"])
        small = project.dispatch(dict(op="replay", id="F0", budget=200))
        self.assertEqual(small["field"], "withdraw.balance")
        self.assertLessEqual(small["shrunk"][1], first["input"][1])
        (self.root / "app.py").write_text(ACCOUNT_APP + LOOP)
        with self.assertRaisesRegex(ValueError, "changed"):
            project.dispatch(dict(op="replay", id="F0"))

    def test_every_rule_in_the_guides_compiles_and_the_account_example_proves(self):
        found = {}
        for page in ("format", "coverage"):
            for block in re.findall(r"```text\n(flow .*?)```", (ROOT / f"docs/{page}.md").read_text(), re.S):
                self.rule.write_text(block)
                done = subprocess.run([ENGINE, "inspect", self.rule], capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, block + done.stdout)
                found[page, block.split()[1]] = block
        self.assertLessEqual({("format", n) for n in ("stock", "fee", "tags", "signup", "account")}, found.keys())
        tags = """
def reply(row):
    used = [w for w in row[0] if w]
    return {"joined": row[1].join(used), "count": len(used), "longest": max(map(len, used), default=0)}
"""
        self.assertEqual(self.prove(self.command(tags, found["format", "tags"]))["rows"], 80)
        self.prove(self.command(tags.replace("if w", ""), found["format", "tags"]), "fail")
        signup = """
from uuid import uuid4
def reply(row): return {"id": uuid4().int >> 80, "token": uuid4().hex, "greeting": "Hello " + row[0]}
"""
        self.prove(self.command(signup, found["format", "signup"]))
        report = self.prove(self.command(signup.replace(".hex", ".hex[1:]"), found["format", "signup"]), "fail")
        self.assertEqual(report["reports"]["F0"]["first"]["field"], "token_length")
        example = ROOT / "examples/account"
        good = (example / "account.py").read_text()
        for change, status in (("", "pass"), ("amount > self.balance + 1", "fail"), ("amount >= self.balance", "fail")):
            with self.subTest(change):
                (self.root / "account.py").write_text(good.replace("amount > self.balance", change) if change else good)
                done = subprocess.run([ROOT / "ph", "prove", example / "account.rf", "--call",
                                       self.root / "account.py:Account"], capture_output=True, text=True)
                answer = json.loads(done.stdout)
                self.assertEqual((answer["status"], answer["rows"]), (status, 4665), answer)

    def test_a_missing_or_extra_step_is_never_a_pass(self):
        for change in ("out[:-1]", "out + [[0]]", "[]"):
            with self.subTest(change):
                broken = ACCOUNT_APP.replace("return out", f"return {change}")
                self.assertIn("steps", self.prove(self.command(broken, ACCOUNT), "error")["reports"]["F0"]["reason"])

    def test_unlisted_inputs_are_sampled_and_never_proved(self):
        rule = "flow size\nin n any int\nin t any text\nout size = len(t)\nout next = n\n"
        good = "reply = lambda row: [len(row[1]), row[0]]\n"
        project = self.command(good, rule, count=300)
        with self.assertRaisesRegex(ValueError, "F0: input n is any int.*use check"):
            project.dispatch(dict(op="prove"))
        checked = project.dispatch(dict(op="check"))
        self.assertEqual((checked["status"], checked["coverage"]), ("pass", "sampled"))
        self.assertNotIn("proof_sha256", checked)
        self.assertIsNone(project.dispatch(dict(op="discover", id="F0"))["flows"][0]["domain_rows"])
        for op, code in (("check", 0), ("prove", 2)):
            done = subprocess.run([ROOT / "ph", op, self.root / "proof.json"], capture_output=True, text=True)
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
            answer = json.loads(done.stdout)
            self.assertEqual(answer.get("coverage"), "sampled" if op == "check" else None)
        self.assertIn("input n is any int", answer["reason"])
        project = self.command(good.replace("row[0]]", "min(row[0], 2**53)]"), rule, count=300)
        failed = project.dispatch(dict(op="check"))
        self.assertEqual((failed["status"], failed["coverage"]), ("fail", "sampled"))
        self.assertEqual(project.dispatch(dict(op="replay", id="F0"))["field"], "next")

    def test_one_is_a_reported_mismatch_for_true(self):
        project = self.command("def reply(row): return [1 if row[0] is True else row[0]]\n",
                               'flow x\nin v true null "a"\nin z list(0..0, "a")\nout r = v\n')
        first = self.prove(project, "fail")["reports"]["F0"]["first"]
        self.assertIs(first["values"]["expected"]["r"], True)
        self.assertIs(type(first["values"]["actual"]["r"]), int)

    def test_altered_reports_are_refused(self):
        project = self.command(ACCOUNT_APP, ACCOUNT)
        report = self.prove(project)["reports"]["F0"]
        flow = dict(count=1640, seed=0, exhaustive=True)
        layout = shape(ACCOUNT)
        verify(report, flow, report["contract"], layout, True)
        for change in (dict(repeated=0), dict(repeated=report["repeated"] - 1), dict(repeated=True), dict(pairs="every"),
                       dict(orders=True),
                       dict(orders=-1), dict(checks=1639), dict(checks=7863), dict(executed=1639), dict(extra=1)):
            with self.subTest(change), self.assertRaises(ValueError):
                verify({**report, **change}, flow, report["contract"], layout, True)
        less = {k: v for k, v in report.items() if k != "repeated"}
        for altered in (flow, dict(flow, fresh=True)):
            with self.assertRaises(ValueError):
                verify(less, altered, report["contract"], layout, True)
        with self.assertRaisesRegex(ValueError, "orders"):
            verify(dict(report, orders=1639), dict(flow, together=True), report["contract"], layout, True)
        verify(dict(report, orders=1640), dict(flow, together=True), report["contract"], layout, True)

        project = self.command(ACCOUNT_APP.replace("[balance]", "[0]"), ACCOUNT)
        report = self.prove(project, "fail")["reports"]["F0"]
        first = report["first"]
        verify(report, flow, report["contract"], layout, True)
        same = dict(first["values"], actual=first["values"]["expected"])
        for change in (dict(field="deposit.other"), dict(field="close.done"), dict(step=0), dict(step=4), dict(action="close"),
                       dict(values=same), dict(values=None), dict(order="AB"), dict(input=[0]), dict(expected=[1])):
            with self.subTest(change), self.assertRaises(ValueError):
                verify({**report, "first": {**first, **change}}, flow, report["contract"], layout, True)
        small = dict({k: first[k] for k in first.keys() - {"index", "input"}}, status="fail", initial=first["input"],
                     shrunk=first["input"], attempted=3, reason="no_progress")
        verify_shrink(small, first, 8, layout.outputs)
        for change in (dict(field="withdraw.balance", action="withdraw"), dict(order="BA"), dict(attempted=9)):
            with self.subTest(change), self.assertRaises(ValueError):
                verify_shrink({**small, **change}, first, 8, layout.outputs)
        self.assertEqual(FAILURE_KEYS & small.keys(), {"field", "expected", "actual"})

    def test_the_repeat_formula(self):
        def asked(count, **options):
            return repeats(dict(count=count, exhaustive=True, **options))
        self.assertEqual([asked(n) for n in (1, 2, 64)], [(2, "every"), (5, "every"), (4097, "every")])
        self.assertEqual([asked(n) for n in (65, 6400, 10**8)], [(65, "sampled"), (164, "sampled"), (4096, "sampled")])
        self.assertEqual([asked(2, calls=n) for n in (6, 7)], [(2, "sampled"), (5, "every")])
        self.assertEqual(asked(2, fresh=True), (0, None))


SERVER = """import json
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    seen = 0
    def log_message(self, *_): pass
    def do_GET(self):
        n = int(self.path[1:])
        Handler.seen = max(Handler.seen, n)
        body = json.dumps(BODY).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
server = HTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
"""


class Hidden(Case):
    """Answers that depend on earlier inputs match the ordered rows and must still be refused."""
    def test_a_direct_call(self):
        self.rule.write_text("flow top\nin n 0..99\nout y = n\n")
        app = self.root / "shop.py"
        flow = dict(worker=[sys.executable, "shop.py"], call=dict(name="top"))
        app.write_text("def top(n): return n\n")
        for flows in ([flow], [dict(flow, group="g"), dict(flow, group="g")]):
            with self.subTest(len(flows)):
                app.write_text("def top(n): return n\n")
                answer = self.prove(self.project(*flows))
                # A group shares one process, and so the 1,000 calls it owes.
                self.assertEqual([r["repeated"] for r in answer["reports"].values()], [900, 65][:len(flows)])
                app.write_text("top_seen = 0\ndef top(n):\n global top_seen\n top_seen = max(top_seen, n)\n return top_seen\n")
                answer = self.prove(self.project(*flows), "error")
                self.assertIn("depends on earlier inputs", answer["reports"]["F0"]["reason"])

    def test_a_scenario_repeats_rows_only_when_they_share_an_application(self):
        self.rule.write_text("flow top\nin n 0..3\nout y = n\n")
        flow = dict(worker=[sys.executable, "server.py"], scenario="steps.json")
        for body, reuse, status in (("n", False, "pass"), ("n", True, "pass"),
                                    ("Handler.seen", False, "pass"), ("Handler.seen", True, "error")):
            with self.subTest(body, reuse=reuse):
                (self.root / "server.py").write_text(SERVER.replace("BODY", body))
                (self.root / "steps.json").write_text(json.dumps(dict(reuse=reuse, steps=[{"http": "GET /$0", "take": [""]}])))
                report = self.prove(self.project(flow), status)["reports"]["F0"]
                if status == "error":
                    self.assertIn("depends on earlier inputs", report["reason"])
                else:
                    self.assertEqual((report.get("repeated"), report["request"].get("fresh")), (96, None) if reuse else (None, True))


if __name__ == "__main__":
    unittest.main()
