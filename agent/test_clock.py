"""The declared wall clock in real programs, and every known way for a program to miss it."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from .clock import Clock, nanoseconds, rows
from .observe import Number
from .project import clock_library
from .test_outside import Outside
from .test_values import ENGINE

JDK = next((path for path in ("/opt/homebrew/opt/openjdk@21/bin/java", shutil.which("java") or "") if os.path.isfile(path)), None)

# Each program prints its wall clock in milliseconds and whether a 30 ms wait took real time.
PYTHON = """import json, threading, time
from datetime import datetime, timezone
start = time.monotonic()
threading.Event().wait(0.03)
print(json.dumps([int(time.time() * 1000), datetime.now(timezone.utc).year, 0.03 <= time.monotonic() - start < 5]))
"""
NODE = """const start = process.hrtime.bigint()
setTimeout(() => {
  const waited = Number(process.hrtime.bigint() - start) / 1e6
  console.log(JSON.stringify([Date.now(), new Date().getUTCFullYear(), waited >= 25 && waited < 5000]))
}, 30)
"""
JAVA = """import java.time.*;
public class Now { public static void main(String[] args) throws Exception {
  long start = System.nanoTime();
  Object lock = new Object();
  synchronized (lock) { lock.wait(30); }
  java.util.concurrent.locks.LockSupport.parkUntil(System.currentTimeMillis() + 10);
  long waited = (System.nanoTime() - start) / 1000000;
  System.out.println("[" + System.currentTimeMillis() + "," + Instant.now().atZone(ZoneOffset.UTC).getYear() + "," + (waited >= 25 && waited < 5000) + "]");
} }
"""
NET = """var timer = System.Diagnostics.Stopwatch.StartNew();
await Task.Delay(30);
Thread.Sleep(5);
var good = timer.ElapsedMilliseconds >= 25 && timer.ElapsedMilliseconds < 5000;
Console.WriteLine($"[{DateTimeOffset.UtcNow.ToUnixTimeMilliseconds()},{DateTime.UtcNow.Year},{(good ? "true" : "false")}]");
"""
PROJECT = """<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType>
<TargetFramework>net10.0</TargetFramework><ImplicitUsings>enable</ImplicitUsings></PropertyGroup></Project>"""
SHOWN = """flow now
in at "1970-01-01T00:00:00Z" "2000-02-29" "2030-01-01T00:59:59.123+01:00" "2100-01-01T00:00:00Z"
out millis = if(at == "1970-01-01T00:00:00Z", 0, if(at == "2000-02-29", 951782400000, if(at == "2100-01-01T00:00:00Z", 4102444800000, 1893455999123)))
out year = if(at == "1970-01-01T00:00:00Z", 1970, if(at == "2000-02-29", 2000, if(at == "2100-01-01T00:00:00Z", 2100, 2029)))
out waited bool = true
"""


@unittest.skipUnless(sys.platform in ("darwin", "linux"), "a clock needs macOS or Linux")
class Programs(Outside):
    def shown(self, *command, rule=SHOWN, **plan):
        self.rule.write_text(rule)
        (self.root / "steps.json").write_text(json.dumps({
            "clock": "$0", "steps": [{"run": ["{app}"], "within": 30, "take": ["/0", "/1", "/2"]}], **plan}))
        return self.project(dict(worker=list(command), scenario="steps.json"))

    def test_python(self):
        path = self.root / "now.py"
        path.write_text(PYTHON)
        self.prove(self.shown(sys.executable, "now.py"))
        self.edit(path, "time.time() * 1000", "time.time() * 1000 + 1")
        self.assertEqual(self.first(self.shown(sys.executable, "now.py"))["field"], "millis")

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_node(self):
        (self.root / "now.js").write_text(NODE)
        self.prove(self.shown("node", "now.js"))

    @unittest.skipUnless(JDK, "requires Java")
    def test_java(self):
        (self.root / "Now.java").write_text(JAVA)
        subprocess.run([Path(JDK).with_name("javac"), "Now.java"], cwd=self.root, check=True)
        self.prove(self.shown(JDK, "-cp", str(self.root), "Now"))

    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_dotnet(self):
        app = self.root / "now"
        app.mkdir()
        (app / "now.csproj").write_text(PROJECT)
        (app / "Program.cs").write_text(NET)
        subprocess.run(["dotnet", "build", "-c", "Release", "-o", "out", "-v", "q", "--nologo"], cwd=app, check=True,
                       stdout=subprocess.DEVNULL)
        self.prove(self.shown("dotnet", str(app / "out/now.dll")))

    @unittest.skipUnless(sys.platform == "darwin", "only macOS has programs that cannot be followed")
    def test_programs_that_miss_the_clock_are_refused(self):
        rule = "flow now\nin at 0..1\nout exit = 0\n"
        plan = dict(rule=rule, steps=[{"run": ["{app}"], "take": ["exit"]}])
        child = "import subprocess, sys, time; time.time(); subprocess.run({}, stdout=subprocess.DEVNULL)"
        cases = [([sys.executable, "-c", child.format("[sys.executable, '-c', 'pass'], env={}")], "ran without the clock"),
                 (["/bin/date"], "did not load the clock"),
                 (["/usr/bin/env", "/bin/date"], "did not load the clock"),
                 (["/bin/sh", "-c", "date; date"], "did not load the clock"),
                 ([sys.executable, "-c", child.format("['/bin/date']")], "ran without the clock: /bin/date"),
                 ([sys.executable, "-c", child.format("['date +%s'], shell=True")], "ran without the clock: /bin/date")]
        cases += [([sys.executable, "-c", f"import os, time; time.time(); os.system({line!r})"], "ran without the clock: /bin/sh")
                  for line in ("true", "exit 0", "python3 --version | cat", "python3 $X", "A=1; python3 -c 1", "python3 *.py")]
        for command, words in cases:
            with self.subTest(command):
                # A named program starts at once. The bridge's own Python arguments are not part of the case.
                self.reason(self.shown(*command, **plan), words)

    def test_a_program_that_starts_others_with_the_clock_passes(self):
        code = ("import os, subprocess, sys\nprint(subprocess.run([sys.executable, '-c', "
                "'import time; print(int(time.time()))'], capture_output=True, text=True).stdout.strip(), flush=True)\n"
                "os.execv(sys.executable, [sys.executable, '-c', 'import time; print(int(time.time()) + 1)'])\n")
        (self.root / "now.py").write_text(code)
        self.prove(self.shown(sys.executable, "now.py", rule='flow n\nin at 5..6\nout text = if(at == 5, "5\\n6\\n", "6\\n7\\n")\n',
                              steps=[{"run": ["{app}"], "take": ["stdout"]}]))

    @unittest.skipUnless(sys.platform == "darwin", "only macOS protects these programs")
    def test_a_program_that_a_protected_one_would_start_is_started_itself(self):
        """env and a shell that only starts one program do nothing else, so nothing is lost without them."""
        # A first line of a script cannot name a folder with a space.
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        app, script, again = folder / "now.py", folder / "now", folder / "again"
        app.write_text("import sys, time; print(int(time.time()), *sys.argv[1:])\n")
        script.write_text("#!/usr/bin/env python3\n" + app.read_text())
        again.write_text(f"#! {script} x#comment\n")
        for file in (script, again):
            file.chmod(0o755)
        python = sys.executable
        ways = [(["/usr/bin/env", python, app], []), (["env", "A=1", "python3", app, "a b"], ["a b"]),
                ([script, "b"], ["b"]), ([again], ["x", str(again)]),
                (["/bin/sh", "-c", f"{python} {app} 'a  b' \"c\"d ''"], ["a  b", "cd", ""]),
                (["sh", "-c", f"A=1 env B=2 {script} 'a;b'"], ["a;b"]), (["/usr/bin/env", "-S", f"python3 {app}", "x"], ["x"])]
        started = "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)"
        for way, left in ways:
            text = "".join(" " + word for word in left)
            rule = f'flow n\nin at 5..6\nout text = if(at == 5, "5{text}\\n", "6{text}\\n")\n'
            for command in (list(map(str, way)), [python, "-c", started, *map(str, way)]):
                with self.subTest(command):
                    self.prove(self.shown(*command, rule=rule, steps=[{"run": ["{app}"], "take": ["stdout"]}]))


@unittest.skipUnless(sys.platform in ("darwin", "linux"), "a clock needs macOS or Linux")
class Calls(Outside):
    RULE = "flow year\nin day 0..20000\nin plus 0..1\nout y = day + plus\n"

    def check(self, path, old, new, rule=RULE, **flow):
        self.rule.write_text(rule)
        project = self.project(dict(clock="$0", **flow))
        self.assertEqual(self.prove(project)["rows"], 40002)
        self.edit(path, old, new)
        self.assertEqual(self.first(project)["field"], "y")

    def test_python_function(self):
        path = self.root / "shop.py"
        path.write_text("import time\ndef year(day, plus):\n    return int(time.time()) + plus\n")
        self.check(path, "+ plus", "+ plus * 2", worker=[sys.executable, "shop.py"], call=dict(name="year"))

    @unittest.skipUnless(sys.platform == "darwin", "only macOS has kevent")
    def test_a_failed_wait_fills_the_whole_register(self):
        # Go's runtime compares all 64 bits with -1, and ends the program when they differ.
        (self.root / "shop.py").write_text(
            "import ctypes, time\nkevent = ctypes.CDLL(None).kevent\nkevent.restype = ctypes.c_int64\n"
            "def failed(at):\n    time.time()\n    return kevent(-1, None, 0, None, 0, None)\n")
        self.rule.write_text("flow failed\nin at 0..1\nout y = -1\n")
        project = self.project(dict(clock="$0", worker=[sys.executable, "shop.py"], call=dict(name="failed")))
        self.assertEqual(self.prove(project)["rows"], 2)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_node_function(self):
        path = self.root / "shop.js"
        path.write_text("exports.year = (day, plus) => Math.floor(Date.now() / 1000) + plus\n")
        self.check(path, "+ plus", "- plus", worker=["node", "shop.js"], call=dict(name="year"))

    @unittest.skipUnless(shutil.which("ruby"), "requires Ruby")
    def test_ruby_function(self):
        path = self.root / "shop.rb"
        path.write_text("def year(day, plus) = Time.now.to_i + plus\n")
        self.check(path, "+ plus", "- plus", worker=["ruby", "shop.rb"], call=dict(name="year"))

    @unittest.skipUnless(shutil.which("php"), "requires PHP")
    def test_php_function(self):
        path = self.root / "shop.php"
        path.write_text("<?php\nfunction year(int $day, int $plus): int { return time() + $plus; }\n")
        # A library in Homebrew's PHP ends the program when the time is exactly zero, so the first day is not there.
        self.check(path, "+ $plus", "- $plus", rule="flow year\nin day 1..20001\nin plus 0..1\nout y = day + plus\n",
                   worker=["php", "shop.php"], call=dict(name="year"))

    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_dotnet_function(self):
        (self.root / "Shop.csproj").write_text(PROJECT.replace("<OutputType>Exe</OutputType>", ""))
        path = self.root / "Shop.cs"
        path.write_text("namespace Shop; public static class Clock { public static int Year(int day, int plus) => "
                        "(int)DateTimeOffset.UtcNow.ToUnixTimeSeconds() + plus; }\n")
        self.check(path, "+ plus", "- plus", hook="Shop.csproj:Shop.Clock.Year")


class Values(unittest.TestCase):
    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "a clock needs macOS or Linux")
    def test_an_unread_clock_is_refused(self):
        with tempfile.TemporaryDirectory() as folder, Clock(clock_library(ENGINE), folder) as clock:
            clock.check()
            with self.assertRaisesRegex(ValueError, "never read the clock"):
                clock.used()

    def test_times_are_exact(self):
        for value, expected in ((0, 0), (Number("1.5"), 1_500_000_000), ("1970-01-01", 0), ("1970-01-01T01:00:00+01:00", 0),
                                ("1970-01-01T00:00:00.000001Z", 1000)):
            with self.subTest(value):
                self.assertEqual(nanoseconds(value), expected)
        for value in (-1, True, None, "soon", "1969-12-31", Number("0.0000000001"), "1970-01-01T00:00:00.1234567Z", 10**10):
            with self.subTest(value), self.assertRaises(ValueError):
                nanoseconds(value)

    def test_rows_keep_their_text(self):
        self.assertEqual(rows('[[1.50,"],["],{"a":[2]}]'), ['[1.50,"],["]', '{"a":[2]}'])
        for line in ("", "[", "[1", "[1 2]", "[1,"):
            with self.subTest(line), self.assertRaises(ValueError):
                rows(line)


if __name__ == "__main__":
    unittest.main()
