"""Plant bugs in small projects with a strong rule, a weak rule and a bug that changes nothing."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from .mutate import FAMILIES, describe, edits

ROOT = Path(__file__).resolve().parents[1]
FEE = {
    "py": "def fee(n, gift):\n    # Never free, < 3\n    if n < 0:\n        raise ValueError('negative')\n"
          "    return n * 2 + (1 if gift else 0)\n",
    "ts": "export function fee(n: number, gift: boolean): number {\n  if (n < 0) throw new RangeError('negative');\n"
          "  return n * 2 + (gift ? 1 : 0);\n}\n",
    "rb": "def fee(n, gift)\n  raise ArgumentError, 'negative' if n < 0\n  n * 2 + (gift ? 1 : 0)\nend\n",
    "php": "<?php\nfunction fee($n, $gift) {\n  if ($n < 0) throw new ValueError('negative');\n"
           "  return $n * 2 + ($gift ? 1 : 0);\n}\n",
}
ERRORS = {"py": "ValueError", "ts": "RangeError", "rb": "ArgumentError", "php": "ValueError"}
STRONG = 'flow fee\nin n -2..4\nin gift bool\nfails n < 0 "{}"\nout total = n * 2 + gift\n'


def planted(text, suffix=".py"):
    return [(e.kind, describe(text, e)[2]) for e in edits(text, suffix)]


class Mutations(unittest.TestCase):
    def test_comments_strings_and_docstrings_are_left_alone(self):
        for suffix, text in ((".py", '"""Select 1 from 2."""\n# a < 1\nx = "1 < 2 and True"\n'),
                             (".js", "// a < 1\n/* 1 + 2 */ log('1 < 2', `3 && 4`, /[1-9]+/);\n"),
                             (".rb", "# 1 + 2\n=begin\n1 < 2\n=end\nputs '1 < 2'\n"),
                             (".rs", "// 1\nfn f<'a>(x: &'a str) { println!(r#\"1 < 2\"#); }\n"),
                             (".cs", '#if A1\n#endif\nList<int> F(Map<A, B> x) => G(@"1 ""2""", \'3\');\n'),
                             (".sql", "-- a = 1\nSELECT 'a = 1' FROM t;\n")):
            with self.subTest(suffix):
                self.assertEqual(planted(text, suffix), [])

    def test_each_kind_of_bug(self):
        for text, after in (("x = a <= b", "x = a < b"), ("x = a == b", "x = a != b"), ("x = a and b", "x = a or b"),
                            ("x = not a", "x = a"), ("x = True", "x = False"), ("x = a - b", "x = a + b"),
                            ("x += y", "x -= y"), ("x = Decimal('0.125')", "x = Decimal('0.126')"),
                            ("x = 10", "x = 9"), ("x = 1.50", "x = 1.51"), ("x = 0.10", "x = 0.09"),
                            ("self.x = y", "pass"), ("save(x)", "pass"), ("raise E(x)", "pass"),
                            ("if a:\n  pass", "if False:"), ("def f():\n  return a", "return None")):
            with self.subTest(text):
                self.assertIn(after, [line for _, line in planted(text)])

    def test_sql_keeps_its_parameters(self):
        found = [line for _, line in planted(
            'db.run("UPDATE t SET n = n - ?, k = ? WHERE id = ? AND n >= ?", x)') if line != "pass"]
        for after in ("SET n = CASE WHEN 1=1 THEN n ELSE n - ? END, k = ? WHERE", "SET n = n + ?,", "id <> ? AND n >= ?",
                      "(id = ? OR 1=1) AND n >= ?", "id = ? AND (n >= ? OR 1=1)", "id = ? OR n >= ?", "n > ?"):
            self.assertTrue([f for f in found if after in f], (after, found))
        self.assertTrue(all(f.count("?") == 4 for f in found))

    def test_every_language_yields_the_same_bugs_each_time(self):
        for suffix in FAMILIES:
            with self.subTest(suffix):
                text = "x = a + 1;\ny = b < 2;\n" if suffix != ".sql" else "SELECT a + 1 FROM t WHERE b < 2;\n"
                self.assertTrue(planted(text, suffix))
                self.assertEqual(planted(text, suffix), planted(text, suffix))


