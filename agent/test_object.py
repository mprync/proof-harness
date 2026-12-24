"""Run the same stateful object plan in two languages without application glue."""
from copy import deepcopy
import json
import os
from pathlib import Path
import py_compile
import shutil
import tempfile
import unittest

from .manifest import load
from .project import Project, close

ROOT = Path(__file__).resolve().parents[1]
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()
STOCK = ROOT / "examples/stock"


class ObjectTrial(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("proof.json","stock.rf","service.py"):
            shutil.copyfile(STOCK/name, self.root/name)
        self.source = self.root / "service.py"
        self.path = self.root / "proof.json"
        self.doc = json.loads(self.path.read_bytes())
        self.flow = self.doc["flows"][0]

    def project(self):
        self.path.write_text(json.dumps(self.doc))
        project = Project(BIN, self.path)
        self.addCleanup(lambda: [close(host) for host in project.hosts.values()])
        return project

    def test_no_adapter_or_stock_worker_and_same_timestamp_repair(self):
        project = self.project()
        expected = project.dispatch({"op":"prove"})
        self.assertEqual(expected["status"], "pass", expected)
        report = expected["reports"]["STOCK-01"]
        self.assertEqual(report["inputs"], "b2422163e56b46bdc68ca9e2d90cb1842e9c95d1d0729327fc507b76bd0151ca")
        self.assertEqual(report["observations"], "c2cc5fb6d7311743e3ea3928e4bed574ddd8395dfae4745a7b2a674402e4a43a")
        clean = self.source.read_bytes()
        stamp = self.source.stat().st_mtime_ns
        edit = dict(op="recheck", paths=["service.py"], exhaustive=True)
        self.assertEqual(project.dispatch(edit)["status"], "preview")
        py_compile.compile(str(self.source), doraise=True)
        self.source.write_bytes(clean.replace(b"self.shipped += units", b"self.shipped -= units"))
        os.utime(self.source, ns=(stamp,stamp))
        self.assertEqual(project.dispatch(edit)["status"], "fail")
        self.assertEqual(project.dispatch({"op":"prove"})["status"], "fail")
        self.assertEqual(project.dispatch({"op":"replay","id":"STOCK-01"})["field"], "shipped")
        self.source.write_bytes(clean)
        os.utime(self.source, ns=(stamp,stamp))
        self.assertEqual(project.dispatch({"op":"prove"})["proof_sha256"], expected["proof_sha256"])

    def test_same_object_contract_for_node_and_python(self):
        (self.root/"stock.rf").write_text("flow timer\nin t 0..8\nin n -1..1\n"
                                           "out start=t\nout now=t+n\nout total=t+n\nout final=0\n")
        self.flow["call"] = dict(name="Timer", new=["$0"], take=[
            "now", ["add","$1","A"], {"sum":"values"}, [{"by":"$0","methods":["reset"]*8+[None]}]])
        targets = [
            (["python3","timer.py"], """class Timer:
    def __init__(self, n):
        self.now, self.values = n, {'B': n}
    def add(self, n, name):
        self.values[name] = n
        self.now += n
        return self.now
    def reset(self):
        return 0
"""),
            (["node","timer.mjs"], """export class Timer {
    constructor(n) {this.now = n; this.values = new Map([["B", n]]);}
    add(n, name) {this.values.set(name, n); return this.now += n;}
    reset() {return 0;}
}""")]
        observations = set()
        for worker, body in targets:
            with self.subTest(runtime=worker[0]):
                self.flow["worker"] = worker
                file = self.root/worker[1]
                file.write_text(body)
                result = self.project().dispatch({"op":"prove"})
                self.assertEqual(result["status"], "pass", result)
                observations.add(result["reports"]["STOCK-01"]["observations"])
                for invalid in (["missing"], [{"sum":"now"}], [{"sum":"values"},"now"],
                                [[{"by":"$1","methods":[None,"reset"]}]], ["now",["add","$5"]]):
                    doc = deepcopy(self.flow["call"]["take"])
                    self.flow["call"]["take"] = (invalid+["now"]*4)[:4]
                    reply = self.project().dispatch({"op":"prove"})
                    self.assertIn(reply["status"], ("error","fail"), invalid)
                    self.assertNotIn("proof_sha256", reply)
                    self.flow["call"]["take"] = doc
        self.assertEqual(len(observations), 1)

    def test_literal_text_and_method_selection_stay_data(self):
        label = "a'\n\"☀️).add(3)\\q"
        (self.root / "stock.rf").write_text("flow label\nin a 0..1\nout v=a\n")
        self.source.write_text(f"""
class Reader:
    def __init__(self, label):
        self.right = label == {label!r}
    def read(self, text):
        return int(self.right and text == {label!r})
""")
        self.flow["call"] = dict(name="Reader", new=[label], take=[
            [{"by":"$0","methods":[None,"read"]},label]])
        result = self.project().dispatch({"op":"prove"})
        self.assertEqual(result["status"], "pass", result)
        (self.root / "stock.rf").write_text("flow label\nin a -1..1\nout v=a\n")
        result = self.project().dispatch({"op":"prove"})
        self.assertEqual(result["status"], "fail", result)
        self.assertNotIn("proof_sha256", result)
        self.assertEqual(result["reports"]["STOCK-01"]["first"]["values"]["input"], {"a": -1})

    def test_non_integer_values_cannot_be_hidden_by_a_matching_total(self):
        (self.root / "stock.rf").write_text("flow count\nin a 1..1\nout v=a\n")
        self.flow["call"] = dict(name="Reader", new=["$0"], take=[{"sum":"values"}])
        for worker, source in [
            (["python3","case.py"], "class Reader:\n def __init__(self,n): self.values = [True]"),
            (["node","case.mjs"], "export class Reader {constructor(n){ this.values = [,1]; }}")
        ]:
            with self.subTest(worker=worker):
                self.flow["worker"] = worker
                (self.root/worker[1]).write_text(source)
                result = self.project().dispatch({"op":"prove"})
                self.assertEqual(result["status"], "fail", result)
                self.assertNotIn("proof_sha256", result)
                self.assertIn("integer" if worker[0] == "node" else "64-bit",
                              result["reports"]["STOCK-01"]["first"]["values"]["actual"]["v"])

    def test_bad_steps_refused_before_start(self):
        for change in [dict(new=False), dict(take=[]), dict(take=[[]]), dict(take=[False]),
                       dict(input="args"), dict(new=["$-1"]), dict(new=["$256"]), dict(new=[True]),
                       dict(take=[{"sum":"holds","extra":1}]), dict(take=[["f", {}]]),
                       dict(take=[["f()"]]), dict(take=[[{"by":"$2","methods":[None]}]]),
                       dict(take=[[{"by":"$1","methods":["run",0]}]])]:
            doc = deepcopy(self.doc)
            doc["flows"][0]["call"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                load(json.dumps(doc).encode())


if __name__ == "__main__":
    unittest.main()
