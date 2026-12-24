"""Typed values, raised errors and shared proofs, checked with planted defects."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", HERE.parents[1] / "target/release/proof-harness")).resolve()
RULE = """flow order
in status "draft" "paid" null
in price 0.00..0.40
in urgent bool
fails status == null "ValueError"
out label = if(status == "paid", "Paid", "Open")
out fee = if(urgent, price + 0.05, price)
out due bool = status == "draft" && price > 0
"""
APP = """import json, sys
mode = sys.argv[1]
def order(status, price, urgent):
    if status is None:
        if mode == 'type': raise KeyError('status')
        if mode == 'silent': return ['Open', price, False]
        raise ValueError('no status at 0x7f12')
    if mode == 'crash' and price == 0.17: raise RuntimeError('boom')
    label = 'Paid' if status == 'paid' else 'Open'
    if mode == 'text' and price == 0.2: label = 'open'
    fee = round(price + 0.05, 2) if urgent else price
    if mode == 'float': fee = price + 0.05 if urgent else price
    due = status == 'draft' and price > 0
    if mode == 'bool': due = int(due)
    return {'label': label, 'fee': fee, 'due': due}
def call(row):
    try: return {'$return': order(*row)}
    except Exception as e: return {'$raised': type(e).__name__, 'message': str(e)}
for line in sys.stdin:
    print(json.dumps([call(row) for row in json.loads(line)]), flush=True)
"""
SLOW = """import os, struct, sys, time
mode, marks = sys.argv[1:]
source, sink = sys.stdin.buffer, sys.stdout.buffer
open(os.path.join(marks, str(os.getpid())), 'w').close()
first = len(os.listdir(marks)) == 1
while head := source.read(24):
    _, n, ni, no, seq = struct.unpack('<4sIIIQ', head)
    out = bytearray(b'RFO1' + head[4:])
    for _ in range(n):
        row = struct.unpack(f'<{ni + 1}q', source.read((ni + 1) * 8))
        time.sleep(0.002)  # Dwarf interpreter start-up, even on a busy machine.
        value = row[1] * 3
        if mode == 'wrong' and row[0] in (2500, 1900): value += 1
        if mode == 'extra' and not first and row[0] > 1000: value += 1
        out += struct.pack('<2q', row[0], value)
    if mode == 'die' and not first: os._exit(3)
    if mode == 'hang' and not first: time.sleep(60)
    sink.write(out); sink.flush()
