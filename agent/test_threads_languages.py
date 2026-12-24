"""Two callers at once in Go, Java, .NET and Rust on Linux: the correct account and one unsafe start of the gate's own cases."""
import json
from pathlib import Path
import shutil
import unittest

from .test_clock import JDK
from .test_late_languages import only_linux
from .test_values import Case

CASES = Path(__file__).resolve().parent.parent / "benchmark/cases"


class Language(Case):
    def check(self, language, chosen):
        case = self.root / f"threads-{language}"
        shutil.copytree(CASES / case.name, case)
        run, = (run for run in json.loads((case / "case.json").read_text())["runs"] if run["name"] == chosen)
        for name, (old, new) in run.get("edit", {}).items():
            self.edit(case / name, old, new)
        _, rule, _, hook = run["command"]
        self.rule.write_text((CASES / case.name / rule).read_text())
        reply = self.project(dict(hook=f"{case.name}/{hook}")).dispatch(dict(op="prove"))
        self.assertEqual({key: reply.get(key) for key in run["expect"]}, run["expect"], reply)
        return reply

    def correct(self, language):
        self.check(language, "correct")

    def unsafe(self, language):
        reply = self.check(language, "unsafe lazy start of what every account uses")
        self.assertIn("for the first time in this process", reply["reports"]["F0"]["first"]["order"])


@only_linux
class Go(Language):
    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_correct(self):
        self.correct("go")

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_unsafe_start(self):
        self.unsafe("go")


@only_linux
class Java(Language):
    @unittest.skipUnless(JDK, "requires Java")
    def test_correct(self):
        self.correct("java")

    @unittest.skipUnless(JDK, "requires Java")
    def test_unsafe_start(self):
        self.unsafe("java")


@only_linux
class Dotnet(Language):
    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_correct(self):
        self.correct("dotnet")

    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_unsafe_start(self):
        self.unsafe("dotnet")


@only_linux
class Rust(Language):
    @unittest.skipUnless(shutil.which("rustc"), "requires rustc")
    def test_correct(self):
        self.correct("rust")

    @unittest.skipUnless(shutil.which("rustc"), "requires rustc")
    def test_unsafe_start(self):
        self.unsafe("rust")
