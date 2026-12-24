"""Products whose tests no watch can see from inside, and an agent that dies."""
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from .adopt.judge import Bench, stopping
from .adopt.runners import Cargo, Jest, Vitest, runner
from .test_adopt import ENGINE, GOOD, TESTS, Product

# As much of Vitest as `adopt` uses: a report, a pattern for the titles and the chosen files.
RUNNER = r"""#!/usr/bin/env node
const fs = require("node:fs"), path = require("node:path");
const args = process.argv.slice(2), said = (name) => args.find((a) => a.startsWith(name))?.slice(name.length);
const chosen = args.filter((a) => a.endsWith(".test.js")), wanted = new RegExp(said("--testNamePattern=") ?? "");
const testResults = (chosen.length ? chosen : ["shop.test.js"]).map((file) => {
  const found = [];
  global.test = (title, body) => {
    if (!wanted.test(title)) return;
    try { body(); found.push({ fullName: title, status: "passed" }); }
    catch (error) { found.push({ fullName: title, status: "failed", failureMessages: [String(error)] }); }
  };
  require(path.resolve(file));
  return { name: path.resolve(file), assertionResults: found };
});
if (said("--outputFile=")) fs.writeFileSync(said("--outputFile="), JSON.stringify({ testResults }));
process.exit(testResults.some((f) => f.assertionResults.some((t) => t.status === "failed")) ? 1 : 0);
"""


class Reports(unittest.TestCase):
    def test_the_command_says_which_runner_it_is(self):
        self.assertEqual([runner(c.split()) for c in ("cargo test --lib", "npx vitest run", "node_modules/.bin/jest", "make test")], [Cargo, Vitest, Jest, None])

    def test_cargo_names_its_tests_by_their_binary(self):
        out = ("     Running unittests src/lib.rs (target/debug/deps/shop-1)\n\nrunning 3 tests\ntest tests::tax ... ok\ntest tests::fee ... FAILED\n"
               "test tests::slow ... ignored\n     Running tests/shop.rs (target/debug/deps/shop-2)\ntest tax - should panic ... ok\n   Doc-tests shop\ntest src/lib.rs - tax (line 3) ... ok\n")
        self.assertEqual([(t["test"], t["file"], t["ok"]) for t in Cargo.tests(out, None, None)], [
            ("src/lib.rs::tests::tax", "src/lib.rs", True), ("src/lib.rs::tests::fee", "src/lib.rs", False), ("src/lib.rs::tests::slow", "src/lib.rs", None),
            ("tests/shop.rs::tax", "tests/shop.rs", True), ("doc::src/lib.rs - tax (line 3)", None, True)])
        self.assertEqual(Cargo.command(["cargo", "test", "--", "--nocapture"], {"src/lib.rs::tests::tax"}, None),
                         ["cargo", "test", "--no-fail-fast", "--", "--nocapture", "--exact", "tests::tax"])
        self.assertEqual(Cargo.command(["cargo", "test"], {"src/lib.rs::tests::tax", "doc::src/lib.rs - tax (line 18) - compile"}, None),
                         ["cargo", "test", "--no-fail-fast", "--", "18)", "tests::tax"])

    def test_a_title_is_matched_as_a_whole_and_as_text(self):
        for made, name, start in ((Jest, "a (b) c", ["jest"]), (Vitest, "a > (b) c", ["vitest"])):
            pattern = next(a for a in made.command(start, {"t.test.js::a (b) c"}, Path("/x")) if a.startswith("--testNamePattern=")).partition("=")[2]
            self.assertRegex(name, pattern)
            self.assertNotRegex(name + " d", pattern)

    def test_a_report_that_is_missing_names_no_test(self):
        self.assertEqual(Jest.tests("", Path("/nowhere"), Path("/")), [])


@unittest.skipUnless(shutil.which("node"), "needs node")
class Unseen(Product):
    """The runtime does not say what a test runs, so each function is broken to find out."""

    def setUp(self):
        super().setUp()
        for name in ("shop.py", "test_shop.py"):
            (self.root / name).unlink()
        self.write("shop.js", "function rate() {\n  return 7;\n}\n\nfunction tax(price) {\n  return Math.floor((price * rate()) / 100);\n}\n\n"
                              "function idle() {\n  return 1;\n}\n\nmodule.exports = { rate, tax, idle };\n")
        self.write("shop.test.js", 'const { tax } = require("./shop.js");\n\ntest("takes tax", () => {\n  if (tax(200) !== 14) throw new Error("not 14");\n});\n')
        self.write("vitest", RUNNER)
        (self.root / "vitest").chmod(0o755)

    def test_a_piece_moves(self):
        reply = self.adoption.begin(["./vitest"])
        self.assertEqual((reply["tests"]["passing"], reply["pieces"]), (1, 1), reply)
        self.assertIn("each function was broken", str(reply["notes"]))
        self.assertIn("idle", str(reply["survey"]["unknown"]))
        self.assertEqual(self.adoption.next("a")["piece"], "shop.js:tax")
        self.write("proofs/tax.rf", "# source: test shop.test.js::takes tax\nflow tax\nin price 0..200\nout result = price * 7 / 100\n")
        reply = self.adoption.check("shop.js:tax", "a", ["proofs/tax.rf", "--call", "shop.js:tax"])
        self.assertTrue(reply.get("accepted"), reply)
        self.assertGreaterEqual(reply["noticed"], reply["by_tests"])
        self.assertEqual(self.adoption.tests()["tests_that_can_go"], ["shop.test.js::takes tax"])

    def test_every_test_answers_for_a_function_that_cannot_be_broken(self):
        with mock.patch("agent.adopt.judge.stopping", side_effect=lambda product, file, label: None if label == "idle" else stopping(product, file, label)):
            self.assertIn("so all of them may", str(self.adoption.begin(["./vitest"])["survey"]["unknown"]))
        test = self.adoption.store.tests()["shop.test.js::takes tax"]
        self.assertEqual((test["maybe"], test["pieces"]), ({"shop.js": [9, 10, 11]}, ["shop.js:tax"]))
        self.write("proofs/tax.rf", "# source: test shop.test.js::takes tax\nflow tax\nin price 0..200\nout result = price * 7 / 100\n")
        self.adoption.next("a")
        self.assertTrue(self.adoption.check("shop.js:tax", "a", ["proofs/tax.rf", "--call", "shop.js:tax"]).get("accepted"))
        self.adoption.tests()
        self.assertLessEqual({9, 10, 11}, set(self.adoption.store.tests()["shop.test.js::takes tax"]["alone"]["lines"]["shop.js"]))


