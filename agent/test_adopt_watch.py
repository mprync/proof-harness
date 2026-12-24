import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from .adopt import suites, survey


class Case(unittest.TestCase):
    def product(self, files):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        return root

    def moment(self, files, command, expected):
        """Where each test asks for a value that is another in each run."""
        root = self.product(files)
        found = survey.survey(root, command)
        one, other = (suites.watched(command, root, found["sources"], found["tests"], "record").tests for _ in range(2))
        self.assertEqual(one.keys(), other.keys())
        self.assertEqual({t.ok for t in other.values()}, {True}, {n: t.why for n, t in other.items()})
        self.assertEqual({n.rpartition("::")[2].rpartition("#")[2].removeprefix("test_"): t.read[0][1] for n, t in other.items()
                          if t.read != one[n].read}, expected)

    def unseen(self, files, command, random, used):
        """Which tests draw values that differ between two runs, and which use a program that no watch can see into."""
        root = self.product(files)
        found = survey.survey(root, command)
        unseen = survey.unseen(root, found["programs"], found["sources"])
        one, other = (suites.watched(command, root, found["sources"], found["tests"], mode, unseen=unseen) for mode in ("judge", "record"))
        self.assertEqual({t.ok for t in other.tests.values()}, {True}, other.output)
        names = {n: n.rpartition("::")[2].rpartition("#")[2].removeprefix("test_") for n in other.tests}
        self.assertEqual({names[n]: other.tests[n].drew[0][1] for n in names if one.tests[n].drew != other.tests[n].drew}, random)
        self.assertEqual({names[n]: t.used for n, t in other.tests.items() if t.used}, used)


SHOP = '''RATE = 7


class Basket:
    def __init__(self):
        self.items = []

    def add(self, price):
        if price < 0:
            raise ValueError("below nothing")
        self.items.append(price)
        return tax(price)


def tax(price):
    return price * RATE // 100


def each(basket):
    for item in basket.items:
        yield item


def sign(user, password):
    return bool(password)
'''
SHOP_TEST = '''import unittest
import shop


class Shop(unittest.TestCase):
    def test_tax(self):
        self.assertEqual(shop.tax(200), 14)

    def test_add(self):
        basket = shop.Basket()
        self.assertEqual(basket.add(100), 7)
        self.assertEqual(list(shop.each(basket)), [100])
        with self.assertRaises(ValueError):
            basket.add(-1)

    def test_sign(self):
        self.assertTrue(shop.sign("someone@company.org", "hunter2"))

    def test_bad(self):
        self.assertEqual(shop.tax(100), 8)

    @unittest.skip("later")
    def test_later(self):
        pass


if __name__ == "__main__":
    unittest.main()
'''