if mode == 'exit' and not first: sys.exit(7)
if mode == 'tail' and not first: sink.write(b'x'); sink.flush()
"""


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def engine(self, *args, code=None):
        done = subprocess.run([BIN, *map(str, args)], capture_output=True, text=True, timeout=60)
        if code is not None:
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return json.loads(done.stdout)


class Typed(Case):
    def setUp(self):
        super().setUp()
        self.rule, self.app = self.root / "order.rf", self.root / "app.py"
        self.rule.write_text(RULE)
        self.app.write_text(APP)

    def prove(self, mode, code, *options, protocol="json-values"):
        return self.engine("run", self.rule, "--exhaustive", *options, "--protocol", protocol,
                           "--", sys.executable, self.app, mode, code=code)

    def test_correct_values_and_expected_error_pass(self):
        batches = [self.prove("clean", 0, "--batch", size) for size in (1, 7, 512)]
        self.assertEqual({r["executed"] for r in batches}, {246})
        self.assertEqual(len({(r["inputs"], r["observations"]) for r in batches}), 1)
        self.assertEqual(self.prove("clean", 0, protocol="json-batch")["status"], "pass")

    def test_planted_defects_name_the_first_wrong_value(self):
        for mode, field, expected, actual in (
            ("text", "label", "Open", "open"), ("type", "error", "ValueError", "raised KeyError: 'status'"),
            ("silent", "error", "ValueError", None), ("bool", "due", False, 0),
            ("crash", "error", None, "raised RuntimeError: boom"),
        ):
            with self.subTest(mode):
                first = self.prove(mode, 1)["first"]
                self.assertEqual(first["field"], field)
                self.assertEqual(first["values"]["expected"][field], expected)
                self.assertEqual(first["values"]["actual"][field], actual)

    def test_binary_floating_point_money_is_not_rounded_away(self):
        report = self.prove("float", 1)
        self.assertEqual(report["first"]["field"], "fee")
        self.assertGreater(len(str(report["first"]["values"]["actual"]["fee"])), 6)

    def test_nested_numbers_are_exact(self):
        self.rule.write_text('flow nested\nin n 1..1\nout y = {"fee": 0.1, "lines": [1.50, null]}\n')
        for value, code in (("{'lines': [{'$decimal': '1.50'}, None], 'fee': 0.1}", 0),
                            ("{'lines': [1.5, None], 'fee': {'$decimal': '0.1000000000000000055'}}", 1)):
            self.app.write_text(f"import json, sys\nfor line in sys.stdin:\n"
                                f"    print(json.dumps([{{'$return': {value}}} for _ in json.loads(line)]), flush=True)\n")
            with self.subTest(value):
                self.prove("clean", code)

    def test_a_text_where_a_decimal_is_expected_is_called_a_text(self):
        for rule, value, shown in (("in n 0.10..0.10\nout y = n", "0.10", "0.10 (text, not a number)"),
                                   ("in n 0.10..0.10\nout y = n", "ten", "ten"), ("in n 0.10..0.10\nout y = n", 0.105, "0.105"),
                                   ('in n 0.10..0.10\nout y = text(n)', 0.1, 0.1), ("in n 1..1\nout y = n", "1", "1")):
            self.rule.write_text(f"flow kinds\n{rule}\n")
            self.app.write_text(f"import json, sys\nfor line in sys.stdin:\n"
                                f"    print(json.dumps([{{'$return': {value!r}}} for _ in json.loads(line)]), flush=True)\n")
            with self.subTest(rule=rule, value=value):
                values = self.prove("clean", 1)["first"]["values"]
                self.assertEqual(values["actual"]["y"], shown)
                self.assertNotEqual(*map(json.dumps, (values["expected"], values["actual"])))

    def test_marked_text_is_text_or_an_exact_decimal_and_nothing_else(self):
        for name, answer, text, code in (("text", '"1.50"', "1.50", 0), ("text", '"1.50"', "1.5", 1), ("money", "1.50", "1.50", 0),
                                         ("money", "1.50", "1.5", 0), ("money", "1.50", "1.51", 1), ("money", "1.50", "1.505", 1),
                                         ("whole", "1", "1", 1), ("flag bool", "true", "true", 1), ("text", '"nan"', "nan", 0),
                                         ("list", '["1"]', "1", 1)):
            self.rule.write_text(f"flow marked\nin n null\nout {name} = {answer}\n")
            self.app.write_text("import json, sys\nfor line in sys.stdin:\n"
                                f"    print(json.dumps([{{'$return': {{'$text': {text!r}}}}} for _ in json.loads(line)]), flush=True)\n")
            with self.subTest(name=name, text=text):
                self.prove("clean", code)

    def test_failure_replays_and_shrinks(self):
        saved = self.root / "failure.json"
        self.prove("crash", 1, "--save", saved)
        worker = ("--protocol", "json-values", "--", sys.executable, self.app, "crash")
        self.assertEqual(self.engine("replay", self.rule, saved, *worker, code=1)["status"], "fail")
        small = self.engine("shrink", self.rule, saved, *worker, code=1)
        self.assertEqual(small["values"]["input"], {"status": "draft", "price": "0.17", "urgent": False})

    def test_integer_workers_are_refused_clearly(self):
        report = self.engine("run", self.rule, "--exhaustive", "--", sys.executable, self.app, "clean", code=2)
        self.assertIn("need a JSON worker", report["reason"])

    def test_integer_rule_reports_the_input_that_raises(self):
        self.rule.write_text("flow half\nin n 0..9\nout y = n\n")
        self.app.write_text(APP.replace("def order(status, price, urgent):", "def order(n):\n    if n == 4: raise IndexError('bad')\n    return n\ndef old(status, price, urgent):"))
        report = self.prove("clean", 1)
        self.assertEqual((report["failed"], report["first"]["input"]), (1, [4]))
        self.assertEqual(report["first"]["values"]["actual"], {"y": "raised IndexError: bad"})

    def test_outside_runner_exchanges_typed_values(self):
        self.app.write_text(APP.split("def call")[0] + """
