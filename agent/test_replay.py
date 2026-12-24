"""Exercise the resident CLI and the actual replay and shrink commands."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RULE = """flow sample
in a 0..20
in b -5..5
out sum = a+b
out diff = a-b
case 1 2
case 20 -5
"""


class Replay(unittest.TestCase):
    def test_replay_and_minimise_only_fresh_failures(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "sample.rf").write_text(RULE)
        source = root / "source"
        source.touch()
        mode = root / "mode"
        mode.write_text("wrong")
        # A hidden change to the observations must still fail exact replay.
        worker = (ROOT / "engine/test/echo.py").read_text()
        (root / "worker.py").write_text(
            'from pathlib import Path\nimport sys\nsys.argv.append(Path("mode").read_text())\n'
            + worker + '\nif Path("mutate").exists(): Path("source").write_text("changed during replay")\n')
        build = 'from pathlib import Path\nwith Path("log").open("a") as f: f.write("x")'
        flow = dict(id="A", contract="sample.rf", worker=[sys.executable, "worker.py"],
                    build=[sys.executable, "-c", build], dependencies=["source"],
                    watch=["worker.py"], count=2, seed=42)
        manifest = root / "project.json"
        manifest.write_text(json.dumps({"version": 1, "global": [], "flows": [flow]}))

        with subprocess.Popen([ROOT / "ph", "project", manifest], cwd=root.parent,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            def ask(op="replay", **args):
                print(json.dumps(dict(op=op, **args)), file=proc.stdin, flush=True)
                return json.loads(proc.stdout.readline())

            self.assertEqual(ask(id="A")["status"], "error")
            self.assertEqual(ask("check", summary=True)["status"], "fail")
            # Another agent can launch the same source checkout between proof and replay.
            subprocess.run([ROOT / "ph", "inspect", root / "sample.rf"],
                           stdout=subprocess.PIPE, check=True, timeout=30)
            for bad in (dict(id="B"), dict(id=[]), dict(id="A", record="sample.rf"),
                        dict(id="A", worker=["echo"]), dict(id="A", summary=True),
                        *(dict(id="A", budget=b) for b in (True, 0, 4097, 1.0, "1", None))):
                self.assertEqual(ask(**bad)["status"], "error", bad)
            exact = ask(id="A")
            self.assertEqual(exact["status"], "fail", exact)
            self.assertEqual((exact["status"], exact["id"], exact["final"]), ("fail", "A", False))
            self.assertEqual((exact["field"], exact["input"]), ("sum", [20, -5]))
            self.assertEqual((exact["expected"], exact["actual"]), ([15, 25], [16, 25]))
            small = ask(id="A", budget=64)
            self.assertEqual((small["initial"], small["shrunk"]), ([20, -5], [7, 0]))
            self.assertEqual((small["expected"], small["actual"]), ([7, 7], [8, 7]))
            self.assertEqual((root / "log").read_text(), "x")

            mode.write_text("clean")
            self.assertEqual(ask(id="A")["status"], "error")
            mode.write_text("wrong")
            source.write_text("edited")
            self.assertEqual(ask(id="A", budget=1)["status"], "error")
            self.assertEqual((root / "log").read_text(), "x")
            self.assertEqual(ask("check")["status"], "fail")
            (root / "mutate").touch()
            self.assertEqual(ask(id="A")["status"], "error")
            (root / "mutate").unlink()
            self.assertEqual(ask("check")["status"], "fail")
            mode.write_text("crash")
            self.assertEqual(ask("check")["status"], "error")
            mode.write_text("wrong")
            self.assertEqual(ask(id="A")["status"], "error")
            self.assertEqual(ask("check")["status"], "fail")
            self.assertEqual(ask("recheck", paths=["sample.rf"])["status"], "fail")
            self.assertEqual(ask(id="A")["status"], "error")
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=30), 0)


if __name__ == "__main__":
    unittest.main()
