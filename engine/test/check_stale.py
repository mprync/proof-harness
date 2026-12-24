"""A worker can change the contract without changing any watched worker files."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", HERE.parents[1] / "target/release/proof-harness")).resolve()
RULE = b"flow sample\nin a 0..20\nin b -5..5\nout sum=a+b\nout diff=a-b\ncase 10 3\n"
EDIT = RULE.replace(b"a+b", b"a-b")
TRIAL = {"op": "run", "count": 1}
FINAL = {**TRIAL, "final": True}

# Keep these controls outside argv so replay sees exactly the original worker identity.
PRELUDE = """
import os
from pathlib import Path
starts = Path("starts")
launch = len(starts.read_bytes()) + 1 if starts.exists() else 1
with starts.open("ab") as log:
    log.write(b"x")

def change(when):
    if os.environ["CHANGE"] != f"{launch}:{when}":
        return
    os.environ["CHANGE"] = ""
    target = Path("sample.rf")
    if os.environ["REMOVE"] == "1":
        target.unlink()
    else:
        Path("replacement").replace(target)
"""


class StaleContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rule = self.root / "sample.rf"
        self.starts = self.root / "starts"
        self.record = self.root / "run.json"
        self.save = self.root / "new.json"
        fixture = (HERE / "echo.py").read_text()
        marker = "    cout.write(out)\n"
        self.assertEqual(fixture.count(marker), 1)
        body = fixture.replace(marker, '    if not count:\n        change("barrier")\n' + marker)
        (self.root / "worker.py").write_text(PRELUDE + body + '\nchange("eof")\n')

    def invoke(self, action, *args, code=2, mode="clean", change="", remove=False, messages=()):
        self.rule.write_bytes(RULE)
        (self.root / "replacement").write_bytes(EDIT)
        self.starts.write_bytes(b"")
        cmd = [BIN, action, self.rule, *args, "--", sys.executable, "worker.py", mode]
        body = "".join(json.dumps(m) + "\n" for m in messages)
        result = subprocess.run(cmd, cwd=self.root, input=body,
                                env=dict(os.environ, CHANGE=change, REMOVE=str(int(remove))),
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        if change:
            if remove:
                self.assertFalse(self.rule.exists())
            else:
                self.assertEqual(self.rule.read_bytes(), EDIT)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        if code == 2:
            error, = replies
            self.assertEqual(error["status"], "error", error)
            self.assertIn("contract" if change else "already exists", error["reason"])
            self.assertFalse(self.save.exists())
        return replies

    def test_run_never_saves_stale_pass_or_failure(self):
        for mode in ("clean", "wrong"):
            for change, remove in (("1:barrier", False), ("1:eof", False), ("1:eof", True)):
                with self.subTest(mode=mode, change=change, remove=remove):
                    self.invoke("run", "--count", "1", "--save", self.save,
                                mode=mode, change=change, remove=remove)

    def test_replay_and_every_shrink_stage(self):
        self.invoke("run", "--count", "1", "--save", self.record, mode="wrong", code=1)
        self.invoke("replay", self.record, mode="wrong", change="1:eof")
        for stage in (1, 2, 3):
            with self.subTest(stage=stage):
                self.invoke("shrink", self.record, "--save", self.save,
                            mode="wrong", change=f"{stage}:eof")
                self.assertEqual(self.starts.read_bytes(), b"x" * stage)

    def test_final_rejects_drift_and_next_request_reloads(self):
        for change in ("1:barrier", "1:eof"):
            with self.subTest(change=change):
                bad, fresh = self.invoke("serve", code=0, change=change, messages=(FINAL, FINAL))
                self.assertEqual((bad["status"], bad["final"]), ("error", False))
                self.assertIn("contract", bad["reason"])
                self.assertEqual((fresh["status"], fresh["final"]), ("fail", True))
                self.assertEqual(fresh["contract"], hashlib.sha256(EDIT).hexdigest())

    def test_trial_keeps_original_hash_until_the_next_request(self):
        first, fresh = self.invoke("serve", code=0, change="1:barrier", messages=(TRIAL, FINAL))
        self.assertEqual((first["status"], first["final"]), ("pass", False))
        self.assertEqual(first["contract"], hashlib.sha256(RULE).hexdigest())
        self.assertEqual((fresh["status"], fresh["final"]), ("fail", True))
        self.assertEqual(fresh["contract"], hashlib.sha256(EDIT).hexdigest())
        self.assertEqual(first["pid"], fresh["pid"])

    def test_save_rejects_existing_inputs_before_launch(self):
        self.invoke("run", "--save", self.rule)
        self.assertEqual(self.starts.read_bytes(), b"")
        self.assertEqual(self.rule.read_bytes(), RULE)
        self.invoke("run", "--count", "1", "--save", self.record, mode="wrong", code=1)
        original = self.record.read_bytes()
        self.invoke("shrink", self.record, "--save", self.record, mode="wrong")
        self.assertEqual(self.starts.read_bytes(), b"")
        self.assertEqual(self.record.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
