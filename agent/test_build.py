"""Exercise trusted builds with a Python compiler and a stand-in for verification."""
from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from .manifest import load
from .project import Project, executable

COMPILER = """import sys, time
from pathlib import Path
assert sys.stdin.read() == "" and sys.argv[1:] == ["literal ; argument"]
root = Path("..")
with Path("log").open("a") as log:
    print("build", file=log)
mode = (root / "mode").read_text()
if mode == "diagnostic":
    print("compiler diagnostic")
if mode == "fail":
    sys.exit(7)
if mode == "hang":
    time.sleep(30)
if mode == "overwrite" and Path.cwd().name == "other":
    (root / "build dir" / "worker").write_text("stale")
if mode.startswith("change "):
    path = root / mode.split()[1]
    path.write_bytes(path.read_bytes() + b" ")
Path("worker").write_text((root / "A.src").read_text() + (root / "B.src").read_text())
"""


class Builds(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cwd = self.root / "build dir"
        self.cwd.mkdir()
        self.mode = self.root / "mode"
        self.mode.write_text("")
        (self.root / "global").touch()
        (self.cwd / "compiler.py").write_text(COMPILER)
        self.flows = []
        for key in "AB":
            (self.root / f"{key}.rf").touch()
            (self.root / f"{key}.src").write_text(key)
            self.flows.append(dict(id=key, contract=f"{key}.rf", cwd=self.cwd.name,
                                   dependencies=[f"{key}.src", "build dir/compiler.py"],
                                   build=[sys.executable, "compiler.py", "literal ; argument"],
                                   worker=["./worker"], watch=["build dir/worker"], seed=1, count=1))
        self.manifest = self.root / "project.json"
        self.manifest.write_bytes(self.encode(self.flows))
        self.project = Project(sys.executable, self.manifest)
        self.project.run = Mock(side_effect=self.verify)

    def encode(self, flows):
        return json.dumps({"version": 1, "flows": flows, "global": ["global"]}).encode()

    def verify(self, key, final):
        return {"status": "pass", "value": (self.cwd / "worker").read_text()}

    def check(self, *paths):
        return self.project.dispatch(dict(op="recheck", paths=list(paths)) if paths else dict(op="check"))

    def builds(self):
        return (self.cwd / "log").read_text().splitlines().count("build")

    def test_manifest_only_and_compatible_groups(self):
        for value in ("echo", None, [], [None], [""], ["a", " "], ["a\0"]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                load(self.encode([dict(self.flows[0], build=value)]))
        a, b = [dict(f, group="pair") for f in self.flows]
        load(self.encode([a, b]))
        with self.assertRaises(ValueError):
            load(self.encode([a, dict(b, build=["other"])]))
        for args in [dict(op="check"), dict(op="recheck", paths=["A.rf"])]:
            with self.assertRaises(ValueError):
                self.project.dispatch(dict(args, build=["unexpected"]))
        self.project.dispatch(dict(op="discover"))
        self.assertFalse((self.cwd / "log").exists())

    def test_stdout_is_reserved_for_replies(self):
        self.mode.write_text("diagnostic")
        script = """from pathlib import Path
import sys
from agent.project import Project
project = Project(sys.executable, Path(sys.argv[1]))
project.run = lambda key, final: {"status": "pass"}
print(project.dispatch({"op": "check"})["status"])
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, self.manifest],
                                capture_output=True, text=True, timeout=10, check=True)
        self.assertEqual(result.stdout.strip(), "pass")
        self.assertIn("compiler diagnostic", result.stderr)

    def test_conflicting_builds_reject_release_and_preview_before_verification(self):
        self.flows[1]["build"] = [sys.executable, "-c",
                                  "from pathlib import Path; Path('worker').write_text('B only')"]
        self.manifest.write_bytes(self.encode(self.flows))
        self.project = Project(sys.executable, self.manifest)
        self.project.run = Mock(side_effect=self.verify)

        # Prime B before A to reverse cache order relative to manifest order.
        self.assertEqual(self.check("B.rf")["reports"]["B"]["value"], "B only")
        for paths in ((), ("A.rf", "B.rf")):
            with self.subTest(paths=paths):
                self.project.run.reset_mock()
                with self.assertRaisesRegex(ValueError, "changed.*worker"):
                    self.check(*paths)
                self.project.run.assert_not_called()
                # Recover with a sparse request. The next preview can reuse A.
                self.assertEqual(self.check("A.rf")["reports"]["A"]["value"], "AB")

    def shadowing_project(self, *, unbuilt=False):
        def publish(cwd, argv, inputs=()):
            worker = cwd / argv[-1] / "worker"
            worker.parent.mkdir(exist_ok=True)
            worker.write_text("fail" if argv[-1] == "fallback" else "pass")
            worker.chmod(0o755)

        for flow, directory in zip(self.flows, ("fallback", "bin")):
            flow.update(worker=["worker"], build=["publish", directory],
                        watch=[f"{self.cwd.name}/{directory}/worker"])
        if unbuilt:
            publish(self.cwd, self.flows[0].pop("build"))
            self.flows[1]["worker"] = ["./bin/worker"]
        self.manifest.write_bytes(self.encode(self.flows))
        self.project = Project(sys.executable, self.manifest)
        self.enterContext(patch.dict(os.environ, PATH="bin:fallback"))
        build = self.enterContext(patch("agent.project.build_worker", side_effect=publish))

        def verify(key, final):
            command = self.project.command(self.project.flows[key], "serve")
            return {"status": Path(command[-1]).read_text(), "program": command[-1]}

        self.project.run = Mock(side_effect=verify)
        return build

    @unittest.skipUnless(os.name == "posix", "executable permissions")
    def test_later_build_cannot_shadow_a_watched_worker(self):
        build = self.shadowing_project()
        with self.assertRaisesRegex(ValueError, "worker executable changed"):
            self.check()
        self.assertEqual(build.call_count, 2)
        self.project.run.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "executable permissions")
    def test_partial_check_rejects_shadowing_of_a_cached_worker(self):
        self.flows.append(dict(self.flows[0], id="C", contract="C.rf", worker=["unselected"]))
        build = self.shadowing_project()
        first = self.check("A.rf")
        self.assertEqual(first["status"], "fail")
        self.assertEqual(first["reports"]["A"]["program"], str(self.cwd / "fallback/worker"))
        self.project.run.reset_mock()
        with self.assertRaisesRegex(ValueError, "worker executable changed"):
            self.check("A.rf", "B.rf")
        self.assertEqual(build.call_count, 2)
        self.project.run.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "executable permissions")
    def test_one_build_cannot_shadow_a_flow_without_a_build(self):
        self.shadowing_project(unbuilt=True)
        for paths in ((), ("A.rf", "B.rf")):
            with self.subTest(paths=paths), self.assertRaisesRegex(ValueError, "worker executable changed"):
                self.check(*paths)
            self.project.run.assert_not_called()
            (self.cwd / "bin/worker").unlink()

    @unittest.skipUnless(os.name == "posix", "executable permissions")
    def test_transient_shadowing_is_rejected_at_launch(self):
        self.shadowing_project(unbuilt=True)
        os.environ["PATH"] = "fallback:bin"
        verify = self.project.run.side_effect

        def switch(key, final):
            with patch.dict(os.environ, PATH="bin:fallback"):
                return verify(key, final)

        self.project.run.side_effect = switch
        result = self.check()
        self.assertEqual(result["status"], "error")
        self.assertIn("worker executable changed", result["reports"]["A"]["reason"])

    @unittest.skipUnless(os.name == "posix", "executable permissions")
    def test_release_and_replay_recheck_priority_with_identical_watched_files(self):
        self.shadowing_project(unbuilt=True)
        os.environ["PATH"] = "fallback:bin"
        self.assertEqual(self.check()["status"], "fail")

        def switch(*args, env=None):
            os.environ["PATH"] = "bin:fallback"
            return {"status": "pass"}

        with patch("agent.project._run_engine", side_effect=switch) as engine:
            # The first replay changes PATH mid-run. The next must stop before launch.
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "worker executable changed"):
                    self.project.dispatch({"op": "replay", "id": "A"})
                engine.assert_called_once()

        os.environ["PATH"] = "fallback:bin"
        self.project.run.side_effect = switch
        with self.assertRaisesRegex(ValueError, "worker executable changed"):
            self.check()

    @unittest.skipUnless(os.name == "posix", "executable permissions")
    def test_group_shares_lookups_and_invalidates_a_changed_cached_selection(self):
        watch = ["build dir/bin/worker", "build dir/fallback/worker"]
        for name in watch:
            worker = self.root / name
            worker.parent.mkdir()
            worker.touch(mode=0o755)
        for flow in self.flows:
            flow.update(group="pair", worker=["worker"], watch=watch)
        self.manifest.write_bytes(self.encode(self.flows))
        self.project = Project(sys.executable, self.manifest)

        def batch(keys, final):
            self.project.command(self.project.flows[keys[0]], "batch")
            return {key: {"status": "pass"} for key in keys}

        self.project.batch = batch
        with patch.dict(os.environ, PATH="bin:fallback"), patch("agent.project.build_worker") as build:
            with patch("agent.project.executable", wraps=executable) as which:
                self.assertEqual(self.check()["status"], "pass")
                # Once after the build, at both release barriers and at launch.
                self.assertEqual(which.call_count, 4)
            self.assertEqual(self.check("A.rf", "B.rf")["status"], "preview")
            build.assert_called_once()
            os.environ["PATH"] = "fallback:bin"
            self.assertEqual(self.check("A.rf", "B.rf")["status"], "preview")
            self.assertEqual(build.call_count, 2)

    @unittest.skipUnless(os.name == "posix", "executable permissions")
    def test_relative_path_builds_cannot_hide_a_collision_behind_a_fallback(self):
        (self.cwd / "bin").mkdir()
        fallback = self.root / "fallback" / "worker"
        fallback.parent.mkdir()
        fallback.write_text("unchanged")
        fallback.chmod(0o755)
        for flow, value in zip(self.flows, ("wrong", "clean")):
            write = ("from pathlib import Path; p = Path('bin/new'); "
                     f"p.write_text({value!r}); p.chmod(0o755); p.replace('bin/worker')")
            flow.update(worker=["worker"], watch=[], build=[sys.executable, "-c", write])
        self.manifest.write_bytes(self.encode(self.flows))
        self.project = Project(sys.executable, self.manifest)
        self.project.run = Mock(return_value={"status": "pass"})
        search = os.pathsep.join(("bin", str(fallback.parent)))
        with chdir(self.root), patch.dict(os.environ, PATH=search):
            for paths in ((), ("A.src", "B.src")):
                with self.subTest(paths=paths), self.assertRaisesRegex(ValueError, "changed.*worker"):
                    self.check(*paths)
                self.project.run.assert_not_called()
                self.assertEqual((self.cwd / "bin/worker").read_text(), "clean")
                self.assertEqual(fallback.read_text(), "unchanged")

            # A missing named product must still get the usual sparse rebuild.
            self.assertEqual(self.check("A.rf")["status"], "partial")
            fallback.unlink()
            (self.cwd / "bin/worker").unlink()
            self.assertEqual(self.check("A.rf")["status"], "partial")
            self.assertEqual((self.cwd / "bin/worker").read_text(), "wrong")

    @unittest.skipUnless(os.name == "posix", "executable permissions")
    def test_empty_path_entry_and_replacement_use_the_stamped_program(self):
        local, fallback = self.cwd / "worker", self.root / "worker"
        local.touch(mode=0o600)
        fallback.touch()
        fallback.chmod(0o755)
        args = ["--option", "literal ; argument"]
        flow = dict(self.flows[0], worker=["worker", *args], watch=["global"])

        def engine(command, **kwargs):
            host = Mock(args=command, returncode=0)
            host.communicate.return_value = ("", None)
            return host

        search = os.pathsep + str(self.root)
        with patch.dict(os.environ, PATH=search), patch("agent.project._Child", side_effect=engine):
            first = self.project.host(flow)
            self.assertEqual(next(self.project.worker_files(flow)), str(fallback))
            self.assertEqual(first.args[-6:], ["--watch", self.root / "global", "--", str(fallback), *args])
            self.assertIs(self.project.host(flow), first)
            local.chmod(0o755)
            current = self.project.host(flow)
            first.communicate.assert_called_once()
            self.assertEqual(next(self.project.worker_files(flow)), str(local))
            self.assertEqual(current.args[-3:], [str(local), *args])
            fallback.unlink()
            local.chmod(0o600)
            with self.assertRaisesRegex(FileNotFoundError, "executable"):
                self.project.command(flow, "batch")

    def test_same_command_in_another_directory_is_a_separate_build(self):
        other = self.root / "other"
        other.mkdir()
        (other / "compiler.py").write_text(COMPILER)
        self.flows[1].update(cwd="other", watch=["other/worker"])
        for flow in self.flows:
            flow["worker"] = [sys.executable, "worker"]
            flow["watch"].append("global")
        self.manifest.write_bytes(self.encode(self.flows))
        self.project = Project(sys.executable, self.manifest)
        self.project.run = Mock(side_effect=self.verify)
        self.assertEqual(self.check("A.rf")["status"], "partial")
        self.assertFalse((other / "log").exists())
        self.assertEqual(self.check()["status"], "pass")
        self.assertEqual(self.builds(), 2)
        self.assertEqual((other / "log").read_text().splitlines(), ["build"])
        self.assertEqual(self.check("A.rf", "B.rf")["status"], "preview")
        self.mode.write_text("overwrite")
        for paths in ((), ("A.src", "B.src")):
            with self.subTest(paths=paths):
                self.project.run.reset_mock()
                with self.assertRaisesRegex(ValueError, "changed"):
                    self.check(*paths)
                self.project.run.assert_not_called()

    def test_shared_cold_build_sparse_edits_and_fresh_release(self):
        self.assertEqual(self.check()["status"], "pass")
        self.assertEqual(self.builds(), 1)
        (self.root / "A.rf").write_text("new rule")
        self.assertEqual(list(self.check("A.rf")["reports"]), ["A"])
        self.assertEqual(self.builds(), 1)
        (self.root / "B.src").write_text("new")
        self.assertEqual(self.check("A.rf")["reports"]["A"]["value"], "Anew")
        self.assertEqual(self.builds(), 2)
        for count, paths in enumerate([("A.src", "B.src"), ("global",), ("unknown",), (), ()], 3):
            with self.subTest(paths=paths):
                self.check(*paths)
                self.assertEqual(self.builds(), count)

    def test_build_receives_its_normalised_inputs_including_unselected_shared_sources(self):
        self.flows[0]["dependencies"][0] = "build dir/../A.src"
        other = dict(self.flows[0], id="unrelated", contract="C.rf", build=["unused"],
                     dependencies=["missing", "absent/../A.src"])
        self.manifest.write_bytes(self.encode([*self.flows, other]))
        compiler = self.cwd / "compiler.py"
        compiler.write_text(COMPILER + """
import os, json
file = Path(os.environ["PROOF_HARNESS_BUILD_INPUTS"])
assert file.is_absolute()
Path("seen").write_text(json.dumps([str(file), json.loads(file.read_bytes())]))
""")
        self.project = Project(sys.executable, self.manifest)
        self.project.run = Mock(side_effect=self.verify)
        with patch.dict(os.environ, PROOF_HARNESS_BUILD_INPUTS="outer"):
            self.assertEqual(self.check("A.rf")["status"], "partial")
            self.assertEqual(os.environ["PROOF_HARNESS_BUILD_INPUTS"], "outer")
        name, paths = json.loads((self.cwd / "seen").read_text())
        self.assertFalse(Path(name).exists())
        self.assertEqual(paths, sorted(map(str, (self.root/"A.src", self.root/"B.src", compiler,
                                                 self.manifest, self.root/"global"))))

    @unittest.skipUnless(os.name == "posix", "directory symlinks")
    def test_parent_after_link_selects_the_physical_source_and_rejects_retargeting(self):
        (self.root/"real/child").mkdir(parents=True)
        (self.root/"real/A.src").touch()
        link = self.root/"alias"
        link.symlink_to("real/child")
        self.flows[0]["dependencies"][0] = "alias/../A.src"
        self.flows[1]["dependencies"].append("A.src")
        self.manifest.write_bytes(self.encode(self.flows))
        project = Project(sys.executable, self.manifest)
        for name, expected in (("alias/../A.src","A"), ("real/A.src","A"), ("A.src","B")):
            found = project.dispatch({"op":"discover","path":name})["flows"]
            self.assertEqual([item["id"] for item in found], [expected])
        link.unlink()
        link.symlink_to("build dir")
        with self.assertRaisesRegex(ValueError, "restart project"):
            project.dispatch({"op":"recheck","paths":["A.rf"]})

    @unittest.skipUnless(os.name == "posix", "directory symlinks")
    def test_broken_directory_link_cannot_claim_an_unrelated_source(self):
        link = self.root / "alias"
        link.symlink_to("build dir")
        self.flows[0]["dependencies"][0] = "alias/../A.src"
        self.manifest.write_bytes(self.encode(self.flows))
        project = Project(sys.executable, self.manifest)
        link.unlink()
        link.symlink_to("missing")
        with self.assertRaises((OSError, ValueError)):
            project.dispatch({"op": "discover", "path": "A.src"})
        for state in ("dangling", "removed"):
            if state == "removed":
                link.unlink()
            with self.subTest(state=state), self.assertRaisesRegex(FileNotFoundError, "A.src"):
                Project(sys.executable, self.manifest).dispatch({"op": "recheck", "paths": ["A.rf"]})
        self.assertFalse((self.cwd / "log").exists())

    def test_first_preview_retires_old_worker_before_rebuilding(self):
        self.check("A.rf")
        self.assertEqual(self.builds(), 1)

        def shutdown():
            self.assertEqual(self.builds(), 1)
            return "", None

        host = Mock(returncode=0, folder=None)
        host.communicate.side_effect = shutdown
        self.project.hosts["A"] = host
        (self.root / "B.src").write_text("2")
        reply = self.check("B.src")
        host.communicate.assert_called_once()
        self.assertEqual(reply["reports"]["B"]["value"], "A2")
        self.assertEqual(self.builds(), 2)
        (self.cwd / "worker").unlink()
        self.check("B.rf")
        self.assertEqual(self.builds(), 3)

    def test_failed_build_never_reuses_old_worker_even_after_rule_only_edit(self):
        self.check("A.rf")
        self.project.run.reset_mock()
        self.mode.write_text("fail")
        for name in ("unknown", "A.rf"):
            with self.assertRaisesRegex(ValueError, "build.*7"):
                self.check(name)
        self.project.run.assert_not_called()
        self.mode.write_text("")
        self.check("A.rf")
        self.assertEqual(self.builds(), 4)

    def test_timeout_is_a_build_error(self):
        self.mode.write_text("hang")
        with patch("agent.project.BUILD_TIMEOUT", 0.3), self.assertRaisesRegex(ValueError, "timed out"):
            self.check("A.rf")
        self.project.run.assert_not_called()

    def test_release_covers_build_and_verification(self):
        for name in ("A.src", "B.rf", "global", "project.json"):
            self.mode.write_text("change " + name)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "changed"):
                self.check()
            self.project.run.assert_not_called()

    def test_later_flow_cannot_add_or_remove_an_earlier_file_argument(self):
        self.flows[0]["worker"].append("optional.cfg")
        self.manifest.write_bytes(self.encode(self.flows))
        project = Project(sys.executable, self.manifest)
        argument = self.cwd / "optional.cfg"

        def mutate(key, final):
            if key == "B":
                if argument.exists():
                    argument.unlink()
                else:
                    argument.write_text("new")
            return {"status": "pass"}

        project.run = mutate
        for change in ("appears", "disappears"):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "changed.*optional.cfg"):
                project.dispatch({"op": "check", "summary": True})

    @unittest.skipUnless(os.name == "posix", "symlink identities")
    def test_replacing_a_link_to_the_same_file_invalidates_the_release(self):
        link = self.cwd / "settings"
        link.symlink_to(self.root / "global")
        self.flows[0]["worker"].append("settings")
        self.manifest.write_bytes(self.encode(self.flows))
        project = Project(sys.executable, self.manifest)

        def replace(key, final):
            if key == "B":
                other = self.cwd / "replacement"
                other.symlink_to(self.root / "global")
                other.replace(link)
            return {"status": "pass"}

        project.run = replace
        with self.assertRaisesRegex(ValueError, "changed.*settings"):
            project.dispatch({"op": "check"})

    def test_verify_cannot_change_build_inputs_or_outputs(self):
        for name in ("A.src", "B.rf", "global", "build dir/worker", "project.json"):
            def mutate(key, final):
                (self.root / name).write_text("changed")
                return {"status": "pass"}

            self.project.run.side_effect = mutate
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "changed"):
                self.check()


if __name__ == "__main__":
    unittest.main()