class Bad(Exception): pass
for line in sys.stdin:
    message = json.loads(line)
    if message.get('op') != 'cases': continue
    rows = []
    for n, *row in message['rows']:
        try:
            value = order(*row)
            rows.append([n, value['label'], value['fee'], value['due']])
        except Exception as e:
            rows.append([n, {'$raised': type(e).__name__}])
    print(json.dumps({'contract': message['contract'], 'rows': rows}), flush=True)
    if message['last']: break
""")
        for mode, verdict in (("clean", "verified"), ("text", "fail"), ("type", "fail")):
            with self.subTest(mode):
                engine = subprocess.Popen([BIN, "exchange", self.rule], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                app = subprocess.Popen([sys.executable, self.app, mode], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                while (message := json.loads(engine.stdout.readline())).get("op") == "cases":
                    print(json.dumps(message), file=app.stdin, flush=True)
                    engine.stdin.write(app.stdout.readline())
                    engine.stdin.flush()
                    if message["last"]:
                        engine.stdin.close()
                for process in (engine, app):
                    process.stdout.close()
                    if not process.stdin.closed: process.stdin.close()
                    process.wait(10)
                self.assertEqual(message["status"], verdict, message)


class Shared(Case):
    def setUp(self):
        super().setUp()
        self.rule, self.app = self.root / "triple.rf", self.root / "slow.py"
        self.rule.write_text("flow triple\nin n 0..2999\nout y = n * 3\n")
        self.app.write_text(SLOW)

    def prove(self, mode, jobs, *options, code=None):
        marks = Path(tempfile.mkdtemp(dir=self.root))
        report = self.engine("run", self.rule, "--exhaustive", "--jobs", jobs, *options,
                             "--", sys.executable, self.app, mode, marks, code=code)
        report.pop("pid", None), report.pop("worker", None)
        return report, len(list(marks.iterdir()))

    def test_shared_proof_has_the_serial_receipt(self):
        trials = [(mode, jobs) for mode in ("clean", "wrong") for jobs in (1, 6)]
        with ThreadPoolExecutor() as pool:
            done = dict(zip(trials, pool.map(lambda trial: self.prove(*trial), trials)))
        for mode in ("clean", "wrong"):
            with self.subTest(mode):
                (one, alone), (many, copies) = done[mode, 1], done[mode, 6]
                self.assertEqual(alone, 1)
                self.assertGreater(copies, 1)
                # The copies answered some rows that a process alone counts towards its calls.
                self.assertEqual("repeated" in one, "repeated" in many)
                self.assertEqual({**one, "repeated": 0}, {**many, "repeated": 0})
        self.assertEqual((many["failed"], many["first"]["index"]), (2, 1900))

    def test_a_faulty_copy_cannot_pass(self):
        verdicts = {"extra": "fail", "die": "error", "exit": "error", "tail": "error", "hang": "error"}
        with ThreadPoolExecutor() as pool:
            done = pool.map(lambda mode: self.prove(mode, 4, "--timeout-ms", 4000), verdicts)
            for (mode, verdict), (report, copies) in zip(verdicts.items(), done):
                with self.subTest(mode):
                    self.assertGreater(copies, 1)
                    self.assertEqual(report["status"], verdict, report)

    def test_a_long_proof_may_outlast_one_timeout(self):
        report, _ = self.prove("clean", 1, "--timeout-ms", 2500, "--batch", 100, code=0)
        self.assertEqual(report["executed"], 3000)

    def test_short_proofs_start_one_worker(self):
        # One process owes 1,000 calls, which cover every pair of 30 rows.
        self.rule.write_text("flow triple\nin n 0..29\nout y = n * 3\n")
        self.assertEqual(self.prove("clean", 8, code=0)[1], 1)


if __name__ == "__main__":
    unittest.main()