class Python(Case):
    pythons = [sys.executable]
    if sys.version_info >= (3, 12) and shutil.which("python3.11"):
        pythons.append(shutil.which("python3.11"))

    def commands(self):
        for python in self.pythons:
            yield [python, "-m", "unittest", "-q"]
            if subprocess.run([python, "-c", "import pytest"], capture_output=True).returncode == 0:
                yield [python, "-m", "pytest", "-q", "-p", "no:cacheprovider"]

    def test_each_test_says_what_it_ran_and_called(self):
        root = self.product({"shop.py": SHOP, "test_shop.py": SHOP_TEST})
        for command in self.commands():
            with self.subTest(command):
                run = suites.watched(command, root, ["shop.py"], ["test_shop.py"], "record")
                tests = {name.rpartition("::")[2]: test for name, test in run.tests.items()}
                self.assertEqual({n: t.ok for n, t in tests.items()},
                                 {"test_tax": True, "test_add": True, "test_sign": True, "test_bad": False, "test_later": None}, run.output)
                self.assertEqual(tests["test_tax"].lines, {"shop.py": [15, 16]})
                self.assertIn(1, run.outside["lines"]["shop.py"])
                self.assertEqual(tests["test_tax"].calls, [{"function": ["shop.py", 15, "tax"], "in": {"price": 200}, "out": 14}])
                calls = {call["function"][2] + str(n): call for n, call in enumerate(tests["test_add"].calls)}
                self.assertEqual(list(calls), ["__init__0", "add1", "each2", "add3"])  # The product called tax itself.
                self.assertEqual(calls["add1"]["out"], 7)
                self.assertEqual(calls["add1"]["self after"], {"Basket#1": {"items": [100]}})
                self.assertEqual(calls["each2"]["yields"], [100])
                self.assertEqual((calls["add3"]["raises"], calls["add3"]["message"]), ("ValueError", "below nothing"))

    def test_a_decorated_function_is_the_one_that_was_called(self):
        root = self.product({"shop.py": "def logged(fn):\n    def inner(*args):\n        return fn(*args)\n    return inner\n\n\n"
                                        "@logged\ndef tax(price):\n    return price * 7 // 100\n",
                             "test_shop.py": "import shop, unittest\n\n\nclass Shop(unittest.TestCase):\n    def test_tax(self):\n"
                                             "        self.assertEqual(shop.tax(100), 7)\n"})
        for command in self.commands():
            with self.subTest(command):
                run = suites.watched(command, root, ["shop.py"], ["test_shop.py"], "record")
                self.assertEqual([c["function"][2] for c in run.tests["test_shop.py::Shop::test_tax"].calls], ["tax"])

    def test_secrets_are_left_out_and_counted(self):
        root = self.product({"shop.py": SHOP, "test_shop.py": SHOP_TEST})
        for command in self.commands():
            with self.subTest(command):
                run = suites.watched(command, root, ["shop.py"], ["test_shop.py"], "record")
                self.assertNotIn("hunter2", json.dumps(run._replace(output="")))
                self.assertNotIn("someone@", json.dumps(run._replace(output="")))
                test = run.tests["test_shop.py::Shop::test_sign"]
                self.assertEqual(test.left_out, {"password": 1, "an email address": 1})

    def test_only_the_chosen_tests_run(self):
        root = self.product({"shop.py": SHOP, "test_shop.py": SHOP_TEST, "test_other.py": "raise SystemExit('not loaded')"})
        for command in self.commands():
            with self.subTest(command):
                chosen = {"test_shop.py::Shop::test_tax"}
                run = suites.watched(command, root, ["shop.py"], ["test_shop.py", "test_other.py"], "judge", chosen)
                self.assertEqual({name: test.ok for name, test in run.tests.items()}, dict.fromkeys(chosen, True), run.output)

    def test_a_command_that_names_no_test_is_one_test(self):
        root = self.product({"shop.py": SHOP, "test_all.py": "import shop\nassert shop.tax(200) == 14\nprint('fine')\n"})
        run = suites.watched([sys.executable, "test_all.py"], root, ["shop.py"], ["test_all.py"], "record")
        test = run.tests[suites.WHOLE]
        self.assertTrue(test.ok)
        self.assertIn(16, test.lines["shop.py"])
        self.assertEqual(test.calls[0]["out"], 14)

    def test_a_program_that_a_test_starts_counts_for_the_test(self):
        root = self.product({"shop.py": SHOP + "\n\nif __name__ == '__main__':\n    print(tax(200))\n", "test_run.py": """import subprocess, sys, unittest


class Run(unittest.TestCase):
    def test_run(self):
        self.assertEqual(subprocess.run([sys.executable, "shop.py"], capture_output=True, text=True).stdout, "14\\n")
"""})
        run = suites.watched([sys.executable, "-m", "unittest"], root, ["shop.py"], ["test_run.py"], "cover")
        self.assertIn(16, run.tests["test_run.py::Run::test_run"].lines["shop.py"], run.output)

    def test_random_values_and_hidden_programs_are_seen(self):
        self.unseen({"shop.py": "import random\nimport subprocess\nimport uuid\n\n\ndef same(n): return n\ndef name(): return uuid.uuid4().hex\ndef pick(): return random.Random().choice([1, 2])\n"
                                "def label(n): return subprocess.run(f'sh label.sh {n}', shell=True, capture_output=True, text=True).stdout\ndef page(): return open('bill.j2').read()\n",
                     "label.sh": "echo $1\n", "bill.j2": "{{ x }}", "notes.md": "x", "Makefile": "all:\n", "main.go": "package main\nfunc main() {}\n",
                     "test_shop.py": """import os, random, secrets, subprocess, tempfile, time, unittest
from random import randint
import shop


class Shop(unittest.TestCase):
    def setUp(self): random.seed(os.environ.get("SEED"))
    def test_plain(self): shop.same(1)
    def test_seeded(self):
        random.seed(3)
        shop.same(randint(0, 1))
    def test_shared(self): shop.same(randint(0, 1))
    def test_own_seeded(self): shop.same(random.Random(4).random())
    def test_own(self): shop.same(random.Random().choice([0, 1]))
    def test_clock(self):
        random.seed(time.time())
        shop.same(random.random())
    def test_secret(self): shop.same(secrets.randbelow(2))
    def test_bytes(self): shop.same(os.urandom(1))
    def test_product(self): shop.pick()
    def test_identity(self): shop.name()
    def test_folder(self):
        with tempfile.TemporaryDirectory(): shop.same(1)
    def test_starts(self): self.assertEqual(shop.label(5), "5\\n")
    def test_reads(self): shop.page()
    def test_makes(self): subprocess.run(["make", "-n"], capture_output=True)
    def test_compiled(self): subprocess.run(["true", "main.go"])
    def test_document(self): open("notes.md").read()
"""}, [sys.executable, "-m", "unittest"],
                    dict(shared="test_shop.py:12", own="test_shop.py:14", clock="test_shop.py:17", secret="test_shop.py:18", bytes="test_shop.py:19", product="shop.py:8"),
                    dict(starts=["label.sh"], reads=["bill.j2"], makes=["Makefile"], compiled=["main.go"]))

    def test_values_of_the_moment_are_seen(self):
        files = {"shop.py": """import datetime as d, logging, os, time
from uuid import uuid4


class Point:
    def __eq__(self, other): return True
    def __hash__(self): return hash("a point")


def same(n): return n
def name(): return uuid4().hex
def stamp(): return d.datetime.now(d.timezone.utc)
def report(): logging.getLogger("shop").warning("sold")
""", "test_shop.py": """import datetime, functools, os, tempfile, time, unittest, uuid
from pathlib import Path
from time import time as clock
from unittest.mock import patch
import shop


class Shop(unittest.TestCase):
    def test_plain(self): shop.same(int(time.mktime(time.gmtime(5))))
    def test_clock(self): shop.same(clock())
    def test_local(self): shop.same(time.localtime().tm_sec)
    def test_text(self): shop.same(time.strftime("%Y"))
    def test_given(self): shop.same(time.strftime("%Y", time.gmtime(5)) + time.ctime(5))
    def test_today(self): shop.same(datetime.date.today())
    def test_process(self): shop.same(os.getpid())
    def test_hash(self): shop.same(hash("x"))
    def test_file(self):
        with open("/dev/urandom", "rb") as file: shop.same(file.read(1))
    def test_path(self): shop.same(os.path.exists("/dev/urandom"))
    def test_pathlib(self):
        with Path("/dev/random").open("rb") as file: shop.same(file.read(1))
    def test_identity(self): shop.same(uuid.uuid1())
    def test_product_identity(self): shop.name()
    def test_product_clock(self): shop.stamp()
    def test_frozen(self):
        with patch("time.time", lambda: 5): shop.same(time.time())
    def test_log(self): shop.report()
    def test_measures(self): shop.same(time.perf_counter() - time.monotonic() < 0)
    def test_folder(self):
        with tempfile.TemporaryDirectory(): shop.same(1)
    def test_number(self): shop.same(hash(5))
    def test_key(self): shop.same({shop.Point(): 1})
"""}
        expected = dict(clock=10, local=11, text=12, today=14, process=15, hash=16, file=18, pathlib=21, identity=22)
        for python in {sys.executable, shutil.which("python3.11") or sys.executable}:
            with self.subTest(python):
                old = {} if python == sys.executable else {"number": "test_shop.py:31"}  # Python 3.11 does not say of what.
                self.moment(files, [python, "-m", "unittest"], old | {
                    **{n: f"test_shop.py:{line}" for n, line in expected.items()}, "product_identity": "shop.py:11", "product_clock": "shop.py:12"})

    def test_the_watch_changes_nothing_for_other_programs(self):
        self.assertEqual(suites.plain([sys.executable, "-c", "print(1)"], os.getcwd())[2], "1\n")


