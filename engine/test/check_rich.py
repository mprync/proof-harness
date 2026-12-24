"""Text, lists, sequences, generated values and hidden state, each with a broken application."""
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", HERE.parents[1] / "target/release/proof-harness")).resolve()
LOOP = """
import json, sys
def call(f, *args):
    try: return {'$return': f(*args)}
    except Exception as e: return {'$raised': type(e).__name__, 'message': str(e)}
for line in sys.stdin:
    message = json.loads(line)
    if isinstance(message, dict):
        if message.get('op') != 'cases': break
        rows = [[n, reply(row)] for n, *row in message['rows']]
        print(json.dumps({'contract': message['contract'], 'rows': rows}), flush=True)
    else:
        print(json.dumps([reply(row) for row in message]), flush=True)
"""
TAGS = """flow tags
in words list(0..3, "red" "blue" "")
in sep text(1..1, ",;")
out joined = join([w for w in words if w != ""], sep)
out count = len([w for w in words if w != ""])
"""
TAGS_APP = """
def tags(words, sep):
    kept = [w for w in words if w]
    return {'joined': sep.join(kept), 'count': len(kept)}
reply = lambda row: call(tags, *row)
"""
ACCOUNT = """flow account
steps 0..4
state balance = 0
do deposit amount 1..2
  set balance = balance + amount
  out balance = balance
do withdraw amount 1..2
  fails amount > balance "ValueError"
  set balance = balance - amount
  out balance = balance
"""
ACCOUNT_APP = """
class Account:
    def __init__(self): self.balance = 0
    def deposit(self, amount):
        self.balance += amount
        return self.balance
    def withdraw(self, amount):
        if amount > self.balance: raise ValueError('short')
        self.balance -= amount
        return self.balance
def reply(row):
    account = Account()
    return [call(getattr(account, name), *args) for name, *args in row[0]]
"""
USERS = """flow user
in name "a" "bc"
see id int
see at text
out label = upper(name) + "-" + text(id)
check positive = id > 0
check stamped = len(at) == 4 && starts(at, "20")
"""
USERS_APP = """
import random
def user(name):
    id = random.randrange(1, 10**9)
    return dict(id=id, at='2024', label=f'{name.upper()}-{id}')
reply = lambda row: call(user, *row)
"""


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.rule, self.app = self.root / "rule.rf", self.root / "app.py"

    def engine(self, *args, code=0, body=None):
        done = subprocess.run([BIN, *map(str, args)], capture_output=True, text=True, timeout=60, input=body)
        self.assertEqual(done.returncode, code, (done.stdout + done.stderr)[:2000])
        return json.loads(done.stdout)

    def prove(self, rule, app, code=0, *options, protocol="json-values", action="run"):
        self.rule.write_text(rule)
        self.app.write_text(app + LOOP)
        return self.engine(action, self.rule, *options, *(["--exhaustive"] if action == "run" else []),
                           "--protocol", protocol, "--", sys.executable, self.app, code=code)

    def exchange(self, rule, app, code=0):
        self.rule.write_text(rule)
        self.app.write_text(app + LOOP)
        command = [BIN, "exchange", self.rule, "--timeout-ms", "20000"]
        with (subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as engine,
              subprocess.Popen([sys.executable, self.app], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as app):
            while (message := json.loads(engine.stdout.readline())).get("op") == "cases":
                print(json.dumps(message), file=app.stdin, flush=True)
                engine.stdin.write(app.stdout.readline())
                engine.stdin.flush()
                if message["last"]:
                    engine.stdin.close()
            app.stdin.close()
            self.assertEqual(engine.wait(10), code, message)
        return message

    def everywhere(self, rule, app, rows, checks, repeated):
        """Every batch size, the audit, replay and an outside runner agree."""
        saved = self.root / "saved.json"
        reports = [self.prove(rule, app, 0, "--batch", size) for size in (1, 7)]
        reports.append(self.prove(rule, app, 0, "--save", saved))
        for report in reports:
            self.assertEqual((report["executed"], report["checks"], report["repeated"]), (rows, checks, repeated))
        self.assertEqual(len({(r["inputs"], r["observations"]) for r in reports}), 1)
        self.assertEqual(self.engine("audit", self.rule, saved)["checks"], checks)
        self.engine("replay", self.rule, saved, "--protocol", "json-values", "--", sys.executable, self.app)
        for change in ({"repeated": repeated - 1}, {"repeated": rows ** 2 + 1001}, {"pairs": "every"}, {"checks": checks - 1}, {"repeated": None}):
            forged = {k: v for k, v in (json.loads(saved.read_text()) | change).items() if v is not None}
            (other := self.root / "forged.json").write_text(json.dumps(forged))
            self.engine("audit", self.rule, other, code=2)
        outside = self.exchange(rule, app)
        self.assertEqual([outside[k] for k in ("checks", "inputs", "observations", "status")],
                         [checks, reports[0]["inputs"], reports[0]["observations"], "verified"])


class Rich(Case):
    def test_lists_and_text(self):
        self.everywhere(TAGS, TAGS_APP, 80, 160, 1000 - 80)
        for old, new in (("if w]", "if w != 'x']"), ("len(kept)", "len(words)"), ("sep.join", "','.join"),
                         ("len(kept)", "float(len(kept)) + 1e-9"), ("len(kept)", "str(len(kept))")):
            with self.subTest(new):
                broken = TAGS_APP.replace(old, new, 1)
                report = self.prove(TAGS, broken, 1)
                self.assertIn(report["first"]["field"], ("joined", "count"))
                self.assertEqual(self.exchange(TAGS, broken, 1)["failed"], report["failed"])

    def test_sequences(self):
        # 1 + 4 + 16 + 64 + 256 rows. A step compares one value, or two for a withdrawal that is not refused.
        # The empty sequence compares its empty reply.
        checks = 1
        for size in range(1, 5):
            for steps in itertools.product((1, 2, -1, -2), repeat=size):
                balance = 0
                for amount in steps:
                    checks += 2 if amount < 0 <= balance + amount else 1
                    balance += amount if balance + amount >= 0 else 0
        self.everywhere(ACCOUNT, ACCOUNT_APP, 341, checks, 1000 - 341)
        broken = ACCOUNT_APP.replace("self.balance += amount", "self.balance = min(5, self.balance + amount)")
        report = self.prove(ACCOUNT, broken, 1, "--save", self.root / "bad.json")
        first = report["first"]
        self.assertEqual((first["field"], first["step"], first["action"]), ("deposit.balance", 3, "deposit"))
        self.assertEqual(first["values"], {"input": {"steps": [["deposit", 2]] * 3},
                                           "expected": {"balance": 6}, "actual": {"balance": 5}})
        self.assertEqual(self.exchange(ACCOUNT, broken, 1)["first"], first)
        for old, new in (("-= amount", "-= 1"), ("raise ValueError('short')", "return self.balance"),
                         ("raise ValueError", "raise KeyError"),
                         ("raise ValueError('short')", "self.balance = 0; raise ValueError('short')"),
                         ("self.balance -= amount\n", "self.balance -= amount - (amount == 2 == self.balance)\n")):
            with self.subTest(new):
                self.prove(ACCOUNT, ACCOUNT_APP.replace(old, new, 1), 1)

    def test_a_sequence_failure_replays_and_shrinks(self):
        broken = ACCOUNT_APP.replace("raise ValueError('short')", "self.balance = -1; raise ValueError('short')")
        saved = self.root / "bad.json"
        report = self.prove(ACCOUNT, broken, 1, "--save", saved)
        worker = ("--protocol", "json-values", "--", sys.executable, self.app)
        self.assertEqual(self.engine("replay", self.rule, saved, *worker, code=1)["first"], report["first"])
        small = self.engine("shrink", self.rule, saved, *worker, code=1)
        self.assertEqual(small["values"]["input"], {"steps": [["withdraw", 1], ["deposit", 1]]})
        self.assertEqual((small["step"], small["action"], small["field"]), (2, "deposit", "deposit.balance"))
        self.engine("audit", self.rule, saved, code=2)

    def test_every_step_needs_its_own_reply(self):
        for change in ("[:-1]", " + [{'$return': 0}]", "[:0]"):
            with self.subTest(change):
                broken = ACCOUNT_APP.rstrip() + change + "\n"
                self.assertIn("steps", self.prove(ACCOUNT, broken, 2)["reason"])
                self.assertIn("steps", self.exchange(ACCOUNT, broken, 2)["reason"])
        failed = self.prove(ACCOUNT, "reply = lambda row: {'$raised': 'ValueError', 'message': 'no start'}\n", 1)
        self.assertEqual(failed["failed"], 341)

    def test_generated_values(self):
        saved = self.root / "saved.json"
        report = self.prove(USERS, USERS_APP, 0, "--save", saved)
        self.assertEqual((report["executed"], report["checks"], report["repeated"]), (2, 10, 1000 - 2))
        worker = ("--protocol", "json-values", "--", sys.executable, self.app)
        self.engine("replay", self.rule, saved, *worker)
        self.assertIn("predict", self.engine("audit", self.rule, saved, code=2)["reason"])
        for old, new, field in (("label=f'{name.upper()}-{id}'", "label=f'{name.upper()}-{id + 1}'", "label"),
                                ("randrange(1, 10**9)", "randrange(-9, 0)", "positive"),
                                ("at='2024'", "at='1999'", "stamped"), ("at='2024'", "at=2024", "at"),
                                ("at='2024'", "at=None", "at"), ("id=id,", "id=str(id),", "id"),
                                ("id=id,", "", "id"), ("id=id,", "id=id + 0.5,", "id")):
            with self.subTest(new):
                broken = self.prove(USERS, USERS_APP.replace(old, new), 1)
                self.assertEqual(broken["first"]["field"], field)
                self.assertEqual(self.exchange(USERS, USERS_APP.replace(old, new), 1)["first"]["field"], field)
        # A replay of a failure compares the verdict and not the generated values.
        broken = USERS_APP.replace("{id}'", "{id + 1}'")
        saved = self.root / "failed.json"
        self.prove(USERS, broken, 1, "--save", saved)
        self.engine("replay", self.rule, saved, *worker, code=1)
        self.assertEqual(self.engine("shrink", self.rule, saved, *worker, code=1)["field"], "label")
        self.app.write_text(USERS_APP + LOOP)
        self.engine("replay", self.rule, saved, *worker, code=2)

    def test_unlisted_inputs_are_only_sampled(self):
        rule = "flow size\nin t any text\nin n any int\nout size = len(t)\nout next = n\n"
        app = "reply = lambda row: [len(row[0]), row[1]]\n"
        error = self.prove(rule, app, 2)
        self.assertIn("input t is any text", error["reason"])
        self.assertIn("input t", self.exchange(rule, app, 2)["reason"])
        worker = ("--protocol", "json-values", "--", sys.executable, self.app)
        passed = self.engine("run", self.rule, "--count", 400, *worker)
        self.assertEqual((passed["status"], passed["checks"], "repeated" in passed), ("pass", 800, False))
        for broken in ("[len(row[0].encode()), row[1]]", "[len(row[0].strip()), row[1]]", "[len(row[0]), float(row[1])]",
                       "[len(row[0]), min(row[1], 2**53)]", "[min(len(row[0]), 1000), row[1]]"):
            with self.subTest(broken):
                self.app.write_text(f"reply = lambda row: {broken}\n" + LOOP)
                self.engine("run", self.rule, "--count", 400, *worker, code=1)
        inventory = self.engine("inventory", body=json.dumps([str(self.rule)]))
        self.assertIsNone(inventory["contracts"][0]["rows"])

    def test_a_run_takes_more_rows_and_replays_them(self):
        self.rule.write_text("flow size\nin t any text\nin n any decimal(2)\nin k 0..3\nout size = len(t)\n")
        drawn = self.engine("draw", self.rule, "--count", 5, "--seed", 3)
        self.assertEqual((drawn["any"], len(drawn["rows"])), (["text", 2, None], 5))
        self.assertEqual(drawn, self.engine("draw", self.rule, "--count", 5, "--seed", 3))
        self.app.write_text("reply = lambda row: [len(row[0]) + (row[0] == 'a name nobody guesses' and row[1] > 5)]\n" + LOOP)
        worker = ("--protocol", "json-values", "--", sys.executable, self.app)
        rows = [["\"other\"", "19.99", "2"], ["\"a name nobody guesses\"", "19.99", "3"]]
        ask = lambda **more: json.dumps({"op": "run", "count": 300, "seed": 1, **more})
        self.assertEqual(self.engine("serve", self.rule, *worker, body=ask())["status"], "pass")
        found = self.engine("serve", self.rule, *worker, body=ask(rows=rows))
        self.assertEqual((found["failed"], found["executed"], found["request"]["rows"]), (1, 300, rows))
        self.assertEqual(found["first"]["values"]["input"], {"t": "a name nobody guesses", "n": 19.99, "k": 3})
        saved = self.root / "any.json"
        saved.write_text(json.dumps({k: v for k, v in found.items() if k != "final"}))
        self.engine("replay", self.rule, saved, *worker, code=1)
        small = self.engine("shrink", self.rule, saved, *worker, code=1)["values"]["input"]
        self.assertEqual((small["t"], small["k"]), ("a name nobody guesses", 0))
        # A language with fewer exact numbers gets none that it cannot hold.
        self.app.write_text("reply = lambda row: [len(row[0]) + (abs(row[1]) > 10**13)]\n" + LOOP)
        self.assertEqual(self.engine("serve", self.rule, *worker, body=ask())["status"], "fail")
        held = self.engine("serve", self.rule, *worker, body=ask(most=2**53 - 1))
        self.assertEqual((held["status"], held["request"]["most"]), ("pass", 2**53 - 1))
        drawn = self.engine("draw", self.rule, "--count", 300, "--seed", 3, "--most", 2**53 - 1)
        self.assertEqual(max(abs(float(n)) for _, n, _ in drawn["rows"]), 9999999999999.99)
        for more, reason in ((dict(rows=[["1", "1", "1"]]), "t does not list"), (dict(most=0), "most must be 1"), (dict(rows=rows, count=1), "does not cover"),
                             (dict(rows=rows, exhaustive=True), "already has every row")):
            with self.subTest(reason):
                self.assertIn(reason, self.engine("serve", self.rule, *worker, body=ask(**more))["reason"])


class Orders(Case):
    """An application that runs concurrent calls in several orders reports each of them."""
    def concurrent(self, second):
        return f"""
def reply(row):
    first = [call(lambda: n) for n in row] if {second!r} != 'steps' else [[1] for _ in row[0]]
    first = first[0] if {second!r} != 'steps' else first
    other = {second if second != 'steps' else 'first'}
    return {{'$orders': [{{'order': 'AB', 'result': first}}, {{'order': 'BA', 'result': other}}]}}
"""

    def test_every_order_must_match(self):
        for rule in ("flow n\nin n 0..9\nout y = n\n", "flow n\nin n 0..9\nin w list(0..0, 1..1)\nout y = n + len(w)\n",
                     'flow n\nin n 0..9\nfails n == 99 "X"\nout y = n\n'):
            with self.subTest(rule):
                one = self.prove(rule, self.concurrent("first"), 0, "--batch", 1, "--save", saved := self.root / "one.json")
                many = self.prove(rule, self.concurrent("first"))
                self.assertEqual((one["orders"], one["checks"]), (20, many["checks"]))
                self.assertEqual(one["observations"], many["observations"])
                self.assertEqual(self.exchange(rule, self.concurrent("first"))["observations"], one["observations"])
                self.assertIn("predict", self.engine("audit", self.rule, saved, code=2)["reason"])
                saved.unlink()
                broken = self.concurrent("{'$return': row[0] + (row[0] == 4)}")
                bad = self.prove(rule, broken, 1, "--save", saved)
                self.assertEqual((bad["failed"], bad["first"]["order"], bad["first"]["index"]), (1, "BA", 4))
                self.assertNotEqual(bad["observations"], one["observations"])
                worker = ("--protocol", "json-values", "--", sys.executable, self.app)
                self.assertEqual(self.engine("shrink", self.rule, saved, *worker, code=1)["order"], "BA")
                saved.unlink()
                self.prove(rule, self.concurrent("{'$raised': 'KeyError'}"), 1)

    def test_malformed_orders_are_errors(self):
        rule = "flow n\nin n 0..9\nout y = n\n"
        for reply in ("[]", "{}", "[{'order': 'A'}]", "[{'order': 'A', 'result': [n]}] * 2",
                      "[{'order': '', 'result': [n]}]", "[{'order': 'A', 'result': {'$orders': []}}]",
                      "[{'order': 'A', 'result': [n, n]}]"):
            with self.subTest(reply):
                self.prove(rule, f"def reply(row):\n    n = row[0]\n    return {{'$orders': {reply}}}\n", 2)


class Defects(Case):
    def one(self, rule, returned, code):
        # Write the reply's own text. A JSON library would repair repeated names and numbers.
        app = f"""import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if isinstance(message, list):
        print('[' + ','.join([{returned!r}] * len(message)) + ']', flush=True)
    elif message.get('op') == 'cases':
        rows = ','.join('[%d,%s]' % (row[0], {returned!r}) for row in message['rows'])
        print('{{"contract":"%s","rows":[%s]}}' % (message['contract'], rows), flush=True)
sys.exit()
"""
        self.prove(rule, app, code)
        self.assertEqual(self.exchange(rule, app, code)["status"], ("verified", "fail", "error")[code])

    def test_a_list_is_not_its_only_item(self):
        for value in ("0.5", "true", "3"):
            kind = " bool" if value == "true" else ""
            rule = f"flow x\nin n 1..1\nout y{kind} = {'0.50 + 0' if value == '0.5' else 'n == 1' if kind else 'n + 2'}\n"
            with self.subTest(value):
                self.one(rule, '{"$return":%s}' % value, 0)
                self.one(rule, '{"$return":{"y":%s,"other":1}}' % value, 0)
                self.one(rule, '{"$return":[%s]}' % value, 1)
                self.one(rule, '{"$return":[[%s]]}' % value, 1)
        self.prove("flow x\nin x 0.0..0.9\nout y = x\n", "reply = lambda row: {'$return': [row[0]]}\n", 1)
        self.prove("flow x\nin x 0.0..0.9\nout y = x\n", "reply = lambda row: [row[0]]\n", 0)

    def test_a_raised_error_is_never_read_as_a_value(self):
        for text in ('{"$raised":"ValueError"}', '{ "$raised" : "ValueError" }', '{"message":"m","$raised":"ValueError"}'):
            with self.subTest(text):
                self.one('flow x\nin n 1..1\nfails n == 1 "ValueError"\nout y = n\n', text, 0)
                self.one("flow x\nin n 1..1\nout y = n\n", text, 1)
                self.one('flow x\nin n 1..1\nout y = "a"\n', text, 1)

    def test_values_json_cannot_hold_never_match(self):
        for rule in ('in n 1..1\nout y = "a"', "in n 1..1\nout y = n", "in n 1..1\nout y = {\"a\":1}",
                     "in n 1..1\nout y bool = n == 1", "in n 1..1\nout y = 1.50 + 0",
                     "in w list(0..0, 1..1)\nout y = w", "in n 1..1\nsee y json\ncheck c = y != 1",
                     "in n 1..1\nsee y int\ncheck c = y != 1"):
            for value in ('{"$unsupported":"a"}', '{"a":{"$unsupported":"1"}}', '[{"$unsupported":"nan"}]', '"\\ud800"'):
                with self.subTest(rule=rule, value=value):
                    self.one(f"flow x\n{rule}\n", '{"$return":%s}' % value, 1)

    def test_a_repeated_name_is_an_error(self):
        for rule, text in (('out y = "a"', '{"y":"b","y":"a"}'), ('out y = {"a":1}', '[{"a":2,"a":1}]'),
                           ('out y = {"a":1}', '{"$return":{"a":2,"a":1}}'), ('out y = {"a":[1]}', '{"$return":{"a":[{"b":1,"b":1}]}}'),
                           ("out y = [n]", '{"$return":[1],"$return":[1]}')):
            with self.subTest(text):
                self.one(f"flow x\nin n 1..1\n{rule}\n", text, 2)

    def test_exponents_are_exact(self):
        for rule, text, code in (("out y = 1.50 + 0", "15e-1", 0), ("out y = 1.50 + 0", "1.5E0", 0),
                                 ("out y = 1.50 + 0", "1.500000000000000000001", 1), ("out y = 0.0000001 + 0", "1e-7", 0),
                                 ("out y = n * 100", "1e2", 0), ("out y = n * 100", "1e400", 1),
                                 ("out y = n * 100", "1e-99999999999", 1), ("out y = n * 100", "1.001e2", 1)):
            with self.subTest(text):
                self.one(f"flow x\nin d 0.0..0.0\nin n 1..1\n{rule}\n", '{"$return":%s}' % text, code)

    def test_a_bare_flag_needs_true_or_false(self):
        self.one("flow x\nin n 1..1\nout y = true\n", '{"$return":true}', 0)
        self.one("flow x\nin n 1..1\nout y = true\n", '{"$return":1}', 1)
        self.one("flow x\nin n 1..1\nout y = n == 1\n", '{"$return":1}', 0)
        self.one("flow x\nin n 1..1\nout y = n == 1\n", '{"$return":true}', 1)


COUNTER = "import json, sys\nstate = {'n': -1, 'max': -1}\ndef f(x):\n    %s\n"
JSON_LOOP = "for line in sys.stdin: print(json.dumps([[f(*row)] for row in json.loads(line)]), flush=True)\n"
BINARY_LOOP = """import struct
source, sink = sys.stdin.buffer, sys.stdout.buffer
while head := source.read(24):
    _, n, ni, no, seq = struct.unpack('<4sIIIQ', head)
    out = b'RFO1' + head[4:]
    for _ in range(n):
        row, x = struct.unpack('<2q', source.read(16))
        out += struct.pack('<2q', row, f(x))
    sink.write(out); sink.flush()
"""
HIDDEN = {
    "counts calls": "state['n'] += 1; return state['n']",
    "needs the previous input": "ok = x == state['n'] + 1; state['n'] = x; return x if ok else -1",
    "keeps the largest": "state['max'] = max(state['max'], x); return state['max']",
}


class Hidden(Case):
    """Answers that depend on earlier inputs pass one ascending run and must still be refused."""
    def refuse(self, size, loop, *options):
        self.rule.write_text(f"flow order\nin x 0..{size - 1}\nout y = x\n")
        for name, body in HIDDEN.items():
            with self.subTest(name, size=size, options=options):
                self.app.write_text(COUNTER % body + loop)
                error = self.engine("run", self.rule, "--exhaustive", *options, "--", sys.executable, self.app, code=2)
                self.assertIn("depends on earlier inputs", error["reason"])
                self.assertRegex(error["reason"], r'\{"x":\d+\}.*expected \{"y":\d+\} and got \{"y":-?\d+\}')

    def test_serial_runs(self):
        for size in (2, 10, 64, 65, 1000):
            self.refuse(size, BINARY_LOOP)
            self.refuse(size, JSON_LOOP, "--protocol", "json-batch", "--batch", 7)

    def test_a_single_row_is_sent_again(self):
        self.rule.write_text("flow order\nin x 0..0\nout y = x\n")
        self.app.write_text(COUNTER % HIDDEN["counts calls"] + BINARY_LOOP)
        error = self.engine("run", self.rule, "--exhaustive", "--", sys.executable, self.app, code=2)
        self.assertIn("depends on earlier inputs", error["reason"])

    def test_batches_and_pipelines(self):
        good = [dict(source=f"flow order{i}\nin x {i}..{i + 9}\nout y = x\n", count=10, seed=0, exhaustive=True) for i in range(3)]
        self.app.write_text("import sys\nf = lambda x: x\n" + BINARY_LOOP)
        for options in ((), ("--pipeline",)):
            done = self.engine("batch", *options, "--", sys.executable, self.app, body=json.dumps(good))
            # The rules share one process, and so the 1,000 calls it owes.
            repeated = [101, 879, 101] if options else [990, 101, 101]
            self.assertEqual([r["repeated"] for r in done["reports"]], repeated)
            self.app.write_text("import sys\nf = lambda x: x + (x == 11)\n" + BINARY_LOOP)
            done = self.engine("batch", *options, "--", sys.executable, self.app, body=json.dumps(good), code=1)
            self.assertEqual([r.get("repeated") for r in done["reports"]], [101, 879, None] if options else [990, 101, None])
            for body in HIDDEN.values():
                self.app.write_text(COUNTER % body + BINARY_LOOP)
                error = self.engine("batch", *options, "--", sys.executable, self.app, body=json.dumps(good), code=2)
                self.assertIn("batch item 0: the answer depends on earlier inputs", error["reason"])
            self.app.write_text("import sys\nf = lambda x: x\n" + BINARY_LOOP)

    def test_shared_runs(self):
        slow = BINARY_LOOP.replace("        out +=", "        time.sleep(0.002)\n        out +=").replace("import struct", "import struct, time")
        self.rule.write_text("flow order\nin x 0..2999\nout y = x\n")
        # Each copy sees ascending rows, so only the repeat can notice.
        self.app.write_text(COUNTER % HIDDEN["keeps the largest"] + slow)
        error = self.engine("run", self.rule, "--exhaustive", "--jobs", 4, "--", sys.executable, self.app, code=2)
        self.assertIn("depends on earlier inputs", error["reason"])

    def test_fresh_rows_are_not_repeated(self):
        self.rule.write_text("flow order\nin x 0..9\nout y = x\n")
        self.app.write_text("import sys\nf = lambda x: x\n" + BINARY_LOOP)
        saved = self.root / "saved.json"
        worker = ("--", sys.executable, self.app)
        report = self.engine("run", self.rule, "--exhaustive", "--fresh", "--save", saved, *worker)
        self.assertEqual((report.get("repeated"), report["request"]["fresh"]), (None, True))
        self.engine("audit", self.rule, saved)
        del report["request"]["fresh"]
        saved.write_text(json.dumps(report))
        self.engine("audit", self.rule, saved, code=2)
        # Sampled rows are never repeated, so the option would promise nothing.
        refused = subprocess.run([BIN, "run", self.rule, "--fresh", *worker], capture_output=True, text=True, timeout=10)
        self.assertEqual((refused.returncode, refused.stdout), (2, ""), refused)
        self.assertIn("--exhaustive", refused.stderr)


if __name__ == "__main__":
    unittest.main()
