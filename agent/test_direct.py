"""Direct callers over the wire and through the engine. Each planted fault must never pass."""
from decimal import Decimal
from functools import cache
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from .manifest import call_plan
from . import plugins
from .project import STREAMS, Project, call_driver
from .test_values import ENGINE, ROOT, Case

# The parts that every build of PHP has. A distribution may package the rest separately.
PHP_PARTS = {"Core", "date", "hash", "json", "pcre", "random", "Reflection", "SPL", "standard"}
RUNTIMES = {".py": sys.executable, ".mjs": "node", ".ts": "node", ".rb": "ruby", ".php": "php"}
ACCOUNT = """flow account
in opening 0..1
steps 0..2
state balance = opening
do deposit amount 1..2
  set balance = balance + amount
  out balance = balance
do withdraw amount 1..2
  fails amount > balance "ShortError"
  set balance = balance - amount
  out balance = balance
  see count int
  check counted = count > 0
"""
ACCOUNTS = {
    ".py": """
class ShortError(Exception): pass
class Account:
    def __init__(self, opening): self.balance, self.count = opening, 0
    async def deposit(self, amount: int):
        print("noise"); self.count += 1; self.balance += amount
        return self.balance
    def withdraw(self, amount):
        self.count += 1
        if amount > self.balance: raise ShortError("short")
        self.balance -= amount
""", ".ts": """
class ShortError extends Error {}
export class Account {
  private balance: number;
  seen = 0;
  constructor(opening: number) { this.balance = opening; }
  async deposit(amount: number): Promise<number> {
    console.log("noise"); process.stdout.write("noise\\n"); this.seen++;
    return this.balance += amount;
  }
  withdraw(amount: number): void {
    this.seen++;
    if (amount > this.balance) throw new ShortError("short");
    this.balance -= amount;
  }
  count(): number { return this.seen; }
}
""", ".rb": """
class ShortError < StandardError; end
class Account
  attr_reader :balance, :count
  def initialize(opening) = (@balance, @count = opening, 0)
  def deposit(amount:)
    puts "noise"; STDOUT.puts "noise"; system "echo noise"
    @count += 1
    @balance += amount
  end
  def withdraw(amount)
    @count += 1
    raise ShortError, "short" if amount > balance
    @balance -= amount
    nil
  end
end
""", ".php": """noise <?php
class ShortError extends Exception {}
class Account {
    private int $seen = 0;
    public function __construct(public int $balance) {}
    public function deposit(int $amount): int {
        echo "noise"; fwrite(STDOUT, "noise"); system("echo noise");
        $this->seen++;
        return $this->balance += $amount;
    }
    public function withdraw(int $amount): void {
        $this->seen++;
        if ($amount > $this->balance) throw new ShortError("short");
        $this->balance -= $amount;
    }
    public function count(): int { return $this->seen; }
}
"""}
# Each function returns a value JSON has no notation for.
UNWRITABLE = {
    ".py": "def f(n): return object() if n else 0\n",
    ".mjs": "export const f = n => n ? new Date(NaN) : 0;\n",
    ".rb": "def f(n) = n == 0 ? 0 : Object.new\n",
    ".php": "<?php function f($n) { return $n ? NAN : 0; }\n",
}
LISTED = {
    ".py": "def f(n): return [n]\n",
    ".mjs": "export const f = n => [n];\n",
    ".rb": "def f(n) = [n]\n",
    ".php": "<?php function f($n) { return [$n]; }\n",
}
TWO = {
    ".py": "def f(a, b): return a\n",
    ".mjs": "export function f(a, b) { return a; }\n",
    ".rb": "def f(a, b) = a\n",
    ".php": "<?php function f($a, $b) { return $a; }\n",
}
# The helper is loaded, and the last one is only read.
HELPED = {
    ".py": ("import helper\ndef f(n): return n + helper.extra\n", "helper.py", "extra = 0\n"),
    ".mjs": ("import { extra } from './helper.mjs';\nexport const f = n => n + extra;\n",
             "helper.mjs", "export const extra = 0;\n"),
    ".rb": ("require_relative 'helper'\ndef f(n) = n + EXTRA\n", "helper.rb", "EXTRA = 0\n"),
}
READ = {
    ".py": "extra = int(open('extra.txt').read())\ndef f(n): return n + extra\n",
    ".mjs": "import { readFileSync } from 'node:fs';\nconst extra = +readFileSync('extra.txt', 'utf8');\n"
            "export const f = n => n + extra;\n",
    ".rb": "EXTRA = File.read('extra.txt').to_i\ndef f(n) = n + EXTRA\n",
}


