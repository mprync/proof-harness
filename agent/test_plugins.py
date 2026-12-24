"""Checks that a plugin can reach anything and decide nothing, and that `plugin check` finds a bad one for the right reason."""
from decimal import Decimal
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from . import bundle, plugged, plugins
from .observe import Number
from .plugin import checks, command, fetch

ROOT = Path(__file__).resolve().parents[1]
ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()
ANSWER = '        print(line_of({"id": request["id"], **told}), flush=True)\n'


class Folder(unittest.TestCase):
    """A private project to work in. Every test leaves the registries as they came with Proof Harness."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ))
        self.addCleanup(os.chdir, os.getcwd())
        self.addCleanup(plugins.install, None)
        self.addCleanup(plugged.abandon)
        os.chdir(self.root)
        os.environ["TMPDIR"] = str(self.root)  # Where a bad plugin leaves its files.

    def change(self, *edits, of="flatfile/store.py", **about):
        """A copy of the flat file plugin, or another one, with one thing changed."""
        program = self.root / "plugins" / of
        folder, manifest = program.parent, program.with_name("plugin.json")
        shutil.rmtree(folder, ignore_errors=True)
        shutil.copytree(ROOT / "plugins" / folder.name, folder, ignore=shutil.ignore_patterns("__pycache__"))
        text = program.read_text(encoding="utf-8")
        for old, new in edits:
            self.assertIn(old, text)
            text = text.replace(old, new)
        program.write_text(text, encoding="utf-8")
        manifest.write_text(json.dumps(json.loads(manifest.read_text()) | about))
        return plugins.Plugin(folder)

    def reason(self, plugin):
        """Why the plugin does not pass. It never gets as far as its own cases, so no engine is needed."""
        reply = command.check(plugin, "no launcher", accept=True)
        self.assertEqual(reply["status"], "fail", reply)
        self.assertFalse(plugins.read_lock(self.root), "a plugin that failed is noted as if it had passed")
        return reply["reason"]


class Bad(Folder):
    """Each of these plugins is wrong in one way, and the checks have to name that way."""

    def rejects(self, reason, *edits, **about):
        self.assertIn(reason, self.reason(self.change(*edits, **about)))

    def test_rounding_a_decimal(self):
        self.rejects("wrote 12345678901234.5678 and read 12345678901234.568",
                     ("parse_float=Decimal)", 'parse_float=lambda text: Decimal(f"{float(text):.17g}").quantize(Decimal("0.001")) + 0 '
                                              'if len(text) > 12 else Decimal(text))'))

    def test_mixing_two_runs(self):
        self.rejects("two runs share their data", ("home / f\"{request['name']}.json\"", 'home / "proof_harness_all.json"'))

    def test_leaving_data_after_kill(self):
        # It writes once more when its input ends, which brings back what the keeper has just removed.
        self.rejects("a killed run left its data behind", (
            "def do_drop(request):\n", "def do_drop(request):\n    mine.clear()\n"),
            ("def do_reset(request):\n", "def do_reset(request):\n    mine.append(request)\n"),
            ("home = None\n", "home, mine = None, []\n"),
            (ANSWER, ANSWER + "    if mine:\n        import time; time.sleep(1)\n        save(mine[-1], {'amount': mine[-1]['statements'][-1][1][-1]})\n"))

    def test_answering_from_a_cache(self):
        self.rejects("did not see a change that another process made",
                     ("def do_read(request):\n", "def do_read(request, seen={}):\n    if request['name'] in seen: return seen[request['name']]\n"
                      "    seen[request['name']] = found = read(request)\n    return found\n\n\ndef read(request):\n"),
                     ("def do_reset(request):\n", "def do_reset(request):\n    do_read.__defaults__[0].clear()\n"))

    def test_showing_a_password(self):
        os.environ["SECRET"] = tempfile.gettempdir()  # A setting of the scenario that names a variable is a secret.
        for old, new in (('return {"engine": "flatfile"}', 'raise ValueError(f"cannot sign in with {home}")'),):
            plugin = self.change((old, new.replace("{home}", "{request['settings']['folder']}")))
            self.examples(plugin, scenario={"engine": "flatfile", "folder": "$ENV:SECRET"})
            reason = self.reason(plugin)
            self.assertIn("one of its messages holds a password", reason)
            self.assertNotIn(os.environ["SECRET"], reason)

    def examples(self, plugin, **more):
        file = plugin.folder / "check.json"
        about = json.loads(file.read_text(encoding="utf-8"))
        about["database"] |= more
        # Not the exact decimals, which json would round here. Nothing gets as far as using them.
        file.write_text(json.dumps(about))

    def test_claiming_a_pass(self):
        for verdict in ("status", "verdict", "expected", "coverage"):
            with self.subTest(verdict=verdict):
                self.rejects(f"it says '{verdict}', and a plugin cannot report a verdict",
                             ('"one": True}', f'"one": True, "{verdict}": "pass"}}'))
        self.rejects("it says 'pass', and a plugin cannot report a verdict", ("**told}", "**told, 'pass': True}"))

    def test_hanging(self):
        self.rejects("no answer to 'read' within 0.5 seconds", ("def do_read(request):\n", "def do_read(request):\n    import time; time.sleep(60)\n"),
                     seconds=0.5)

    def test_answering_twice(self):
        self.rejects("it answered twice", (ANSWER, ANSWER * 2))

    def test_saying_something_after_the_end(self):
        self.rejects("it said something after the end", (ANSWER, ANSWER + '    print(line_of({"id": 99, "ok": {}}), flush=True)\n'))

    def test_what_is_no_valid_answer(self):
        self.rejects("unknown field 'rows'", ('"one": True}', '"one": True, "rows": 1}'))
        self.rejects("'one' has a value of the wrong type", ('"one": True}', '"one": 1}'))
        self.rejects("'value' is missing", ('return {"value": load(request).get(request["query"]), "one": True}', 'return {"one": True}'))
        self.rejects("a line that is not a JSON object", (ANSWER, '        print("reading", flush=True)\n' + ANSWER))
        self.rejects("an answer to a request that nobody made".replace("an answer to", "it answered"),
                     ('{"id": request["id"]', '{"id": request["id"] + 1'))
        self.rejects("too long or not complete", ('return {"value": load(request).get(request["query"])',
                                                  'return {"value": "x" * (5 << 20)'))

    def test_a_service_that_names_headers_as_it_likes(self):
        self.rejects("'headers' has a value of the wrong type", ('"headers": {}', '"headers": {"X-Word": "a"}'), of="line/line.py")

    def test_a_step_that_leaves_a_process(self):
        # The process keeps standard error open, which must not keep the check waiting.
        self.rejects("a killed run left a process behind", ("def answer(request):\n", "def answer(request):\n    import subprocess\n    subprocess.Popen(['sleep', '40'], stdout=subprocess.DEVNULL)\n"),
                     of="file/folder.py")

    def test_rounding_in_one_place_only(self):
        plugin = self.change(("    save(request, data)\n    return {}\n\n\ndef do_read", "    if 'other' in data: data['other'] = float(data['other'])\n"
                                                                                        "    save(request, data)\n    return {}\n\n\ndef do_read"))
        file = plugin.folder / "check.json"
        place = '"more": [{"write": ["set", "other", "$0"], "read": "other", "values": [0.10, 12345678901234.5678]}], "wrong"'
        file.write_text(file.read_text(encoding="utf-8").replace('"wrong"', place), encoding="utf-8")
        self.assertIn("wrote 12345678901234.5678 and read 12345678901234.568", self.reason(plugin))

    def test_ending_badly(self):
        self.rejects("it ended too early", ("def do_reset(request):\n", "def do_reset(request):\n    sys.exit()\n"))
        self.rejects("it ended with exit 3", (ANSWER, ANSWER + "    sys.exit(3)\n"))

    def test_changing_nothing_or_too_much(self):
        self.rejects("it accepted the statement that must fail", ("        del data[key]", "        data.pop(key, None)"))
        self.rejects("its data is still there after 'drop'", (".unlink(missing_ok=True)", ".exists()"))
        self.rejects("it answered a request that does not exist", ('return globals()["do_" + request["do"]](request)',
                                                                   'return globals().get("do_" + request["do"], lambda _: {})(request)'))

    def test_a_plugin_without_a_planted_fault(self):
        plugin = self.change()
        shutil.rmtree(plugin.folder / "cases")
        self.assertIn("holds no case", self.reason(plugins.Plugin(plugin.folder)))

    def test_examples_that_hide_rounding(self):
        plugin = self.change()
        self.examples(plugin, values=[0.5, 1, "a"])
        self.assertIn("an example of decimal, integer, text, null", self.reason(plugin))


class Web(unittest.TestCase):
    def test_the_http_service_never_asks_for_the_name_of_the_machine(self):
        # Where names are looked up slowly, that takes longer than a plugin may take to start.
        spec = importlib.util.spec_from_file_location("web", ROOT / "plugins/http/web.py")
        web = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(web)
        with patch("socket.getfqdn", side_effect=AssertionError("asked")), web.Server(("127.0.0.1", 0), web.Handler) as server:
            self.assertGreater(server.server_port, 0)


class Contract(Folder):
    def refuses(self, reason, **about):
        with self.assertRaisesRegex(ValueError, reason):
            self.change(**about)

    def test_plugin_json(self):
        self.refuses("contract 2, and this is 1", contract=2)
        self.refuses("unknown field", hooks=[])
        self.refuses("needs a version", version="")
        self.refuses("run must be a command", run=[])
        self.refuses("a name has small letters", name="../up")
        self.refuses("parts are database, service, step, language", parts={"judge": {}})
        self.refuses("the part step needs kinds", parts={"step": {}})
        self.refuses("can of the part database must be a list from tls, together", parts={"database": {"engines": ["a"], "can": ["judge"]}})
        self.refuses("whole of the part database must be one of never, may, must", parts={"database": {"engines": ["a"], "whole": True}})
        self.refuses("either schemes and a port, or fields", parts={"database": {"engines": ["a"], "schemes": ["a"]}})
        self.refuses("seconds must be at most 600", seconds=601)

    def test_a_name_that_is_taken(self):
        for part, fields in ("database", {"engines": ["postgres"]}), ("step", {"kinds": ["run"]}), ("step", {"kinds": ["take"]}), (
                "language", {"files": [".py"], "name": "P", "runtime": "p", "caller": "p"}):
            self.change(name="mine", parts={part: fields})
            plugins.install(None)
            with self.subTest(part=part), self.assertRaisesRegex(ValueError, f"plugin mine: Proof Harness already has a {part}"):
                plugins.install(self.root)
            with self.assertRaises(ValueError):
                plugins.install(self.root)  # Once refused is not good enough the second time.

    def test_the_plugin_of_a_project_replaces_the_shipped_one_and_only_there(self):
        mine = self.change(version="2.0.0")
        plugins.install(self.root)
        self.assertEqual(plugins.owner("database", "flatfile").folder, mine.folder)
        plugins.install(None)
        self.assertEqual(plugins.owner("database", "flatfile").folder, ROOT / "plugins/flatfile")

    def test_a_link_and_a_changed_file(self):
        plugin = self.change()
        with self.assertRaisesRegex(ValueError, "not in proof.lock"):
            plugin.verified()
        command.note(self.root, plugin, "local", plugins.CHECKS)
        self.assertTrue(plugin.verified()["checked"])
        (plugin.folder / "store.py").touch()
        self.assertTrue(plugin.verified()["checked"])
        (plugin.folder / "extra.txt").write_text("new")
        with self.assertRaisesRegex(ValueError, "not the ones in proof.lock"):
            plugin.verified()
        command.note(self.root, plugin, None)
        self.assertFalse(plugin.verified()["checked"], "a changed plugin kept its pass")
        (plugin.folder / "link").symlink_to("/etc")
        with self.assertRaisesRegex(ValueError, "cannot hold a link"):
            plugin.digest()

    def test_every_file_is_in_the_hash_or_refused(self):
        plugin = self.change()
        command.note(self.root, plugin, "local", plugins.CHECKS)
        for left in "__pycache__/store.cpython-314.pyc", "cases/__pycache__/impl", ".git/config", ".git", "cases/.DS_Store", "__PYCACHE__/x":
            with self.subTest(left=left):
                file = plugin.folder / left
                file.parent.mkdir(exist_ok=True)
                file.write_text("5")
                with self.assertRaisesRegex(ValueError, "cannot hold .*Remove it"):
                    plugin.verified()
                shutil.rmtree(file.parent) if file.parent.name in ("__pycache__", ".git", "__PYCACHE__") else file.unlink()
                plugin.verified()
        (plugin.folder / "empty").mkdir()
        with self.assertRaisesRegex(ValueError, "cannot hold an empty folder: empty"):
            plugin.verified()

    def test_a_plugin_leaves_nothing_in_its_own_folder(self):
        for name, kind in ("firebird", "Direct False"), ("mail", "Process False"):
            plugin = next(plugin for plugin in plugins.found(ROOT) if plugin.name == name)
            before = plugin.digest()
            code = ("import sys; sys.path.insert(0, sys.argv[1]); from agent import plugins, plugged; "
                    "plugin = plugins.Plugin(sys.argv[2]); talk = plugged.converse(plugin, next(iter(plugin.parts))); print(type(talk).__name__, 'wire' in sys.modules)")
            env = {name: value for name, value in os.environ.items() if not name.startswith("PYTHON")}
            done = subprocess.run([sys.executable, "-c", code, str(ROOT), str(plugin.folder)], env=env, capture_output=True, text=True)
            self.assertEqual((done.stdout.strip(), done.stderr), (kind, ""))
            self.assertEqual(plugin.digest(), before)

    def test_a_program_that_a_plugin_leaves_is_named(self):
        plugin = self.change(("import json\n", "import json, subprocess\nLEFT = subprocess.Popen(['sleep', '60'], stdin=subprocess.DEVNULL)\n"
                                              "open('../pid', 'w').write(str(LEFT.pid))\n"))
        notes = self.root / "notes"
        with patch.dict(os.environ, PROOF_HARNESS_NOTES=str(notes)), patch.object(plugged, "CLOSING", 0.5):
            plugged.converse(plugin, "database")
            plugged.finish()
            os.kill(int((self.root / "plugins/pid").read_text()), signal.SIGKILL)
        self.assertEqual(json.loads(notes.read_text()), ["the plugin flatfile ended, but left a program running that holds its output", False])

    def test_a_pass_of_older_checks_is_none(self):
        plugin = self.change()
        command.note(self.root, plugin, "local", plugins.CHECKS)
        with patch.object(plugins, "CHECKS", plugins.CHECKS + 1):
            self.assertFalse(plugin.verified()["checked"])

    def test_a_shipped_plugin_is_the_one_that_was_checked(self):
        for plugin in plugins.found(ROOT):
            with self.subTest(plugin=plugin.name):
                plugin.verified()

    def test_a_line_keeps_every_digit(self):
        value = {"a": [Decimal("12345678901234567.10"), Number("70.10")], "b": "1.50", "c": 9007199254740993}
        self.assertEqual(plugged.line(value), b'{"a":[12345678901234567.10,70.10],"b":"1.50","c":9007199254740993}\n')


class Sources(Folder):
    """What `plugin add` takes, and what it refuses before it writes anything."""

    def archive(self, *members):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as archive:
            for name, kind, content in members:
                item = tarfile.TarInfo(name)
                item.type, item.size = kind, len(content) if kind == tarfile.REGTYPE else 0
                item.linkname = "/etc/passwd"
                archive.addfile(item, io.BytesIO(content))
        return data.getvalue()

    def refuses(self, reason, data):
        folder = self.root / "out"
        folder.mkdir(exist_ok=True)
        with self.assertRaisesRegex(ValueError, reason):
            fetch.unpack(data, folder)
        self.assertEqual([path for path in self.root.rglob("*") if path != folder and folder not in path.parents], [])

    def test_an_archive_cannot_lead_out_of_its_folder(self):
        for name in ("../up", "/etc/up", "a/../../up", "C:up", "a\\..\\up"):
            with self.subTest(name=name):
                self.refuses("leads out of its folder", self.archive((name, tarfile.REGTYPE, b"x")))
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE):
            with self.subTest(kind=kind):
                self.refuses("something else than files", self.archive(("link", kind, b"")))
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            link = zipfile.ZipInfo("link")
            link.external_attr = 0o120777 << 16
            archive.writestr(link, "/etc/passwd")
        self.refuses("something else than files", data.getvalue())
        self.refuses("not a zip or tar archive", b"neither")

    def test_an_archive_has_a_size_and_a_number_of_files(self):
        with patch.object(fetch, "BYTES", 1000):
            self.refuses("more than", self.archive(("a", tarfile.REGTYPE, bytes(600)), ("b", tarfile.REGTYPE, bytes(600))))
        shutil.rmtree(self.root / "out")
        with patch.object(fetch, "FILES", 2):
            self.refuses("more than 2 files", self.archive(*((str(n), tarfile.REGTYPE, b"") for n in range(3))))

    def test_add_a_folder_an_archive_and_a_repository(self):
        plugin = self.change()
        away = self.root / "away"
        shutil.move(plugin.folder, away)
        archive = shutil.make_archive(str(self.root / "flatfile-1.0.0"), "gztar", self.root, "away")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
        repository = self.root / "flat.git"
        shutil.copytree(away, repository)
        for words in (["init", "-q"], ["add", "."], ["-c", "user.name=a", "-c", "user.email=a@example.com", "commit", "-qm", "a"]):
            subprocess.run(["git", *words], cwd=repository, env=env, check=True, capture_output=True)
        for source, origin in ((str(away), "local"), (archive, "local"), (f"file://{repository}", f"file://{repository}")):
            with self.subTest(source=source):
                reply = command.add(source)
                self.assertEqual((reply["status"], reply["checked"], reply["folder"]), ("pass", False, "plugins/flatfile"))
                self.assertEqual(plugins.read_lock(self.root)["flatfile"]["source"], origin)
                self.assertEqual(plugins.Plugin(self.root / "plugins/flatfile").digest(), plugins.Plugin(away).digest())
        (self.root / "plugins/flatfile/store.py").write_text("mine")
        with self.assertRaisesRegex(ValueError, "changes of your own"):
            command.add(str(away))
        command.add("plugins/flatfile")
        self.assertEqual(plugins.read_lock(self.root)["flatfile"]["source"], f"file://{repository}")

    def test_the_lock_never_holds_a_password(self):
        self.assertEqual(fetch.bare("https://me:secret@example.com/a.git"), "https://example.com/a.git")


class Shipped(Folder):
    """A new plugin of every part works before anybody has changed it, in a release without Cargo."""

    @classmethod
    def setUpClass(cls):
        cls.release = Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "release"
        found = bundle.run_path(str(ROOT / "ph"))
        with patch.object(bundle, "run_path", lambda _: {**found, "build": lambda: str(ENGINE)}):
            bundle.create(cls.release)

    def ask(self, *args, code=0):
        done = subprocess.run([self.release / "ph", "plugin", *args], cwd=self.root, capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, code, (done.stdout, done.stderr))
        return json.loads(done.stdout)

    def start(self, part):
        self.assertFalse(self.ask("new", "my-own", part)["checked"])
        reply = self.ask("check", "my-own")
        self.assertEqual((reply["status"], reply["checked"]), ("pass", True), reply)
        self.assertTrue(plugins.read_lock(self.root)["my-own"]["checked"])
        mine = next(entry for entry in self.ask("list")["plugins"] if entry["plugin"] == "my-own")
        self.assertEqual((mine["checked"], mine["source"]), (True, "local"))
        changed = self.root / "plugins/my-own/check.json"
        changed.write_text(changed.read_text() + "\n")
        self.assertIn("not the ones in proof.lock", self.ask("check", code=1)["plugins"][0]["reason"])

    def test_what_comes_with_proof_harness_is_in_its_lock_and_passed(self):
        lock = {name: (entry["sha256"], entry["checked"]) for name, entry in plugins.read_lock(ROOT).items()}
        self.assertEqual({plugin.name: (plugin.digest(), plugins.CHECKS) for plugin in plugins.found(ROOT)}, lock)

    def test_database(self):
        self.start("database")

    def test_service(self):
        self.start("service")

    def test_step(self):
        self.start("step")

    @unittest.skipUnless(shutil.which("perl"), "needs perl")
    def test_language(self):
        self.start("language")


if __name__ == "__main__":
    unittest.main()
