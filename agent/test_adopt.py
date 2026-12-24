import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from .adopt.adoption import Adoption, cites
from .adopt.command import main
from .test_folders import until

ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", Path(__file__).resolve().parent.parent / "target/release/proof-harness")).resolve()

SHOP = '''RATE = 7


def tax(price):
    if price < 0:
        raise ValueError("below nothing")
    return part(price * RATE)


def part(n):
    return n // 100


def label(n):
    return "free" if n == 0 else "paid"
'''
TESTS = '''import unittest
import shop


class Shop(unittest.TestCase):
    def test_tax(self):
        self.assertEqual(shop.tax(200), 14)
        self.assertEqual(shop.tax(0), 0)
        self.assertEqual(shop.tax(199), 13)

    def test_below(self):
        with self.assertRaises(ValueError):
            shop.tax(-1)

    def test_label(self):
        self.assertEqual([shop.label(0), shop.label(1)], ["free", "paid"])
'''
GOOD = '''# source: test test_shop.py::Shop::test_tax
flow tax
in price -2..300
fails price < 0 "ValueError"
out result = price * 7 / 100
'''


class Product(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.write("shop.py", SHOP)
        self.write("test_shop.py", TESTS)
        self.adoption = Adoption(self.root, ENGINE)
        self.addCleanup(self.adoption.__exit__)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)

    def write(self, name, text):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(text)


