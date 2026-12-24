"""Prove a standalone HTTP application through its normal public interface."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from .project import Project, close

ROOT = Path(__file__).resolve().parents[1]
ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()


class HttpProof(unittest.TestCase):
    def test_route_parameters_are_complete_quoted_segments(self):
        from .observe import route
        self.assertEqual(route("/fees/$1/$0?q=$0", [-40, 0]), "/fees/0/-40?q=-40")
        self.assertEqual(route("/fees/a$0/$0.json", [3]), "/fees/a$0/$0.json")
        self.assertEqual(route("/fees/$0", ["a/b ?ç"]), "/fees/a%2Fb%20%3F%C3%A7")
        for path, row in (("//other/$0", [1]), ("/fees/$2", [1]), ("/$0", [None]), ("/$0", [True])):
            with self.subTest(path=path, row=row), self.assertRaises(ValueError):
                route(path, row)

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "standalone service"
        shutil.copytree(ROOT / "examples/payments", root)
        self.root = root
        self.manifest = root / "proof.json"
        self.server = root / "server.mjs"
        self.steps = root / "edit.json"
        self.project = Project(ENGINE, self.manifest)
        self.addCleanup(self.finish)

    def finish(self):
        for host in self.project.hosts.values():
            close(host)

    def prove(self):
        return self.project.dispatch({"op": "prove"})

    def test_stale_write_with_identical_http_statuses_cannot_pass(self):
        clean = self.prove()
        self.assertEqual(clean["status"], "pass", clean)
        self.assertEqual((clean["rows"], clean["checks"]), (27, 351))
        source = self.server.read_text()
        marker = "reply.writeHead(changes ? 200 : 412).end()"
        self.assertEqual(source.count(marker), 1)
        stale = "if (!changes) db.prepare('UPDATE payments SET amount=?, version=version+1 WHERE id=?').run(amount, id)"
        self.server.write_text(source.replace(marker, stale + "\n    " + marker))
        broken = self.prove()
        self.assertEqual(broken["status"], "fail", broken)
        report = broken["reports"]["PAY-REPLACE"]
        first = report["first"]
        self.assertEqual((report["failed"], first["field"]), (27, "final_version"))
        self.assertEqual(first["actual"][:9], first["expected"][:9])
        self.assertEqual((first["actual"][4], first["actual"][7], first["actual"][9]), (200, 412, 3))
        replay = self.project.dispatch({"op": "replay", "id": "PAY-REPLACE"})
        self.assertEqual(replay["field"], "final_version")
        self.server.write_text(source)
        self.assertEqual(self.prove()["proof_sha256"], clean["proof_sha256"])
        self.assertFalse(list(self.root.rglob("*.db*")))

    def test_independent_rows_and_wrong_reads(self):
        source = self.server.read_text()
        for old, new, field in [
            ("get(id)", "get(2)", "opened_a"),
            ("reply.writeHead(changes ?", "db.exec('UPDATE payments SET amount=0 WHERE id=2'); reply.writeHead(changes ?", "other_amount"),
        ]:
            with self.subTest(field=field):
                self.assertEqual(source.count(old), 1)
                self.server.write_text(source.replace(old, new))
                result = self.prove()
                self.assertEqual(result["status"], "fail", result)
                self.assertEqual(result["reports"]["PAY-REPLACE"]["first"]["field"], field)

    def test_fresh_application_per_case_is_the_default(self):
        code = self.server.read_text()
        self.server.write_text("let requests = 0\n" + code.replace("amount: row.amount",
                               "amount: row.amount + Number(++requests > 2)"))
        shared = self.prove()
        self.assertEqual(shared["reports"]["PAY-REPLACE"]["failed"], 26, shared)
        doc = json.loads(self.steps.read_bytes())
        del doc["reuse"]
        self.steps.write_text(json.dumps(doc))
        fresh = self.prove()
        self.assertEqual((fresh["status"], fresh["rows"]), ("pass", 27), fresh)
        # A fresh application repeats no row, so several copies have no repeats to share.
        manifest = json.loads(self.manifest.read_bytes())
        manifest["flows"][0]["jobs"] = 3
        self.manifest.write_text(json.dumps(manifest))
        self.finish()
        self.project = Project(ENGINE, self.manifest)
        shared = self.prove()
        self.assertEqual((shared["status"], shared["rows"]), ("pass", 27), shared)

    def test_shutdown_write_invalidates_result(self):
        code = self.server.read_text().replace("() => db.close()",
                "() => { db.exec('UPDATE payments SET version=9'); db.close() }")
        self.server.write_text(code)
        result = self.prove()
        self.assertEqual(result["status"], "error", result)
        self.assertNotIn("proof_sha256", result)

    def test_server_can_log_after_announcing_its_port(self):
        self.server.write_text(self.server.read_text().replace("const path =",
            "await new Promise(resolve => process.stdout.write(Buffer.alloc(32768), resolve))\n  const path ="))
        result = self.prove()
        self.assertEqual(result["status"], "pass", result)

    def test_only_the_named_startup_line_can_supply_a_loopback_port(self):
        code = self.server.read_text()
        code = code.replace("console.log('http://", "console.log('Starting app\\n  Now listening on: http://")
        self.server.write_text(code)
        doc = json.loads(self.steps.read_bytes())
        self.steps.write_text(json.dumps(dict(doc, listen="Now listening on:")))
        result = self.prove()
        self.assertEqual(result["status"], "pass", result)
        for bad in ("https://127.0.0.1:", "http://0.0.0.0:", "http://127.0.0.1:1234/path/"):
            with self.subTest(bad=bad):
                self.server.write_text(code.replace("http://127.0.0.1:", bad))
                self.assertEqual(self.prove()["status"], "error")

    def test_isolated_python_server_uses_current_sources(self):
        (self.root / "app.py").write_text("""import os, sys, signal
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from http.server import BaseHTTPRequestHandler, HTTPServer
from value import n
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(f'[{n}]'.encode())
app = HTTPServer(('127.0.0.1', 0), Handler)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
print('http://127.0.0.1:' + str(app.server_port), flush=True)
app.serve_forever()
""")
        (self.root / "edit.rf").write_text("flow read\nin a 1..1\nout n = a\n")
        self.steps.write_text('{"steps":[{"http":"GET /","take":["/0"]}]}')
        value = self.root / "value.py"
        value.write_text("n = 1")
        when = value.stat().st_mtime_ns
        subprocess.run([sys.executable, "-I", "-c",
                        "import py_compile; py_compile.compile('value.py', doraise=True, "
                        "invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)"],
                       cwd=self.root, check=True)
        value.write_text("n = 2")
        os.utime(value, ns=(when, when))
        spec = json.loads(self.manifest.read_bytes())
        for flag in ("-I", "-E"):
            with self.subTest(flag=flag):
                spec["flows"][0].update(worker=[sys.executable, flag, "app.py"], watch=["app.py", "value.py"])
                self.manifest.write_text(json.dumps(spec))
                project = Project(ENGINE, self.manifest)
                try:
                    result = project.dispatch({"op": "prove"})
                    self.assertEqual(result["status"], "fail", result)
                    self.assertEqual(result["reports"]["PAY-REPLACE"]["first"]["actual"], [2])
                finally:
                    for host in project.hosts.values():
                        close(host)

    def test_truncated_json_body_cannot_supply_evidence(self):
        code = self.server.read_text()
        self.server.write_text(code.replace("reply.writeHead(200, {", """
            return reply.socket.end('HTTP/1.1 200 OK\\r\\nETag: "1"\\r\\nContent-Length: 100\\r\\nConnection: close\\r\\n\\r\\n'
                + JSON.stringify({amount: row.amount}))
            reply.writeHead(200, {"""))
        result = self.prove()
        self.assertEqual(result["status"], "error", result)
        self.assertNotIn("proof_sha256", result)

    def test_a_reference_requires_exactly_one_header(self):
        code = self.server.read_text()
        self.server.write_text(code.replace("ETag: JSON.stringify(String(row.version))",
                                          """ETag: ['"1"', '"9"']"""))
        # A reference still has to be unambiguous when the value is not an observation.
        doc = json.loads(self.steps.read_bytes())
        for step in doc["steps"][:2]:
            step["take"][step["take"].index("@ETag")] = "/version"
        self.steps.write_text(json.dumps(doc))
        self.server.write_text(self.server.read_text().replace("{ amount: row.amount }",
                                                            "{ amount: row.amount, version: 1 }"))
        result = self.prove()
        self.assertEqual(result["status"], "error", result)
        self.assertNotIn("proof_sha256", result)

    def test_no_result_from_malformed_or_ambiguous_observations(self):
        doc = json.loads(self.steps.read_bytes())
        for step in ({"read":"SELECT amount FROM payments"},
                     {"read":"DELETE FROM payments RETURNING amount"},
                     {"read":"SELECT NULL"}, {"http":"GET /payments/1", "take":["/absent"]},
                     {"http":"GET /payments/1", "take":[""]},
                     {"http":"GET /payments/1", "take":["/amount"], "unknown": 1}):
            with self.subTest(step=step):
                doc["steps"][-1] = step
                self.steps.write_text(json.dumps(doc))
                result = self.prove()
                self.assertEqual(result["status"], "error", result)
                self.assertNotIn("proof_sha256", result)
                self.assertNotIn("oversized", result["reports"]["PAY-REPLACE"]["reason"], "the reason is the scenario's own")
        self.server.write_text("console.log('https://example.invalid/')")
        self.assertEqual(self.prove()["status"], "error")


if __name__ == "__main__":
    unittest.main()
