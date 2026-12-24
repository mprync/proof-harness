"""Exercise the distributed launcher with a stand-in engine and no Cargo."""
import hashlib
import json
import os
from pathlib import Path
from runpy import run_path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from . import bundle

ENGINE = """#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path
if sys.argv[1] != "serve":
    print(json.dumps([os.getcwd(), *sys.argv[1:]]))
    sys.exit()
digest = hashlib.sha256(Path(sys.argv[2]).read_bytes()).hexdigest()
for line in sys.stdin:
    msg = json.loads(line)
    if msg["op"] == "layout":
        reply = dict(contract=digest, name="tiny", inputs=1, outputs=["x"], pins=0, sampled=[])
    else:
        request = dict(count=1, seed=42, offset=0, batch=512, input=None)
        reply = dict(contract=digest, flow="tiny", request=request, status="pass", final=msg["final"],
                     pid=os.getpid(), executed=1, checks=1, failed=0, first=None, worker=digest,
                     observations=digest, inputs=digest)
    print(json.dumps(reply), flush=True)
"""


ENGINES = {path.stem for path in Path(__file__).parent.glob("db_*.py")}
PRODUCTS = {f"agent/products/{path.name}" for path in Path(__file__).parent.glob("products/*.json")}
ROOT = Path(__file__).resolve().parents[1]
# What reaches other plugins, runs their checks and holds those that come with Proof Harness.
PLUGGED = {"agent/plugins.py", "agent/plugged.py", "agent/step_plugin.py", "proof.lock",
           *(f"agent/plugin/{name}.py" for name in ("__init__", "command", "checks", "fetch")),
           *(f"benchmark/{name}.py" for name in ("__init__", "cases", "needs", "keeper")),
           *(path.relative_to(ROOT).as_posix() for path in (ROOT / "agent/adopt").rglob("*") if path.is_file() and "__pycache__" not in path.parts),
           *(path.relative_to(ROOT).as_posix() for path in (ROOT / "plugins").rglob("*")
             if path.is_file() and "__pycache__" not in path.parts and path.name != ".DS_Store")}
CACHED = {f"{folder}/__pycache__/{name}.{sys.implementation.cache_tag}.pyc" for folder, names in {"agent": (
    "__init__", "manifest", "project", "checkpoint", "tracking", "trees", "mcp_server", "http_steps", "client", "call", "observe", "outside",
    "services", "watch", "clock", "folders", "databases", "engines", "load", *ENGINES, "together", "callers", "inside", "caller", "kept", "branches", "inputs",
    "challenge", "mutate", "hooks", "hook_sources", "schedules", "awaits", "steps",
    "plugins", "plugged", "step_plugin"),
    "agent/plugin": ("__init__", "command", "checks", "fetch"),
    "agent/adopt": [path.stem for path in (ROOT / "agent/adopt").glob("*.py")],
    "agent/adopt/watch": [path.stem for path in (ROOT / "agent/adopt/watch").glob("*.py")],
    "agent/browser": ("__init__", "pages", "case", "chrome", "firefox", "transport", "gallery", "picture", "audit")}.items() for name in names}


