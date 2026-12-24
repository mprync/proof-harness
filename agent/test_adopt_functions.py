"""Checks that every function is found with its lines in each language, and that breaking one breaks nothing else."""
import shutil
import subprocess
import unittest

from .adopt.functions import broken, functions, qualified

SOURCES = {
    ".py": ("RATE = 7\n\n\n@cache\ndef fee(n,\n        gift=False):\n    if n:\n        return 1\n    return RATE\n\n\n"
            "class Shop:\n    def total(self): return 2\n\n    async def late(self):\n        return 3\n",
            [("fee", 4, 7, 9), ("Shop.total", 13, 13, 13), ("Shop.late", 15, 16, 16)]),
    ".js": ("const RATE = 7;\nexport function fee(n) {\n  if (n) { return 1; }\n  return RATE;\n}\n"
            "const half = n => {\n  return n / 2;\n};\nconst twice = n => n * 2;\nclass Shop {\n  #x = 1;\n"
            "  total(n) {\n    return call(n);\n  }\n  static async late() {\n    return 3;\n  }\n}\n"
            "module.exports = { fee, name: function (x) {\n  return x;\n} };\nexports.late = function (x) {\n  return x;\n};\nmodule.exports = x => x + 1;\n"
            "export default function (x) {\n  return x;\n}\n",
            [("fee", 2, 2, 5), ("half", 6, 6, 8), ("twice", 9, 9, 9), ("Shop.total", 12, 12, 14), ("Shop.late", 15, 15, 17), ("name", 19, 19, 21),
             ("late", 22, 22, 24), ("exports", 25, 25, 25), ("default", 26, 26, 28)]),
    ".ts": ("export function fee(n: number, o: { gift: boolean }): { a: number } {\n  return { a: n };\n}\n"
            "class Shop<T> {\n  total(n: T): Map<string, T> {\n    return x;\n  }\n}\nexport const half = (n: number): number => {\n  return n / 2;\n}\n"
            "expect(fee(2)).toEqual({ a: 2 });\n",
            [("fee", 1, 1, 3), ("Shop.total", 5, 5, 7), ("half", 9, 9, 11)]),
    ".rb": ("module Post\n  class Shop\n    def fee(n)\n      return 1 if n\n      2\n    end\n\n    def self.one = 1\n  end\nend\n"
            "def late(a,\n         b)\n  a\nend\n",
            [("Post::Shop.fee", 3, 4, 6), ("Post::Shop.one", 8, 8, 8), ("late", 11, 13, 14)]),
    ".rs": ("const RATE: i64 = 7;\npub struct Shop { n: i64 }\nimpl Shop {\n    pub fn total(&self, n: i64) -> i64 {\n        if n > 1 { 1 } else { 2 }\n    }\n}\n"
            "impl std::fmt::Display for Shop {\n    fn fmt(&self) -> R {\n        ok()\n    }\n}\nfn fee<T: Copy>(n: T) -> Option<T>\nwhere T: Ord {\n    None\n}\n"
            "impl<T: Into<Vec<T>>> From<T> for Till<T> {\n    fn from(n: T) -> Self {\n        Till\n    }\n}\nfn sum<I>(n: I)\nwhere I: Iterator<Item = i64> {\n    n\n}\n",
            [("Shop.total", 4, 4, 6), ("Shop.fmt", 9, 9, 11), ("fee", 13, 14, 16),
             ("Till.from", 18, 18, 20), ("sum", 22, 23, 25)]),
    ".go": ("package shop\n\nfunc (s *Shop) Total(n int) (int, error) {\n\treturn n, nil\n}\n\nfunc Fee(n int) int {\n\tif n > 1 {\n\t\treturn 2\n\t}\n\treturn 1\n}\n",
            [("Total", 3, 3, 5), ("Fee", 7, 7, 12)]),
    ".c": ("static int rate = 7;\nint fee(int n);\nint fee(int n)\n{\n    if (n > 1) { return call(n); }\n    return rate;\n}\n",
           [("fee", 3, 4, 7)]),
    ".java": ("class Shop {\n  static final int RATE = 7;\n  @Override public int total(int n) throws Bad {\n    if (n > 1) { return 2; }\n    return new Fee(n) { }.x();\n  }\n}\n",
              [("Shop.total", 3, 3, 6)]),
    ".cs": ("namespace A.B;\npublic record Shop(int N) {\n  public int Total(int n)\n  {\n    return n;\n  }\n  int Half(int n) => n / 2;\n}\n",
            [("Shop.Total", 3, 4, 6)]),
    ".php": ("<?php\nclass Shop {\n  public function total(int $n): int {\n    return $n;\n  }\n}\nfunction fee($n) {\n  return 1;\n}\n",
             [("Shop.total", 3, 3, 5), ("fee", 7, 7, 9)]),
    ".swift": ("struct Shop {\n  func total(_ n: Int) -> Int {\n    return n\n  }\n}\n", [("Shop.total", 2, 2, 4)]),
    ".kt": ("class Shop {\n  fun total(n: Int): Int {\n    return n\n  }\n}\nfun half(n: Int) = n / 2\n", [("Shop.total", 2, 2, 4)]),
}


class Functions(unittest.TestCase):
    def test_every_language(self):
        for suffix, (text, expected) in SOURCES.items():
            with self.subTest(suffix):
                found = functions(text, suffix)
                self.assertEqual([(qualified(f), f.start, f.end) for f in found], [(n, s, e) for n, s, _, e in expected])
                first = {n: b for n, _, b, _ in expected}
                self.assertTrue(all(f.start <= f.body <= f.end for f in found))
                if suffix in (".py", ".rb"):
                    self.assertEqual({qualified(f): f.body for f in found}, first)

    def test_a_broken_function_stops_its_caller_only(self):
        text = SOURCES[".py"][0].replace("@cache\n", "")
        for f in functions(text, ".py"):
            space = {}
            exec(broken(text, ".py", [f]), space)
            shop = space["Shop"]()
            for name, call in (("fee", lambda: space["fee"](0)), ("total", shop.total)):
                with self.subTest(broken=f.name, called=name):
                    if name == f.name:
                        self.assertRaisesRegex(RuntimeError, "proof-harness", call)
                    else:
                        call()

    def test_a_function_that_is_one_expression_breaks_too(self):
        for suffix, text, command in ((".js", "const one = n =>\n  n > 1 ? 2 : 3;\none(1);\n", ["node", "-e"]),
                                      (".rb", "def one(n) = n > 1 ? 2 : 3\none(1)\n", ["ruby", "-e"]),
                                      (".rb", "def one(n); n; end\none(1)\n", ["ruby", "-e"])):
            if shutil.which(command[0]):
                with self.subTest(suffix, text=text):
                    stopped = broken(text, suffix, functions(text, suffix))
                    self.assertEqual(subprocess.run([*command, text]).returncode, 0)
                    self.assertIn("proof-harness", subprocess.run([*command, stopped], capture_output=True, text=True).stderr)


if __name__ == "__main__":
    unittest.main()