@cache
def plain_php():
    """Options that take the functions of every optional extension away."""
    code = "echo json_encode(array_map('get_extension_funcs', array_combine($e = get_loaded_extensions(), $e)));"
    found = json.loads(subprocess.run(["php", "-r", code], check=True, capture_output=True).stdout)
    names = (name for part, names in found.items() if part not in PHP_PARTS for name in names or ())
    return "-d", "disable_functions=" + ",".join(names)


class Direct(Case):
    def each(self, sources):
        for suffix, source in sources.items():
            if shutil.which(RUNTIMES[suffix]):
                app = self.root / f"app{suffix}"
                app.write_text(source)
                yield app

    def flow(self, app, name="f", **call):
        return dict(worker=[RUNTIMES[app.suffix], app.name], call=dict(name=name, **call))

    def send(self, app, rule, rows, name="f", code=0, number=None, **call):
        """Speak the wire format without an engine."""
        flow = self.flow(app, name, **call)
        plan = call_plan(flow, rule) or call.get("input", "args")
        plugins.install(None)
        streams = STREAMS if app.suffix == ".php" else ()
        init = [call["init"]] if "init" in call else []
        options = plain_php() if app.suffix == ".php" else ()
        done = subprocess.run([*streams, flow["worker"][0], *options, call_driver(flow), app.name, name, plan, *init],
                              cwd=self.root, input=json.dumps(rows) + "\n", text=True, capture_output=True)
        self.assertEqual(done.returncode, code, done)
        if code:
            return done.stderr
        replies, kept = done.stdout.splitlines()
        self.assertIn("$kept", json.loads(kept))
        return json.loads(replies, parse_float=number, parse_int=number)

    def refused(self, app, rule, status="error", **options):
        self.rule.write_text(rule)
        return self.prove(self.project(self.flow(app), **options), status)


class Sequences(Direct):
    def test_each_row_starts_afresh_and_errors_keep_the_object(self):
        rows = [[1, [["deposit", 2], ["withdraw", 5], ["withdraw", 1]]], [0, []], [0, [["deposit", 1]]]]
        for app in self.each(ACCOUNTS):
            with self.subTest(app.suffix):
                short = {"$raised": "ShortError", "message": "short"}
                self.assertEqual(self.send(app, ACCOUNT, rows, "Account"),
                                 [[{"$return": 3}, short, {"balance": 2, "count": 3}], [], [{"$return": 1}]])

    def test_a_missing_method_or_wrong_parameters_stop_the_caller(self):
        for app in self.each(ACCOUNTS):
            with self.subTest(app.suffix):
                rows = [[0, [["deposit", 1]]]]
                self.assertIn("audit", self.send(app, ACCOUNT + "do audit\n  see count int\n", rows, "Account", 1))
                wide = ACCOUNT.replace("do withdraw amount 1..2", "do withdraw")
                self.assertIn("withdraw", self.send(app, wide, rows, "Account", 1))
                self.assertIn("Account", self.send(app, ACCOUNT, [[[["deposit", 1]]]], "Account", 1))

    def test_lists_and_records_are_values(self):
        rule = "flow basket\nsteps 0..1\ndo add items list(0..2, {\"code\":\"a\",\"count\":2} {\"code\":\"b\",\"count\":3})\n  out total = 0\n  out lines = 0\n"
        for app in self.each({
            ".py": """
from dataclasses import dataclass
@dataclass
class Line: code: str; count: int
class Basket:
    def add(self, items: list[Line]): return dict(total=sum(i.count for i in items), lines=items)
""", ".ts": """
type Line = { code: string, count: number };
export class Basket {
  add(items: Line[]) { return { total: items.reduce((n, i) => n + i.count, 0), lines: items }; }
}
""", ".rb": """
class Basket
  def add(items) = { total: items.sum { |i| i[:count] }, lines: items }
end
""", ".php": """<?php
class Basket {
    function add(array $items) { return ["total" => array_sum(array_column($items, "count")), "lines" => $items]; }
}
"""}):
            with self.subTest(app.suffix):
                lines = [{"code": "a", "count": 2}, {"code": "b", "count": 3}]
                self.assertEqual(self.send(app, rule, [[[["add", lines]]]], "Basket"), [[{"total": 5, "lines": lines}]])

    def test_an_observation_that_cannot_be_read_is_not_the_actions_error(self):
        rule = "flow a\nsteps 0..1\ndo go\n  fails true \"Broken\"\n  see size int\n"
        for app in self.each({
            ".py": "class A:\n def go(self): pass\n def size(self): raise type('Broken', (Exception,), {})('x')\n",
            ".mjs": "class Broken extends Error {}\nexport class A { go() {} size() { throw new Broken('x'); } }\n",
            ".rb": "class Broken < StandardError; end\nclass A\n def go = nil\n def size = raise(Broken, 'x')\nend\n",
            ".php": "<?php class Broken extends Exception {}\n"
                    "class A { function go() {} function size() { throw new Broken('x'); } }\n",
        }):
            with self.subTest(app.suffix):
                [[entry]] = self.send(app, rule, [[[["go"]]]], "A")
                self.assertEqual(list(entry), ["size"])
                self.assertIn("$unsupported", entry["size"])


