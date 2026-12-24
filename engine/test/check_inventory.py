"""Validate the batched preflight independently of the checkpoint code."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

BIN = Path(os.environ.get("PROOF_HARNESS_BIN", Path(__file__).resolve().parents[2]/"target/release/proof-harness")).resolve()


class Inventory(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.pair = "flow a\nin x -1..5\nin y 3..8\nout plus=x+y\ncase 1 4\n"
        self.one = "flow b\nin y 0..1\nout b=y\nout c=1-y\n"
        (self.root/"pair.rf").write_text(self.pair)
        (self.root/"one test.rf").write_text(self.one)

    def ask(self, docs, code=0):
        p = subprocess.run([BIN,"inventory"],input=json.dumps(docs).encode(),cwd=self.root,
                           capture_output=True,timeout=8)
        self.assertEqual(p.returncode,code,p.stderr+p.stdout)
        return json.loads(p.stdout)

    def test_inventory_correlates_repeated_names_in_order_and_keeps_pin_counts_separate(self):
        names = ["pair.rf", "one test.rf", "pair.rf"]*731
        expected = [dict(path=name,contract=hashlib.sha256((self.root/name).read_bytes()).hexdigest(),
                         rows=42 if name=="pair.rf" else 2,inputs=2 if name=="pair.rf" else 1,
                         outputs=1 if name=="pair.rf" else 2) for name in names]
        self.assertEqual(self.ask(names), {"contracts":expected})

    def test_bad_or_unbounded_inputs_never_produce_partial_inventory(self):
        file = self.root/"bad.rf"
        for source in [self.pair.replace("5","100000000"),"not a rule", self.one+"#"*(1<<20)]:
            file.write_text(source)
            reply = self.ask(["pair.rf","bad.rf"],2)
            self.assertEqual(reply["status"],"error")
            self.assertIn("bad.rf",reply["reason"])
            self.assertNotIn("contracts",reply)
        for paths in [[], ["pair.rf"]*4097, ["missing.rf"], [5], ["."], {}]:
            with self.subTest(paths=str(paths)[:50]):
                self.assertEqual(self.ask(paths,2)["status"],"error")


if __name__ == "__main__":
    unittest.main()