class Killed(Product):
    def test_nothing_of_a_killed_run_goes_on(self):
        said = self.root / "pid"
        endless = f"import os, pathlib, time; pathlib.Path({str(said)!r}).write_text(str(os.getpid())); time.sleep(60)"
        for stop in signal.SIGKILL, signal.SIGTERM:
            said.unlink(missing_ok=True)
            work = "import os, sys\nfrom agent.adopt import suites\nsuites.plain([sys.executable, '-c', sys.argv[1]], '.')\n"
            child = subprocess.Popen([sys.executable, "-c", work, endless], cwd=Path(__file__).resolve().parents[1])
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            self.until(lambda: said.exists() and said.read_text())
            pid = int(said.read_text())
            child.send_signal(stop)
            child.wait()
            self.until(lambda: self.gone(pid))

    def until(self, happens):
        for _ in range(400):
            if happens():
                return
            time.sleep(0.05)
        self.fail("it did not happen in 20 seconds")

    @staticmethod
    def gone(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def test_an_agent_that_dies_while_it_checks_loses_nothing(self):
        self.write("test_shop.py", "import time\ntime.sleep(0.3)\n" + TESTS)  # So that it dies before the last bug.
        self.adoption.begin([sys.executable, "-m", "unittest", "-q"])
        self.adoption.next("a", "shop.py:tax")
        self.write("proofs/tax.rf", GOOD)
        self.adoption.__exit__()
        work = ("import sys\nfrom agent.adopt.adoption import Adoption\n"
                "Adoption(sys.argv[1], sys.argv[2]).check('shop.py:tax', 'a', ['proofs/tax.rf', '--call', 'shop.py:tax'])\n")
        with tempfile.TemporaryDirectory() as temporary:
            child = subprocess.Popen([sys.executable, "-c", work, self.root, ENGINE], cwd=self.root, start_new_session=True,
                                     env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "TMPDIR": temporary},
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            state = sqlite3.connect(self.root / ".proof-harness/adopt/state.sqlite")
            self.addCleanup(state.close)
            for _ in range(1200):
                if (seen := state.execute("select count(*) from verdict").fetchone()[0]) or child.poll() is not None:
                    break
                time.sleep(0.05)
            child.send_signal(signal.SIGKILL)
            child.wait()
        self.assertEqual(child.returncode, -signal.SIGKILL)
        self.assertGreater(seen, 0)
        self.adoption.store = None
        self.assertEqual(self.adoption.status()["held"], {"shop.py:tax": "a"})
        self.assertGreaterEqual(state.execute("select count(*) from verdict").fetchone()[0], seen)
        with self.assertRaisesRegex(ValueError, "a"):
            self.adoption.next("b", "shop.py:tax")
        reply = self.adoption.check("shop.py:tax", "a", ["proofs/tax.rf", "--call", "shop.py:tax"])
        self.assertTrue(reply.get("accepted"), reply)
        self.assertEqual(len(json.loads((self.root / "proofs/proof.json").read_text())["flows"]), 1)


if __name__ == "__main__":
    unittest.main()


class Stalled(Product):
    """A busy machine can stop a run that no bug slowed down."""

    def test_only_a_run_that_stops_twice_is_a_noticed_bug(self):
        slow = self.root.parent / f"{self.root.name}-slow"
        self.addCleanup(slow.unlink, missing_ok=True)
        self.write("test_shop.py", f'''import pathlib, time, unittest
import shop


class Shop(unittest.TestCase):
    def test_label(self):
        slow = pathlib.Path({str(slow)!r})
        if slow.exists():
            slow.unlink()
            time.sleep(60)
        while shop.label(0) != "free":
            time.sleep(60)
''')
        self.adoption.begin([sys.executable, "-m", "unittest", "-q"])
        product = self.adoption.product(self.adoption.store)
        name, text = "test_shop.py::Shop::test_label", product.source["shop.py"].text
        with Bench(product, 1) as bench:
            place = bench.places[0]
            place.ready([name])
            place.limit = 3
            for before, after, noticed in (("RATE = 7", "RATE = 8", set()), ('"free"', '"fee"', {name})):
                slow.touch()
                self.assertEqual(place.failing([name], "shop.py", text.replace(before, after))[0], noticed)
            self.assertFalse(place.failing([name])[0])
            for results, noticed in ((["timed_out", "survived"], False), (["invalid", "caught"], True), (["invalid", "invalid"], None), (["timed_out", "timed_out"], True), (["caught"], True)):
                made = mock.Mock(stamp=0, **{"challenge.side_effect": results})
                with mock.patch.object(place, "rule", return_value=made):
                    self.assertIs(place.notices(mock.Mock(folder=self.root), "shop.py", text), noticed)