CART = """RATE = 7
function tax(price) {
  return price * RATE / 100
}
class Basket {
  #items = []
  add(price, password) {
    if (price < 0) throw new RangeError("below nothing")
    this.#items.push(price)
    this.count = this.#items.length
    return tax(price)
  }
}
async function later(price) {
  await null
  return tax(price)
}
"""
CART_TEST = """
test("tax", () => assert.equal(tax(200), 14))
describe("basket", () => {
  it("adds", () => {
    const basket = new Basket()
    assert.equal(basket.add(100, "hunter2"), 7)
    assert.throws(() => basket.add(-1), RangeError)
    assert.ok(basket instanceof Basket)
  })
  it("waits", async () => assert.equal(await later(100), 7))
})
test("bad", () => assert.equal(tax(100), 8))
"""


@unittest.skipUnless(shutil.which("node"), "needs Node")
class Node(Case):
    def shapes(self):
        commonjs = 'const test = require("node:test"), { describe, it } = test, assert = require("node:assert")\n'
        yield {"cart.js": CART.replace("RATE = 7", "const RATE = 7") + "module.exports = { tax, Basket, later }\n",
               "cart.test.js": commonjs + 'const { tax, Basket, later } = require("./cart")\n' + CART_TEST}
        yield {"cart.mjs": CART.replace("RATE = 7", "const RATE = 7") + "export { tax, Basket, later }\n",
               "cart.test.mjs": 'import test, { describe, it } from "node:test"\nimport assert from "node:assert"\n'
                                'import { tax, Basket, later } from "./cart.mjs"\n' + CART_TEST}

    def test_each_test_says_what_it_ran_and_called(self):
        for files in self.shapes():
            source, tests = files
            for command in (["node", "--test"], ["node", tests]):
                with self.subTest(command, source=source):
                    run = suites.watched(command, self.product(files), [source], [tests], "record")
                    self.assertEqual({n.partition("::")[2]: t.ok for n, t in run.tests.items()},
                                     {"tax": True, "basket > adds": True, "basket > waits": True, "bad": False}, run.output)
                    tax = run.tests[f"{tests}::tax"]
                    self.assertEqual(tax.lines, {source: [2, 3, 4]})
                    self.assertEqual(tax.calls, [{"function": [source, 2, "tax"], "in": {"price": 200}, "out": 14}])
                    adds = run.tests[f"{tests}::basket > adds"]
                    self.assertEqual([c["function"][1:] for c in adds.calls], [[5, "Basket"], [7, "add"], [7, "add"]])
                    self.assertEqual((adds.calls[1]["out"], adds.calls[1]["this after"]), (7, {"Basket#1": {"count": 1}}))
                    self.assertEqual((adds.calls[2]["raises"], adds.calls[2]["message"]), ("RangeError", "below nothing"))
                    self.assertEqual(adds.left_out, {"password": 1})
                    self.assertEqual(run.tests[f"{tests}::basket > waits"].calls[0]["out"], 7)

    def test_random_values_and_hidden_programs_are_seen(self):
        self.unseen({"shop.js": "const { randomUUID } = require('node:crypto')\nexports.same = n => n\nexports.name = () => randomUUID()\nexports.pick = () => Math.random() < 0.5\n",
                     "label.sh": "echo $1\n", "bill.ejs": "<%= x %>", "package.json": '{"scripts": {"label": "sh label.sh"}}', "shop.test.mjs": """import test from "node:test"
import crypto, { randomInt } from "node:crypto"
import { exec, execSync, spawn, spawnSync } from "node:child_process"
import { mkdtempSync, readFileSync, rmSync } from "node:fs"
import { readFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { promisify } from "node:util"
import shop from "./shop.js"
test("plain", () => shop.same(1))
test("math", () => shop.same(Math.random()))
test("int", () => shop.same(randomInt(2)))
test("web", () => shop.same(globalThis.crypto.getRandomValues(new Uint8Array(1))))
test("product", () => shop.pick())
test("identity", () => shop.name())
test("folder", () => rmSync(mkdtempSync(`${tmpdir()}/rf-test-`), { recursive: true }))
test("shell", () => execSync("sh label.sh 5"))
test("later", () => promisify(exec)("sh label.sh 5"))
test("spawned", (t, done) => { spawn("sh", ["label.sh"]).on("close", () => done()) })
test("npm", () => { spawnSync("npm", ["--version"]) })
test("reads", () => readFileSync("bill.ejs"))
test("promised", async () => { await readFile(new URL("bill.ejs", import.meta.url)) })
"""}, ["node", "--test"], dict(math="shop.test.mjs:10", int="shop.test.mjs:11", web="shop.test.mjs:12", product="shop.js:4"),
                    dict(shell=["label.sh"], later=["label.sh"], spawned=["label.sh"], npm=["package.json"], reads=["bill.ejs"], promised=["bill.ejs"]))

    def test_values_of_the_moment_are_seen(self):
        self.moment({"shop.js": "const { randomUUID } = require('node:crypto')\nexports.same = n => n\nexports.name = () => randomUUID()\nexports.stamp = () => new Date()\n",
                     "shop.test.mjs": """import test, { mock } from "node:test"
import assert from "node:assert"
import { readFileSync, openSync, readSync } from "node:fs"
import shop from "./shop.js"
test("plain", () => shop.same(new Date(5).getTime() + Date.UTC(2020)))
test("now", () => shop.same(Date.now()))
test("date", () => shop.same(new Date().getDay()))
test("text", () => shop.same(Date()))
test("process", () => shop.same(process.pid))
test("web", () => shop.same(crypto.randomUUID()))
test("file", () => readSync(openSync("/dev/urandom"), Buffer.alloc(1)))
test("identity", () => shop.name())
test("product", () => shop.stamp())
test("kind", () => { class Day extends Date {}; assert(new Day(5) instanceof Date); assert(new Date(5).constructor === Date); assert.equal(typeof Date(), "string") })
test("frozen", () => { mock.timers.enable({ apis: ["Date"], now: 5 }); shop.same(Date.now()); mock.timers.reset() })
"""}, ["node", "--test"], {**{n: f"shop.test.mjs:{line}" for n, line in dict(now=6, date=7, text=8, process=9, web=10, file=11, kind=14).items()},
                          "identity": "shop.js:3", "product": "shop.js:4"})

    def test_a_runner_may_import_a_commonjs_test(self):
        files = {**next(self.shapes()), "run.mjs": 'await import("./cart.test.js")\n'}
        run = suites.watched(["node", "run.mjs"], self.product(files), ["cart.js"], ["cart.test.js"], "record")
        self.assertEqual(run.tests["?::tax"].calls, [{"function": ["cart.js", 2, "tax"], "in": {"price": 200}, "out": 14}], run.output)

    def test_only_the_files_of_chosen_tests_run(self):
        files = {**next(self.shapes()), "other.test.js": 'throw new Error("loaded")\n'}
        run = suites.watched(["node", "--test"], self.product(files), ["cart.js"], ["cart.test.js", "other.test.js"], "judge", {"cart.test.js::tax"})
        self.assertEqual({n: t.ok for n, t in run.tests.items()}, {"cart.test.js::tax": True}, run.output)

    def test_a_test_file_without_a_framework_is_one_test(self):
        files = {"cart.js": CART.replace("RATE = 7", "const RATE = 7") + "module.exports = { tax }\n",
                 "cart.test.js": 'require("node:assert").equal(require("./cart").tax(200), 14)\n'}
        run = suites.watched(["node", "--test"], self.product(files), ["cart.js"], ["cart.test.js"], "record")
        self.assertEqual({n: (t.ok, t.calls[0]["out"]) for n, t in run.tests.items()}, {"cart.test.js": (True, 14)}, run.output)


