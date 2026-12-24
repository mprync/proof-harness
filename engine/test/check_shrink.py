"""Exercise shrink through the public CLI after the release build."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
BIN = HERE.parents[1] / "target/release/proof-harness"
TOY = """flow sample
in a 0..20
in b -5..5
out sum = a+b
out diff = a-b
case 1 2
case 20 -5
"""


class Shrink(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.rule = root / "sample.rf"
        self.rule.write_text(TOY)
        self.record = root / "original.json"
        self.small = root / "small.json"
        self.echo = root / "echo.py"
        self.echo.write_bytes((HERE / "echo.py").read_bytes())

    def invoke(self, action, *args, code=1, mode="wrong"):
        cmd = [BIN, action, self.rule, *args, "--", sys.executable, self.echo, mode]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        value = json.loads(result.stdout)
        self.assertEqual(value["status"], {0: "pass", 1: "fail", 2: "error"}[code])
        return value

    def record_run(self, count=2, code=1):
        return self.invoke("run", "--count", str(count), "--save", self.record, code=code)

    def test_generated_failure_shrinks_deterministically_and_replays(self):
        original = self.record_run()
        self.assertEqual(original["first"]["index"], 1)
        result = self.invoke("shrink", self.record, "--save", self.small)
        self.assertEqual(result, self.invoke("shrink", self.record))
        self.assertEqual(result["initial"], [20, -5])
        self.assertEqual(result["shrunk"], [7, 0])
        self.assertEqual(result["field"], "sum")
        self.assertEqual(result["reason"], "no_progress")
        self.assertTrue(0 < result["attempted"] <= 64)
        saved = json.loads(self.small.read_text())
        self.assertEqual(saved["request"]["input"], result["shrunk"])
        self.assertEqual(saved["first"]["index"], 0)
        self.assertEqual(saved["executed"], 1)
        replay = self.invoke("replay", self.small)
        self.assertEqual(replay["observations"], saved["observations"])
        again = self.invoke("shrink", self.small)
        self.assertEqual(again["initial"], again["shrunk"])
        self.invoke("shrink", self.record, "--save", self.small, code=2)
        self.assertEqual(json.loads(self.small.read_text()), saved)

    def test_budget_and_nearest_allowed_values(self):
        self.rule.write_text(TOY.replace("0..20", "8..20").replace("-5..5", "-5..-2")
                             .replace("case 1 2\n", ""))
        self.record_run(1)
        one = self.invoke("shrink", self.record, "--budget", "1")
        self.assertEqual((one["attempted"], one["reason"], one["shrunk"]), (1, "budget", [8, -5]))
        self.assertEqual(self.invoke("shrink", self.record)["shrunk"], [8, -2])
        for invalid in ("0", "4097"):
            self.invoke("shrink", self.record, "--budget", invalid, code=2)

    def test_declared_boundary_preserves_a_discontinuous_failure(self):
        self.rule.write_text("flow gap\nin a 0..20 7\nin b 0..0\n"
                             "out sum=a+(a>7 && a<20)\nout diff=a\ncase 20 0\n")
        self.record_run(1)
        self.assertEqual(self.invoke("shrink", self.record)["shrunk"], [7, 0])

    def test_extreme_negative_bisection(self):
        self.rule.write_text("flow negative\nin a -9223372036854775808..0\nin b 0..0\n"
                             "out sum=a\nout diff=if(a <= -7, 0, a)\ncase -9223372036854775808 0\n")
        self.record_run(1)
        self.assertEqual(self.invoke("shrink", self.record, "--budget", "100")["shrunk"], [-7, 0])

    def test_different_field_is_not_a_reduction(self):
        self.rule.write_text(TOY.replace("a-b", "a-b+if(a<7,1,0)").replace("case 1 2\n", ""))
        self.record_run(1)
        result = self.invoke("shrink", self.record)
        self.assertEqual((result["field"], result["shrunk"]), ("sum", [7, 0]))

    def test_tampering_passing_runs_and_changed_sources(self):
        self.record_run(1, code=0)
        self.invoke("shrink", self.record, code=2)
        self.record.unlink()
        original = self.record_run()
        for patch in ({"observations": "0" * 64}, {"inputs": "0" * 64},
                      {"worker": "0" * 64}, {"first": {**original["first"], "actual": [1, 2]}},
                      {"command": ["echo", "ignored"]}):
            self.small.write_text(json.dumps(original | patch))
            self.invoke("shrink", self.small, code=2)
        self.invoke("shrink", self.record, mode="clean", code=2)
        self.echo.write_text(self.echo.read_text() + "# same behaviour, changed worker\n")
        self.invoke("shrink", self.record, code=2)
        self.echo.write_bytes((HERE / "echo.py").read_bytes())
        self.rule.write_text(TOY + "# changed\n")
        self.invoke("shrink", self.record, code=2)

    def test_evaluation_error_stops_search(self):
        self.rule.write_text(TOY.replace("a-b", "a-b+0/a"))
        self.record_run()
        self.invoke("shrink", self.record, "--save", self.small, code=2)
        self.assertFalse(self.small.exists())

    def test_probes_and_fresh_confirmation_fail_closed(self):
        for mutation in (
            "bad = bad and key != 0",  # Generated failure depends on its row ID.
            "if a == 0: sys.exit(3)",  # A probe crashes.
            "if a == 7 and seq == 1: bad = 2",  # Same field, new actual on restart.
            "if a == 7 and seq == 1: mode = 'tail'",  # Extra bytes on final EOF.
        ):
            with self.subTest(mutation=mutation):
                source = (HERE / "echo.py").read_text()
                marker = "        out.extend(struct.pack("
                self.assertEqual(source.count(marker), 1)
                self.echo.write_text(source.replace(marker, f"        {mutation}\n{marker}"))
                self.record_run()
                self.invoke("shrink", self.record, "--save", self.small, code=2)
                self.assertFalse(self.small.exists())
                self.record.unlink()


if __name__ == "__main__":
    unittest.main()