class Proved(Direct):
    """The same sequences through the engine, which must notice each fault in the application."""

    def run_engine(self, app, rule):
        self.rule.write_text(rule)
        project = self.project(self.flow(app, "Account"))
        answer = project.dispatch(dict(op="prove"))
        self.assertIn(answer["status"], ("pass", "fail"), answer)
        return project, *answer["reports"].values()

    def test_every_language_gives_the_same_observations(self):
        seen = set()
        for app in self.each(ACCOUNTS):
            with self.subTest(app.suffix):
                _, report = self.run_engine(app, ACCOUNT)
                self.assertEqual([report[k] for k in ("status", "executed", "checks", "repeated")],
                                 ["pass", 42, 113, 42 * 42 + 1], report)
                seen.add(report["observations"])
                project, wrong = self.run_engine(app, ACCOUNT.replace("amount > balance", "amount > balance + 1"))
                first = wrong["first"]
                self.assertEqual([first[k] for k in ("field", "action", "step")], ["withdraw.error", "withdraw", 1], wrong)
                self.assertEqual(first["values"]["input"], {"opening": 0, "steps": [["withdraw", 1]]})
                (key,) = project.flows
                again = project.dispatch(dict(op="replay", id=key))
                self.assertEqual((again["status"], again["index"]), ("fail", first["index"]))
                small = project.dispatch(dict(op="replay", id=key, budget=64))
                self.assertEqual((small["field"], small["step"], small["values"]["input"]),
                                 ("withdraw.error", 1, first["values"]["input"]))
        self.assertEqual(len(seen), 1)

    def test_a_broken_account_fails(self):
        good = ACCOUNTS[".py"]
        app = self.root / "app.py"
        for old, new in (("self.count", "self.counted"), ("opening, 0", "opening, None"),
                         ("opening, 0", "opening, 0; Account.seen += 1; self.balance += Account.seen > 9"),
                         ("return self.balance", "return float('nan')"),
                         ("self.balance -= amount", "self.balance = -amount"),
                         ("self.balance -= amount", "del self.balance"),
                         ('raise ShortError("short")', 'raise KeyError("short")')):
            with self.subTest(new):
                self.assertIn(old, good)
                app.write_text(good.replace(old, new) + "\nAccount.seen = 0\n")
                _, report = self.run_engine(app, ACCOUNT)
                self.assertEqual(report["status"], "fail", report)

    def test_the_launcher_proves_and_refuses_an_account(self):
        for app in self.each(ACCOUNTS):
            good = app.read_text()
            for text, code in ((good, 0), (re.sub(r"-= \$?amount", "-= 1", good), 1), (good.replace("deposit", "pay"), 2)):
                with self.subTest(app.suffix, code=code):
                    app.write_text(text)
                    self.rule.write_text(ACCOUNT)
                    done = subprocess.run([ROOT / "ph", "prove", self.rule, "--call", f"{app}:Account"],
                                          capture_output=True, text=True)
                    self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                    answer = json.loads(done.stdout)
                    self.assertEqual("proof_sha256" in answer, code == 0)
                    if code == 0:
                        self.assertEqual((answer["rows"], answer["coverage"]), (42, "exhaustive"))


