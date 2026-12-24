"""Check that a source edit wins over timestamp-valid Python bytecode."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from .project import Project, close

ROOT = Path(__file__).resolve().parents[1]
ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()
SERVICE = "examples/stock/service.py"
COMPILE = """import py_compile, sys
print(py_compile.compile(sys.argv[1], doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP))
"""


class PythonReload(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.manifest = self.root / "examples/stock/proof.json"
        manifest = json.loads((ROOT / self.manifest.relative_to(self.root)).read_bytes())
        flow, = manifest["flows"]
        for name in [self.manifest.name, *manifest["global"], flow["contract"], "service.py"]:
            path = (self.manifest.parent / name).resolve()
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path.relative_to(self.root), path)
        self.source = self.root / SERVICE
        self.good = self.source.read_bytes()
        self.bad = self.good.replace(b"if units == original", b"if units != original")
        self.assertNotEqual(self.good, self.bad)
        self.mtime = self.source.stat().st_mtime_ns
        self.enterContext(patch.dict(os.environ, PYTHONPATH=""))
        os.environ.pop("PYTHONPYCACHEPREFIX", None)

    def session(self):
        project = Project(ENGINE, self.manifest)

        def finish():
            for host in project.hosts.values():
                close(host)

        self.addCleanup(finish)
        return project

    def edit(self, body):
        self.source.write_bytes(body)
        os.utime(self.source, ns=(self.mtime, self.mtime))
        self.assertEqual((self.source.stat().st_size, self.source.stat().st_mtime_ns),
                         (len(self.good), self.mtime))

    def compile_cache(self, path=SERVICE):
        path = subprocess.check_output(["python3", "-B", "-c", COMPILE, path],
                                       cwd=self.root, text=True, timeout=10).strip()
        cache = self.root / path
        self.addCleanup(self.assert_cache_preserved, cache, cache.read_bytes())

    def assert_cache_preserved(self, path, expected):
        self.assertEqual(path.read_bytes(), expected)

    def test_preview_release_and_replay_see_an_edit_that_preserves_size_and_timestamp(self):
        self.compile_cache()
        project = self.session()
        request = {"op": "recheck", "paths": ["service.py"]}
        before = project.dispatch(request)
        self.assertEqual(before["status"], "preview", before)
        self.edit(self.bad)
        preview = project.dispatch(request)
        release = project.dispatch({"op": "check"})
        cold = self.session().dispatch({"op": "check"})
        for name, result in (("preview", preview), ("release", release), ("cold", cold)):
            with self.subTest(request=name):
                self.assertEqual(result["status"], "fail", result)
                report = result["reports"]["STOCK-01"]
                self.assertEqual((report["executed"], report["failed"]), (4096, 1297))
                self.assertEqual(report["first"]["field"], "retried")
                self.assertNotEqual(report["worker"], before["reports"]["STOCK-01"]["worker"])
        self.assertEqual(release["status"], "fail")
        replay = project.dispatch({"op": "replay", "id": "STOCK-01"})
        self.assertEqual((replay["status"], replay["field"]), ("fail", "retried"))

    def test_a_redirected_cache_cannot_hide_a_repair(self):
        os.environ["PYTHONPYCACHEPREFIX"] = str(self.root / "external cache")
        self.edit(self.bad)
        self.compile_cache()
        self.edit(self.good)
        result = self.session().dispatch({"op": "check"})
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(result["reports"]["STOCK-01"]["checks"], 49152)

    def test_python_ignoring_environment_variables_cannot_load_old_code(self):
        manifest = json.loads(self.manifest.read_bytes())
        manifest["flows"][0]["worker"].insert(1, "-E")
        self.manifest.write_text(json.dumps(manifest))
        self.compile_cache()
        self.edit(self.bad)
        result = self.session().dispatch({"op": "check"})
        self.assertEqual(result["status"], "fail", result)
        self.assertEqual(result["reports"]["STOCK-01"]["failed"], 1297)

    @unittest.skipUnless(os.name == "posix", "needs symbolic links")
    def test_watch_the_real_source_imported_through_a_different_directory(self):
        actual = self.root / "implementation.py"
        self.source.rename(actual)
        self.source.symlink_to(actual)
        self.source = actual
        manifest = json.loads(self.manifest.read_bytes())
        manifest["flows"][0]["watch"] = ["../../implementation.py"]
        self.manifest.write_text(json.dumps(manifest))
        self.compile_cache()
        self.edit(self.bad)
        result = self.session().dispatch({"op": "check"})
        self.assertEqual(result["status"], "fail", result)
        self.assertEqual(result["reports"]["STOCK-01"]["failed"], 1297)


if __name__ == "__main__":
    unittest.main()
