"""Ordinary module exports require no project-specific worker or SDK."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from .manifest import load
from .project import Project, close

ROOT = Path(__file__).resolve().parents[1]
ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()


class Units(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "unit project"
        self.root.mkdir()
        (self.root / "rule.rf").write_text("flow units\nin x -32..31\nin y 1..12\nout value = 2*x + y\n")
        self.project_file = self.root / "rules.json"

    def session(self, **fields):
        flow = dict(id="fee", contract="rule.rf", seed=42, count=32, dependencies=[], watch=[],
                    call={"name": "price"}, **fields)
        self.project_file.write_text(json.dumps({"version": 1, "global": [], "flows": [flow]}))
        project = Project(ENGINE, self.project_file)
        self.addCleanup(lambda: [close(host) for host in project.hosts.values()])
        return project

    def prove(self, *args, code=0):
        cli = os.environ.get("PROOF_HARNESS_CLI", ROOT / "ph")
        result = subprocess.run([cli, "prove", "rule.rf", *args], cwd=self.root,
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        reply = json.loads(result.stdout)
        self.assertFalse(self.project_file.exists())
        self.assertFalse((self.root / ".proof-harness").exists())
        if code == 0:
            self.assertEqual((reply["scope"], reply["full"], reply["final"], reply["coverage"],
                              reply["rows"], reply["checks"]), ("rule", False, True, "exhaustive", 768, 768))
            self.assertEqual(len(reply["proof_sha256"]), 64)
        else:
            self.assertNotIn("proof_sha256", reply)
        return reply

    def test_single_rule_needs_only_an_export_or_a_command(self):
        (self.root / "unit.py").write_text("def price(x, y): return 2*x + y")
        (self.root / "unit.ts").write_text("export const price = (x: number, y: number) => 2*x + y")
        self.prove("--call", f"{self.root}/unit.py:price")
        self.prove("--call", "unit.ts:price")
        body = ("import json, sys\nassert sys.argv[1:] == ['--fresh']\n"
                "for line in sys.stdin:\n x,y = json.loads(line); print(json.dumps([2*x+y]),flush=True)")
        self.prove("--jsonl", sys.executable, "-u", "-c", body, "--fresh")
        self.prove("--json-batch", sys.executable, "-u", "-c",
                   "import json,sys\nfor s in sys.stdin: print(json.dumps([[2*x+y] for x,y in json.loads(s)]))")
        (self.root / "unit.py").write_text("def price(x, y): return 2*x - y")
        self.assertEqual(self.prove("--call", "unit.py:price", code=1)["status"], "fail")

    def test_dev_hook_uses_the_configured_service_and_closes_before_a_pass(self):
        (self.root / "app.mjs").write_text("""
import { appendFileSync } from "node:fs";
export function init(harness) {
    const app = {
        factor: 2,
        register(plugin) { plugin(this, {}, () => appendFileSync("calls", "ready ")); },
        async price(x, y) { return this.factor*x + y; },
        async close() { appendFileSync("calls", "closed"); }
    };
    if (harness) app.register(harness);
    return app;
}
""")
        (self.root / "app.py").write_text("""
class Service:
    def __init__(self, factor): self.factor = factor
    async def price(self, x, y): return self.factor*x + y
    def close(self):
        with open('calls', 'a') as out: out.write(' closed')

def init(harness=None):
    service = Service(2)
    if harness: harness(service)
    return service