class Moves(Product):
    def begin(self):
        reply = self.adoption.begin([sys.executable, "-m", "unittest", "-q"])
        self.assertEqual(reply["status"], "pass", reply)
        return reply

    def check(self, piece, rule, *how, agent="a", file="proofs/tax.rf"):
        self.write(file, rule)
        return self.adoption.check(piece, agent, [file, *(how or ("--call", "shop.py:tax"))])

    def test_a_product_moves_piece_by_piece(self):
        reply = self.begin()
        self.assertEqual((reply["tests"], reply["pieces"]), (dict(passing=3, failing=0, skipped=0), 2))
        piece = self.adoption.next("a", "shop.py:tax")
        self.assertIn("RATE = 7", piece["around"])
        self.assertEqual(piece["calls"][0], {"in": {"price": -1}, "raises": "ValueError", "message": "below nothing"})
        self.assertLess(len(json.dumps(piece)), 6000)
        reply = self.check("shop.py:tax", GOOD)
        self.assertTrue(reply.get("accepted"), reply)
        self.assertEqual(self.adoption.next("a")["piece"], "shop.py:label")
        label = ("shop.py:label", '# source: test test_shop.py::Shop::test_label\nflow label\nin n 0..3\n'
                                  'out result = if(n == 0, "free", "paid")\n', "--call", "shop.py:label")
        self.assertEqual(self.check(*label)["why"], "rule taken")
        self.write("proofs/tax.rf", GOOD)
        reply = self.check(*label, file="proofs/label.rf")
        self.assertTrue(reply.get("accepted"), reply)
        self.assertIsNone(self.adoption.next("a")["piece"])
        reply = self.adoption.tests()
        self.assertEqual(reply["tests_that_can_go"], [f"test_shop.py::Shop::test_{n}" for n in ("below", "label", "tax")], reply)
        self.assertEqual(self.adoption.status()["tests that can go"], reply["tests_that_can_go"])
        self.write("proofs/tax.rf", "changed")
        self.assertNotIn("tests that can go", self.adoption.status())
        self.assertEqual((self.root / "shop.py").read_text(), SHOP)

    def test_a_shared_function_that_the_rules_leave_out_becomes_a_piece(self):
        product = "def low(n):\n    return part(n) + 5\n\n\ndef high(n):\n    return part(n) + 7\n\n\ndef part(n):\n    return n // 100\n"
        self.write("shop.py", product)
        self.write("test_shop.py", "import unittest\nimport shop\n\n\nclass Shop(unittest.TestCase):\n    def test_both(self):\n        self.assertEqual((shop.low(200), shop.high(200)), (7, 9))\n")
        self.begin()
        for name, more in ("low", 5), ("high", 7):
            self.adoption.next("a", f"shop.py:{name}")
            reply = self.check(f"shop.py:{name}", f"# source: test test_shop.py::Shop::test_both\nflow {name}\nin n 0..50\nout sum = {more}\n",
                               "--call", f"shop.py:{name}", file=f"proofs/{name}.rf")
            self.assertTrue(reply.get("accepted"), reply)
        reply = self.adoption.tests()
        self.assertEqual((reply["tests_that_can_go"], reply["new_pieces"]), ([], ["shop.py:part"]))
        self.write("shop.py", product + "\n")
        self.begin()
        self.assertEqual(self.adoption.next("a")["piece"], "shop.py:part")
        reply = self.check("shop.py:part", "# source: test test_shop.py::Shop::test_both\nflow part\nin n 0..300\nout hundreds = n / 100\n",
                           "--call", "shop.py:part", file="proofs/part.rf")
        self.assertTrue(reply.get("accepted"), reply)
        self.assertEqual(self.adoption.recheck()["accepted_again"], ["shop.py:high", "shop.py:low"])
        self.assertEqual(self.adoption.tests()["can go"], 1)

    def refused(self, rule, *how, **more):
        reply = self.check("shop.py:tax", rule, *how, **more)
        self.assertFalse(reply.get("accepted"), reply)
        self.assertEqual(self.adoption.status()["pieces"]["done"], 0)
        return reply["why"], reply

    def test_a_rule_that_does_not_do_the_job_is_refused_for_its_own_reason(self):
        self.begin()
        self.adoption.next("a", "shop.py:tax")
        why, reply = self.refused(GOOD.replace("7 / 100", "8 / 100"))
        self.assertEqual(why, "disagrees")
        self.assertIn('"expected"', reply["reason"])
        self.write("proofs/copy.py", "def tax(price):\n    if price < 0:\n        raise ValueError()\n    return price * 7 // 100\n")
        self.assertEqual(self.refused(GOOD, "--call", "proofs/copy.py:tax")[0], "not run")
        self.write("proofs/loud.py", "import sys\nsys.path.insert(0, __file__.rpartition('/')[0] + '/..')\nimport shop\n\n\ndef tax(price):\n"
                                         "    try:\n        shop.tax(price)\n    except ValueError:\n        pass\n    return 1\n")
        self.assertEqual(self.refused("# source: observed\nflow tax\nin price -2..300\nout ran = 1\n", "--call", "proofs/loud.py:tax")[0], "asserts nothing")
        why, reply = self.refused(GOOD.replace("-2..300", "0..50"))
        self.assertEqual(why, "weaker")
        self.assertIn(dict(file="shop.py", line=5, before="if price < 0:", after="if False:", noticed_by=["test_shop.py::Shop::test_below"]), reply["missed"])

    def test_a_rule_says_where_its_values_come_from(self):
        self.begin()
        self.adoption.next("a", "shop.py:tax")
        rule = GOOD.partition("\n")[2]
        self.write("prices.md", "The tax is 7 %.\n\n")
        for source in ("", "# source: test test_shop.py::Shop::test_none\n", "# source: test test_shop.py::Shop::test_label\n",
                       "# source: document README.md:3\n", "# source: document shop.py:7\n", "# source: document test_shop.py:7\n",
                       "# source: document proofs/tax.rf:1\n", "# source: document ./ph/../shop.py:7\n", "# source: document prices.md:2\n", '# source: person ""\n', "# source: guess\n"):
            with self.subTest(source):
                self.assertEqual(self.refused(source + rule)[0], "no source")
        self.assertTrue(self.check("shop.py:tax", "# source: document prices.md:1\n" + rule).get("accepted"))

    def test_a_rule_neither_reads_the_source_nor_needs_the_tests(self):
        self.begin()
        self.adoption.next("a", "shop.py:tax")
        start = "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parents[1]))\nimport shop\n\n\ndef tax(price):\n    shop.tax(7)\n"
        rule = "# source: observed\nflow tax\nin price 0..2\nout ran = 1\n"
        code = SHOP.partition("def tax")[2].partition("def part")[0].count("\n")
        for text in (f"    return int(Path(shop.__file__).stat().st_size == {len(SHOP)})\n",
                     f"    import inspect\n    return int(inspect.getsource(shop.tax).count('\\n') == {code - 2})\n",
                     "    names = shop.tax.__code__\n    return int((names.co_names, names.co_varnames, names.co_nlocals) == (('ValueError', 'part', 'RATE'), ('price',), 1))\n"):
            with self.subTest(text):
                self.write("proofs/till.py", start + text)
                self.assertEqual(self.refused(rule, "--call", "proofs/till.py:tax")[0], "reads the source")
        self.write("proofs/till.py", start + "    import test_shop\n    return int(len(vars(test_shop.Shop)) > 2)\n")
        self.assertEqual(self.refused(rule, "--call", "proofs/till.py:tax")[0], "needs the tests")

    def test_a_rule_that_the_manifest_no_longer_holds_is_not_accepted(self):
        self.begin()
        self.adoption.next("a", "shop.py:tax")
        self.assertTrue(self.check("shop.py:tax", GOOD).get("accepted"))
        manifest = self.root / "proofs/proof.json"
        kept = manifest.read_text()
        self.assertEqual(json.loads(kept)["flows"][0]["count"], 303)
        self.assertEqual(self.adoption.tests()["can go"], 2)
        weak = json.loads(kept)
        weak["flows"][0].update(count=1)
        for text in (json.dumps(weak), '{"version": 1, "global": [], "flows": []}', "no JSON", None):
            with self.subTest(text):
                manifest.write_text(text) if text else manifest.unlink()
                self.assertEqual(list(self.adoption.status()["check again"]), ["shop.py:tax"])
                self.assertEqual(self.adoption.tests()["can go"], 0)
        manifest.write_text(kept)
        self.assertEqual(self.adoption.tests()["can go"], 2)
        manifest.unlink()
        self.assertIn("not listed", self.adoption.recheck()["refused"]["shop.py:tax"])
        reply = self.adoption.status()
        self.assertEqual((reply["pieces"]["done"], reply["bugs"]["noticed_by_rules"]), (0, 0))

    def test_a_rule_over_every_text_is_sampled_in_a_manifest_of_its_own(self):
        self.write("shop.py", 'def name(text):\n    if len(text) > 3:\n        return text[:3]\n    return text\n')
        self.write("test_shop.py", "import unittest\nimport shop\n\n\nclass Shop(unittest.TestCase):\n    def test_name(self):\n"
                                   "        self.assertEqual([shop.name(t) for t in ('', 'abc', 'abcd')], ['', 'abc', 'abc'])\n")
        self.begin()
        self.adoption.next("a")
        rule = "# source: test test_shop.py::Shop::test_name\nflow name\nin text any text\nout short = if(len(text) > 3, slice(text, 0, 3), text)\n"
        reply = self.check("shop.py:name", rule, "--call", "shop.py:name", file="proofs/name.rf")
        self.assertEqual((reply.get("accepted"), reply.get("coverage")), (True, "sampled"), reply)
        self.assertEqual([f.name for f in (self.root / "proofs").glob("*.json")], ["sampled.json"])
        reply = self.adoption.tests()
        self.assertEqual((reply["can go"], reply["instead"]), (1, ["ph check proofs/sampled.json"]), reply)
        self.assertEqual(self.adoption.status()["only sampled"], ["shop.py:name"])

    def test_tests_that_changed_since_the_first_plan_are_listed(self):
        self.begin()
        self.assertNotIn("tests changed since the first plan", self.adoption.status())
        weaker = TESTS.replace("        self.assertEqual(shop.tax(199), 13)\n", "")
        self.write("test_shop.py", weaker)
        self.begin()
        self.begin()
        self.assertEqual(self.adoption.status()["tests changed since the first plan"], {"test_shop.py": "changed"})
        self.write("test_shop.py", TESTS.replace("test_below", "tried_below"))
        self.begin()
        self.assertEqual(self.adoption.status()["tests changed since the first plan"],
                         {"test_shop.py": "changed", "test_shop.py::Shop::test_below": "no longer runs"})
        self.write("test_shop.py", TESTS)
        self.begin()
        self.assertNotIn("tests changed since the first plan", self.adoption.status())

    def test_a_random_test_decides_nothing(self):
        self.write("test_shop.py", TESTS + "\n    def test_any(self):\n        import random\n        price = random.randrange(10 ** 6)\n"
                                           "        self.assertEqual(shop.tax(price), 8 if price == 5 else price * 7 // 100)\n")
        self.begin()
        self.adoption.next("a", "shop.py:tax")
        reply = self.check("shop.py:tax", GOOD)
        self.assertEqual((reply.get("accepted"), list(reply["random tests"])), (True, ["test_shop.py::Shop::test_any"]), reply)
        reply = self.adoption.tests()
        self.assertEqual(reply["tests_that_can_go"], [f"test_shop.py::Shop::test_{n}" for n in ("below", "tax")])
        self.assertIn("random values", reply["tests_that_stay"]["test_shop.py::Shop::test_any"])

    def test_a_killed_command_leaves_no_folder(self):
        ready = self.root.parent / f"{self.root.name}.ready"
        self.addCleanup(ready.unlink, missing_ok=True)
        self.write("test_shop.py", f"import pathlib, sys, time\nif 'proof_harness_watch' in sys.modules:\n    pathlib.Path({str(ready)!r}).touch()\n    time.sleep(60)\n")
        room = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = {**os.environ, "TMPDIR": str(room), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        run = subprocess.Popen([sys.executable, "-c", "import os, signal, sys\nfrom agent.adopt.adoption import Adoption\nAdoption('.', None).begin([sys.executable, '-m', 'unittest'])"],
                               env=env, start_new_session=True)
        self.assertTrue(until(ready.exists))
        os.killpg(run.pid, signal.SIGKILL)
        run.wait()
        self.assertTrue([*room.rglob("*")])
        subprocess.run([sys.executable, "-c", "from agent.folders import Run\nRun().remove()"], env=env, check=True)
        self.assertEqual([f for f in room.rglob("*") if f.parent != room or not f.name.startswith("rf")], [])

    def test_a_product_that_changes_while_a_rule_is_checked_is_refused(self):
        from .adopt import adoption
        self.begin()
        self.adoption.next("a", "shop.py:tax")
        judge = adoption.judge

        def change(store, *rest):
            self.write("shop.py", SHOP + "\n")
            return judge(store, *rest)

        with unittest.mock.patch.object(adoption, "judge", change):
            self.assertEqual(self.refused(GOOD)[0], "product changed")
        self.assertIn("changed", self.adoption.status())
        with self.assertRaisesRegex(ValueError, "changed"):
            self.adoption.next("a")

    def test_two_agents_never_hold_one_piece(self):
        self.begin()
        held = [self.adoption.next(name)["piece"] for name in ("a", "b", "c")]
        self.assertEqual(sorted(held[:2]), ["shop.py:label", "shop.py:tax"])
        self.assertIsNone(held[2])
        self.assertEqual(self.adoption.next("a")["piece"], held[0])  # As after a restart.
        with self.assertRaisesRegex(ValueError, "held by a"):
            self.adoption.next("c", held[0])
        with self.assertRaisesRegex(ValueError, "held by a, not by b"):
            self.check(held[0], GOOD, agent="b")

    def test_a_piece_is_free_again_an_hour_after_its_agent_stopped(self):
        from .adopt import store
        self.begin()
        first = self.adoption.next("a")["piece"]
        now = store.time.time()
        with unittest.mock.patch.object(store.time, "time", lambda: now + 3700):
            self.assertEqual(self.adoption.next("b")["piece"], first)
        with self.assertRaisesRegex(ValueError, "held by b"):
            self.check(first, GOOD)

    def test_a_test_whose_values_differ_from_run_to_run_stays(self):
        self.write("shop.py", SHOP.replace("def label(n):", "def label(n, at=None):"))
        self.write("test_shop.py", TESTS.replace("import unittest\n", "import random, socket, subprocess, sys, tempfile, time, unittest\n") + """
    def test_order(self):
        for word in {"a", "b", "c", "d", "e", "f"}:
            self.assertEqual(shop.label(ord(word)), "paid")

    def test_child(self):
        n = subprocess.check_output([sys.executable, "-c", "import os; print(os.getpid())"])
        self.assertEqual(shop.label(int(n)), "paid")

    def test_place(self):
        with tempfile.NamedTemporaryFile() as file, socket.create_server(("localhost", 0)) as server:
            port = server.getsockname()[1]
            self.assertEqual(shop.label(1, file.name), "paid")
            self.assertEqual(shop.label(1, {"b", "a", "c", "d"}), "paid")
            self.assertEqual(shop.label(1, f"http://localhost:{port}/x"), "paid")

    def test_clock(self):
        self.assertEqual(shop.label(int(time.time())), "paid")


for n in random.sample(range(10 ** 9), 2):
    setattr(Shop, f"test_any_{n}", lambda self, n=n: self.assertEqual(shop.label(n), "paid"))
""")
        self.assertEqual(self.begin()["tests"]["passing"], 9)
        self.adoption.next("a", "shop.py:label")
        reply = self.check("shop.py:label", '# source: test test_shop.py::Shop::test_label\nflow label\nin n 0..3\n'
                           'out result = if(n == 0, "free", "paid")\n', "--call", "shop.py:label", file="proofs/label.rf")
        self.assertTrue(reply.get("accepted"), reply)
        reply = self.adoption.tests()
        self.assertEqual(reply["tests_that_can_go"], ["test_shop.py::Shop::test_label", "test_shop.py::Shop::test_place"], reply)
        why = {n.rpartition("::")[2].removeprefix("test_"): reason for n, reason in reply["tests_that_stay"].items()}
        for name, reason in dict(order="differ from run to run|the same values in each run", child="differ from run to run|the same values in each run",
                                 clock="such as the time, .*test_shop.py:3").items():
            self.assertRegex(why[name], reason)
        self.assertEqual([("its name changes too" in reason) for n, reason in why.items() if n.startswith("any")], [True, True])
        self.assertNotIn("no longer runs", json.dumps(self.adoption.status()))

    def test_a_failing_test_stops_its_piece_with_a_question(self):
        self.write("test_shop.py", TESTS.replace("(199), 13", "(199), 14"))
        self.begin()
        asked = self.adoption.status()["questions"]
        self.assertIn("test_tax fails on the product", asked["shop.py:tax"])
        self.assertEqual(self.adoption.next("a")["piece"], "shop.py:label")
        self.adoption.ask("shop.py:label", "a", "Is one paid?")
        self.assertIsNone(self.adoption.next("a")["piece"])
        self.adoption.answer("shop.py:label", "Yes.")
        self.assertIn("Is one paid? Answer: Yes.", self.adoption.next("a")["note"])
        self.adoption.leave("shop.py:label", "a", "a person looks at it")
        self.assertEqual(self.adoption.status()["cannot move"], {"shop.py:label": "a person looks at it"})

    def test_rules_may_share_a_helper_and_are_checked_again_when_it_changes(self):
        self.begin()
        self.adoption.next("a", "shop.py:tax")
        helper = "import pathlib, sys\nsys.path.insert(0, str(pathlib.Path(__file__).parent.parent))\nfrom shop import label, tax\n"
        self.write("proofs/helper.py", helper)
        self.assertTrue(self.check("shop.py:tax", GOOD, "--call", "proofs/helper.py:tax").get("accepted"))
        self.adoption.next("a")
        self.write("proofs/helper.py", helper + "# Changed.\n")
        reply = self.check("shop.py:label", '# source: test test_shop.py::Shop::test_label\nflow label\nin n 0..3\nout result = if(n == 0, "free", "paid")\n',
                           "--call", "proofs/helper.py:label", file="proofs/label.rf")
        self.assertEqual(list(reply["check again"]), ["shop.py:tax"])
        self.begin()  # Whoever holds a piece keeps it.
        self.assertEqual(self.adoption.next("a")["reason"], "no piece is left. Run `ph adopt tests` to see which tests can go")
        self.assertEqual(self.adoption.recheck(), dict(status="pass", accepted_again=["shop.py:tax"], refused={}))

    def test_a_parametrised_test_is_named_with_or_without_its_case(self):
        self.assertEqual([cites(a, "t.py::test_a[1-2]") for a in ("t.py::test_a[1-2]", "t.py::test_a", "t.py::test_a[1]", "t.py::test")], [True, True, False, False])

    def test_nothing_private_is_kept(self):
        self.write("shop.py", SHOP + "\n\ndef sign(password, note):\n    return note\n")
        key = "sk_" + "live_abcdefgh1234"  # In two parts, so that no scanner takes it for a real one.
        self.write("test_shop.py", TESTS + f"\n    def test_sign(self):\n        self.assertEqual(shop.sign('hunter2', '{key}'), '{key}')\n")
        self.assertEqual(self.begin()["left_out"], {"password": 1, "a key": 2})
        folder = self.root / ".proof-harness/adopt"
        self.assertEqual((folder.stat().st_mode & 0o777, (folder / "state.sqlite").stat().st_mode & 0o777), (0o700, 0o600))
        kept = b"".join(f.read_bytes() for f in folder.iterdir())
        self.assertNotIn(b"hunter2", kept)
        self.assertNotIn(key[:11].encode(), kept)


class Command(Product):
    """The same through the command line, where each command is a process of its own."""

    def tell(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(args, lambda: contextlib.nullcontext(ENGINE)), code, out.getvalue())
        self.assertEqual(out.getvalue().count("\n"), 1)
        return json.loads(out.getvalue())

    def test_the_whole_way(self):
        self.tell("next", "--agent", "a", code=2)
        self.assertEqual(self.tell("--jobs", "2", "--tests", sys.executable, "-m", "unittest", "-q")["pieces"], 2)
        self.assertEqual(self.tell("next", "--agent", "a", "shop.py:tax")["piece"], "shop.py:tax")
        self.write("proofs/tax.rf", GOOD.replace("300", "10"))
        call = "shop.py:tax", "--agent", "a", "--jobs", "1", "proofs/tax.rf", "--call", "shop.py:tax"
        self.assertEqual(self.tell("check", *call, code=1)["why"], "weaker")
        self.write("proofs/tax.rf", GOOD)
        self.assertTrue(self.tell("check", *call)["accepted"])
        self.assertTrue(self.tell("check", "shop.py:tax", "--jobs", "1")["accepted"])  # Again, as it was accepted.
        self.write("shop.py", SHOP + "\n")
        self.tell("--jobs", "1")
        self.assertEqual(self.tell("check", "--jobs", "1")["accepted_again"], ["shop.py:tax"])
        self.write("shop.py", SHOP.replace("n // 100", "n // 100 + (n == 1750)"))
        self.tell("--jobs", "1")
        self.assertIn("disagrees", self.tell("check", "--jobs", "1", code=1)["refused"]["shop.py:tax"])
        self.write("shop.py", SHOP)
        self.tell("--jobs", "1")
        self.assertIn("refused", self.tell("next", "--agent", "a", "shop.py:tax")["note"])
        self.assertTrue(self.tell("check", *call)["accepted"])
        self.tell("next", "--agent", "b")
        self.tell("question", "shop.py:label", "--agent", "b", "Is", "it?")
        self.tell("answer", "shop.py:label", "Yes")
        self.tell("next", "--agent", "b")
        self.tell("leave", "shop.py:label", "--agent", "b", "nobody knows")
        self.assertEqual(self.tell("tests")["tests_that_can_go"], ["test_shop.py::Shop::test_below", "test_shop.py::Shop::test_tax"])
        self.assertEqual(self.tell("status")["pieces"], dict(open=0, held=0, asked=0, done=1, left=1))
        self.tell("nothing", code=2)
        self.tell("next", code=2)


if __name__ == "__main__":
    unittest.main()
