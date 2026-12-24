"""Exercise the standalone price manifest with real Cargo and a prebuilt engine."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from .project import Project, build_inputs, close

ROOT = Path(__file__).resolve().parents[1]
ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()
SOURCE = "main.rs"


class CargoBuild(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        example = Path("examples/price")
        self.manifest = Path(scratch) / example / "proof.json"
        config = json.loads((ROOT / example / self.manifest.name).read_bytes())
        flow, = config["flows"]
        for item in [self.manifest.name, flow["contract"], *config["global"], *flow["dependencies"]]:
            dest = self.manifest.parent / item
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / example / item, dest)
        self.flow = flow
        self.worker = self.manifest.parent / flow.get("cwd", ".") / flow["worker"][0]
        self.source = self.manifest.parent / SOURCE
        self.original = self.source.read_bytes()
        self.assertEqual(self.original.count(b"subtotal + 7"), 1)
        self.mtime = self.source.stat().st_mtime_ns

    def edit(self, value):
        mutated = self.original.replace(b"subtotal + 7", b"subtotal + " + value)
        self.source.write_bytes(mutated)
        os.utime(self.source, ns=(self.mtime, self.mtime))
        self.assertEqual(self.source.stat().st_mtime_ns, self.mtime)
        self.assertEqual(self.source.stat().st_size, len(self.original))

    @unittest.skipUnless(os.name == "posix", "directory symlinks")
    def test_same_time_edit_of_the_file_rust_includes_through_a_symlink(self):
        root = self.manifest.parent
        (root / "real/inner").mkdir(parents=True)
        (root / "alias").symlink_to("real/inner")
        alias = "alias/../fee.rs"
        source = root / "real/fee.rs"
        for file in (source, root / "fee.rs"):
            file.write_text("const FEE: i64 = 7;\n")
        self.assertTrue((root / alias).samefile(source))
        self.source.write_bytes(b'include!("alias/../fee.rs");\n' + self.original.replace(b"+ 7", b"+ FEE"))
        config = json.loads(self.manifest.read_bytes())
        config["flows"][0]["dependencies"].append(alias)
        config["flows"][0]["checkpoint"] = True
        self.manifest.write_text(json.dumps(config))
        project = Project(ENGINE, self.manifest)
        self.addCleanup(lambda: [close(host) for host in project.hosts.values()])
        self.assertEqual(project.dispatch({"op":"prove"})["status"], "pass")
        before = source.stat()
        source.write_text("const FEE: i64 = 8;\n")
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        for request in ({"op":"prove"}, {"op":"prove", "fresh":True}):
            with self.subTest(request=request):
                reply = project.dispatch(request)
                self.assertEqual(reply["status"], "fail", reply)
                self.assertEqual(reply["reports"]["PRICE"]["first"]["actual"], [8])

        # Point at the passing file in the project root, then remove the link.
        # Even though the lexical path still exists, rustc can no longer open it.
        def restart(fresh=False):
            session = Project(ENGINE, self.manifest)
            try:
                return session.dispatch({"op": "prove", "fresh": fresh})
            finally:
                for host in session.hosts.values():
                    close(host)

        (root / "alias").unlink()
        (root / "alias").symlink_to("real")
        self.assertEqual(restart()["status"], "pass")
        (root / "alias").unlink()
        for fresh in (False, True):
            with self.subTest(fresh=fresh), self.assertRaisesRegex(FileNotFoundError, "fee.rs"):
                restart(fresh)

    def test_second_session_building_the_same_worker_preserves_pending_replay(self):
        self.edit(b"8")
        projects = [Project(ENGINE, self.manifest) for _ in range(2)]
        self.addCleanup(lambda: [close(h) for p in projects for h in p.hosts.values()])
        for project in projects:
            self.assertEqual(project.dispatch({"op":"check"})["status"], "fail")
        self.assertEqual(projects[0].dispatch({"op":"replay","id":"PRICE"})["field"], "total")

    def test_locked_build_reuses_only_intact_cargo_products(self):
        project = Project(ENGINE, self.manifest)
        files = project.shared | project.sources[project.build_for["PRICE"]]
        context = self.enterContext(build_inputs([str(project.root / p) for p in files]))
        env = dict(context, CARGO_BUILD_BUILD_DIR=str(self.manifest.parent / "external"),
                   CARGO_TARGET_DIR=str(self.manifest.parent / "shared"), CARGO_TERM_COLOR="never")
        cache = self.worker.parent / ".proof-harness-price"

        def build(*, fresh):
            result = subprocess.run(self.flow["build"], cwd=self.manifest.parent / self.flow.get("cwd", "."),
                                    env=env, capture_output=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b"Finished", result.stderr)
            self.assertEqual(b"Compiling" not in result.stderr, fresh, result.stderr)
            self.assertEqual({p.name for p in self.worker.parent.iterdir()}, {cache.name, self.worker.name})
            self.assertFalse(Path(env["CARGO_BUILD_BUILD_DIR"]).exists())
            self.assertFalse(Path(env["CARGO_TARGET_DIR"]).exists())

        build(fresh=False)
        clean = self.worker.read_bytes()
        build(fresh=True)
        self.worker.write_bytes(b"not a worker")
        build(fresh=True)
        self.assertEqual(self.worker.read_bytes(), clean)
        victim = next(p for p in cache.rglob("*") if p.is_file() and p.stat().st_size == len(clean)
                      and p.read_bytes() == clean)
        self.assertFalse(victim.samefile(self.worker))
        victim.write_bytes(b"broken")
        build(fresh=False)
        self.assertEqual(self.worker.read_bytes(), clean)
        self.edit(b"8")
        build(fresh=False)
        self.assertNotEqual(self.worker.read_bytes(), clean)
        build(fresh=True)
        self.edit(b"7")
        build(fresh=False)
        self.assertEqual(self.worker.read_bytes(), clean)

        # An interrupted build leaves no complete receipt. Never reuse its private directory.
        (cache / "receipt").unlink()
        build(fresh=False)
        self.assertEqual(self.worker.read_bytes(), clean)

    def test_preview_rebuilds_only_when_needed(self):
        project = Project(ENGINE, self.manifest)

        def preview(status="preview", path="price.rf"):
            result = project.dispatch({"op": "recheck", "paths": [path]})
            self.assertEqual(result["status"], status, result)
            self.assertIs(result["final"], False)
            if status == "fail":
                self.assertEqual(result["reports"]["PRICE"]["first"]["field"], "total")

        try:
            preview()
            with patch("agent.project.build_worker") as build:
                preview()
                build.assert_not_called()
            self.edit(b"8")
            preview("fail", SOURCE)
            for change in ("delete", "replace"):
                if os.name == "nt":  # Windows locks a running executable.
                    close(project.hosts.pop("PRICE"))
                if change == "delete":
                    self.worker.unlink()
                else:
                    other = self.worker.with_name("replacement")
                    other.write_bytes(b"not a worker")
                    other.replace(self.worker)
                preview("fail")
        finally:
            for host in project.hosts.values():
                close(host)

    def test_cold_check_rebuilds_and_failed_compile_preserves_last_worker(self):
        def check(diagnostic=None):
            code = ("import sys; from pathlib import Path; from agent.project import serve; "
                    "sys.exit(serve(sys.argv[1], Path(sys.argv[2])))")
            proc = subprocess.run([sys.executable, "-B", "-c", code, ENGINE, self.manifest],
                                  cwd=ROOT, input=b'{"op":"check"}\n', capture_output=True,
                                  check=True, timeout=150)
            reply = json.loads(proc.stdout)
            if diagnostic:
                self.assertIn(diagnostic, proc.stderr, (reply, proc.stderr))
            elif reply["status"] == "error":
                self.fail((reply, proc.stderr))
            return reply

        initial = check()
        self.assertEqual(initial["status"], "pass", initial)
        self.edit(b"8")
        result = check()
        self.assertEqual((result["status"], result["final"]), ("fail", True), result)
        self.assertEqual(result["reports"]["PRICE"]["first"]["field"], "total")
        previous = self.worker.read_bytes()
        self.edit(b"?")
        error = check(b"expected expression")
        self.assertEqual(error["status"], "error", error)
        self.assertIn("build failed", error["reason"])
        self.assertEqual(self.worker.read_bytes(), previous)
        self.edit(b"7")
        lock = self.manifest.parent / "Cargo.lock"
        original_lock = lock.read_bytes()
        manifest = lock.with_name("Cargo.toml")
        manifest.write_text(manifest.read_text().replace('version = "0.1.0"', 'version = "0.1.1"'))
        self.assertEqual(check(b"--locked")["status"], "error")
        self.assertEqual(lock.read_bytes(), original_lock)
        self.assertEqual(self.worker.read_bytes(), previous)
        manifest.write_text(manifest.read_text().replace('version = "0.1.1"', 'version = "0.1.0"'))
        self.assertEqual(check()["status"], "pass")


if __name__ == "__main__":
    unittest.main()
