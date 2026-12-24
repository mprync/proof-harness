"""Layout metadata, cache invalidation and pin coverage on a resident engine."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", HERE.parents[1] / "target/release/proof-harness")).resolve()
sys.path.insert(0, str(HERE.parents[1]))
from agent.project import Project, ask, close

RULE = b"flow sample\nin a 0..2\nin b 0..2\nlet x=a+b\nout sum=x\nout diff=a-b\ncross 0 0\n"


class Layout(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        self.source = folder / "sample.rf"
        self.source.write_bytes(RULE)
        self.flow = dict(id="test", contract="sample.rf", dependencies=[], watch=[], count=9,
                         seed=42, worker=[sys.executable, str(HERE / "echo.py")])
        manifest = folder / "project.json"
        manifest.write_text(json.dumps({"version": 1, "global": [], "flows": [self.flow]}))
        self.project = Project(BIN, manifest)
        self.expected = dict(contract=hashlib.sha256(RULE).hexdigest(), name="sample",
                             inputs=2, outputs=["sum", "diff"], pins=9, sampled=[])

    def test_layout_reloads_without_returning_the_pin_list(self):
        host = self.project.host(self.project.flows["test"])
        self.addCleanup(close, host)
        self.assertEqual(ask(host, op="layout"), self.expected)
        self.assertEqual(len(ask(host, op="inspect")["schema"]["pinned"]), 9)
        with patch("agent.project.ask", wraps=ask) as send:
            self.project.run("test", False)
            self.project.run("test", False)
            self.source.write_bytes(RULE + b"case 1 1\n")
            with self.assertRaisesRegex(ValueError, "cover all pins"):
                self.project.run("test", True)
            self.assertEqual([c.kwargs["op"] for c in send.call_args_list],
                             ["layout", "run", "run", "layout"])

    def test_bad_metadata_never_reaches_run(self):
        for bad in (dict(contract="0" * 64), dict(extra=1), dict(name="a-b"), dict(inputs=True),
                    dict(inputs=257), dict(outputs=[]), dict(outputs=["a", "a"]),
                    dict(outputs=[{}]), dict(pins=False), dict(pins=-1)):
            with self.subTest(bad=bad), patch.object(self.project, "host"), \
                    patch("agent.project.ask", return_value=dict(self.expected, **bad)) as send:
                with self.assertRaises(ValueError):
                    self.project.run("test", True)
                self.assertEqual(send.call_count, 1)


if __name__ == "__main__":
    unittest.main()
