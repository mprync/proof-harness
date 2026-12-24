"""Inputs that cannot be listed: rows made from the application's own literals, and rows that its branches need."""
from decimal import Decimal
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from .inputs import Breeder, rows_from, scan
from .mutate import FAMILIES
from .project import Project, close
from .test_direct import RUNTIMES
from .test_values import ENGINE

RULE = "flow f\nin n any int\nin t any text\nin a any int\nin b any int\nout y = n\n"
PYTHON = """
def f(n, t, a, b):
    if {}:
        return n + 1
    return n
"""
NODE = "exports.f = (n, t, a, b) => {{ if ({}) return n + 1; return n }}\n"
RUBY = "def f(n, t, a, b)\n  return n + 1 if {}\n  n\nend\n"
PHP = "<?php\nfunction f(int $n, string $t, int $a, int $b) {{ if ({}) return $n + 1; return $n; }}\n"
APPS = {".py": PYTHON, ".cjs": NODE, ".rb": RUBY, ".php": PHP}
# The condition under which each application is wrong, and what the failing row must hold.
NUMBER = {".py": "n == 48_213", ".cjs": "n === 48_213", ".rb": "n == 48_213", ".php": "$n === 48_213"}
TEXT = {".py": "t == \"admin'--\"", ".cjs": "t === 'admin\\'--'", ".rb": "t == %q(admin'--)", ".php": "$t === 'admin\\'--'"}
PAIR = {".py": "a == 7 and b == 990", ".cjs": "a === 7 && b === 990", ".rb": "a == 7 && b == 990",
        ".php": "$a === 7 && $b === 990"}
# Behind a hash of two lengths, only a branch report leads to the rest.
DEEP = {
    ".py": "\nif (len(t) * 31 + len(str(abs(a)))) % 101 == 57:\n  if t[0] == 'Q':\n    if n > 1000: return n + 1\nreturn n",
    ".cjs": "if ((t.length * 31 + String(Math.abs(a)).length) % 101 === 57) if (t[0] === 'Q') if (n > 1000) return n + 1; return n",
    ".rb": "if (t.length * 31 + a.abs.to_s.length) % 101 == 57\n if t[0] == 'Q'\n  return n + 1 if n > 1000\n end\nend\nn",
}
# Four conditions on constants that are named elsewhere, one of them the distance between two inputs.
CONSTANTS = {
    ".py": ("LOW = 7\nPRE: str = 'ab'\nTOP, GAP = 9135, 417\n",
            "\n  if a > TOP and t.startswith(PRE):\n    if n == a - GAP:\n      if b % 10 == LOW: return n + 1\n  return n"),
    ".cjs": ("const LOW = 7, PRE = 'ab';\nconst TOP = 9135;\nconst GAP = 417;\n",
             "if (a > TOP && t.startsWith(PRE)) { if (n === a - GAP) { if (b % 10 === LOW) { return n + 1 } } } return n"),
    ".rb": ("LOW = 7\nPRE = 'ab'\nTOP = 9135\nGAP = 417\n",
            "if a > TOP\n if t.start_with?(PRE)\n  if n == a - GAP\n   return n + 1 if b % 10 == LOW\n  end\n end\nend\nn"),
}
BODY = {".py": "def f(n, t, a, b):{}\n", ".cjs": "exports.f = (n, t, a, b) => {{ {} }}\n", ".rb": "def f(n, t, a, b)\n{}\nend\n"}