class Bundle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        tools = self.root / "path"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        self.env = {"PATH": str(tools)}
        engine = self.root / "fixture"
        engine.write_text(ENGINE)
        engine.chmod(0o700)
        (self.root / "clock").write_bytes(b"library")
        launcher = run_path(str(Path(__file__).resolve().parents[1] / "ph"))
        self.build = Mock(return_value=str(engine))
        self.enterContext(patch.object(bundle, "run_path", return_value={**launcher, "build": self.build}))
        self.dest = self.root / "portable tools"

    def invoke(self, *args, body="", code=0):
        proc = subprocess.run([self.dest / "ph", *args], cwd=self.root, env=self.env,
                              text=True, input=body, capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        return json.loads(proc.stdout)

    def test_moved_bundle_runs_direct_check_and_project_without_cargo(self):
        bundle.create(self.dest)
        self.build.assert_called_once_with()
        self.dest = self.dest.rename(self.root / "moved")
        (self.root / "fixture").unlink()
        flow = dict(id="one", contract="tiny.rf", dependencies=[], watch=[],
                    worker=["python3"], count=1, seed=42)
        (self.root / "tiny.rf").write_text("flow tiny\nin a 0..1\nout x = a\n")
        (self.root / "m.json").write_text(json.dumps({"version": 1, "global": [], "flows": [flow]}))
        self.assertEqual(self.invoke("inspect", "tiny.rf"), [str(self.root), "inspect", "tiny.rf"])
        self.assertEqual(self.invoke("check", "m.json")["status"], "pass")
        reply = self.invoke("project", "m.json", body='{"op":"recheck","paths":["tiny.rf"]}\n')
        self.assertEqual(reply["status"], "preview")
        names = {"ph", "engine/proof-harness", "agent/__init__.py", "agent/manifest.py",
                 "agent/project.py", "agent/checkpoint.py", "agent/tracking.py", "agent/trees.py", "agent/mcp_server.py", "agent/http_steps.py", "agent/client.py",
                 "agent/observe.py", "agent/outside.py", "agent/services.py", "agent/watch.py", "agent/clock.py", "engine/clock", "agent/folders.py",
                 "agent/databases.py", "agent/load.py", "agent/engines.py", *(f"agent/{name}.py" for name in ENGINES), *PRODUCTS, "agent/together.py", "agent/callers.py", "agent/inside.py", "agent/steps.py",
                 *(f"agent/browser/{name}" for name in ("__init__.py", "pages.py", "case.py", "chrome.py", "firefox.py",
                                                        "transport.py", "gallery.py", "picture.py", "audit.py", "audit.js", "tools.js", "watch.js")),
                 "agent/call.cjs", "agent/call.py", "agent/caller.py", "agent/kept.py", "agent/kept.cjs", "agent/kept.rb",
                 "agent/branches.py", "agent/branches.cjs", "agent/branches.rb", "agent/inputs.py",
                 "agent/schedules.py", "agent/awaits.py", "agent/schedules.rb", "agent/schedules.cjs", "agent/call.rb", "agent/challenge.py",
                 "agent/mutate.py", "agent/hooks.py", "agent/hook.cs.in", "agent/hook.go.in", "agent/threads.c.in", "agent/threads.go.in", "agent/threads.swift.in", "agent/threads.java.in", "agent/threads.rs.in", "agent/threads.cs.in", "agent/points.cs.in", "agent/points.go.in", "agent/points-9.java.in", "agent/points-24.java.in",
                 "agent/hook.rs.in", "agent/hook.java.in", "agent/hook_sources.py",
                 "agent/hook.c.in", "agent/hook.cpp.in", "agent/hook.swift.in", *PLUGGED} | CACHED
        files = {name: hashlib.sha256((self.dest / name).read_bytes()).hexdigest() for name in names}
        self.assertEqual(json.loads((self.dest / "bundle.json").read_text()), {"files": files})
        self.assertEqual({str(p.relative_to(self.dest)) for p in self.dest.rglob("*")},
                         names | {"bundle.json"} | {parent.as_posix() for name in names for parent in Path(name).parents if parent.name})

    def test_bytecode_is_used_verified_and_names_no_build_folder(self):
        bundle.create(self.dest)
        driver = [sys.executable, "-v", "agent/call.py", "missing.py", "f", "args"]
        shown = subprocess.run(driver, cwd=self.dest, env=self.env, text=True, capture_output=True, timeout=10).stderr
        self.assertRegex(shown, r"matches .*caller\.py")
        self.assertRegex(shown, r"code object from .*caller\.cpython")
        for name in CACHED:
            self.assertNotIn(str(self.root).encode(), (self.dest / name).read_bytes(), name)
        cached = self.dest / min(CACHED)
        original = cached.read_bytes()
        cached.write_bytes(original + b"x")
        self.assertIn("bundle", self.invoke("check", "missing", code=2)["reason"])
        cached.unlink()
        self.assertIn("bundle", self.invoke("check", "missing", code=2)["reason"])
        cached.write_bytes(original)
        self.assertIn("missing", self.invoke("check", "missing", code=2)["reason"])
        extra = cached.with_name("json.pyc")
        extra.touch()
        self.assertIn("bundle", self.invoke("check", "missing", code=2)["reason"])

    def test_a_python_without_stored_bytecode_leaves_the_bundle_unchanged(self):
        bundle.create(self.dest)
        for name in CACHED:
            (self.dest / name).unlink()
        for folder in {(self.dest / name).parent for name in CACHED}:
            folder.rmdir()
        subprocess.run([sys.executable, "agent/call.py", "missing.py", "f", "args"], cwd=self.dest, env=self.env,
                       capture_output=True, timeout=10)
        self.assertFalse((self.dest / "agent/__pycache__").exists())

    def test_a_changed_module_never_runs(self):
        bundle.create(self.dest)
        for name in ("project", "manifest", "challenge"):
            module = self.dest / f"agent/{name}.py"
            original = module.read_bytes()
            module.write_text(f"open({str(self.root / 'ran')!r}, 'w')")
            for args in (("check", "m"), ("prove", "m"), ("challenge", "m"), ("project", "m"), ("inspect", "tiny.rf")):
                self.invoke(*args, code=2)
                self.assertFalse((self.root / "ran").exists(), (name, args))
            module.write_bytes(original)

    def test_redirected_bytecode_cannot_replace_a_verified_module(self):
        bundle.create(self.dest)
        project = self.dest / "agent/project.py"
        source, mtime = project.read_bytes(), project.stat().st_mtime_ns
        self.env["PYTHONPYCACHEPREFIX"] = str(self.root / "cache")
        project.write_bytes(b'raise RuntimeError("stale launcher")'.ljust(len(source)))
        os.utime(project, ns=(mtime, mtime))
        subprocess.run([sys.executable, "-B", "-m", "py_compile", project],
                       check=True, env=self.env, timeout=10)
        project.write_bytes(source)
        os.utime(project, ns=(mtime, mtime))
        result = self.invoke("check", "missing.json", code=2)
        self.assertIn("missing.json", result["reason"])

    def test_corrupt_incomplete_and_stale_copies_fail_closed(self):
        bundle.create(self.dest)
        index = self.dest / "bundle.json"
        for name in ("bundle.json", "engine/proof-harness", "agent/project.py", "agent/mcp_server.py",
                     "agent/observe.py", "agent/outside.py", "agent/services.py", "agent/watch.py", "agent/clock.py", "engine/clock", "agent/folders.py",
                     "agent/http_steps.py", "agent/client.py", "agent/checkpoint.py", "agent/tracking.py", "agent/trees.py",
                     "agent/databases.py", "agent/load.py", "agent/engines.py", *(f"agent/{name}.py" for name in ENGINES), *PRODUCTS, "agent/together.py", "agent/callers.py",
                     "agent/call.py", "agent/caller.py", "agent/kept.py", "agent/kept.cjs", "agent/kept.rb",
                 "agent/branches.py", "agent/branches.cjs", "agent/branches.rb", "agent/inputs.py",
                     "agent/schedules.py", "agent/awaits.py", "agent/schedules.rb", "agent/schedules.cjs", "agent/call.cjs", "agent/call.rb", "agent/challenge.py",
                     "agent/mutate.py", "agent/hooks.py", "agent/hook.cs.in", "agent/hook.go.in", "agent/threads.c.in", "agent/threads.go.in", "agent/threads.swift.in", "agent/threads.java.in", "agent/threads.rs.in", "agent/threads.cs.in", "agent/points.cs.in", "agent/points.go.in", "agent/points-9.java.in", "agent/points-24.java.in",
                     "agent/hook.rs.in", "agent/hook.java.in", "agent/hook_sources.py",
                 "agent/hook.c.in", "agent/hook.cpp.in", "agent/hook.swift.in", *PLUGGED):
            with self.subTest(name=name):
                file = self.dest / name
                original = file.read_bytes()
                if file == index:
                    bad = json.loads(original)
                    bad["files"]["engine/proof-harness"] = "0" * 64
                    file.write_text(json.dumps(bad, indent=2, sort_keys=True) + "\n")
                else:
                    file.write_bytes(original + b"\n# stale\n")
                error = self.invoke("check", "missing", code=2)
                self.assertEqual(error["status"], "error")
                self.assertIn("bundle", error["reason"])
                self.invoke("inspect", "tiny.rf", code=2)
                file.write_bytes(original)
        (self.dest / "agent/stale.py").touch()
        self.invoke("project", "missing", code=2)
        (self.dest / "agent/stale.py").unlink()
        module = self.dest / "agent/mcp_server.py"
        original = module.rename(self.root / "original.py")
        self.invoke("inspect", "tiny.rf", code=2)
        module.symlink_to(original)
        self.invoke("inspect", "tiny.rf", code=2)
        module.unlink()
        original.rename(module)
        index.unlink()
        self.invoke("inspect", "tiny.rf", code=2)

    def test_failed_build_leaves_no_partial_output(self):
        self.build.side_effect = SystemExit(7)
        with self.assertRaises(SystemExit):
            bundle.create(self.dest)
        self.assertFalse(self.dest.exists())

    def test_collision_does_not_build_or_overwrite(self):
        self.dest.mkdir()
        with self.assertRaises(FileExistsError):
            bundle.create(self.dest)
        self.dest.rmdir()
        self.dest.write_text("keep")
        with self.assertRaises(FileExistsError):
            bundle.create(self.dest)
        self.assertEqual(self.dest.read_text(), "keep")
        self.build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
