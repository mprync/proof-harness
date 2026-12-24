"""Unmodified line-oriented commands can be checked without a binary worker."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", HERE.parents[1] / "target/release/proof-harness")).resolve()
RULE = "flow pair\nin a -30..55\nin b -5..33\nout sum=a+b\nout diff=a-b\n"
SCRIPT = """import json, sys
batch, mode = sys.argv[1:]
for line in sys.stdin:
    rows = json.loads(line)
    if batch == 'jsonl':
        rows = [rows]
    result = [[a+b, a-b] for a,b in rows]
    if mode == 'shift':
        result.reverse()
    if mode == 'missing':
        result.pop()
    if mode == 'extra':
        result.append([0,0])
    if batch == 'jsonl':
        result = result[0]
    if mode == 'clean' or mode in ('missing', 'extra', 'shift', 'tail', 'crash'):
        print(json.dumps(result), flush=True)
    elif mode == 'short':
        sys.stdout.write(json.dumps(result))
        break
    else:
        print(mode, flush=True)
if mode == 'tail':
    print("[]")
sys.exit(9 if mode == 'crash' else 0)
"""


class Command(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.app = self.root / "ordinary command.py"
        self.app.write_text(SCRIPT)
        self.rule = self.root / "pair.rf"
        self.rule.write_text(RULE)
        self.record = self.root / "proof.json"

    def invoke(self, protocol, *args, mode="clean", command=None, code=0, operation="run"):
        worker = command or [sys.executable, self.app, protocol, mode]
        p = subprocess.run([BIN, operation, self.rule, *args, "--protocol", protocol, "--", *worker],
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        result = json.loads(p.stdout)
        self.assertEqual(result["status"], ("pass", "fail", "error")[code])
        return result

    def test_both_modes_match_binary_proof_for_every_input(self):
        binary = self.invoke("binary", "--exhaustive", command=[sys.executable, HERE/"echo.py"])
        for mode in ("jsonl", "json-batch"):
            with self.subTest(mode=mode):
                result = self.invoke(mode, "--exhaustive", "--save", self.record)
                for field in ("inputs", "observations", "executed", "checks", "request"):
                    self.assertEqual(result[field], binary[field])
                replay = self.invoke(mode, self.record, operation="replay")
                self.assertEqual(result, dict(replay, pid=result["pid"]))
                self.record.unlink()

    def test_a_plain_command_can_run_without_importing_proof_harness(self):
        if not shutil.which("jq"):
            self.skipTest("jq is an optional external application")
        result = self.invoke("jsonl", "--exhaustive",
                             command=["jq", "--unbuffered", "-c", "[.[0]+.[1],.[0]-.[1]]"])
        self.assertEqual(result["checks"], 6708)

    def test_no_silent_row_loss_or_reordering(self):
        for mode in ("missing", "extra", "short", "tail", "crash", "[]", "[[true,1]]", "[[1,1.5]]", "[[1,1e30]]"):
            with self.subTest(mode=mode):
                self.invoke("json-batch", "--count", "1", mode=mode, code=2)
        mismatch = self.invoke("json-batch", "--exhaustive", mode="shift", code=1)
        self.assertEqual(mismatch["first"]["index"], 0)
        for mode in ("[false,2]", "[null,1]", "[1,2,3]", "[1,9223372036854775808]", "[1,2] []",
                     "[1]", "short", "tail", "crash", " " * 5000 + "[1,2]"):
            with self.subTest(mode=mode[:30]):
                self.invoke("jsonl", "--count", "1", mode=mode, code=2)

    def test_every_spelling_of_a_whole_number_is_that_number(self):
        self.rule.write_text("flow pair\nin a 990..1010\nin b 10..10\nout sum=a+b\nout diff=a-b\n")
        plain = self.invoke("json-batch", "--exhaustive")
        for protocol in ("jsonl", "json-batch"):
            for spelling in ("'%.1f' % n", "'%.17e' % n", "'%d00e-2' % n"):
                self.app.write_text(f"""import json, sys
show = lambda n: {spelling}
for line in sys.stdin:
    rows = json.loads(line)
    shown = ['[%s,%s]' % (show(a+b), show(a-b)) for a, b in (rows if {protocol == "json-batch"} else [rows])]
    print('[%s]' % ','.join(shown) if {protocol == "json-batch"} else shown[0], flush=True)
""")
                with self.subTest(protocol=protocol, spelling=spelling):
                    self.assertEqual(self.invoke(protocol, "--exhaustive")["observations"], plain["observations"])
                    self.app.write_text(self.app.read_text().replace("show(a-b)", "show(a-b+1)"))
                    self.invoke(protocol, "--exhaustive", code=1)

    def test_protocol_is_part_of_worker_identity(self):
        # Same program and arguments. This command accepts a single array or an array of arrays.
        code = ("import json,sys\nfor s in sys.stdin:\n"
                " r=json.loads(s)\n b=isinstance(r[0],list)\n"
                " a,c=r[0] if b else r\n v=[a+c,a-c]\n print(json.dumps([v] if b else v),flush=True)")
        command = [sys.executable, "-c", code]
        first = self.invoke("jsonl", "--count", "1", "--save", self.record, command=command)
        second = self.invoke("json-batch", "--count", "1", command=command)
        self.assertEqual(first["observations"], second["observations"])
        self.assertNotEqual(first["worker"], second["worker"])
        self.invoke("json-batch", self.record, command=command, operation="replay", code=2)

    def test_a_worker_that_cannot_observe_a_case_says_why(self):
        for protocol in ("jsonl", "json-batch", "json-values"):
            with self.subTest(protocol=protocol):
                result = self.invoke(protocol, mode='{"$error":"the bank did not start"}', code=2)
                self.assertEqual(result["reason"], "the bank did not start")

    def test_duplicate_reply_cannot_satisfy_a_final_or_the_next_contract(self):
        self.rule.write_text("flow pair\nin a 3..3\nin b 1..1\nout sum=a+b\nout diff=a-b\n")
        for mode in ("jsonl", "json-batch"):
            answer = "[4,2]" if mode == "jsonl" else "[[4,2]]"
            self.app.write_text(f"""import sys
for i, line in enumerate(sys.stdin):
    if not i:
        print('{answer}', flush=True)
        print('{answer}', flush=True)
""")
            suffix = ["--protocol", mode, "--", sys.executable, self.app]
            messages = "".join(json.dumps(dict(op="run", count=1, final=final)) + "\n"
                               for final in (False, True))
            with self.subTest(mode=mode, op="serve"):
                proc = subprocess.run([BIN, "serve", self.rule, *suffix], input=messages, capture_output=True,
                                      text=True, timeout=8)
                self.assertEqual(proc.returncode, 0, proc)
                preview, final = map(json.loads, proc.stdout.splitlines())
                self.assertFalse(preview["final"])
                self.assertEqual((final["status"], final["final"]), ("error", False), final)
            with self.subTest(mode=mode, op="batch"):
                contract = dict(source=self.rule.read_text(), count=1, seed=0, exhaustive=True)
                proc = subprocess.run([BIN, "batch", "--timeout-ms", "2000", *suffix], input=json.dumps([contract, contract]),
                                      capture_output=True, text=True, timeout=8)
                self.assertEqual(proc.returncode, 2, proc)
                self.assertEqual(json.loads(proc.stdout)["status"], "error")


if __name__ == "__main__":
    unittest.main()
