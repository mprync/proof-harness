"""Exercise the packaged benchmark once, then challenge the evidence offline."""
import copy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from .bench import audit, read_report

ROOT = Path(__file__).resolve().parents[1]


class Evidence(unittest.TestCase):
    @unittest.skipUnless(all(map(shutil.which, ("dotnet", "go", "javac", "java", "rustc"))),
                         "requires the four development toolchains")
    def test_development_hooks_detect_changed_code_and_bind_every_receipt(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / "hooks.json"
        result = subprocess.run([ROOT / "ph", "bench", "--hooks", "--flows", "2", "--rounds", "1",
                                 "--out", path], cwd=root, capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        evidence = read_report(path, summary["sha256"])
        verified = subprocess.run([ROOT / "ph", "bench", "--audit", path, summary["sha256"]],
                                  cwd=root, check=True, capture_output=True, text=True, timeout=20)
        self.assertEqual(verified.stdout, result.stdout)
        self.assertEqual(summary["hook_checkpoint_bytes"], evidence["hooks"]["bytes"])
        audit(evidence)
        records = {t["phase"]: t for t in evidence["hooks"]["trials"]}
        self.assertEqual(records["hook_initial"]["reply"]["rows"], 4004)
        self.assertEqual(records["hook_restart"]["reply"]["checkpoint"]["reused"], 4)
        self.assertEqual(records["hook_forced"]["reply"]["checkpoint"]["executed"], 4)
        wrong_rule = records["hook_rule_changed"]["reply"]
        self.assertEqual(wrong_rule["checkpoint"]["executed_rows"], 4004)
        self.assertEqual(records["hook_rule_repaired"]["reply"]["proof_sha256"],
                         records["hook_initial"]["reply"]["proof_sha256"])
        for language in ("net", "go", "java", "rust"):
            self.assertEqual(records["hook_" + language]["reply"]["status"], "partial")
            self.assertEqual(records[f"hook_{language}_replay"]["reply"]["actual"], [8])
            first = wrong_rule["reports"]["price."+language]["first"]
            self.assertEqual((first["expected"], first["actual"]), ([8], [7]))
        for phase, field, invalid in (
            ("initial", ("reports", "price.net", "inputs"), "0"*64),
            ("warm", ("proof_sha256",), "0"*64),
            ("restart", ("checkpoint", "executed"), 1),
            ("rust", ("full",), True),
            ("initial", ("notes",), {}),
            ("java_changed", ("reports", "price.java", "failed"), 0),
            ("go_replay", ("actual",), [7]),
            ("net_repaired", ("proof_sha256",), records["hook_java"]["reply"]["proof_sha256"]),
            ("rule_changed", ("reports", "price.rust", "first", "actual"), [8]),
            ("rule_changed", ("reports", "price.net", "contract"),
             records["hook_initial"]["reply"]["reports"]["price.net"]["contract"]),
            ("rule_repaired", ("checkpoint", "reused"), 4),
            ("forced", ("reports", "price.go", "worker"), "a"*64),
        ):
            with self.subTest(phase=phase), self.assertRaises(ValueError):
                altered = copy.deepcopy(evidence)
                row = next(t["reply"] for t in altered["hooks"]["trials"] if t["phase"] == "hook_" + phase)
                for key in field[:-1]:
                    row = row[key]
                row[field[-1]] = invalid
                audit(altered)

    def test_measured_calls_scope_timings_and_receipts(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / "evidence.json"
        result = subprocess.run([ROOT / "ph", "bench", "--flows", "3", "--rounds", "2",
                                 "--out", path], cwd=root, check=True, capture_output=True, timeout=90)
        pin = json.loads(result.stdout)["sha256"]
        self.assertEqual(pin, sha256(path.read_bytes()).hexdigest())
        report = read_report(path, pin)
        audit(report)
        trials = report["project"]["trials"]
        self.assertEqual([t["phase"] for t in trials],
                         ["initial", "warm", "restart", "scoped", "scoped", "changed", "retry",
                          "repaired", "confirmed", "forced"])
        self.assertEqual([t["reply"]["checkpoint"]["executed"] for t in trials],
                         [3, 0, 0, 0, 0, 1, 1, 1, 0, 3])
        for trail, value in (
            (("stock", 0, "traces", "inputs"), "0"*64),
            (("stock", 1, "ns"), False),
            (("stock", 2, "runner"), "other"),
            (("project", "trials", 0, "calls"), "a"*64),
            (("project", "trials", 1, "reply", "proof_sha256"), "0"*64),
            (("project", "trials", 2, "reply", "checkpoint", "reused"), 1),
            (("project", "trials", 3, "reply", "full"), True),
            (("project", "trials", 5, "reply", "reports", "f1", "failed"), 0),
            (("runtime", "files", "agent/call.py"), "d"*64),
            (("runtime", "bytes"), 900000000),
            (("runtime", "engine_bytes"), False),
            (("runtime", "bytecode_bytes"), 1),
            (("runtime", "files", "agent/__pycache__/extra.cpython-314.pyc"), "d"*64),
            (("host", "python_sha256"), "unknown"),
            (("host", "python"), ""),
            (("summary", "scoped", "median_ns"), 0),
        ):
            with self.subTest(field=trail), self.assertRaises(ValueError):
                altered = copy.deepcopy(report)
                target = altered
                for key in trail[:-1]:
                    target = target[key]
                target[trail[-1]] = value
                audit(altered)
        # An independent pin must catch even a plausible rewritten timing.
        trials[-1]["ns"] += 1
        path.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "digest"):
            read_report(path, pin)