""")
        self.prove("--call", "app.mjs:init:price")
        self.prove("--call", "app.py:init:price")
        self.assertEqual((self.root / "calls").read_text(), "ready closed closed")

    @unittest.skipUnless(os.name == "posix", "directory symlinks")
    def test_direct_call_and_project_watch_the_module_after_a_link_and_parent(self):
        (self.root/"real/child").mkdir(parents=True)
        (self.root/"alias").symlink_to("real/child")
        (self.root/"fees.py").write_text("def price(x, y): return 2*x+y")
        (self.root/"real/fees.py").write_text("def price(x, y): return 2*x-y")
        module = "alias/../fees.py"
        self.prove("--call", module+":price", code=1)
        project = self.session(worker=[sys.executable, module])
        self.assertEqual(project.dispatch({"op":"prove"})["status"], "fail")
        self.assertIn("real/fees.py", project.flows["fee"]["watch"])

    @unittest.skipUnless(os.name == "posix", "directory symlinks")
    def test_invalid_directory_cannot_fall_back_to_a_matching_module(self):
        (self.root / "fees.py").write_text("def price(x, y): return 2*x+y")
        (self.root / "loop").symlink_to("loop")
        (self.root / "dangling").symlink_to("missing")
        for name in ("loop", "dangling", "fees.py"):
            with self.subTest(name=name):
                self.prove("--call", f"{name}/../fees.py:price", code=2)

    def test_hook_requires_one_registration_and_an_explicit_public_method(self):
        for body in ("pass", "h(object())", "h(api); h(api)", "h(api); return api"):
            (self.root / "app.py").write_text(
                "class Service:\n def price(self,x,y): return 2*x+y\n"
                " def close(self): raise ValueError('close failed')\napi=Service()\n"
                f"def init(h): {body}\n")
            self.prove("--call", "app.py:init:price", code=2)
        for target in ("app.py", "app.py:init:", "app.py:init:__init__", "app.py:init:a.b",
                       "app.py:init:price:extra", "app.py:init:price --other"):
            self.prove("--call", target, code=2)
        self.prove("--call", "app.py:init:price", "extra", code=2)

    def test_no_bindings_same_contract_hot_reload_and_replay(self):
        cases = [([sys.executable, "fees.py"], "def price(x, y): return 2*x + y"),
                 (["node", "fees.mjs"], "export function price(x, y) { return 2*x + y }")]
        hashes = set()
        for command, body in cases:
            module = self.root / command[-1]
            module.write_text(body)
            project = self.session(worker=command)
            self.assertEqual(project.dispatch(dict(op="discover", path=module.name))["flows"][0]["id"], "fee")
            clean = project.dispatch(dict(op="prove"))
            self.assertEqual((clean["status"], clean["checks"]), ("pass", 768), clean)
            hashes.add(clean["reports"]["fee"]["observations"])
            edit = dict(op="recheck", paths=[module.name])
            self.assertEqual(project.dispatch(edit)["status"], "preview")
            mtime = module.stat().st_mtime_ns
            module.write_text(body.replace("2*x", "3*x"))
            os.utime(module, ns=(mtime, mtime))
            self.assertEqual(project.dispatch(edit)["status"], "fail")
            failed = project.dispatch(dict(op="prove"))
            self.assertEqual(failed["reports"]["fee"]["failed"], 756)
            self.assertEqual(project.dispatch(dict(op="replay", id="fee"))["field"], "value")
            module.write_text(body)
            self.assertEqual(project.dispatch(dict(op="prove"))["proof_sha256"], clean["proof_sha256"])
        self.assertEqual(len(hashes), 1)

    def test_an_app_cannot_import_proof_harnesss_own_modules(self):
        (self.root / "unit.py").write_text(
            "import sys\ntry:\n    import observe\nexcept ImportError:\n    observe = None\n"
            "def price(x, y): return 2*x + y + (observe is not None) + ('call' in sys.modules or 'caller' in sys.modules)")
        self.prove("--call", "unit.py:price")
        (self.root / "caller.py").write_text("extra = 0")
        (self.root / "unit.py").write_text("from caller import extra\ndef price(x, y): return 2*x + y + extra")
        self.prove("--call", "unit.py:price")

    def test_row_input_multiple_results_and_grouped_calls(self):
        (self.root / "f.py").write_text("def price(pair): return pair[0]+pair[1], pair[0]-pair[1]")
        (self.root / "rule.rf").write_text("flow units\nin x 0..5\nin y 0..6\nout a=x+y\nout b=x-y\n")
        self.session(worker=[sys.executable, "f.py"], group="g")
        doc = json.loads(self.project_file.read_bytes())
        first = doc["flows"][0]
        first["call"]["input"] = "row"
        doc["flows"].append(dict(first, id="second"))
        self.project_file.write_text(json.dumps(doc))
        project = Project(ENGINE, self.project_file)
        result = project.dispatch(dict(op="prove"))
        self.assertEqual((result["status"], result["rows"], result["checks"]), ("pass", 84, 168), result)
        self.assertEqual(len({r["pid"] for r in result["reports"].values()}), 1)

    def test_wrong_shapes_or_missing_exports_never_pass(self):
        for name, command, code, status in [
            ("f.py", sys.executable, "def price(x, y): return True", "fail"),
            ("f.py", sys.executable, "def price(x, y): return (1, 2)", "fail"),
            ("f.mjs", "node", "export const price = () => 2**53", "fail"),
            ("f.mjs", "node", "export const cost = () => 0", "error")
        ]:
            with self.subTest(code=code):
                (self.root/name).write_text(code)
                result = self.session(worker=[command, name]).dispatch(dict(op="prove"))
                self.assertEqual(result["status"], status, result)
                self.assertNotIn("proof_sha256", result)

    def test_invalid_call_selectors(self):
        base = dict(id="fee", count=1, seed=1, worker=["node", "a.js"], contract="r", dependencies=[],
                    watch=[], call={"name":"price"})
        for fields in [dict(worker=["node"]), dict(worker=["node", "missing"]), dict(call=None),
                       dict(worker=["python3", "legacy.py", "fees.py"]),
                       dict(worker=["python3", "-m", "legacy", "fees.py"]),
                       dict(worker=["python3", "-c", "legacy()", "fees.py"]),
                       dict(worker=["node", "-e", "0", "fees.mjs"]),
                       dict(worker=["node", "legacy.js", "fees.js"]),
                       dict(worker=["python3", "fees.ts"]),
                       dict(worker=["other", "fees.py"]),
                       dict(call={"name": "a.b"}), dict(call={"name":"f", "input":"inputs"}),
                       dict(call={"name":"f", "extra":True}), dict(protocol="binary"), dict(scenario="r")]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                load(json.dumps({"version":1, "global":[], "flows":[{**base, **fields}]}).encode())


if __name__ == "__main__":
    unittest.main()