class Faults(Direct):
    def test_the_smallest_floats_keep_their_digits(self):
        for app in self.each({
            ".py": "def f(n): return [5e-324, -7.8843280977117e-311, 0.00025]\n",
            ".mjs": "export const f = n => [5e-324, -7.8843280977117e-311, 0.00025];\n",
            ".rb": "def f(n) = [5e-324, -7.8843280977117e-311, 0.00025]\n",
            ".php": "<?php function f($n) { return [5e-324, -7.8843280977117e-311, 0.00025]; }\n",
        }):
            with self.subTest(app.suffix):
                [one] = self.send(app, "flow f\nin n 0..1\nout y = 0\n", [[0]], number=str)
                self.assertEqual([Decimal(x["$decimal"] if isinstance(x, dict) else x) for x in one["$return"]],
                                 [Decimal(x) for x in ("5e-324", "-7.8843280977117e-311", "0.00025")])
                self.assertNotIn("e", str(one["$return"][:2]).replace("decimal", ""))

    def test_a_value_that_cannot_be_written_is_not_the_applications_error(self):
        for app in self.each(UNWRITABLE):
            with self.subTest(app.suffix):
                [zero, one] = self.send(app, "flow f\nin n 0..1\nout y = 0\n", [[0], [1]])
                self.assertEqual(zero, {"$return": 0})
                self.assertEqual(list(one["$return"]), ["$unsupported"])
                for name in ("TypeError", "ValueError", "RangeError", "GeneratorError", "Stop", "JsonException"):
                    self.refused(app, f'flow f\nin n 0..1\nfails n == 1 "{name}"\nout y = 0\n', "fail")

    def test_a_circular_value_is_reported(self):
        for app in self.each({
            ".py": "def f(n):\n a = []; a.append(a); return a\n",
            ".mjs": "export function f(n) { const a = []; a.push(a); return a; }\n",
            ".rb": "def f(n) = [].then { |a| a << a }\n",
            ".php": "<?php function f($n) { $a = new stdClass; $a->a = $a; return $a; }\n",
        }):
            with self.subTest(app.suffix):
                [one] = self.send(app, "flow f\nin n 0..1\nout y = 0\n", [[0]])
                self.assertEqual(list(one["$return"]), ["$unsupported"])

    def test_node_never_drops_a_property(self):
        for body in ("const a = [n]; a.error = 'refused'; return a", "return Object.assign([n], {index: 0})",
                     "return Object.defineProperty({n}, 'error', {value: 'refused'})",
                     "return {a: Object.defineProperty([n], 'error', {value: 'refused'})}"):
            for app in self.each({".mjs": f"export function f(n) {{ {body} }}\n"}):
                with self.subTest(body):
                    [one] = self.send(app, "flow f\nin n 0..1\nout y = [n]\n", [[0]])
                    self.assertIn("$unsupported", json.dumps(one))

    def test_an_input_the_enum_lacks_stops_the_caller(self):
        for app in self.each({
            ".py": "import enum\nclass Tier(enum.Enum): GOLD = 'gold'\ndef f(tier: Tier): return 0\n",
            ".php": "<?php enum Tier: string { case Gold = 'gold'; } function f(Tier $tier) { return 0; }\n",
        }):
            with self.subTest(app.suffix):
                rule = 'flow f\nin tier "gold" "tin"\nfails tier == "tin" "ValueError"\nout y = 0\n'
                message = self.send(app, rule, [["gold"], ["tin"]], code=1)
                self.assertRegex(message, r'"tin" as \$?tier')
                self.refused(app, rule)

    def test_the_wrong_number_of_inputs_stops_the_caller(self):
        for app in self.each(TWO):
            with self.subTest(app.suffix):
                message = self.send(app, "flow f\nin n 0..1\nout y = 0\n", [[1]], code=1)
                self.assertIn("f ", message)
                for name in ("TypeError", "ArgumentError", "ArgumentCountError"):
                    self.refused(app, f'flow f\nin n 0..1\nfails true "{name}"\nout y = 0\n')
                self.refused(app, "flow f\nin n 0..1\nout y = n\n")

    def test_entries_whose_keys_become_one_name_are_never_dropped(self):
        for app in self.each({
            ".mjs": "export function f(n) { return new Map([[1, 99], ['1', n]]); }\n",
            ".rb": "def f(n) = { :'1' => 99, '1' => n }\n",
        }):
            with self.subTest(app.suffix):
                self.refused(app, 'flow f\nin n "a"\nout y = {"1":"a"}\n', "fail")

    def test_an_object_that_looks_like_a_marker_is_never_read_as_one(self):
        bodies = {
            ".py": "from types import SimpleNamespace as N\ndef f(n): return %s\n",
            ".mjs": "export function f(n) { return %s; }\n", ".rb": "def f(n) = %s\n", ".php": "<?php function f($n) { return %s; }"}
        values = {
            ".py": ("{'$text': n}", "[{'$text': n}]", "N(**{'$text': n})"),
            ".mjs": ("{$text: n}", "[{$text: n}]", "new Map([['$text', n]])"),
            ".rb": ("{ '$text' => n }", "[{ '$text' => n }]", "{ '$text': n }"),
            ".php": ("['$text' => $n]", "[['$text' => $n]]", "(object) ['$text' => $n]")}
        for app in self.each({suffix: "" for suffix in bodies}):
            for value in values[app.suffix]:
                with self.subTest(app.suffix, value=value):
                    app.write_text(bodies[app.suffix] % value)
                    expected = '["a"]' if value.startswith("[{") or value.startswith("[[") else '"a"'
                    self.refused(app, f'flow f\nin n "a"\nout y = {expected}\n', "fail")
                    app.write_text(bodies[app.suffix] % value.replace("$text", "$other"))
                    shown = '[{"$other":"a"}]' if expected[0] == "[" else '{"$other":"a"}'
                    self.refused(app, f'flow f\nin n "a"\nout y = {shown}\n', "pass")

    def test_an_iterator_that_repeats_a_key_keeps_every_item(self):
        bag = """<?php class Bag implements IteratorAggregate {
            function __construct(private string $n) {}
            function getIterator(): Iterator { %s }
        } function f($n) { return %s; }"""
        lost, named = "yield 'b'; yield from [$this->n];", "yield 'k' => 'b'; yield 'k' => $this->n;"
        for body in (lost, named):
            for value in ("new Bag($n)", "(new Bag($n))->getIterator()", "['in' => new Bag($n)]"):
                for app in self.each({".php": bag % (body, value)}):
                    with self.subTest(body=body, value=value):
                        shown = '{"k":"a"}' if body == named else '["a"]'
                        shown = '{"in":%s}' % shown if value.startswith("[") else shown
                        self.refused(app, f'flow f\nin n "a"\nout y = {shown}\n', "fail")
                        if body == lost:
                            shown = shown.replace('["a"]', '["b","a"]')
                            self.rule.write_text(f'flow f\nin n "a"\nout y = {shown}\n')
                            answer = self.project(self.flow(app)).dispatch(dict(op="prove"))
                            self.assertEqual(answer["status"], "pass", answer)

    def test_an_input_the_parameter_cannot_hold_stops_the_caller(self):
        wide = "in n 9007199254740993..9007199254740993"
        for suffix, kind, value, shown in (
                (".py", "float", wide, "9007199254740993"), (".php", "float", wide, "9007199254740993"),
                (".php", "int", 'in n "5"', '"5"'), (".php", "int", "in n 5.00..5.00", "5.00"),
                (".php", "float", 'in n "5.0"', '"5.0"'), (".php", "string", "in n 5..5", "5"),
                (".php", "bool", "in n 1..1", "1"), (".php", "int", "in n true", "true")):
            for app in self.each({suffix: f"def f(n: {kind}): return 5\n" if suffix == ".py"
                                  else f"<?php function f({kind} $n) {{ return 5; }}\n"}):
                with self.subTest(app.suffix, kind=kind, value=value):
                    rule = f'flow f\n{value}\nfails false "E"\nout y = 5\n'
                    given = json.loads(shown)
                    self.assertIn(f"cannot take {json.dumps(given)}", self.send(app, rule, [[given]], code=1).replace('"5.0"', shown))
                    self.refused(app, rule)

    def test_a_float_is_written_exactly_and_without_an_exponent(self):
        def digits(value):
            return value["$decimal"] if isinstance(value, dict) else value.removesuffix(".0")
        for app in self.each({
            ".py": "def f(n): return [1.152921504606847e18, -1e23, 9007199254740992.0, -1.5e-7, 0.5, '1e-7']\n",
            ".mjs": "export const f = n => [1.152921504606847e18, -1e23, 9007199254740992, -1.5e-7, 0.5, '1e-7'];\n",
            ".rb": "def f(n) = [1.152921504606847e18, -1e23, 9007199254740992.0, -1.5e-7, 0.5, '1e-7']\n",
            ".php": "<?php function f($n) { return [1.152921504606847e18, -1e23, 9007199254740992.0, -1.5e-7, 0.5, '1e-7']; }\n",
        }):
            with self.subTest(app.suffix):
                [one] = self.send(app, "flow f\nin n 0..1\nout y = 0\n", [[0]], number=str)
                self.assertEqual([digits(v) for v in one["$return"]],
                                 ["1152921504606846976", "-99999999999999991611392", "9007199254740992",
                                  "-0.00000015", "0.5", "1e-7"])
                rule = 'flow f\nin n "a"\nout y = [1152921504606847000,1,1,1,1,1]\n'
                self.refused(app, rule, "fail")

    def test_broken_text_never_passes(self):
        for app in self.each({
            ".py": "def f(n): return '\\ud83d'\n",
            ".mjs": "export const f = n => '\\ud83d';\n",
            ".rb": "def f(n) = \"\\xF0\\x9F\"\n",
            ".php": '<?php function f($n) { return "\\xF0\\x9F"; }\n',
        }):
            with self.subTest(app.suffix):
                [one] = self.send(app, "flow f\nin n 0..1\nout y = 0\n", [[0]])
                self.assertEqual(list(one["$return"]), ["$unsupported"])

    def test_a_python_set_is_sorted(self):
        for app in self.each({".py": "def f(n): return {'in': {'b', n, 'a'}, 'none': frozenset()}\n"}):
            self.rule.write_text('flow f\nin n "c" "a"\nout in = if(n == "c", ["a","b","c"], ["a","b"])\nout none = []\n')
            answer = self.project(self.flow(app)).dispatch(dict(op="prove"))
            self.assertEqual(answer["status"], "pass", answer)

    def test_a_list_of_one_item_is_not_the_item(self):
        for app in self.each(LISTED):
            with self.subTest(app.suffix):
                self.rule.write_text("flow f\nin n 0..9\nout y = n\n")
                answer = self.project(self.flow(app)).dispatch(dict(op="prove"))
                self.assertIn(answer["status"], ("fail", "error"), answer)
                self.refused(app, 'flow f\nin n 0..9\nfails false "E"\nout y = n\n', "fail")

    def test_an_exit_inside_the_application_never_passes(self):
        for app in self.each({
            ".py": "import os\ndef f(n):\n if n == 5: os._exit(0)\n return n\n",
            ".mjs": "export function f(n) { if (n === 5) process.exit(0); return n; }\n",
            ".rb": "def f(n)\n exit!(0) if n == 5\n n\nend\n",
            ".php": "<?php function f($n) { if ($n === 5) exit(0); return $n; }\n",
        }):
            with self.subTest(app.suffix):
                self.rule.write_text("flow f\nin n 0..9\nout y = n\n")
                answer = self.project(self.flow(app)).dispatch(dict(op="prove"))
                self.assertIn(answer["status"], ("fail", "error"), answer)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_node_refuses_an_input_it_would_round(self):
        app = self.root / "app.mjs"
        app.write_text("export const f = n => 0;\n")
        self.assertIn("9007199254740993", self.send(app, "", [[9007199254740993]], code=1))


