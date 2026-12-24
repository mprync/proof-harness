import json
from pathlib import Path
import tempfile
import unittest

from .adopt.survey import survey


class Survey(unittest.TestCase):
    def look(self, files, command=None):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            return survey(root, command)

    def test_a_python_service(self):
        found = self.look({"app/main.py": 'import psycopg\nimport requests\n\n\n@app.get("/orders/{id}")\ndef order(id):\n'
                                          '    return requests.get("https://rates.example.com/v1").json()\n',
                           "app/sums.py": "def tax(n):\n    return n * 7 // 100\n", "tests/test_sums.py": "def test_tax():\n    pass\n",
                           "node_modules/x/y.js": "function no() {}\n", "proofs/adapter.py": "def no(): pass\n"})
        self.assertEqual((found["languages"], found["sources"], found["tests"]), ({"Python": 2}, ["app/main.py", "app/sums.py"], ["tests/test_sums.py"]))
        self.assertEqual((found["routes"], found["databases"], found["hosts"]), (["GET /orders/{id} (app/main.py:5)"], ["PostgreSQL"], ["rates.example.com"]))
        self.assertEqual((found["command"][1:], found["functions"], found["programs"]), (["-m", "pytest", "-q"], 2, []))
        self.assertEqual(found["unknown"], ["not looked at, as others wrote or built what is in them: node_modules"])

    def test_a_node_package(self):
        found = self.look({"package.json": json.dumps(dict(main="lib/cart.js", bin={"cart": "cli.js"}, scripts=dict(test="mocha"))),
                           "lib/cart.js": "function tax(n) { return n }\n", "cli.js": "function main() {}\n", "test/cart.js": "\n"})
        self.assertEqual(found["command"], ["npm", "test", "--silent"])
        self.assertEqual(found["entries"], ["lib/cart.js (package.json main)", "cli.js (package.json bin)"])

    def test_what_it_cannot_tell_is_said(self):
        found = self.look({"main.go": "package main\nfunc main() { tax(2) }\nfunc tax(n int) int { return n }\n", "bad.py": "def (:\n"})
        self.assertIsNone(found["command"])
        self.assertEqual(found["entries"], ["main.go"])
        self.assertEqual(len(found["unknown"]), 4)
        self.assertIn("bad.py cannot be read as Python", found["unknown"][0])
        self.assertEqual(found["programs"], ["bad.py"])

    def test_every_program_that_no_bug_can_be_planted_in_is_named(self):
        found = self.look({"shop.py": "def tax(n):\n    return n\n", "label.sh": "echo heavy\n", "tools/deploy": "#!/usr/bin/env perl\n", "Makefile": "all:\n",
                           "db/fee.sql": "select 1;\n", "pages/bill.html": "<b>{{ total }}</b>\n", "pages/about.html": "<b>Hello</b>\n", "bin/run.rb": "def go = 1\n",
                           "letter.txt": "Hello\n", "index.d.ts": "export {}\n", "lib/rate.lua": "return 7\n"})
        self.assertEqual(found["programs"], ["Makefile", "db/fee.sql", "label.sh", "lib/rate.lua", "pages/bill.html", "tools/deploy"])
        self.assertEqual(found["sources"], ["bin/run.rb", "shop.py"])
        self.assertIn("6 program files, so every test that is seen to start or read one stays: Makefile, db/fee.sql, ", found["unknown"][0])

    def test_a_folder_without_source_is_refused(self):
        with self.assertRaisesRegex(ValueError, "no source file"):
            self.look({"README.md": "hello"})


if __name__ == "__main__":
    unittest.main()