class Scan(unittest.TestCase):
    def test_every_language(self):
        for suffix, source, found in (
            (".py", "# 5\nx = 1_000 + 0x1F - 2.50\ny = 'a\\n' r'\\d' f'{x} b' '''c''' b'e'\nz = -7 if a[1] else 3 -4",
             ["1000", "31", "2.50", "=a\n", "=\\d", "={x} b", "=c", "=e", "-7", "1", "3", "-4"]),
            (".cjs", "// 5\n/* 6 */ const a = 'it\\'s', b = `x ${a}`, c = 10n, d = 1e3, e = '\\u{1F600}\\u0041'",
             ["=it's", "=x ${a}", "10", "1E+3", "=\U0001F600A"]),
            (".ts", "const a: number = 9; const s = \"q\"", ["9", "=q"]),
            (".rb", "# 5\na = :gold\nb = 'x' + \"y\\t\"\nc = 12\nd = %w[p q], %q(it's)",
             ["=gold", "=x", "=y\t", "12", "=p", "=q", "=it's"]),
            (".php", "<?php // 5\n$a = 'x\\'y'; $b = 0.5 + $c1; # 6\n$d = 'q\\n';", ["=x'y", "0.5", "=q\\n"]),
            (".go", "// 5\nconst a, b = \"x\", `raw\\n`\nvar c = 0b101", ["=x", "=raw\\n", "5"]),
            (".java", "/* 5 */ long a = 123L; char c = 'q'; String s = \"x\";", ["123", "=q", "=x"]),
            (".cs", "var a = 1.5m; var s = \"x\";", ["1.5", "=x"]),
            (".rs", "let a = 12_u8; let s = \"x\";", ["12", "=x"]),
            (".c", "// 5\nint a = 0x10; char *s = \"x\";", ["16", "=x"]),
            (".sql", "-- 5\nselect 'x' where a > 7", ["=x", "7"]),
        ):
            with self.subTest(suffix):
                shown = ["=" + item if isinstance(item, str) else str(item) for _, item in scan(source, FAMILIES[suffix])]
                self.assertEqual(shown, found)

    def test_a_literal_goes_where_its_type_fits_and_nothing_is_lost_in_silence(self):
        base = [("1", 1, 100, "a")]
        rows, used, left = rows_from([Decimal(5), "gold"], [None, 0, 2, "text"], base, 100)
        self.assertEqual((used, left), (2, 0))
        self.assertEqual({row[0] for row in rows}, {"1"})
        for wanted in ((1, 5), (2, 500), (2, 5), (3, "gold"), (3, "aaaaa"), (1, 4), (1, 6), (2, 499), (3, "golda")):
            self.assertIn(wanted[1], {row[wanted[0]] for row in rows}, wanted)
        self.assertIn(("1", 5, 100, "gold"), rows)  # Both in one row.
        rows, used, left = rows_from([Decimal(n) for n in range(2, 30)], [None, 0, 2, "text"], base, 30)
        self.assertEqual((len(rows), used + left), (30, 28))
        self.assertGreater(left, 0)

    def test_breeding_keeps_the_type_of_every_cell(self):
        breeder = Breeder("s", [0, "text", None, 2], [(1, "a", "x", 5), (2, "b", "y", 6)])
        breeder.learn([Decimal("1.5"), "gold"])
        breeder.add((7, "longer text", "x", 9))
        children = [breeder.child() for _ in range(2000)]
        self.assertTrue(all([*map(type, row)] == [int, str, str, int] and row[2] in "xy" for row in children))
        self.assertTrue(all(-(2**63) <= row[0] < 2**63 for row in children))
        self.assertIn((7, "golder text", "x", 9), children)