class Challenge(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "shop"
        self.root.mkdir()

    def files(self, **names):
        for name, text in names.items():
            (self.root / name.replace("_", ".")).write_text(text)

    def challenge(self, *args, code=0):
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}
        done = subprocess.run([sys.executable, ROOT / "ph", "challenge", *args], cwd=self.root, text=True,
                              capture_output=True)
        self.assertEqual(done.returncode, code, (done.stdout, done.stderr[-2000:]))
        # The person's own files are never touched, and nothing new appears beside them.
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns)
                                  for p in self.root.rglob("*") if p.is_file()})
        return json.loads(done.stdout)

    def test_a_strong_rule_leaves_no_survivor(self):
        for suffix, runtime in (("py", sys.executable), ("ts", "node"), ("rb", "ruby"), ("php", "php")):
            if shutil.which(runtime):
                with self.subTest(suffix):
                    self.files(fee_rf=STRONG.format(ERRORS[suffix]), **{f"app_{suffix}": FEE[suffix]})
                    reply = self.challenge("fee.rf", "--call", f"app.{suffix}:fee", "--jobs", "2")
                    self.assertEqual((reply["status"], reply["survivors"]), ("pass", []))
                    self.assertGreater(reply["caught"], 8)
                    self.assertEqual(reply["planted"], reply["found"])

    def test_a_weak_rule_names_the_bugs_it_misses(self):
        self.files(fee_rf='flow fee\nin n 1..4\nin gift bool\nout total = n * 2 + gift\n', app_py=FEE["py"])
        reply = self.challenge("fee.rf", "--call", "app.py:fee", code=1)
        self.assertEqual((reply["status"], reply["survived"]), ("fail", len(reply["survivors"])))
        self.assertEqual([(s["file"], s["line"], s["before"], s["after"]) for s in reply["survivors"]], [
            ("app.py", 3, "if n < 0:", "if False:"),
            ("app.py", 3, "if n < 0:", "if n <= 0:"),
            ("app.py", 3, "if n < 0:", "if n < 1:"),
            ("app.py", 4, "raise ValueError('negative')", "pass"),
        ])
        self.assertTrue(all(s["reason"] for s in reply["survivors"]))

    def test_a_change_that_makes_no_difference_survives(self):
        self.files(top_rf="flow top\nin n 0..9\nout y = if(n > 3, n, 3)\n",
                   app_py="def top(n):\n    return n if n > 3 else 3\n")
        reply = self.challenge("top.rf", "--call", "app.py:top", code=1)
        self.assertEqual([s["after"] for s in reply["survivors"]],
                         ["return n if n >= 3 else 3", "return n if n > 2 else 3"])

    def test_a_bug_that_never_answers_is_timed_out(self):
        self.files(sum_rf="flow sum\nin n 0..3\nout y = n\n",
                   app_py="def total(n):\n    y = 0\n    while n > 0:\n        n -= 1\n        y += 1\n    return y\n")
        reply = self.challenge("sum.rf", "--call", "app.py:total")
        self.assertGreater(reply["timed_out"], 0)
        self.assertEqual(reply["survived"], 0)

    def test_a_bug_that_does_not_build_is_invalid_not_caught(self):
        self.files(top_rf="flow top\nin n 0..9\nout y = n + 1\n",
                   app_py="def top(n):\n    return n + 1\n",
                   build_py="import sys\nsys.exit('- ' in open('app.py').read())\n",
                   proof_json=json.dumps(dict(version=1, **{"global": []}, flows=[dict(
                       id="T", contract="top.rf", dependencies=["build.py"], watch=[], count=10, seed=0,
                       build=[sys.executable, "-B", "build.py"], worker=[sys.executable, "app.py"],
                       call=dict(name="top"))])))
        reply = self.challenge("proof.json", "--source", "app.py")
        self.assertEqual((reply["invalid"], reply["caught"], reply["survived"]), (1, 3, 0))
        # A disk that fills up is no fault of a bug.
        full = self.root.parent / "full"
        self.files(build_py=f"import pathlib, sys\nfull = pathlib.Path({str(full)!r})\n"
                            "full.touch() if '- ' in open('app.py').read() else None\nsys.exit(full.exists())\n")
        self.assertIn("the unmodified project stopped proving", self.challenge("proof.json", "--source", "app.py", code=2)["reason"])

    def test_a_project_that_does_not_prove_is_an_error(self):
        self.files(top_rf="flow top\nin n 0..9\nout y = n\n", app_py="def top(n):\n    return 1\n")
        reply = self.challenge("top.rf", "--call", "app.py:top", code=2)
        self.assertIn("does not prove", reply["reason"])

    def test_nothing_to_plant_is_an_error(self):
        self.files(top_rf="flow top\nin n 0..9\nout y = n\n", app_py="top = abs\n")
        self.assertIn("nothing was challenged", self.challenge("top.rf", "--call", "app.py:top", code=2)["reason"])
        for args in (["top.rf", "--limit", "0"], ["top.rf", "--what", "1"], [], ["top.rf", "--call"]):
            self.assertEqual(self.challenge(*args, code=2)["status"], "error")

    def test_a_file_no_rule_runs_is_one_survivor(self):
        self.files(top_rf="flow top\nin n 0..9\nout y = n + 1\n", app_py="def top(n):\n    return n + 1\n",
                   other_py="def other(n):\n    return n * 3 + 4\n")
        reply = self.challenge("top.rf", "--source", "app.py", "--source", "other.py", "--call", "app.py:top", code=1)
        self.assertEqual([(s["file"], s["reason"]) for s in reply["survivors"]], [("other.py", "no rule runs this file")])

    def test_a_limit_takes_the_same_sample_each_time(self):
        self.files(fee_rf='flow fee\nin n 1..4\nin gift bool\nout total = n * 2 + gift\n', app_py=FEE["py"])
        first, again = (self.challenge("fee.rf", "--call", "app.py:fee", "--limit", "9", "--jobs", jobs, code=1)
                        for jobs in "13")
        self.assertEqual(first, again)
        self.assertEqual((first["planted"], first["coverage"]), (9, "sampled"))

    def test_a_rule_over_every_number_is_sampled_the_same_way_each_time(self):
        self.files(fee_rf="flow fee\nin n any int\nout y = if(n > 700, 3, n * 2)\n", app_py="def fee(n):\n    if n > 700:\n        return 3\n    return n * 2\n")
        first, again = (self.challenge("fee.rf", "--call", "app.py:fee", "--jobs", jobs) for jobs in "12")
        self.assertEqual(first, again)
        self.assertEqual((first["survived"], first["sampled"]), (0, ["rule"]))
        self.files(fee_rf="flow fee\nin n any int\nsee y int\ncheck low = if(n < 0, y < 0, true)\n")
        self.assertGreater(self.challenge("fee.rf", "--call", "app.py:fee", code=1)["survived"], 0)

    def test_an_undeclared_helper_can_be_named_and_restarts_the_worker(self):
        self.files(top_rf="flow top\nin n 0..9\nout y = n + 1\n", app_py="from helper import more\ntop = more\n",
                   helper_py="def more(n):\n    return n + 1\n")
        reply = self.challenge("top.rf", "--source", "helper.py", "--call", "app.py:top")
        self.assertEqual((reply["caught"], reply["survived"]), (4, 0))

    def test_sql_in_a_command(self):
        app = """import json, sqlite3, sys
db = sqlite3.connect(":memory:")
db.execute("CREATE TABLE stock (id INT, n INT)")
for line in sys.stdin:
    have, take = json.loads(line)
    db.execute("DELETE FROM stock")
    db.executemany("INSERT INTO stock VALUES (?, ?)", [(1, have), (2, 5)])
    db.execute("UPDATE stock SET n = n - ? WHERE id = 1 AND n >= ?", (take, take))
    rows = dict(db.execute("SELECT id, n FROM stock"))
    print(json.dumps([rows[1]SECOND]), flush=True)
"""
        rule = "flow stock\nin have 0..3\nin take 0..3\nout left = if(have >= take, have - take, have)\n"
        self.files(weak_rf=rule, weak_py=app.replace("SECOND", ""), strong_rf=rule + "out other = 5\n",
                   strong_py=app.replace("SECOND", ", rows[2]"))
        weak = self.challenge("weak.rf", "--jsonl", sys.executable, "weak.py", code=1)
        missed = [s["after"] for s in weak["survivors"]]
        self.assertTrue([a for a in missed if "WHERE (id = 1 OR 1=1) AND n >= ?" in a], missed)
        strong = self.challenge("strong.rf", "--jsonl", sys.executable, "strong.py")
        self.assertEqual((strong["status"], strong["survived"]), ("pass", 0), strong)

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_a_compiled_hook_builds_each_bug(self):
        self.files(go_mod="module shop\n\ngo 1.22\n", top_rf="flow top\nin n 0..9\nout y = if(n > 3, n * 2, 0)\n",
                   shop_go="package shop\n\nfunc top(n int64) int64 {\n\ttwice := n * 2\n\tif n > 3 {\n"
                           "\t\treturn twice\n\t}\n\treturn 0\n}\n")
        reply = self.challenge("top.rf", "--hook", "shop.go:top", "--jobs", "2")
        self.assertEqual((reply["status"], reply["caught"], reply["planted"]), ("pass", 10, 10), reply)


if __name__ == "__main__":
    unittest.main()