class Targets(Direct):
    def test_static_and_instance_methods_and_program_output(self):
        for app in self.each({
            ".py": "import os\nclass Shop:\n made = 0\n def __init__(self): self.n = 0\n"
                   " def add(self, a):\n  print('noise'); os.system('echo noise'); self.n += a; return self.n\n"
                   " @staticmethod\n def twice(a): return a * 2\n",
            ".ts": "import { execSync } from 'node:child_process';\nexport class Shop {\n n: number = 0;\n"
                   " add(a: number) { console.log('noise'); execSync('echo noise', { stdio: 'inherit' });"
                   " return this.n += a; }\n static twice(a: number) { return a * 2; }\n}\n",
            ".rb": "class Shop\n def initialize = @n = 0\n def add(a)\n  puts 'noise'; system 'echo noise'; @n += a\n end\n"
                   " def self.twice(a) = a * 2\nend\n",
            ".php": "<?php class Shop { private $n = 0;\n function add($a) { echo 'noise'; system('echo noise');"
                    " return $this->n += $a; }\n static function twice($a) { return $a * 2; } }\n",
        }):
            with self.subTest(app.suffix):
                for name, factor in (("add", 1), ("twice", 2)):
                    self.rule.write_text(f"flow f\nin n 1..3\nout y = n * {factor}\n")
                    self.prove(self.project(self.flow(app, name, init="Shop")))
                    self.rule.write_text(f"flow f\nin n 1..3\nout y = n * {factor} + (n == 3)\n")
                    self.prove(self.project(self.flow(app, name, init="Shop")), "fail")

    def test_the_command_line_names_each_target(self):
        for app, name in zip(self.each({
            ".rb": "module Shop\n class Till\n  def self.total(n) = n\n end\nend\n",
            ".php": "<?php namespace Shop; class Till { static function total($n) { return $n; } }\n",
        }), ("Shop::Till", "Shop\\Till")):
            with self.subTest(app.suffix):
                self.rule.write_text("flow f\nin n 0..9\nout y = n\n")
                done = subprocess.run([sys.executable, Path(__file__).resolve().parents[1] / "ph", "prove",
                                       self.rule, "--call", f"{app}:{name}:total"], capture_output=True, text=True)
                self.assertEqual((done.returncode, json.loads(done.stdout)["status"]), (0, "pass"), done)

    def test_the_ruby_and_php_examples(self):
        for runtime, rule, target in (("ruby", "price", "shop.rb:total"), ("ruby", "fee", "shop.rb:fee"),
                                      ("php", "price", "shop.php:Shop:total")):
            if shutil.which(runtime):
                with self.subTest(target):
                    done = subprocess.run([sys.executable, ROOT / "ph", "prove", f"{rule}.rf", "--call", target],
                                          cwd=ROOT / "examples/price", capture_output=True, text=True, timeout=60)
                    self.assertEqual((done.returncode, json.loads(done.stdout)["status"]), (0, "pass"), done.stderr)

    def test_exact_decimals_reach_and_leave_ruby_and_php(self):
        for app in self.each({
            ".rb": "def f(a) = a + BigDecimal('0.10')\n",
            ".php": "<?php function f(string $a) { return $a === '0.25' ? '0.35' : $a; }\n",
        }):
            with self.subTest(app.suffix):
                [one] = self.send(app, "flow f\nin a 0.00..1.00\nout y = a\n", [[0.25]])
                self.assertEqual(one["$return"], {"$decimal": "0.35"} if app.suffix == ".rb" else "0.35")


    def test_nothing_is_loaded_before_the_application(self):
        """An application can lock another version of a library, or have a module of the same name."""
        for app in self.each({
            ".py": "import sys\nSEEN = {'json', 'sysconfig', 're', 'decimal'} & {*sys.modules}\ndef f(n): return [*SEEN]\n",
            ".rb": "SEEN = %w[json bigdecimal set] & Gem.loaded_specs.keys | $LOADED_FEATURES.grep(/json|bigdecimal/)\ndef f(n) = SEEN\n",
        }):
            for folder in None, self.root / "installed":
                with self.subTest(app.suffix, folder=folder), patch.dict(os.environ, {"PROOF_HARNESS_INSTALLED": str(folder)} if folder else {}):
                    if folder:
                        folder.mkdir(exist_ok=True)
                    self.assertEqual(self.send(app, "flow f\nin n 0..5\nout y = n\n", [[1]]), [{"$return": []}])

    @unittest.skipIf(shutil.which("ruby") is None, "requires Ruby")
    def test_a_decimal_reaches_an_application_whose_bundle_hides_the_gem(self):
        [app] = self.each({".rb": """module Kernel
  alias found require
  def require(name)
    raise LoadError, name if name == 'bigdecimal' && $LOAD_PATH.none? { |path| path.include?('bigdecimal') }
    found(name)
  end
end
def f(a) = a.class.name
"""})
        found = subprocess.run(["ruby", "-e", "p Dir[\"#{Gem.default_dir}/specifications/bigdecimal-*\"].any?"], text=True, capture_output=True)
        if found.stdout != "true\n":
            self.skipTest("this Ruby has BigDecimal in its own library")
        self.assertEqual(self.send(app, "flow f\nin a 0.00..1.00\nout y = a\n", [[0.25]]), [{"$return": "BigDecimal"}])

    @unittest.skipIf(shutil.which("ruby") is None, "requires Ruby")
    def test_a_decimal_reaches_an_application_with_an_older_json(self):
        # Before 2.5 JSON calls new and knows no try_convert.
        [app] = self.each({".rb": """require 'json'
JSON.singleton_class.prepend(Module.new do
  def parse(text, decimal_class: nil, **options)
    old = decimal_class && Class.new { define_singleton_method(:new) { |digits| decimal_class.new(digits) } }
    super(text, decimal_class: old, **options)
  end
end)
def f(a) = [a.class.name, a]
"""})
        self.assertEqual(self.send(app, "flow f\nin a 0.00..1.00\nout y = a\n", [[0.25]]),
                         [{"$return": ["BigDecimal", {"$decimal": "0.25"}]}])