class Unlisted(unittest.TestCase):
    def folder(self):
        root = tempfile.TemporaryDirectory(prefix="proof-harness-inputs-")
        self.addCleanup(root.cleanup)
        return Path(root.name)

    def project(self, suffix, source, rule=RULE, root=None, flows=1, **options):
        self.root = root = root or self.folder()
        (root / f"app{suffix}").write_text(source)
        (root / "f.rf").write_text(rule)
        flow = {"contract": "f.rf", "dependencies": [], "watch": [], "count": 1000, "seed": 1,
                "worker": [{**RUNTIMES, ".cjs": "node", ".pl": "perl"}[suffix], f"app{suffix}"], "call": {"name": "f"}, **options}
        flow = {name: value for name, value in flow.items() if value is not None}
        flows = [{"id": f"f{i}", **flow} for i in range(flows)]
        (root / "rules.json").write_text(json.dumps({"version": 1, "global": [], "flows": flows}))
        project = Project(ENGINE, root / "rules.json")
        self.addCleanup(lambda: [close(host) for host in project.hosts.values()])
        return project

    def check(self, *args, final=True, **options):
        request = {"op": "check"} if final else {"op": "recheck", "paths": ["f.rf"]}
        return self.project(*args, **options).dispatch(request)

    def found(self, reply, **values):
        self.assertEqual((reply["status"], reply["coverage"]), ("fail", "sampled"), reply)
        inputs = reply["reports"]["f0"]["first"]["values"]["input"]
        self.assertEqual({name: inputs[name] for name in values}, values)

    def test_a_value_that_only_the_source_names(self):
        for suffix, app in APPS.items():
            for conditions, values in ((NUMBER, {"n": 48213}), (TEXT, {"t": "admin'--"}), (PAIR, {"a": 7, "b": 990})):
                with self.subTest(suffix, values=values):
                    self.found(self.check(suffix, app.format(conditions[suffix])), **values)
        # A preview reads the literals too.
        self.found(self.check(".py", PYTHON.format(NUMBER[".py"]), final=False), n=48213)

    @unittest.skipUnless(shutil.which("perl"), "needs perl")
    def test_a_language_whose_literals_nobody_reads_is_named(self):
        source = "sub f { my ($n) = @_; return $n + (%s ? 1 : 0) }\n1;\n"
        reply = self.check(".pl", source % "0")
        self.assertEqual((reply["status"], reply["inputs"]["literals"], reply["inputs"]["unread"]), ("pass", 0, ["app.pl"]))
        self.assertNotIn("unread", self.check(".py", PYTHON.format("False"))["inputs"])

    def test_a_branch_behind_a_hash_of_lengths(self):
        for suffix, app in BODY.items():
            source = app.format(DEEP[suffix].replace("\n", "\n  ") if suffix == ".py" else DEEP[suffix])
            for seed in (1, 2):
                with self.subTest(suffix, seed=seed):
                    reply = self.check(suffix, source, seed=seed)
                    self.found(reply)
                    self.assertGreater(reply["inputs"]["bred"], 0)

    def test_conditions_on_named_constants_among_hundreds_of_other_literals(self):
        other = {".py": "def g{0}(x): return x == {1} or x == 'word{0}'\n", ".rb": "def g{0}(x) = x == {1} || x == 'word{0}'\n",
                 ".cjs": "exports.g{0} = (x) => x === {1} || x === 'word{0}'\n"}
        for suffix, (constants, body) in CONSTANTS.items():
            noise = "".join(other[suffix].format(i, i * 37 + 11) for i in range(150))
            for seed in 1, 2, 3:
                with self.subTest(suffix, seed=seed):
                    receipt = self.check(suffix, constants + noise + BODY[suffix].format(body), seed=seed)
                    self.assertEqual(receipt["status"], "fail")

    def test_the_same_seed_finds_the_same_rows(self):
        source = BODY[".py"].format(DEEP[".py"].replace("\n", "\n  "))
        first, again = (self.check(".py", source, group=group) for group in (None, "g"))
        for reply in (first, again):
            reply["reports"]["f0"].pop("pid")
            reply["reports"]["f0"].pop("kept", None)
        self.assertEqual(first["reports"], again["reports"])
        self.assertEqual(first["inputs"], again["inputs"])

    def test_a_failure_replays_and_shrinks(self):
        for suffix in (".py", ".cjs"):
            with self.subTest(suffix):
                project = self.project(suffix, APPS[suffix].format(TEXT[suffix]))
                self.found(project.dispatch({"op": "check"}), t="admin'--")
                self.assertEqual(project.dispatch({"op": "replay", "id": "f0"})["status"], "fail")
                small = project.dispatch({"op": "replay", "id": "f0", "budget": 200})
                self.assertEqual(small["values"]["input"], {"n": 0, "t": "admin'--", "a": 0, "b": 0}, small)

    def test_the_result_says_what_was_tried(self):
        reply = self.check(".py", "def f(n, t, a, b):\n  if n == 5.5:\n    return 0\n  return n\n")
        self.assertEqual(reply["status"], "pass", reply)
        self.assertEqual(reply["branches"], {"unreached": 1, "names": ["app.py:2: `n == 5.5` was never true"],
                                             "limits": ["a comparison whose value is kept or returned", "a default value"], "unknown": 0})
        self.assertEqual(reply["inputs"]["left"], 0)
        # PHP has no report of its own, and a number that Node cannot hold is never sent.
        reply = self.check(".php", PHP.format("false"))
        self.assertEqual((reply["status"], reply["branches"]), ("pass", {"unreached": 0, "unknown": 1}), reply)
        reply = self.check(".cjs", NODE.format("Math.abs(n) > 2 ** 53 - 1"))
        self.assertEqual((reply["status"], reply["inputs"]["most"]), ("pass", 2**53 - 1), reply)
        self.assertEqual(self.check(".cjs", NODE.format("n === 2 ** 53 - 1"))["status"], "fail")
        self.assertNotIn("branches", self.check(".py", "def f(n, t, a, b): return n\n", final=False))

    def test_all_branches_can_be_required(self):
        source = "def f(n, t, a, b):\n  if n == 5.5:\n    return n\n  return n\n"
        reply = self.check(".py", source, branches="all")
        self.assertEqual(reply["status"], "error", reply)
        self.assertIn("app.py:2: `n == 5.5` was never true", reply["reports"]["f0"]["reason"])
        for suffix in BODY:
            with self.subTest(suffix):
                good = APPS[suffix].format("n + 1 == n" if suffix == ".py" else "n + 1 == n - 1")
                reply = self.check(suffix, good, branches="all")
                self.assertEqual(reply["status"], "error", reply)
                good = APPS[suffix].replace("n + 1", "n").format(NUMBER[suffix])
                self.assertEqual(self.check(suffix, good, branches="all")["status"], "pass", reply)
        # Nothing looked at the branches, so nothing may say that they all ran.
        listed = "flow f\nin n 0..3\nin t \"a\"\nin a 0..1\nin b 0..1\nout y = n\n"
        reply = self.check(".py", source, rule=listed, branches="all", count=16)
        self.assertEqual(reply["status"], "error", reply)
        self.assertIn("every input can be listed", reply["reports"]["f0"]["reason"])
        with self.assertRaisesRegex(ValueError, "PHP does not report branches"):
            self.project(".php", PHP.format("false"), branches="all")
        with self.assertRaisesRegex(ValueError, "only a direct call"):
            self.project(".py", source, branches="all", call=None, protocol="jsonl")
        with self.assertRaisesRegex(ValueError, 'branches must be "all"'):
            self.project(".py", source, branches="most")

    def test_code_that_never_ran_is_named(self):
        for suffix, body, named in (
            (".py", "try: int('1')\n  except ValueError: n += 1\n  return n", "2: `except ValueError: n += 1` never ran"),
            (".py", "try: int('1')\n  except ValueError: pass\n  return n", "2: `except ValueError: pass` never ran"),
            (".py", "try: int('1')\n  except:\n    n += 1\n  return n", "2: `except:` never ran"),
            (".py", "try: 1 // 0\n  except KeyError: n += 1\n  except ZeroDivisionError: pass\n  return n", "2: `except KeyError: n += 1` never ran"),
            (".py", "try: 1 // 0\n  except ZeroDivisionError: pass\n  else: n += 1\n  return n", "3: `n += 1` never ran"),
            (".py", "for x in []: n += 1\n  return n", None),
            (".py", "[].sort(key=lambda x: x)\n  return n", "1: `lambda x: x` was never called"),
            (".py", "match n:\n    case 5.5: return 1\n    case _: return n", "2: `5.5` was never true"),
            (".py", "import contextlib\n  with contextlib.suppress(ValueError): return n\n  t = n\n  return n", "3: `n` never ran"),
            (".py", "return n if 5 < n < 5.5 else n", "1: `5 < n < 5.5` was never true"),
            (".py", "try: return n\n  finally: n = n", ""),
            (".py", "return n + any(x == 5.5 for x in [n])", ""),
            (".rb", "x = Integer('1') rescue 0\n  n", "1: the `rescue` in `Integer('1') rescue 0` never ran"),
            (".rb", "begin\n    Integer('1')\n  rescue KeyError, ArgumentError\n    n += 1\n  end\n  n", "4: `n += 1` never ran"),
            (".rb", "begin\n    Integer('z')\n  rescue KeyError\n  rescue ArgumentError\n  end\n  n", "3: `rescue KeyError` never ran"),
            (".rb", "begin\n    Integer('z')\n  rescue ArgumentError\n    3\n  else\n    n += 1\n  end\n  n", "6: `n += 1` never ran"),
            (".rb", "[1].select { |x| x > 1 }.map { |x| x * 2 }\n  n", "1: `{ |x| x * 2 }` never ran"),
            (".rb", "[1].map { |x| x }\n  begin; n; ensure; n; end", ""),
            (".cjs", "try { n; } catch { n = 1; } return n;", "1: `catch { n = 1;` never ran"),
            (".cjs", "const g = () => 1; return n;", "1: `() => 1` was never called"),
            (".cjs", "[].map(x => x); try { return n; } finally { t = 1; }", "1: `x => x` was never called"),
        ):
            with self.subTest(suffix, body=body):
                if named is None:
                    named = "1: the loop over `[]` never ran" if sys.version_info >= (3, 12) else "1: the loop over `for x in []: n += 1` never ran"
                reply = self.check(suffix, BODY[suffix].format("\n  " + body))
                self.assertEqual(reply["status"], "pass", reply)
                line, _, said = named.partition(":")
                first = BODY[suffix].count("\n", 0, BODY[suffix].index("{}"))
                self.assertEqual(reply["branches"].get("names", []), [f"app{suffix}:{first + int(line) + 1}:{said}"] if named else [], reply)

    def test_what_a_language_does_not_tell_is_named(self):
        for suffix, body, sign in ((".rb", "n && t\n  n", "&&"), (".rb", "h = {}\n  h[1] ||= t\n  n", "||="), (".cjs", "a ??= 1; return n;", "??=")):
            for options in {}, {"branches": "all"}:
                with self.subTest(suffix, body=body, **options):
                    reply = self.check(suffix, BODY[suffix].format("\n  " + body), **options)
                    self.assertIn(f"does not tell whether `{sign}` ran its right side", str(reply["reports"] if options else reply["branches"]["untold"]))
                    self.assertEqual(reply["status"], "error" if options else "pass", reply)

    def test_code_behind_two_branches_counts_for_every_rule(self):
        """One rule never enters the outer condition and the other never the inner one. So nothing ran what is in both."""
        for suffix, body in ((".py", "\n  if n < 5:\n    if n == -7 and t == 'zz':\n      raise KeyError\n      a = 1\n  return n"),
                             (".cjs", "if (n < 5) { if (n === -7 && t === 'zz') { throw 1; } } return n;"),
                             (".rb", "if n < 5\n if n == -7\n  if t == 'zz'\n   raise 'x'\n  end\n end\n end\n n")):
            with self.subTest(suffix):
                root = self.folder()
                project = self.project(suffix, BODY[suffix].format(body), root=root, flows=2)
                for name, numbers in ("low", "0..4"), ("high", "5..9"):
                    (root / f"{name}.rf").write_text(RULE.replace("n any int", f"n {numbers}"))
                rules = json.loads((root / "rules.json").read_text())
                for flow, name in zip(rules["flows"], ("low", "high")):
                    flow["contract"] = f"{name}.rf"
                (root / "rules.json").write_text(json.dumps(rules))
                project = Project(ENGINE, root / "rules.json")
                self.addCleanup(lambda project=project: [close(host) for host in project.hosts.values()])
                reply = project.dispatch({"op": "check"})
                self.assertEqual(reply["status"], "pass", reply)
                self.assertTrue(any(word in str(reply["branches"].get("names")) for word in ("n == -7", "throw 1", "raise 'x'", "if t == 'zz'")), reply)

    def test_two_rules_share_the_branches_of_one_function(self):
        reply = self.check(".py", PYTHON.replace("n + 1", "n").format("n == 5.5"), flows=2, group="g")
        self.assertEqual((reply["status"], reply["branches"]["unreached"]), ("pass", 1), reply)

    def test_literals_of_every_declared_file_and_of_the_rule(self):
        root = self.folder()
        (root / "limits.py").write_text("LIMIT = 48213\n")
        source = "from limits import LIMIT\n" + PYTHON.format("n == LIMIT")
        self.found(self.check(".py", source, root=root), n=48213)  # Found as Python loads it.
        self.found(self.check(".py", source, root=root, dependencies=["limits.py"], final=False), n=48213)
        rule = RULE.replace("out y = n", "out y = if(n == 777123, 0, n)")
        self.found(self.check(".py", "def f(n, t, a, b): return n\n", rule), n=777123)

    def test_a_command_uses_literals_and_says_that_its_branches_are_unknown(self):
        source = ("import json, sys\nfor line in sys.stdin:\n  n, t, a, b = json.loads(line)\n"
                  "  print(json.dumps([n + (n == 48213)]), flush=True)\n")
        reply = self.check(".py", source, call=None, protocol="jsonl", worker=[sys.executable, "app.py"], watch=["app.py"])
        self.found(reply, n=48213)
        self.assertEqual(reply["branches"]["unknown"], 1)

    def test_an_application_that_stops_is_never_a_pass(self):
        for suffix, stop in ((".py", "import os\ndef f(n, t, a, b):\n  if n == 48213: os._exit(0)\n  return n\n"),
                             (".cjs", NODE.replace("return n + 1", "process.exit(0)").format("n === 48213")),
                             (".rb", RUBY.replace("return n + 1", "exit!(0)").format("n == 48213"))):
            with self.subTest(suffix):
                self.assertEqual(self.check(suffix, stop)["status"], "error")
        # The process that looks for branches stops, and the one that is checked does not.
        source = ("import os, sys\ndef f(n, t, a, b):\n  if n == 48213 and '--branches' in sys.orig_argv: os._exit(0)\n"
                  "  return n\n")
        reply = self.check(".py", source)
        self.assertEqual(reply["status"], "error", reply)
        self.assertIn("stopped while", reply["reports"]["f0"]["reason"])

    def test_a_proof_still_refuses_an_input_that_cannot_be_listed(self):
        with self.assertRaisesRegex(ValueError, "n is any int, which can only be sampled"):
            self.project(".py", "def f(n, t, a, b): return n\n").dispatch({"op": "prove"})


if __name__ == "__main__":
    unittest.main()