TILL = """RATE = 7

def tax(price)
  price * RATE / 100
end

class Basket
  attr_reader :items

  def initialize
    @items = []
  end

  def add(price, password: nil)
    raise ArgumentError, "below nothing" if price < 0
    @items << price
    tax(price)
  end

  def safe(price)
    add(price)
  rescue ArgumentError
    nil
  end
end
"""
TILL_TEST = """require "minitest/autorun"
require_relative "till"

class TillTest < Minitest::Test
  def test_tax = assert_equal(14, tax(200))
  def test_bad = assert_equal(8, tax(100))

  def test_add
    basket = Basket.new
    assert_equal 7, basket.add(100, password: "hunter2")
    assert_raises(ArgumentError) { basket.add(-1) }
    assert_nil basket.safe(-1)
  end
end
"""


@unittest.skipUnless(shutil.which("ruby") and subprocess.run(["ruby", "-rminitest", "-e", ""], capture_output=True).returncode == 0,
                     "needs Ruby with Minitest")
class Ruby(Case):
    def test_each_test_says_what_it_ran_and_called(self):
        root = self.product({"till.rb": TILL, "test_till.rb": TILL_TEST})
        run = suites.watched(["ruby", "test_till.rb"], root, ["till.rb"], ["test_till.rb"], "record")
        tests = {n.rpartition("#")[2]: t for n, t in run.tests.items()}
        self.assertEqual({n: t.ok for n, t in tests.items()}, {"test_tax": True, "test_bad": False, "test_add": True}, run.output)
        self.assertEqual(tests["test_tax"].lines, {"till.rb": [3, 4]})
        self.assertEqual((tests["test_tax"].calls[0]["in"], tests["test_tax"].calls[0]["out"]), ({"price": 200}, 14))
        calls = tests["test_add"].calls
        self.assertEqual([c["function"][2] for c in calls], ["initialize", "add", "add", "safe"])
        self.assertEqual((calls[1]["out"], calls[1]["self after"]), (7, {"Basket#1": {"@items": [100]}}))
        self.assertEqual(calls[1]["in"]["password"], {"left out": "password"})
        self.assertEqual((calls[2]["raises"], calls[2]["message"]), ("ArgumentError", "below nothing"))
        self.assertEqual(calls[3].get("out", "missing"), None)

    def test_random_values_and_hidden_programs_are_seen(self):
        self.unseen({"shop.rb": "require 'securerandom'\ndef same(n) = n\ndef ident = SecureRandom.uuid\ndef pick = [1, 2].sample\n", "label.sh": "echo $1\n", "bill.erb": "<%= 1 %>",
                     "test_shop.rb": """require "minitest/autorun"; require "minitest/mock"
require "open3"
require "tmpdir"
require_relative "shop"
class ShopTest < Minitest::Test
  def test_plain = same(1)
  def test_shared = same(rand(2))
  def test_mixed = same([1, 2].shuffle)
  def test_mixed_seeded = same([1, 2].shuffle(random: Random.new(3)))
  def test_own_seeded = same(Random.new(3).rand(2))
  def test_own = same(Random.new.rand(2))
  def test_secret = same(SecureRandom.random_number(2))
  def test_product = pick
  def test_identity = ident
  def test_folder = Dir.mktmpdir { same(1) }
  def test_stub = Random.stub(:rand, 1) { File.stub(:read, "") { same(Random.rand(2)) } }
  def test_shell = assert(system("sh label.sh 5", out: File::NULL))
  def test_ticks = `sh label.sh 5`
  def test_open3 = Open3.capture2("sh", "label.sh", "5")
  def test_reads = File.read("bill.erb")
  def test_opens = open("bill.erb") { |f| f.read }
end
"""}, ["ruby", "test_shop.rb"], dict(shared="test_shop.rb:7", mixed="test_shop.rb:8", own="test_shop.rb:11", secret="test_shop.rb:12", product="shop.rb:4"),
                    dict(shell=["label.sh"], ticks=["label.sh"], open3=["label.sh"], reads=["bill.erb"], opens=["bill.erb"]))

    def test_values_of_the_moment_are_seen(self):
        self.moment({"shop.rb": "require 'date'\nrequire 'securerandom'\ndef same(n) = n\ndef ident = SecureRandom.uuid\ndef stamp = Time.now\n",
                     "test_shop.rb": """require "minitest/autorun"
require "logger"
require "tmpdir"
require_relative "shop"
class ShopTest < Minitest::Test
  def test_plain = same(Time.at(5))
  def test_clock = same(Time.now.to_i)
  def test_real = same(Process.clock_gettime(Process::CLOCK_REALTIME))
  def test_measures = same(Process.clock_gettime(Process::CLOCK_MONOTONIC) > 0)
  def test_today = same(Date.today)
  def test_process = same(Process.pid)
  def test_dollar = same(1)
  def test_file = same(File.read("/dev/urandom", 1))
  def test_identity = ident
  def test_product = stamp
  def test_frozen = Time.stub(:now, Time.at(5)) { same(Time.now) }
  def test_log = Logger.new(File::NULL).warn("sold")
  def test_folder = Dir.mktmpdir { same(1) }
end
""".replace('autorun"', 'autorun"; require "minitest/mock"', 1)}, ["ruby", "test_shop.rb"], {
    **{n: f"test_shop.rb:{line}" for n, line in dict(clock=7, real=8, today=10, process=11, file=13).items()}, "identity": "shop.rb:4", "product": "shop.rb:5"})

    def test_only_the_chosen_tests_run(self):
        root = self.product({"till.rb": TILL, "test_till.rb": TILL_TEST})
        chosen = {"test_till.rb::TillTest#test_tax"}
        run = suites.watched(["ruby", "test_till.rb"], root, ["till.rb"], ["test_till.rb"], "judge", chosen)
        self.assertEqual({n: t.ok for n, t in run.tests.items()}, dict.fromkeys(chosen, True), run.output)


if __name__ == "__main__":
    unittest.main()