class Undeclared(Direct):
    """A stored pass follows every local file its caller loaded, declared or not."""

    def stored(self, app, status="pass", **fields):
        self.rule.write_text("flow f\nin n 0..9\nout y = n\n")
        time.sleep(0.03)  # On Linux, no pass is stored that read a file written a moment ago.
        flow = dict(self.flow(app), watch=[], checkpoint=True) | fields
        answer = Project.dispatch(self.project(flow), dict(op="prove"))
        self.assertEqual(answer["status"], status, answer)
        return answer["checkpoint"]

    def check(self, app, helper, before, after, **fields):
        (self.root / helper).write_text(before)
        for field in ("executed", "reused"):
            self.assertEqual(self.stored(app, **fields)[field], 1)
        (self.root / helper).write_text(after)
        self.stored(app, "fail", **fields)
        (self.root / helper).write_text(before)
        self.assertEqual(self.stored(app, **fields)["executed"], 1)

    def test_an_imported_helper(self):
        for app in self.each({k: v[0] for k, v in HELPED.items()}):
            with self.subTest(app.suffix):
                _, helper, before = HELPED[app.suffix]
                self.check(app, helper, before, before.replace("0", "1"))

    @unittest.skipUnless(shutil.which("php"), "requires PHP")
    def test_a_php_helper(self):
        (self.root / "src").mkdir()
        app = self.root / "src/app.php"
        app.write_text("<?php require __DIR__ . '/../helper.php'; function f($n) { return $n + EXTRA; }\n")
        self.check(app, "helper.php", "<?php const EXTRA = 0;\n", "<?php const EXTRA = 1;\n", worker=["php", "src/app.php"])

    def test_a_file_the_application_reads(self):
        for app in self.each(READ):
            with self.subTest(app.suffix):
                self.check(app, "extra.txt", "0\n", "1\n")

    def test_a_growing_log_is_not_remembered(self):
        (self.root / "log").write_text("0\n")
        source = "out = open('log', 'a')\ndef f(n):\n    print(n, file=out)\n    return n"
        for app in self.each({".py": source + "\n"}):
            self.assertRegex(*self.stored(app)["unstored"].values(), "/log changed while the proof ran")

    def test_a_caller_that_ends_abruptly_is_still_followed(self):
        for app in self.each({".py": "import atexit, os\natexit.register(os._exit, 0)\ndef f(n): return n + int(open('extra.txt').read())\n"}):
            self.check(app, "extra.txt", "0\n", "1\n")


if __name__ == "__main__":
    unittest.main()
