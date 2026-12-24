"""Compare the actual wire traces against an independent Cartesian product."""
import hashlib
from itertools import product
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

HERE = Path(__file__).resolve().parent
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", HERE.parents[1] / "target/release/proof-harness")).resolve()
RULE = """flow pair
in a -8..9 -7 1 2
in b -2..2 -1 1
out sum=a+b
out diff=a-b
case 7 1
case 7 1
cross 1 0
"""


def traces(start, end):
    inputs, outputs = hashlib.sha256(), hashlib.sha256()
    for i, (a, b) in enumerate(product(range(start, end + 1), range(-2, 3))):
        inputs.update(struct.pack("<Qqq", i, a, b))
        outputs.update(struct.pack("<Qqq", i, a+b, a-b))
    return inputs.hexdigest(), outputs.hexdigest()


class Exhaustive(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.contract = self.root / "pair.rf"
        self.contract.write_text(RULE)
        self.saved = self.root / "proof.json"

    def invoke(self, action, *args, mode="clean", code=0, body=None):
        cmd = [BIN, action]
        if action != "batch":
            cmd.append(self.contract)
        cmd.extend(args)
        if action != "audit":
            cmd.extend(["--", sys.executable, HERE/"echo.py", mode])
        p = subprocess.run(cmd, capture_output=True, input=body, text=True, timeout=10)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        return json.loads(p.stdout)

    def test_exact_trace_including_every_bound_with_and_without_pipelining(self):
        for a, b, batch in [(-8, 9, 1), (-8, 9, 32), (7, 7, 512), (-1024, 1009, 512)]:
            with self.subTest(start=a, end=b, batch=batch):
                rule = RULE.replace("-8..9 -7 1 2", f"{a}..{b}").replace("cross 1 0", "cross 7 0")
                self.contract.write_text(rule)
                r = self.invoke("run", "--exhaustive", "--batch", str(batch))
                n = (b-a+1)*5
                self.assertEqual(r["request"], dict(count=n, offset=0, batch=batch, seed=0,
                                                     input=None, exhaustive=True))
                self.assertEqual((r["status"], r["executed"], r["checks"]), ("pass", n, 2*n))
                self.assertEqual((r["inputs"], r["observations"]), traces(a, b))

    def test_audit_and_replay_require_the_original_cartesian_product(self):
        saved = self.invoke("run", "--exhaustive", "--save", self.saved)
        replay = self.invoke("replay", self.saved)
        self.assertEqual(saved, dict(replay, pid=saved["pid"]))
        receipt = self.invoke("audit", self.saved)
        self.assertEqual((receipt["status"], receipt["rows"], receipt["checks"]), ("verified", 90, 180))
        for field, value in (("inputs", "a"*64), ("observations", "b"*64), ("executed", 89),
                             ("checks", 179), ("failed", 1), ("contract", "c"*64), ("status", "fail"),
                             ("request", dict(saved["request"], count=89)),
                             ("request", dict(saved["request"], exhaustive=False))):
            with self.subTest(field=field):
                self.saved.write_text(json.dumps({**saved, field: value}))
                self.assertEqual(self.invoke("audit", self.saved, code=2)["status"], "error")
        self.saved.unlink()
        sample = self.invoke("run", "--count", "90", "--save", self.saved)
        self.assertNotIn("exhaustive", sample["request"])
        self.invoke("audit", self.saved, code=2)
        sample["request"].update(exhaustive=True, seed=0)
        self.saved.write_text(json.dumps(sample))
        self.invoke("audit", self.saved, code=2)

    def test_mismatches_replay_and_shrink_but_do_not_certify(self):
        r = self.invoke("run", "--exhaustive", "--save", self.saved, mode="wrong", code=1)
        self.assertEqual((r["failed"], r["first"]["index"], r["first"]["input"]), (15, 75, [7, -2]))
        self.invoke("audit", self.saved, code=2)
        self.assertEqual(self.invoke("replay", self.saved, mode="wrong", code=1)["first"], r["first"])
        small = self.invoke("shrink", self.saved, mode="wrong", code=1)
        self.assertEqual(small["shrunk"], [7, 0])

    def test_audit_requires_all_named_fields_even_when_the_value_is_null(self):
        saved = self.invoke("run", "--exhaustive", "--save", self.saved)
        for bad in ({k: v for k,v in saved.items() if k != "first"},
                    dict(saved, request={k: v for k,v in saved["request"].items() if k != "input"}),
                    dict(saved, request=[0,0,90,512,None,True])):
            with self.subTest(request=bad["request"]):
                self.saved.write_text(json.dumps(bad))
                self.invoke("audit", self.saved, code=2)

    def test_never_downgrade_or_publish_an_interrupted_run(self):
        for option, value in (("--offset", "1"), ("--input", "[7,1]"), ("--count", "89"), ("--seed", "5")):
            with self.subTest(option=option):
                self.invoke("run", "--exhaustive", option, value, "--save", self.saved, code=2)
                self.assertFalse(self.saved.exists())
        for mode in ("short", "sequence", "key", "tail", "crash"):
            with self.subTest(mode=mode):
                self.invoke("run", "--exhaustive", "--save", self.saved, mode=mode, code=2)
                self.assertFalse(self.saved.exists())
        for limits in ("0..20000000", "-9223372036854775808..9223372036854775807"):
            self.contract.write_text(RULE.replace("-8..9 -7 1 2", limits))
            r = self.invoke("run", "--exhaustive", "--save", self.saved, code=2)
            self.assertIn("100000000", r["reason"])
            self.assertFalse(self.saved.exists())

    def test_a_preview_can_be_superseded_before_final_exhaustive_verification(self):
        worker = self.root / "worker.py"
        worker.write_bytes((HERE/"echo.py").read_bytes())
        with subprocess.Popen([BIN, "serve", self.contract, "--", sys.executable, worker],
                              text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                print('{"op":"run","count":50}', file=proc.stdin, flush=True)
                first = json.loads(proc.stdout.readline())
                worker.write_bytes(worker.read_bytes() + b"\n# changed\n")
                print('{"op":"run","exhaustive":true,"final":true}', file=proc.stdin, flush=True)
                last = json.loads(proc.stdout.readline())
            finally:
                proc.stdin.close()
                proc.wait(timeout=10)
        self.assertEqual((last["status"], last["final"]), ("pass", True), last)
        self.assertNotEqual(last["pid"], first["pid"])
        self.assertNotEqual(last["worker"], first["worker"])

    def test_batches_must_validate_each_cardinality_before_running(self):
        good = dict(source=RULE, count=90, seed=0, exhaustive=True)
        bad = dict(good, count=89)
        result = self.invoke("batch", body=json.dumps([good, good]))
        self.assertTrue(result["final"])
        self.assertEqual([r["executed"] for r in result["reports"]], [90, 90])
        self.assertTrue(all(r["request"]["exhaustive"] for r in result["reports"]))
        error = self.invoke("batch", body=json.dumps([good, bad]), code=2)
        self.assertIn("item 1", error["reason"])
        self.assertNotIn("reports", error)


if __name__ == "__main__":
    unittest.main()
