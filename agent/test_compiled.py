"""What a compiled caller must never turn into a pass, in every language."""
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from .folders import behind
from .test_direct import ACCOUNT
from .test_values import JAVA, ROOT, Callers, Case

NEEDS = {".go": "go", ".rs": "rustc", ".java": "javac", ".csproj": "dotnet", ".c": "cc", ".cpp": "c++", ".swift": "swiftc"}
KOTLIN = [str(path) for path in sorted(Path.home().glob(".gradle/wrapper/dists/*/*/*/lib/kotlin-compiler-embeddable-*.jar"))[-1:]]


def kotlin(source, folder):
    """Compile with kotlinc, or with the compiler inside an installed Gradle. Returns the standard library's jar."""
    program = shutil.which("kotlinc")
    if program:
        subprocess.run([program, source, "-d", folder], check=True, capture_output=True)
        return next(Path(program).resolve().parents[1].rglob("kotlin-stdlib.jar"))
    lib = Path(KOTLIN[0]).parent
    stdlib = next(lib.glob("kotlin-stdlib-*.jar"))
    subprocess.run(["java", "-cp", f"{lib}/*", "org.jetbrains.kotlin.cli.jvm.K2JVMCompiler", "-no-stdlib", "-no-reflect",
                    "-cp", stdlib, source, "-d", folder], check=True, capture_output=True)
    return stdlib


needs_kotlin = unittest.skipUnless(shutil.which("javac") and (KOTLIN or shutil.which("kotlinc")), "requires Kotlin")


class Honest(Case):
    """One source per language: `odd` gives not-a-number for 1, `keep` returns its number, `single` wraps it."""

    def rows(self, target, rule, status):
        self.rule.write_text("flow odd\n" + rule)
        reply = self.project(dict(hook=target)).dispatch(dict(op="prove"))
        self.assertEqual(reply["status"], status, reply)
        return reply

    def check(self, path, source, error, target="{}", refused=False):
        if source:
            (self.root / path).write_text(source)
        hook = f"{path}:{target}"
        self.rows(hook.format("keep"), "in x 0..3\nout y = x\n", "pass")
        for name in ("odd", "endless"):
            with self.subTest(name):
                # Failing to describe a value is not the application's own error.
                reply = self.rows(hook.format(name), f'in x 0..1\nfails x == 1 "{error}"\nout y = 0\n', "fail")
                first = reply["reports"]["F0"]["first"]
                self.assertEqual(first["input"], [1])
                self.assertIn("$unsupported", str(first["values"]["actual"]))
        with self.subTest("null"):
            self.rows(hook.format("keep"), "in x null\nout y = 0\n", "error")
        with self.subTest("one-item list"):
            if refused:  # C cannot say how long a returned list is.
                with self.assertRaisesRegex(ValueError, "build failed"):
                    self.rows(hook.format("single"), "in x 0..3\nout y = x\n", "error")
                return
            self.rows(hook.format("single"), "in x 0..3\nout y = x\n", "fail")
            reply = self.rows(hook.format("single"), 'in x 2..3\nfails x < 0 "never"\nout y = x\n', "fail")
            self.assertEqual(reply["reports"]["F0"]["first"]["values"]["actual"]["y"], [2])

    def remembered(self, hook):
        """A method that counts its calls gives every right answer in order. Asking again shows it."""
        for rule in ("in x 0..9\nout y = x\n", 'in x 0..9\nfails x < 0 "never"\nout y = x\n'):
            self.assertIn("depends on earlier inputs", str(self.rows(hook, rule, "error")))

    def miscounted(self, hook, right=1, wrong=2):
        """Ask over the binary exchange for more observations than the method returns."""
        self.rule.write_text("flow keep\nin x 0..3\nout y = x\n")
        project = self.project(dict(hook=hook))
        project.trees.scan(project.flows, lambda path: path)
        project.prepare(project.flows, False, frozenset())
        project.tell("F0", self.rule.read_text())
        command = project.command(project.flows["F0"], "run", self.rule, "--exhaustive", values=False)
        for observations, status in ((right, True), (wrong, False)):
            frame = struct.pack("<4sIIIQqq", b"RFI1", 1, 1, observations, 0, 0, 3)
            done = subprocess.run(command[command.index("--") + 1:], cwd=self.root, input=frame, capture_output=True)
            self.assertEqual(done.returncode == 0, status, done)

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_go(self):
        (self.root / "go.mod").write_text("module shop\n\ngo 1.22\n")
        self.check("shop.go", """package shop
import "math"
type Line struct { Count int64; Notes *string; Rows []struct{ Price int64 } }
func keep(x int64) int64 { return x }
func odd(x int64) float64 { if x == 1 { return math.NaN() }; return 0 }
func endless(x int64) float64 { if x == 1 { return math.Inf(1) }; return 0 }
func single(x int64) []int64 { return []int64{x} }
func count(l Line) int64 { return l.Count }
var calls int64 = -1
func called(x int64) int64 { calls++; return calls }
""", "panic")
        self.remembered("shop.go:called")
        for line, status in (('{"count":0,"notes":null,"rows":[]}', "pass"), ('{"count":null}', "error"),
                             ('{"count":0,"rows":[{"price":null}]}', "error")):
            with self.subTest(line):
                self.rows("shop.go:count", f"in l {line}\nout y = 0\n", status)

    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_dotnet(self):
        (self.root / "Shop.cs").write_text("""static class Shop {
    internal static long keep(long x) => x;
    internal static double odd(long x) => x == 1 ? double.NaN : 0;
    internal static double endless(long x) => x == 1 ? double.PositiveInfinity : 0;
    internal static long[] single(long x) => [x];
    static long calls;
    internal static long called(long x) => calls++;
    internal static long[] both(long x) => [x, x];
    internal static async void forget(long x) => await System.Threading.Tasks.Task.Yield();
    internal static long open<T>(T x) => 0;
    internal static long view(System.ReadOnlySpan<long> x) => 0;
}
""")
        self.check("Shop.csproj", """<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>
<TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>""", "ArgumentException", "Shop.{}")
        self.remembered("Shop.csproj:Shop.called")
        self.miscounted("Shop.csproj:Shop.keep")
        self.miscounted("Shop.csproj:Shop.both", 2, 3)
        for name in ("forget", "open", "view"):
            with self.subTest(name), self.assertRaises((AssertionError, ValueError)):
                self.rows(f"Shop.csproj:Shop.{name}", "in x 0..3\nout y = 0\n", "pass")

    @unittest.skipUnless(shutil.which("rustc"), "requires Rust")
    def test_rust(self):
        self.check("shop.rs", """
fn keep(x: i64) -> i64 { x }
fn odd(x: i64) -> f64 { if x == 1 { f64::NAN } else { 0.0 } }
fn endless(x: i64) -> f64 { if x == 1 { f64::INFINITY } else { 0.0 } }
fn single(x: i64) -> [i64; 1] { [x] }
""", "panic")

    @unittest.skipUnless(shutil.which("javac"), "requires a JDK")
    def test_java(self):
        self.check("Shop.java", """class Shop {
    record Line(long count, String note) {}
    static long keep(long x) { return x; }
    static double odd(long x) { return x == 1 ? Double.NaN : 0; }
    static double endless(long x) { return x == 1 ? Double.POSITIVE_INFINITY : 0; }
    static long[] single(long x) { return new long[] {x}; }
    static long count(Line line) { return line.count(); }
    static long calls;
    static long called(long x) { return calls++; }
    static java.util.List<Long> listed(long x) { return java.util.List.of(x); }
    static char letter(long x) { return (char) x; }
    static double near(double x) { return x; }
    static long fee(int x) { return -1; }
    static long fee(double x) { return (long) x; }
}
""", "ArithmeticException")
        self.remembered("Shop.java:called")
        self.miscounted("Shop.java:keep")
        for name, rule, status in (("listed", "in x 0..3\nout y = x\n", "fail"), ("letter", "in x 65..66\nout y = x\n", "fail"),
                                   ("near", "in x 9007199254740993..9007199254740993\nout y = 9007199254740992\n", "error"),
                                   ("near", "in x 0..3\nout y = x\n", "pass"), ("fee", "in x 0..3\nout y = x\n", "error")):
            with self.subTest(name):
                self.rows(f"Shop.java:{name}", rule, status)
        for line, status in (('{"count":0,"note":null}', "pass"), ('{"count":null,"note":""}', "error"),
                             ('{"count":0,"other":1}', "error")):
            with self.subTest(line):
                self.rows("Shop.java:count", f"in l {line}\nout y = 0\n", status)

    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_c(self):
        self.check("shop.c", """#include <math.h>
/* long keep(int wrong) { */
static long keep(long x) { return x; }
double odd(long x) { return x == 1 ? NAN : 0; }
float endless(long x) { return x == 1 ? INFINITY : 0; }
long *single(long x) { static long held[1]; held[0] = x; return held; }
_Bool flag(signed char x, unsigned y) { return x == 0 && y == 0; }
int main(void) { return 0; }
""", "nan", refused=True)
        for x, y, status in (("0..0", "0..0", "pass"), ("128..128", "0..0", "error"), ("0..0", "-1..-1", "error"),
                             ("true", "0..0", "error"), ("0..0", '"0"', "error"), ("null", "0..0", "error")):
            with self.subTest(x=x, y=y):
                self.rows("shop.c:flag", f"in x {x}\nin y {y}\nout z bool = true\n", status)

    @unittest.skipUnless(shutil.which("c++"), "requires a C++ compiler")
    def test_cpp(self):
        self.check("shop.cc", """#include <limits>
#include <optional>
#include <vector>
long keep(long x) { return x; }
double odd(long x) { return x == 1 ? std::numeric_limits<double>::quiet_NaN() : 0; }
float endless(long x) { return x == 1 ? std::numeric_limits<float>::infinity() : 0; }
std::vector<long> single(long x) { return {x}; }
long count(const std::vector<std::optional<int>>& xs) { return xs.size(); }
long plain(const std::vector<int>& xs) { return xs.size(); }
int main() { return 0; }
""", "runtime_error")
        for name, status in (("count", "pass"), ("plain", "error")):
            with self.subTest(name):
                self.rows(f"shop.cc:{name}", "in xs [1, null]\nout y = 2\n", status)

    @unittest.skipUnless(shutil.which("swiftc"), "requires Swift")
    def test_swift(self):
        self.check("Shop.swift", """struct Line: Decodable { let count: Int; let note: String? }
func keep(_ x: Int) -> Int { x }
func odd(_ x: Int) -> Double { x == 1 ? .nan : 0 }
func endless(_ x: Int) -> Float { x == 1 ? .infinity : 0 }
func single(_ x: Int) -> [Int] { [x] }
func count(line: Line) -> Int { line.count }
""", "ProofHarnessUnsupported")
        for line, status in (('{"count":0,"note":null}', "pass"), ('{"count":null}', "error"), ('{"note":""}', "error")):
            with self.subTest(line):
                self.rows("Shop.swift:count", f"in l {line}\nout y = 0\n", status)

    @needs_kotlin
    def test_kotlin(self):
        source = self.root / "Shop.kt"
        source.write_text("""package shop
data class Line(val count: Long, val note: String?)
fun keep(x: Long) = x
fun odd(x: Long) = if (x == 1L) Double.NaN else 0.0
fun endless(x: Long) = if (x == 1L) Double.POSITIVE_INFINITY else 0.0
fun single(x: Long) = listOf(x)
fun count(line: Line) = line.count
""")
        shutil.copy(kotlin(source, self.root / "classes"), self.root / "stdlib.jar")
        self.check("classes,stdlib.jar", None, "ArithmeticException", "shop.ShopKt.{}")
        for line, status in (('{"count":0,"note":null}', "pass"), ('{"count":null,"note":""}', "error"),
                             ('{"count":0,"other":1}', "error")):
            with self.subTest(line):
                self.rows("classes,stdlib.jar:shop.ShopKt.count", f"in l {line}\nout y = 0\n", status)


class Tracked(Case):
    """A stored proof is never reused after a file it was built from changes, wherever that file is."""

    def files(self, **files):
        for name, text in files.items():
            path = self.root / name.replace("__", "/").replace("_dot_", ".")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def changed(self, hook, path, old, new, refused=None, **flow):
        """Prove with a checkpoint, plant a defect in one input, and prove again."""
        self.rule.write_text("flow total\nin n 0..9\nout y = n * 2\n")
        flow = dict(hook=hook, checkpoint=True, **flow)
        if refused:
            with self.assertRaisesRegex(ValueError, refused):
                self.prove(self.project(flow))
            self.prove(self.project(dict(flow, checkpoint=False)))
            self.edit(self.root / path, old, new)
            self.first(self.project(dict(flow, checkpoint=False)))
            return
        self.prove(self.project(flow))
        self.assertEqual(self.prove(self.project(flow))["checkpoint"]["reused"], 1)
        self.edit(self.root / path, old, new)
        self.first(self.project(flow))

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_go(self):
        mod = "module %s\n\ngo 1.22\n"
        rate = "package rates\nfunc Rate(n int64) int64 { return n * 2 }\n"
        use = 'package shop\nimport "example.com/rates"\nfunc total(n int64) int64 { return rates.Rate(n) }\n'
        need = mod % "shop" + "\nrequire example.com/rates v1.0.0\nreplace example.com/rates v1.0.0 => ../rates\n"
        with self.subTest("replace"):
            self.files(app__shop_dot_go=use, app__go_dot_mod=need, rates__rates_dot_go=rate,
                       rates__go_dot_mod=mod % "example.com/rates")
            self.changed("app/shop.go:total", "rates/rates.go", "* 2", "* 3", refused="Untracked.*rates")
            self.files(rates__rates_dot_go=rate)
            self.changed("app/shop.go:total", "rates/rates.go", "* 2", "* 3", trees=["rates"])
        with self.subTest("vendor"):  # The vendored copy is what ships.
            self.files(rates__rates_dot_go=rate)
            subprocess.run(["go", "mod", "vendor"], cwd=self.root / "app", check=True, capture_output=True)
            (self.root / "rates/rates.go").write_text("package rates\nfunc Rate(n int64) int64 { return 0 }\n")
            self.changed("app/shop.go:total", "app/vendor/example.com/rates/rates.go", "* 2", "* 3")
        with self.subTest("embed"):
            self.files(files__go_dot_mod=mod % "shop", files__rate_dot_txt="2", files__shop_dot_go="""package shop
import ("bytes"; _ "embed")
//go:embed rate.txt
var rate []byte
func total(n int64) int64 { return n * int64(bytes.TrimSpace(rate)[0] - '0') }
""")
            self.changed("files/shop.go:total", "files/rate.txt", "2", "3", refused="Untracked.*rate.txt")
        with self.subTest("symlink"):
            self.files(files__rate_dot_txt="2")
            link = self.root.with_name("link")
            link.symlink_to(self.root)
            with patch.dict(os.environ, PWD=str(link / "files")):  # What a shell says after cd link/files.
                self.prove(self.project(dict(hook="files/shop.go:total")))

    @unittest.skipUnless(shutil.which("javac"), "requires a JDK")
    def test_java(self):
        with self.subTest("resource"):
            if sys.platform == "darwin" and platform.machine() not in subprocess.check_output(["lipo", "-archs", behind(shutil.which("java"))], text=True):
                self.skipTest("this Java is for another processor, so it cannot be followed")
            self.files(Shop_dot_java="""import java.util.Scanner;
public class Shop { static long total(long n) { return n * new Scanner(Shop.class.getResourceAsStream("/rate.txt")).nextLong(); } }
""", classes__rate_dot_txt="2")
            subprocess.run(["javac", "-d", "classes", "Shop.java"], cwd=self.root, check=True)
            self.changed("classes:Shop.total", "classes/rate.txt", "2", "3")
        with self.subTest("jar that names a jar"):
            self.files(lib__rates_dot_txt="2", names_dot_txt="Class-Path: lib/rates.jar\n", first__Shop_dot_java="""
public class Shop { static long total(long n) { return Shop.class.getResource("/rates.txt") == null ? 0 : n * 2; } }
""")
            for line in ("javac -d out first/Shop.java", "jar cf lib/rates.jar -C lib rates.txt",
                         "jar cfm shop.jar names.txt -C out ."):
                subprocess.run(line.split(), cwd=self.root, check=True)
            self.rule.write_text("flow total\nin n 0..9\nout y = n * 2\n")
            flow = dict(hook="shop.jar:Shop.total", checkpoint=True)
            with self.assertRaisesRegex(ValueError, "Untracked.*rates.jar"):
                self.prove(self.project(flow))
            self.prove(self.project(dict(flow, dependencies=["lib/rates.jar"])))

    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_dotnet(self):
        app = PROJECT.replace("</Project>", "%s</Project>")
        shop = "public static class Shop { public static long Total(long n) => n * %s; }\n"
        with self.subTest("imported properties"):
            props = "<Project><PropertyGroup><DefineConstants>$(DefineConstants);RATE%s</DefineConstants></PropertyGroup></Project>"
            rate = "\n#if RATE2\n2\n#else\n3\n#endif\n"
            self.files(a__app__App_dot_csproj=app % '<Import Project="../rate.props" />', a__rate_dot_props=props % 2, a__app__Shop_dot_cs=shop % rate)
            self.changed("a/app/App.csproj:Shop.Total", "a/rate.props", "RATE2", "RATE3", refused="Untracked.*rate.props")
            self.files(a__rate_dot_props=props % 2)
            self.changed("a/app/App.csproj:Shop.Total", "a/rate.props", "RATE2", "RATE3", dependencies=["a/rate.props"])
            self.files(b__app__App_dot_csproj=app % "", b__Directory_dot_Build_dot_props=props % 2, b__app__Shop_dot_cs=shop % rate)
            self.changed("b/app/App.csproj:Shop.Total", "b/Directory.Build.props", "RATE2", "RATE3")
        rates = "public static class Rates { public static long Rate => %d; }\n"
        with self.subTest("project reference"):
            self.files(c__app__App_dot_csproj=app % '<ItemGroup><ProjectReference Include="../rates/Rates.csproj" /></ItemGroup>',
                       c__rates__Rates_dot_csproj=PROJECT, c__rates__Rates_dot_cs=rates % 2, c__app__Shop_dot_cs=shop % "Rates.Rate")
            self.changed("c/app/App.csproj:Shop.Total", "c/rates/Rates.cs", "=> 2", "=> 3")
        with self.subTest("assembly by path"):
            self.files(d__app__App_dot_csproj=app % '<ItemGroup><Reference Include="Rates"><HintPath>../lib/Rates.dll</HintPath></Reference></ItemGroup>',
                       d__app__Shop_dot_cs=shop % "Rates.Rate")
            subprocess.run(["dotnet", "build", "c/rates/Rates.csproj", "-v:q", "-nodeReuse:false", "-p:UseSharedCompilation=false",
                            "-o", "d/lib"], cwd=self.root, check=True, capture_output=True)
            self.rule.write_text("flow total\nin n 0..9\nout y = n * 3\n")
            flow = dict(hook="d/app/App.csproj:Shop.Total", checkpoint=True)
            with self.assertRaisesRegex(ValueError, "Untracked.*Rates.dll"):
                self.prove(self.project(flow))
            self.prove(self.project(dict(flow, dependencies=["d/lib/Rates.dll"])))

    @unittest.skipUnless(shutil.which("go") and shutil.which("clang"), "requires Go and clang")
    def test_go_with_c(self):
        header = "static long rate(long n) { return n * 2; }\n"
        shop = """package shop
// #cgo CFLAGS: -I${SRCDIR}/../clib
// #include "rates.h"
import "C"
func total(n int64) int64 { return int64(C.rate(C.long(n))) }
"""
        self.files(clib__rates_dot_h=header, app__shop_dot_go=shop, app__go_dot_mod="module shop\n\ngo 1.22\n")
        self.changed("app/shop.go:total", "clib/rates.h", "* 2", "* 3", refused="Untracked.*rates.h")
        self.files(clib__rates_dot_h=header)
        # An empty build cache makes Go compile its own C packages too.
        with tempfile.TemporaryDirectory() as cache, patch.dict(os.environ, GOCACHE=cache):
            self.changed("app/shop.go:total", "clib/rates.h", "* 2", "* 3", trees=["clib"])
        self.files(clib__rates_dot_h=header, app__shop_dot_go=shop.replace("// #inc", "// #cgo LDFLAGS: -lrates\n// #inc"))
        with self.assertRaisesRegex(ValueError, "links -lrates"):
            self.prove(self.project(dict(hook="app/shop.go:total", checkpoint=True, trees=["clib"])))


class ExactManaged(Case):
    """Many methods of one object, built once. Each case runs one method through the engine."""

    def table(self, target, sources, cases):
        for name, text in sources.items():
            (self.root / name).write_text(text)
        names = dict.fromkeys((case[0], case[1] is not None) for case in cases)
        self.rule.write_text("flow all\nsteps 0..1\n" + "".join(
            f"do {name}{' x 0..0' * given}\n  out y = 0\n" for name, given in names))
        project = self.project(dict(hook=target))
        project.trees.scan(project.flows, lambda path: path)
        project.prepare(project.flows, False, frozenset())
        project.tell("F0", self.rule.read_text())
        command = project.command(project.flows["F0"], "run", self.rule, "--exhaustive", values=True)
        for name, given, want, status, *message in cases:
            with self.subTest(name, given=given):
                expected = want if want.startswith("fails ") else f"out y = {want}"
                value = "" if given is None else " x " + re.sub(r"^-?[\d.]+$", r"\g<0>..\g<0>", given)
                self.rule.write_text(f"flow one\nsteps 1..1\ndo {name}{value}\n  {expected}\n"
                                     + "  out y = 0\n" * want.startswith("fails "))
                done = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
                reply = json.loads(done.stdout)
                self.assertEqual(reply["status"], status, (reply, done.stderr))
                if message or status == "error":
                    self.assertIn(*message or ["cannot pass"], json.dumps(reply, ensure_ascii=False) + done.stderr)

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_go(self):
        self.table("shop.go:Shop", {"go.mod": "module shop\n\ngo 1.22\n", "shop.go": """package shop
import ("encoding/json"; "errors"; "fmt"; "time")
type Shop struct{}
type Side string
type Odd int
func (o Odd) MarshalText() ([]byte, error) { return []byte(fmt.Sprint("odd ", int(o))), nil }
type Line struct { Count int64 `json:"count"`; Note *string `json:"note"` }
type Base struct { Id int64 }
type Order struct { Base; Lines []Line `json:",omitempty"`; Total json.Number; Skip func() `json:"-"` }
type Price struct { Amount string `json:"$decimal"` }
type Label struct { Text string `json:"$text"` }
type Own struct{}
func (Own) MarshalJSON() ([]byte, error) { return []byte(`{"a":[{"$text":"x"}]}`), nil }
type Hidden struct { Count int64; secret int64 }
type Node struct { Next *Node; Prev *Node }
type Failed struct { text string }
func (f *Failed) Error() string { return f.text }
func (Shop) Wide(x float64) float64 { return x }
func (Shop) Narrow(x float32) float32 { return x }
func (Shop) Small(x int8) int8 { return x }
func (Shop) Text(x string) string { return x }
func (Shop) Flag(x bool) bool { return x }
func (Shop) Loose(x any) any { return x }
func (Shop) Fields(x map[string]any) int { return len(x) }
func (Shop) Counts(x map[int]int64) int64 { return x[1] }
func (Shop) Pair(x [2]int64) int64 { return x[0] + x[1] }
func (Shop) Line(x Line) Line { return x }
func (Shop) Lines(x []Line) int { return len(x) }
func (Shop) Number(x json.Number) json.Number { return x }
func (Shop) Broken() string { return "caf\\xe9" }
func (Shop) Seventh() float64 { x := 0.1; return x + 0.2 }
func (Shop) Big() float64 { return 1 << 60 }
func (Shop) Long() float32 { return 123456789 }
func (Shop) Tenth() float32 { return 0.1 }
func (Shop) Tiny() float64 { return 0.0000001 }
func (Shop) Order() Order { return Order{Base{7}, nil, "1.50", nil} }
func (Shop) Nested() map[string]any { return map[string]any{"a": []any{int8(1), 2.5, "x", nil, Side("buy")}} }
func (Shop) Keys() map[any]int { return map[any]int{1: 1, "1": 2} }
func (Shop) Odds() map[Odd]Odd { return map[Odd]Odd{3: 5} }
func (Shop) Price() Price { return Price{"1.5"} }
func (Shop) Label() []any { return []any{Label{"x"}} }
func (Shop) Marker() map[string]any { return map[string]any{"$decimal": "1.5"} }
func (Shop) Both() map[string]any { return map[string]any{"$decimal": "1.5", "y": 1} }
func (Shop) Own() any { return Own{} }
func (Shop) Hidden() Hidden { return Hidden{1, 2} }
func (Shop) Partly() map[string]any { return map[string]any{"y": 1, "f": func() {}} }
func (Shop) Cycle() *Node { n := &Node{}; n.Next, n.Prev = n, n; return n }
func (Shop) Day() time.Time { return time.Date(2026, 1, 2, 0, 0, 0, 0, time.UTC) }
func (Shop) Bytes() []byte { return []byte("hi") }
func (Shop) Wrapped() error { return fmt.Errorf("outer: %w", &Failed{"inner"}) }
func (Shop) Typed() error { return &Failed{"why"} }
func (Shop) Plain() error { return errors.New("short") }
"""}, [
            ("wide", "9007199254740992", "9007199254740992", "pass"),
            ("wide", "9007199254740993", "9007199254740992", "error", "without changing it"),
            ("wide", "0.1", "0.1", "pass"), ("wide", '"5"', "5", "error"), ("wide", "null", "0", "error"),
            ("narrow", "16777216", "16777216", "pass"), ("narrow", "16777217", "16777216", "error"),
            ("narrow", "0.1", "0.1", "pass"), ("small", "127", "127", "pass"), ("small", "128", "-128", "error"),
            ("small", "1.0", "1", "error"), ("small", "true", "1", "error"), ("text", '"é😀"', '"é😀"', "pass"),
            ("text", "5", '"5"', "error"), ("text", "null", '""', "error"), ("flag", "1", "true", "error"),
            ("loose", '{"id":[9007199254740993]}', '{"id":[9007199254740992]}', "error"),
            ("loose", '{"id":[1.5,null,"a",7]}', '{"id":[1.5,null,"a",7]}', "pass"),
            ("fields", '{"id":9007199254740993}', "1", "error"), ("fields", '{"a":1,"b":2}', "2", "pass"),
            ("counts", '{"1":5}', "5", "pass"), ("counts", '{"1":5,"01":6}', "6", "error"),
            ("counts", '{"a":5}', "0", "error"), ("pair", "[1,2]", "3", "pass"), ("pair", "[1,2,3]", "3", "error"),
            ("pair", "[1]", "1", "error"), ("line", '{"count":1}', '{"count":1,"note":null}', "pass"),
            ("line", '{"count":1,"gift":true}', '{"count":1,"note":null}', "error", "gift"),
            ("line", '{"count":1,"COUNT":2}', '{"count":2,"note":null}', "error"),
            ("line", '{"count":null}', '{"count":0,"note":null}', "error"),
            ("lines", '[{"count":1},{"x":1}]', "2", "error"), ("number", "1.50", "1.5", "pass"),
            ("number", '"1.5"', "1.5", "error"),
            ("broken", None, '"caf\ufffd"', "fail", "not UTF-8"),
            ("seventh", None, "0.30000000000000004", "pass"), ("big", None, "1152921504606846976", "pass"),
            ("big", None, "1152921504606847000", "fail"), ("long", None, "123456792", "pass"),
            ("long", None, "123456790", "fail"), ("tenth", None, "0.1", "pass"), ("tiny", None, "0.0000001", "pass"),
            ("order", None, '{"Id":7,"Total":1.5}', "pass"),
            ("nested", None, '{"a":[1,2.5,"x",null,"buy"]}', "pass"), ("keys", None, '{"1":1}', "fail", "named"),
            ("odds", None, '{"odd 3":"odd 5"}', "pass"), ("price", None, "1.5", "fail", "object: the key $decimal"),
            ("label", None, '["x"]', "fail", "object: the key $text"), ("own", None, '{"a":["x"]}', "fail", "$text"),
            ("marker", None, "1.5", "fail", "object: the key $decimal"),
            ("both", None, "1", "pass"),
            ("hidden", None, '{"Count":1}', "fail", "secret"), ("partly", None, "1", "pass"),
            ("cycle", None, "null", "fail", "nested too deeply"), ("day", None, '"2026-01-02T00:00:00Z"', "pass"),
            ("bytes", None, '"aGk="', "pass"), ("wrapped", None, 'fails true "Failed"', "fail"),
            ("typed", None, 'fails true "Failed"', "pass"), ("plain", None, 'fails true "short"', "pass"),
        ])

    @unittest.skipUnless(shutil.which("javac"), "requires a JDK")
    def test_java(self):
        self.table("Shop.java:Shop", {"Shop.java": """
import java.math.*; import java.util.*; import java.util.concurrent.*;
interface Twice<T> { long twice(T x); }
public class Shop implements Twice<Long> {
    enum Tier { Gold; static Tier parse(String text) { return Gold; } }
    record Line(long count, String note) {}
    record Page<T>(T first, List<T> rest) {}
    record Price(String $decimal) {}
    record Label(String $text) {}
    sealed interface Result permits Done, Failed, None {}
    record Done(long y) implements Result {}
    record Failed(long y) implements Result {}
    record None() implements Result {}
    static class Base { int id = 1; } static class Twin extends Base { int id = 2; }
    static class Empty {}
    static class Node { Node next = this, back = this; }
    static class Inner extends RuntimeException {} static class Outer extends RuntimeException { Outer(Throwable t) { super(t); } }
    public long twice(Long x) { return x * 2; }
    long two(int x) { return -1; } long two(double x) { return 5; }
    double wide(double x) { return x; } float narrow(float x) { return x; } Double boxed(Double x) { return x; }
    byte small(byte x) { return x; } long primitive(long x) { return x; } Long number(Long x) { return x; }
    String text(String x) { return x; } boolean flag(Boolean x) { return x; } BigDecimal money(BigDecimal x) { return x; }
    char letter(char x) { return x; } char initial() { return 'A'; } Object loose(Object x) { return x; }
    long pair(long[] x) { return x[0]; } int items(Set<Long> x) { return x.size(); }
    long keys(Map<Integer, Long> x) { return x.get(1); } Tier tier(Tier x) { return x; } Line line(Line x) { return x; }
    long page(Page<Long> x) { return x.first() + x.rest().get(0); } <T extends Comparable<T>> T same(T x) { return x; }
    long later(java.time.LocalDate x) { return x.getDayOfMonth(); }
    String broken() { return "a\\ud800"; } double seventh() { return 0.1 + 0.2; } double big() { return 1L << 60; }
    float long_() { return 123456789; } float tenth() { return 0.1f; } double tiny() { return 1e-7; }
    Map<Object, Integer> twins() { Map<Object, Integer> m = new LinkedHashMap<>(); m.put(1, 9); m.put("1", 5); return m; }
    Map<Tier, Integer> tiers() { return Map.of(Tier.Gold, 1); } Map<Line, Integer> lines() { return Map.of(new Line(1, ""), 1); }
    Object unordered() { return new HashSet<>(List.of("b", "a", "Bb", "AaAa", "BBBB")); }
    Object linked() { return new LinkedHashSet<>(List.of("b", "a")); } Object sorted() { return new TreeSet<>(List.of(10, 9)); }
    Result done() { return new Done(1); } Result none() { return new None(); } Base twin() { return new Twin(); }
    Object empty() { return List.of(new Empty()); } Node cycle() { return new Node(); }
    Object partly() { return Map.of("y", 1, "f", new Empty()); }
    Price price() { return new Price("1.5"); } Object label() { return List.of(new Label("x")); }
    Object marker() { return Map.of("$decimal", "1.5"); } Object both() { return Map.of("$decimal", "1.5", "y", 1); }
    long waits() { return CompletableFuture.<Long>supplyAsync(() -> { throw new Inner(); }).join(); }
    long nested() throws Exception { throw new ExecutionException(new Inner()); }
    long outer() { throw new Outer(new Inner()); }
    CompletableFuture<Long> future() { return CompletableFuture.supplyAsync(() -> { throw new Outer(new Inner()); }); }
    Future<Long> stopped() { CompletableFuture<Long> f = new CompletableFuture<>(); f.cancel(true); return f; }
    long thread() throws Exception { Thread t = new Thread(() -> { throw new Inner(); }); t.start(); t.join(); return 1; }
}
"""}, [
            ("twice", "4", "8", "pass"), ("two", "5", "5", "error", "more than one method"),
            ("wide", "9007199254740992", "9007199254740992", "pass"), ("wide", "9007199254740993", "9007199254740992", "error"),
            ("wide", "0.1", "0.1", "pass"), ("wide", '"5"', "5", "error"), ("boxed", '"5"', "5", "error"),
            ("boxed", "9007199254740993", "9007199254740992", "error"), ("boxed", "null", "null", "pass"),
            ("narrow", "16777217", "16777216", "error"), ("narrow", "16777216", "16777216", "pass"), ("narrow", "0.1", "0.1", "pass"),
            ("small", "128", "-128", "error"), ("primitive", "null", "0", "error"), ("primitive", "1.5", "1", "error"),
            ("number", '"5"', "5", "error"), ("text", "5", '"5"', "error"), ("text", '"é😀"', '"é😀"', "pass"),
            ("flag", '"true"', "true", "error"), ("money", '"1.5"', "1.5", "error"), ("money", "1.50", "1.5", "pass"),
            ("letter", '"A"', '"A"', "pass"), ("letter", "65", '"A"', "error"), ("initial", None, "65", "fail"),
            ("initial", None, '"A"', "pass"), ("loose", '{"a":[9007199254740993,null]}', '{"a":[9007199254740993,null]}', "pass"),
            ("pair", '["1"]', "1", "error"), ("items", "[1,2]", "2", "pass"), ("items", "[1,1]", "1", "error"),
            ("keys", '{"1":5}', "5", "pass"), ("keys", '{"01":5}', "5", "error"), ("tier", '"Gold"', '"Gold"', "pass"),
            ("tier", '"GOLD"', '"Gold"', "error"), ("line", '{"count":1}', '{"count":1,"note":null}', "pass"),
            ("line", '{"count":1,"gift":2}', '{"count":1,"note":null}', "error", "no field [gift]"),
            ("line", '{"note":"x"}', '{"count":0,"note":"x"}', "error"), ("page", '{"first":1,"rest":[2]}', "3", "pass"),
            ("same", "5", "5", "pass"), ("later", '"2026-01-02"', "2", "pass"),
            ("broken", None, '"a\ufffd"', "fail", "half a character"), ("seventh", None, "0.30000000000000004", "pass"),
            ("big", None, "1152921504606846976", "pass"), ("big", None, "1152921504606847000", "fail"),
            ("long_", None, "123456792", "pass"), ("long_", None, "123456790", "fail"), ("tenth", None, "0.1", "pass"),
            ("tiny", None, "0.0000001", "pass"), ("twins", None, '{"1":5}', "fail", "named 1"), ("tiers", None, '{"Gold":1}', "pass"),
            ("lines", None, "null", "fail", "a key that is not"), ("unordered", None, '["AaAa","BBBB","Bb","a","b"]', "pass"),
            ("linked", None, '["b","a"]', "pass"), ("sorted", None, "[9,10]", "pass"), ("done", None, '{"Done":{"y":1}}', "pass"),
            ("done", None, "1", "fail"), ("none", None, '"None"', "pass"), ("twin", None, '{"id":2}', "fail", "named id"),
            ("empty", None, "[{}]", "fail", "no fields"), ("cycle", None, "null", "fail", "nested too deeply"),
            ("partly", None, "1", "pass"), ("price", None, "1.5", "fail", "object: the key $decimal"),
            ("label", None, '["x"]', "fail", "object: the key $text"), ("marker", None, "1.5", "fail", "object: the key $decimal"),
            ("both", None, "1", "pass"), ("waits", None, 'fails true "Inner"', "fail", "CompletionException"),
            ("nested", None, 'fails true "Inner"', "fail", "ExecutionException"), ("nested", None, 'fails true "ExecutionException"', "pass"),
            ("outer", None, 'fails true "Outer"', "pass"), ("outer", None, 'fails true "Inner"', "fail"),
            ("future", None, 'fails true "Outer"', "pass"), ("future", None, 'fails true "Inner"', "fail"),
            ("stopped", None, 'fails true "CancellationException"', "pass"), ("thread", None, "1", "error", "Inner"),
        ])

    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_dotnet(self):
        self.table("Shop.csproj:My.Shop", {"Shop.csproj": PROJECT, "Shop.cs": """
using System; using System.Collections; using System.Collections.Generic; using System.Collections.Immutable; using System.Linq;
using System.Text.Json; using System.Text.Json.Nodes; using System.Text.Json.Serialization; using System.Threading.Tasks;
namespace My;
public class Shop {
    public enum Tier { Gold, Silver }
    public record Line(long Count, string? Note, int Size = 7);
    public record Named(long Count, string Note);
    public class Bag { public long Count { get; set; } public string? Note; public long Twice => Count * 2; }
    public record Price([property: JsonPropertyName("$decimal")] string Amount);
    public record Label([property: JsonPropertyName("$text")] object Text);
    public abstract record Outcome { private Outcome() { } public record Done(long Y) : Outcome; public record Failed(long Y) : Outcome; public record None : Outcome; }
    [JsonDerivedType(typeof(Cat), "cat")] public class Pet { public long Age { get; set; } } public class Cat : Pet { }
    public class Empty { }
    public class Node { public Node Next => this; }
    public class Broken { public long Rate => throw new InvalidOperationException("rate"); }
    public class Inner : Exception { } public class Outer(Exception e) : Exception("outer", e) { }
    public long Two(int x) => -1; public long Two(double x) => 5; public long Spare(long x, long y = 5) => x + y;
    public long Either(long x) => 1; public long Either(long x, long y = 5) => 2;
    public double Wide(double x) => x; public float Narrow(float x) => x; public double? Boxed(double? x) => x; public decimal Money(decimal x) => x;
    public byte Small(byte x) => x; public long Primitive(long x) => x; public long? Number(long? x) => x; public string? Text(string? x) => x;
    public bool Flag(bool x) => x; public char Letter(char x) => x; public char Initial() => 'A'; public object? Loose(object? x) => x;
    public long Pair(long[] x) => x[0]; public int Items(HashSet<long> x) => x.Count; public long Keys(Dictionary<int, long> x) => x[1];
    public Tier Level(Tier x) => x; public Line Whole(Line x) => x; public Named Strict(Named x) => x; public Bag Held(Bag x) => x;
    public double Rows(List<double> x) => x[0]; public long Later(DateOnly x) => x.Day; public string Same(Guid x) => x.ToString();
    public string Cut() => "a\\ud800"; public double Seventh() => 0.1 + 0.2; public double Big() => 1L << 60; public float Long() => 123456789f;
    public float Tenth() => 0.1f; public double Tiny() => 1e-7; public decimal Paid() => 1.50m; public double Zero() => -0.0;
    public Tier Unknown() => (Tier)7; public (long, string) Tuple() => (1, "a"); public JsonNode Json() => JsonNode.Parse("{\\"a\\":1.50}")!;
    public object Twins() => new Dictionary<object, long> { [1] = 5, ["1"] = 5 }; public object Tiers() => new Dictionary<Tier, long> { [Tier.Gold] = 1 };
    public object Lines() => new Dictionary<Bag, long> { [new Bag()] = 1 };
    public object Unordered() => new HashSet<string> { "b", "Bb", "a" }; public object Sorted() => new SortedSet<long> { 10, 9 };
    public object Frozen() => ImmutableHashSet.Create(10L, 9L);
    public Outcome Done() => new Outcome.Done(1); public Outcome None() => new Outcome.None(); public Pet Kitten() => new Cat { Age = 1 };
    public object Bare() => new[] { new Empty() }; public object Cycle() => new Node(); public object Shaky() => new Broken();
    public object Partly() => new object[] { 1, double.NaN }; public object Deal() => new Price("1.5"); public object[] Tag() => [new Label("x")];
    public object Marker() => new Dictionary<string, string> { ["$decimal"] = "1.5" }; public object Odd() => new Label(5);
    public object Dollars() => new Dictionary<string, string> { ["$decimal"] = "1.5", ["b"] = "" };
    public object Lazy() => Enumerable.Range(1, 2).Select(x => x * 2); public object Act() => (Action)(() => { });
    public object Both() => new Bag { Count = 1, Note = "n" };
    public async Task<long> Waits() { await Task.Yield(); throw new Inner(); } public Task<long> Many() => Task.WhenAll(Waits()).ContinueWith(t => t.Result[0]);
    public long Outside() => throw new Outer(new Inner()); public async ValueTask<long> Soon() { await Task.Yield(); return 3; }
    public long Lost() { Task.Run(() => { throw new Inner(); }); System.Threading.Thread.Sleep(50); return 1; }
}
"""}, [
            ("Two", "5", "5", "error", "matches Two, found 2"), ("Spare", "1", "6", "pass"), ("Either", "1", "2", "error", "matches Either, found 2"),
            ("Wide", "9007199254740992", "9007199254740992", "pass"), ("Wide", "9007199254740993", "9007199254740992", "error"),
            ("Wide", "0.1", "0.1", "pass"), ("Wide", '"5"', "5", "error"), ("Boxed", '"5"', "5", "error"), ("Boxed", "null", "null", "pass"),
            ("Boxed", "9007199254740993", "9007199254740992", "error"), ("Rows", "[9007199254740993]", "9007199254740992", "error"),
            ("Narrow", "16777217", "16777216", "error"), ("Narrow", "16777216", "16777216", "pass"), ("Narrow", "0.1", "0.1", "pass"),
            ("Money", "1.50", "1.5", "pass"), ("Money", '"1.5"', "1.5", "error"), ("Small", "256", "0", "error"),
            ("Primitive", "null", "0", "error"), ("Primitive", "1.5", "1", "error"), ("Primitive", '"5"', "5", "error"),
            ("Number", '"5"', "5", "error"), ("Number", "null", "null", "pass"), ("Text", "5", '"5"', "error"), ("Text", '"é😀"', '"é😀"', "pass"),
            ("Flag", '"true"', "true", "error"), ("Letter", '"A"', '"A"', "pass"), ("Letter", "65", '"A"', "error"),
            ("Initial", None, "65", "fail"), ("Initial", None, '"A"', "pass"),
            ("Loose", '{"a":[9007199254740993,null]}', '{"a":[9007199254740993,null]}', "pass"),
            ("Pair", '["1"]', "1", "error"), ("Items", "[1,2]", "2", "pass"), ("Items", "[1,1]", "1", "error"),
            ("Keys", '{"1":5}', "5", "pass"), ("Keys", '{"01":5}', "5", "error"),
            ("Level", '"Gold"', '"Gold"', "pass"), ("Level", '"gold"', '"Gold"', "error"), ("Level", "1", '"Silver"', "error"),
            ("Level", '"1"', '"Silver"', "error"), ("Level", '"Gold, Silver"', '"Silver"', "error"),
            ("Whole", '{"count":1}', '{"count":1,"note":null,"size":7}', "pass"),
            ("Whole", '{"note":"x"}', '{"count":0,"note":"x","size":7}', "error", "it has no Count"),
            ("Whole", '{"count":1,"gift":2}', '{"count":1,"note":null,"size":7}', "error"),
            ("Strict", '{"count":1}', '{"count":1,"note":null}', "error", "it has no Note"),
            ("Held", '{"count":1,"note":"n"}', '{"count":1,"note":"n","twice":2}', "pass"),
            ("Held", '{"count":1,"twice":5}', '{"count":1,"note":null,"twice":2}', "error", "nothing can set Twice"),
            ("Later", '"2026-01-02"', "2", "pass"),
            ("Cut", None, '"a\ufffd"', "fail", "half a character"), ("Seventh", None, "0.30000000000000004", "pass"),
            ("Big", None, "1152921504606846976", "pass"), ("Big", None, "1152921504606847000", "fail"),
            ("Long", None, "123456792", "pass"), ("Long", None, "123456790", "fail"), ("Tenth", None, "0.1", "pass"),
            ("Tiny", None, "0.0000001", "pass"), ("Paid", None, "1.5", "pass"), ("Zero", None, "0", "pass"),
            ("Unknown", None, "7", "fail", "$unsupported"), ("Tuple", None, '[1,"a"]', "pass"), ("Json", None, '{"a":1.5}', "pass"),
            ("Twins", None, '{"1":5}', "fail", "named 1"), ("Tiers", None, '{"Gold":1}', "pass"), ("Lines", None, "null", "fail", "a key that is not"),
            ("Unordered", None, '["Bb","a","b"]', "pass"), ("Sorted", None, "[9,10]", "pass"), ("Frozen", None, "[10,9]", "pass"),
            ("Done", None, '{"Done":{"y":1}}', "pass"), ("Done", None, "1", "fail"), ("None", None, '"None"', "pass"),
            ("Kitten", None, '{"age":1}', "fail", "cat"), ("Bare", None, "[{}]", "fail", "no public fields"),
            ("Cycle", None, "null", "fail", "nested too deeply"), ("Shaky", None, "null", "fail", "rate"), ("Partly", None, "1", "fail", "NaN"),
            ("Deal", None, "1.5", "fail", "object: the key $decimal"), ("Tag", None, '["x"]', "fail", "object: the key $text"),
            ("Marker", None, "1.5", "fail", "object: the key $decimal"), ("Odd", None, "5", "fail"), ("Dollars", None, "1.5", "fail"),
            ("Lazy", None, "[2,4]", "pass"), ("Act", None, "null", "fail", "$unsupported"), ("Both", None, '{"count":1,"note":"n","twice":2}', "pass"),
            ("Waits", None, 'fails true "Inner"', "pass"), ("Many", None, 'fails true "Inner"', "fail", "AggregateException"),
            ("Outside", None, 'fails true "Outer"', "pass"), ("Outside", None, 'fails true "Inner"', "fail"), ("Soon", None, "3", "pass"),
            ("Lost", None, "1", "error", "nobody waited for"),
        ])

    @needs_kotlin
    def test_kotlin(self):
        (self.root / "Shop.kt").write_text("""package shop
sealed class Result { data class Done(val y: Long) : Result(); object None : Result() }
enum class Tier { Gold }
data class Line(val count: Long, val note: String? = "x")
data class Price(val `$decimal`: String)
class Shop {
    fun wide(x: Double) = x
    fun line(x: Line) = x
    fun tier(x: Tier) = x
    @JvmOverloads fun spare(x: Long, y: Long = 5) = x + y
    fun two(x: Int) = 1
    fun two(x: Long) = 2
    fun done(): Result = Result.Done(1)
    fun none(): Result = Result.None
    fun price() = Price("1.5")
    fun counts() = listOf(1u)
    fun sorted() = hashSetOf("b", "a", "AaAa", "BBBB")
}
""")
        shutil.copy(kotlin(self.root / "Shop.kt", self.root / "classes"), self.root / "stdlib.jar")
        self.table("classes,stdlib.jar:shop.Shop", {}, [
            ("wide", "9007199254740993", "9007199254740992", "error"), ("line", '{"count":1}', '{"count":1,"note":null}', "pass"),
            ("line", '{"count":1,"no":2}', '{"count":1,"note":null}', "error", "no field"), ("tier", '"gold"', '"Gold"', "error"),
            ("spare", "1", "6", "pass"), ("two", "1", "2", "error", "more than one method"), ("done", None, '{"Done":{"y":1}}', "pass"),
            ("none", None, '"None"', "pass"), ("price", None, "1.5", "fail", "object: the key $decimal"),
            ("counts", None, '[{"data":1}]', "fail", "not a value"), ("sorted", None, '["AaAa","BBBB","a","b"]', "pass"),
        ])


class Headers(Case):
    """A stored pass depends on every header, and the compiler's own list says which those are."""

    def check(self, suffix):
        (self.root / "lib").mkdir()
        header, source = self.root / "lib/rates.h", self.root / f"shop{suffix}"
        header.write_text("static long rate(long n) { return n * 2; }\n")
        source.write_text('#include "lib/rates.h"\nlong total(long n) { return rate(n); }\n')
        self.rule.write_text("flow total\nin n 0..9\nout y = n * 2\n")
        flow = dict(hook=f"shop{suffix}:total", checkpoint=True)
        self.prove(self.project(flow))
        self.assertEqual(self.prove(self.project(flow))["checkpoint"]["reused"], 1)
        header.write_text("static long rate(long n) { return n * 2 + (n == 9); }\n")
        self.assertEqual(self.first(self.project(flow))["input"], [9])
        header.rename(self.root / "lib/rates.table")
        source.write_text(source.read_text().replace("rates.h", "rates.table"))
        with self.assertRaisesRegex(ValueError, "Untracked compiler input"):
            self.prove(self.project(flow))
        self.assertEqual(self.first(self.project(dict(flow, trees=["lib"])))["input"], [9])

    def hidden(self, suffix, include, flags="CFLAGS", folder="C_INCLUDE_PATH"):
        """Every way to read a header the compiler would call a system one, and every way to link a file."""
        app, vendor = self.root / "app", self.root / "vendor"
        app.mkdir(), vendor.mkdir()
        (vendor / "rates.h").write_text("static long rate(long n) { return n * 2; }\n")
        (vendor / "api.h").write_text('#pragma GCC system_header\n#include "rates.h"\n')
        (vendor / "rates.o").write_text("")
        self.rule.write_text("flow total\nin n 0..9\nout y = n * 2\n")
        flow = dict(hook=f"app/shop{suffix}:total", checkpoint=True)
        for name, text, env in (("-isystem", "<rates.h>", {flags: f"-isystem '{vendor}'"}),
                                ("folder", "<rates.h>", {folder: str(vendor)}), ("pragma", '"../vendor/api.h"', {})):
            with self.subTest(name), patch.dict(os.environ, env):
                (app / f"shop{suffix}").write_text(f"{include}#include {text}\nlong total(long n) {{ return rate(n); }}\n")
                self.prove(self.project(dict(flow, checkpoint=False)))
                with self.assertRaisesRegex(ValueError, r"Untracked compiler input.*vendor/rates\.h"):
                    self.prove(self.project(flow))
                self.prove(self.project(dict(flow, trees=["vendor"])))
        for words in (f"'{vendor}/rates.o'", "-lrates", "-Wl,-force_load,rates.a", "-O1 -framework Rates", "@rates.txt"):
            with self.subTest(words), patch.dict(os.environ, {flags: words}):
                with self.assertRaisesRegex(ValueError, f"{flags} links"):
                    self.prove(self.project(flow))
        with patch.dict(os.environ, {flags: "-O2 -Wall -I . -D LIMIT=1"}):
            self.prove(self.project(dict(flow, trees=["vendor"])))

    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_c(self):
        self.check(".c")
        self.hidden(".c", "")

    @unittest.skipUnless(shutil.which("c++"), "requires a C++ compiler")
    def test_cpp(self):
        self.check(".cpp")
        self.hidden(".cpp", "#include <string>\n", "CXXFLAGS", "CPLUS_INCLUDE_PATH")


@unittest.skipUnless(shutil.which("cargo"), "requires Cargo")
class Crate(Case):
    """A stored pass depends on everything the compiler and the build script of a crate read."""

    def setUp(self):
        super().setUp()
        self.app = self.root / "app"
        for path, text in {"Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n',
                           "Cargo.lock": 'version = 3\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n'}.items():
            self.write(path, text)
        self.rule.write_text("flow total\nin n 0..9\nout y = n * 2\n")
        self.flow = dict(hook="app/Cargo.toml:total", checkpoint=True)

    def write(self, path, text):
        file = self.app / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def after(self, change, **flow):
        """A pass is stored, and the change is then seen."""
        flow = dict(self.flow, **flow)
        self.prove(self.project(flow))
        self.assertEqual(self.prove(self.project(flow))["checkpoint"]["reused"], 1)
        change()
        self.assertEqual(self.first(self.project(flow))["input"], [0])

    def test_build_script(self):
        script = """fn main() {
    SAYS let rate = std::fs::read_to_string("native/rate.txt").unwrap();
    let file = std::path::Path::new(&std::env::var("OUT_DIR").unwrap()).join("rate.rs");
    std::fs::write(file, format!("const RATE: i64 = {};", rate.trim())).unwrap();
}
"""
        self.write("src/lib.rs", 'include!(concat!(env!("OUT_DIR"), "/rate.rs"));\npub fn total(n: i64) -> i64 { n * 2 + RATE }\n')
        self.write("build.rs", script.replace("SAYS", ""))
        self.write("native/rate.txt", "0")
        with self.assertRaisesRegex(ValueError, r"build script does not say.*native/rate\.txt"):
            self.prove(self.project(self.flow))
        self.after(lambda: self.write("native/rate.txt", "1"), trees=["app"])
        for watched in ("native/rate.txt", "native"):
            with self.subTest(watched):
                self.write("native/rate.txt", "0")
                self.write("build.rs", script.replace("SAYS", f'println!("cargo:rerun-if-changed={watched}");'))
                with self.assertRaisesRegex(ValueError, r"Untracked compiler input\. Add.*native/rate\.txt"):
                    self.prove(self.project(self.flow))
                self.after(lambda: self.write("native/rate.txt", "1"), trees=["app/native"])
        self.write("native/rate.txt", "0")
        self.after(lambda: self.edit(self.app / "build.rs", "rate.trim()", "1"), trees=["app"])

    def test_inputs(self):
        total = "pub fn total(n: i64) -> i64 { n * 2 + RATE }\n"
        self.write("src/lib.rs", 'const RATE: i64 = include_bytes!("../rate.bin")[0] as i64 - 48;\n' + total)
        self.write("rate.bin", "0")
        with self.assertRaisesRegex(ValueError, r"Untracked compiler input.*rate\.bin"):
            self.prove(self.project(self.flow))
        self.after(lambda: self.write("rate.bin", "1"), dependencies=["app/rate.bin"])
        rate = 'const RATE: i64 = option_env!("RATE").is_some() as i64;\n'
        self.write("src/lib.rs", rate + total)
        with patch.dict(os.environ):
            self.after(lambda: os.environ.update(RATE="1"))
        for setting in ('[env]\nRATE = "1"\n', '[build]\nrustflags = ["--cfg", "dear"]\n'):
            with self.subTest(setting):
                self.write("src/lib.rs", 'const RATE: i64 = (option_env!("RATE").is_some() || cfg!(dear)) as i64;\n' + total)
                self.after(lambda: self.write(".cargo/config.toml", setting))
                shutil.rmtree(self.app / ".cargo")
        (self.root / "shop.rs").write_text(rate + 'const NOTE: &[u8] = include_bytes!("note.bin");\n' + total)
        (self.root / "note.bin").write_text("0")
        with self.assertRaisesRegex(ValueError, r"Untracked compiler input.*note\.bin"):
            self.prove(self.project(dict(self.flow, hook="shop.rs:total")))
        with patch.dict(os.environ):
            self.after(lambda: os.environ.update(RATE="1"), hook="shop.rs:total", dependencies=["note.bin"])


class Example(Case):
    def test_postage(self):
        folder = ROOT / "examples/postage"
        for name, target, bug in (("postage.c", "postage", ("? 8500", "? 8505")), ("postage.cpp", "postage.quote", (" && cents % 2", "")),
                                  ("Postage.swift", "postage", (".bankers", ".plain"))):
            if not shutil.which(NEEDS[Path(name).suffix]):
                continue
            with self.subTest(name):
                shutil.copy(folder / "postage.rf", self.rule)
                shutil.copy(folder / name, self.root)
                hook = dict(hook=f"{name}:{target}")
                self.assertEqual(self.prove(self.project(hook))["rows"], 600)
                self.edit(self.root / name, *bug)
                self.assertEqual(self.first(self.project(hook))["field"], "price")


class Classes(Callers):
    """Java and Kotlin that something else built: a folder of class files, a jar, or both."""

    def charge(self, name, source, edits, build, hook):
        path = self.root / name
        path.write_text(source)
        clean = path.read_text()
        for old, new, status in (("", "", "pass"), *edits):
            with self.subTest(new):
                self.assertIn(old, clean)
                path.write_text(clean.replace(old, new, 1))
                build(path)
                # A stored pass must not outlive the classes it was proved with.
                self.prove(self.project(dict(hook=hook, checkpoint=True)), status)

    def jar(self, path):
        subprocess.run(["javac", "-d", self.root / "classes", path], check=True)
        subprocess.run(["jar", "--create", "--file", self.root / "shop.jar", "-C", self.root / "classes", "."], check=True)

    @unittest.skipUnless(shutil.which("jar"), "requires a JDK")
    def test_class_folder_and_jar(self):
        source = JAVA.replace("import java.math.*;", "package shop;\nimport java.math.*;", 1)
        edits = ('"Rush"', '"rush"', "fail"), ("HALF_EVEN", "HALF_UP", "fail")
        for place in ("classes", "shop.jar"):
            with self.subTest(place):
                self.charge("Shop.java", source, edits, self.jar, place + ":shop.Shop.charge")

    @unittest.skipUnless(shutil.which("jar"), "requires a JDK")
    def test_source_with_a_classpath(self):
        (self.root / "Rates.java").write_text("package rates; public class Rates { public static long twice(long n) { return n * 2; } }")
        (self.root / "Shop.java").write_text("class Shop { static long twice(long n) { return rates.Rates.twice(n); } }")
        self.rule.write_text("flow twice\nin n 0..9\nout y = n * 2\n")
        self.jar(self.root / "Rates.java")
        (self.root / "Rates.java").unlink()
        with self.assertRaisesRegex(ValueError, "build failed"):
            self.prove(self.project(dict(hook="Shop.java:twice")))
        self.prove(self.project(dict(hook="Shop.java,shop.jar:twice", checkpoint=True)))
        (self.root / "Rates.java").write_text("package rates; public class Rates { public static long twice(long n) { return n + n % 9; } }")
        self.jar(self.root / "Rates.java")
        self.prove(self.project(dict(hook="Shop.java,shop.jar:twice", checkpoint=True)), "fail")

    @needs_kotlin
    def test_kotlin_classes(self):
        def build(path):
            shutil.copy(kotlin(path, self.root / "classes"), self.root / "stdlib.jar")

        self.charge("Shop.kt", """package shop
import java.math.BigDecimal
import java.math.RoundingMode
enum class Tier(val rate: String) { gold("0.05"), basic("0.10") }
data class Answer(val label: String, val fee: BigDecimal, val free: Boolean)
class LookupError(text: String) : Exception(text)
object Prices {
    fun charge(tier: String, amount: BigDecimal, rush: Boolean): Answer {
        if (tier == "") throw LookupError("no tier")
        val fee = (amount * BigDecimal(Tier.valueOf(tier).rate)).setScale(2, RoundingMode.HALF_EVEN)
        return Answer(if (rush) "Rush" else "Normal", fee, amount.signum() == 0)
    }
}
fun charge(tier: String, amount: BigDecimal, rush: Boolean) = Prices.charge(tier, amount, rush)
""", (("HALF_EVEN", "HALF_UP", "fail"),), build, "classes,stdlib.jar:shop.ShopKt.charge")


class Exact(Case):
    """The value policy in C, C++, Swift and Rust. Every case of one function shares one build."""

    def cases(self, hook, *cases, **shared):
        """Each case is (inputs, outputs, status), and an output that must pass is the exact value."""
        for i, (given, wanted, _) in enumerate(cases):
            (self.root / f"case{i}.rf").write_text(f"flow t\n{given}\n{wanted}\n")
        flows = [dict(hook=hook, contract=f"case{i}.rf", **shared) for i in range(len(cases))]
        reports = self.project(*flows).dispatch(dict(op="prove"))["reports"]
        for i, (given, wanted, status) in enumerate(cases):
            with self.subTest(hook=hook, given=given, wanted=wanted):
                self.assertEqual(reports[f"F{i}"]["status"], status, reports[f"F{i}"])
                if status == "error":  # The caller refused it. The rule itself is sound.
                    self.assertRegex(reports[f"F{i}"]["reason"], "worker|depends on earlier inputs")
        return [reports[f"F{i}"] for i in range(len(cases))]

    def picks(self, hook, *values):
        """A function of one index. A value of None must not be described, so it can only fail."""
        reports = self.cases(hook, *((f"in n {i}..{i}", f"out y = {'null' if value is None else value}",
                                      "fail" if value is None else "pass") for i, value in enumerate(values)))
        for i, value in enumerate(values):
            if value is None:
                with self.subTest(hook=hook, unsupported=i):
                    self.assertIn("$unsupported", str(reports[i]["first"]["values"]["actual"]))

    def test_state_between_calls(self):
        """State that a call leaves behind shows, because the rows are sent again until a process has answered 1,000 calls.
        Output straight to descriptor 1 is not a reply."""
        for name, source in {"shop.c": """#include <unistd.h>
int f(int x) { static int calls; write(1, "[[0]]\\n", 6); return ++calls > MOST ? -1 : x; }
""", "shop.cpp": """#include <iostream>
#include <unistd.h>
int f(int x) { static thread_local int calls; std::cout << "[[0]]" << std::endl; write(1, "[[0]]\\n", 6); return ++calls > MOST ? -1 : x; }
""", "shop.rs": """thread_local!(static CALLS: std::cell::Cell<i64> = std::cell::Cell::new(0));
extern "C" { fn write(file: i32, text: *const u8, size: usize) -> isize; }
fn f(x: i64) -> i64 {
    println!("[[0]]");
    unsafe { write(1, b"[[0]]\\n".as_ptr(), 6) };
    CALLS.set(CALLS.get() + 1);
    if CALLS.get() > MOST { -1 } else { x }
}
""", "Shop.swift": """import Foundation
var calls = 0
func f(_ x: Int) -> Int { print("[[0]]"); _ = write(1, "[[0]]\\n", 6); calls += 1; return calls > MOST ? -1 : x }
"""}.items():
            if not shutil.which(NEEDS[Path(name).suffix]):
                continue
            for most, status in ((1000, "pass"), (999, "error")):
                (self.root / name).write_text(source.replace("MOST", str(most)))
                self.cases(f"{name}:f", ("in x 0..9", "out y = x", status))

    def takes(self, hook, *cases):
        """A function that returns 0 when its input arrived exactly. Each case is (input, status)."""
        self.cases(hook, *((f"in x {given}..{given}" if re.fullmatch(r"-?[\d.]+", given) else f"in x {given}",
                            "out y = 0", status) for given, status in cases))

    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_c(self):
        (self.root / "shop.c").write_text(r"""#include <math.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
__attribute__((constructor)) static void loud(void) { write(1, "[{\"y\":0}]\n", 10); }
double wide(int n) { double all[] = {20.0, 100.0, 1152921504606846976.0, 0.1, 1e-7, 123456.75, -0.5, 1e22}; return all[n]; }
float narrow(int n) { float all[] = {123456792, 0.1f, 16777216, 0.3f}; return all[n]; }
const char *text(int n) { const char *all[] = {"caf\xc3\xa9", "\xff", "\xe2\x82", "a\xc0\xaf", "\xed\xa0\x80", NULL}; return all[n]; }
long real(double x) { return x == 16777217 || x == 0.1 ? 0 : 1; }
long small(float x) { return x == 16777216 || x == 0.1f ? 0 : 1; }
long word(const char *x) { return !strcmp(x, "true") ? 0 : 1; }
""")
        self.picks("shop.c:wide", "20.00", 100, 1152921504606846976, "0.1", "0.0000001", "123456.75", "-0.5", 10 ** 22)
        self.picks("shop.c:narrow", 123456792, "0.1", 16777216, "0.3")
        self.picks("shop.c:text", '"caf\u00e9"', None, None, None, None, "null")
        self.takes("shop.c:real", ("16777217", "pass"), ("9007199254740993", "error"), ("0.10", "pass"), ("16777217.0", "pass"))
        self.takes("shop.c:small", ("16777216", "pass"), ("16777217", "error"), ("0.1", "pass"), ('"0.1"', "error"))
        self.takes("shop.c:word", ('"true"', "pass"), ("true", "error"), ("false", "error"))

    def fields(self, path, write, fields):
        """One function whose result has every field. A wanted value of None must not be described."""
        good, bad = ([field for field in fields if (field[2] is None) is missing] for missing in (False, True))
        for title, some, status in (("described", good, "pass"), ("refused", bad, "fail")):
            place = path.format(title)
            (self.root / place).write_text(write([(f"r{i}", kind, value) for i, (kind, value, _) in enumerate(some)]))
            outs = "\n".join(f"out r{i} = {'null' if value is None else value}" for i, (*_, value) in enumerate(some))
            [report] = self.cases(f"{place}:results", ("in n 0..0", outs, status))
            for i, seen in enumerate(some if status == "fail" else ()):
                with self.subTest(seen):
                    self.assertIn("$unsupported", str(report["first"]["values"]["actual"][f"r{i}"]))

    @unittest.skipUnless(shutil.which("rustc"), "requires Rust")
    def test_rust(self):
        shapes = r"""use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
/* enum Fake { Money(i64) } */ const NOTE: &str = "enum Fake { Money(i64) }"; const RAW: &str = r#"enum "Fake" { Money(i64) }"#;
#[derive(Debug, Clone)] struct Circle { size: i64 }
#[derive(Debug, Clone)] struct Square { size: i64 }
#[derive(Debug, Clone)] enum Shape { Circle(Circle), Square(Square), Flat { size: i64 }, Empty }
#[derive(Debug, Clone)] enum Move { Charge(i64), Refund(i64) }
#[derive(Debug, Clone)] struct Money(i64);
#[derive(Debug, Clone)] struct Wide<'a, T: Into<Vec<i64>>> where T: Clone { cost: T, note: &'a str }
"""
        self.fields("{}.rs", lambda some: shapes + "#[derive(Debug)] struct Results { "
                    + " ".join(f"{name}: {kind}," for name, kind, _ in some) + " }\nfn results(_n: i64) -> Results { Results { "
                    + " ".join(f"{name}: {value}," for name, _, value in some) + " } }\n", (
            ("Shape", "Shape::Circle(Circle { size: 1 })", '{"Circle":{"size":1}}'), ("Circle", "Circle { size: 1 }", '{"size":1}'),
            ("Shape", "Shape::Flat { size: 1 }", '{"Flat":{"size":1}}'), ("Shape", "Shape::Empty", '"Empty"'),
            ("Move", "Move::Refund(1)", '{"Refund":1}'), ("Money", "Money(5)", 5), ("Option<Money>", "Some(Money(5))", 5),
            ("Wide<'static, Vec<i64>>", 'Wide { cost: vec![1], note: "a" }', '{"cost":[1],"note":"a"}'),
            ("f64", "20.0", 20), ("f64", "1152921504606846976.0", 1152921504606846976), ("f64", "1e22", 10 ** 22), ("f64", "1e-7", "0.0000001"),
            ("f64", "-1.5e-9", "-0.0000000015"), ("f64", "123456.75", "123456.75"), ("f64", "0.1f32 as f64", "0.10000000149011612"),
            ("f32", "123456792.0", 123456792), ("f32", "0.1", "0.1"), ("Vec<f32>", "vec![123456792.0, 0.3]", "[123456792,0.3]"),
            ("Option<Option<i64>>", "None", "null"), ("Option<Option<i64>>", "Some(None)", None), ("f64", "f64::NAN", None),
            ("HashSet<i64>", "(1..=4).collect()", "[1,2,3,4]"), ("BTreeSet<i64>", "[10, 9].into()", "[9,10]"),
            ("BTreeMap<&'static str, &'static str>", '[("$decimal", "1.5")].into()', None),
            ("Vec<BTreeMap<&'static str, &'static str>>", 'vec![[("$text", "x")].into()]', None)))
        (self.root / "extra.rs").write_text("#[derive(Debug)] pub enum Fee { Money(i64), None }\n")
        (self.root / "shop.rs").write_text(shapes + r"""
#[path = "extra.rs"] mod extra;
struct Loud(&'static str);
impl std::fmt::Debug for Loud { fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result { f.write_str(self.0) } }
#[derive(Debug)] enum Refusal { Late, Low(Loud), Short { by: i64 } }
fn loud(n: i64) -> Result<i64, Loud> {
    Err(Loud(["invalid currency, not invalid amount", "invalid", "invalid(5)", "invalid (5)", "invalid(5) twice", "\"invalid\"", "5", "invalid {5"][n as usize]))
}
fn refuse(n: i64) -> Result<i64, Refusal> { Err(match n { 0 => Refusal::Late, 1 => Refusal::Low(Loud("a")), _ => Refusal::Short { by: 1 } }) }
fn text(_n: i64) -> Result<i64, String> { Err("too late".into()) }
fn boxed(n: i64) -> Result<i64, Box<dyn std::error::Error>> { if n == 0 { Err("too late".into()) } else { Ok("x".parse::<i64>()?) } }
fn code(_n: i64) -> Result<i64, i32> { Err(5) }
#[derive(Debug)] enum Discount { None, Half, Some(i64) }
fn root(_n: i64) -> Option<Discount> { Some(Discount::None) }
fn some(_n: i64) -> Discount { Discount::Some(5) }
#[derive(Debug)] struct Quote { price: Option<i64>, cut: Discount, fee: Option<extra::Fee>, moves: (Option<i64>, Vec<Option<Discount>>) }
fn quote(_n: i64) -> Quote { Quote { price: None, cut: Discount::None, fee: Some(extra::Fee::Money(3)), moves: (None, vec![None, Some(Discount::Half)]) } }
type Maybe = Option<i64>;
#[derive(Debug)] struct Hidden { price: Maybe }
fn hidden(_n: i64) -> Hidden { Hidden { price: None } }
fn single(x: f32) -> f32 { x }
fn exact(x: f64) -> i64 { if x == 16777217.0 || x == 0.1 { 0 } else { 1 } }
fn small(x: f32) -> i64 { if x == 16777216.0 || x == 0.1 { 0 } else { 1 } }
#[derive(PartialEq, Eq, Hash)] struct Same(i64);
impl std::fmt::Display for Same { fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result { f.write_str("same") } }
fn clash(_n: i64) -> HashMap<Same, i64> { [(Same(1), 9), (Same(2), 5)].into() }
fn marker(_n: i64) -> HashMap<String, String> { [("$text".to_string(), "x".to_string())].into() }
fn set(_n: i64) -> HashSet<String> { ["d", "b", "a", "c"].map(String::from).into() }
fn twice(_n: i64) -> Option<Option<i64>> { Some(None) }
fn wraps(x: u8) -> u8 { x + 1 }
fn long(x: Vec<f64>) -> usize { (x[0] == 1.0 / 9.0) as usize }
""")
        self.cases("shop.rs:long", (f"in x [0.{'1' * 39}]", "out y = 1", "pass"))
        for name, *cases in (
                ("loud", *((i, f'fails n >= 0 "{word}"\nout y = 0', status) for i, word, status in (
                    (0, "invalid", "fail"), (0, "Loud", "pass"), (1, "invalid", "pass"), (2, "invalid", "pass"), (3, "Loud", "pass"),
                    (4, "Loud", "pass"), (5, "Loud", "pass"), (6, "Loud", "pass"), (7, "Loud", "pass")))),
                ("refuse", *((i, f'fails n >= 0 "{word}"\nout y = 0', "pass") for i, word in enumerate(("Late", "Low", "Short")))),
                ("text", (0, 'fails n >= 0 "too late"\nout y = 0', "pass")),
                ("boxed", (0, 'fails n >= 0 "too late"\nout y = 0', "pass"), (1, 'fails n >= 0 "ParseIntError"\nout y = 0', "pass")),
                ("code", (0, 'fails n >= 0 "i32"\nout y = 0', "pass")),
                ("root", (0, "out y = null", "fail"), (0, 'out y = "None"', "pass")), ("some", (0, 'out y = {"Some":5}', "pass")),
                ("quote", (0, 'out y = {"price":null,"cut":"None","fee":{"Money":3},"moves":[null,[null,"Half"]]}', "pass")),
                ("hidden", (0, "out price = null", "fail")), ("clash", (0, 'out y = {"same":9}', "fail"), (0, 'out y = {"same":5}', "fail")),
                ("marker", (0, 'out y = "x"', "fail")), ("set", (0, 'out y = ["a","b","c","d"]', "pass")), ("twice", (0, "out y = null", "fail")),
                ("wraps", (255, 'fails n == 255 "panic"\nout y = 0', "pass"))):
            self.cases(f"shop.rs:{name}", *((f"in n {i}..{i}", *rest) for i, *rest in cases))
        self.takes("shop.rs:exact", ("16777217", "pass"), ("9007199254740993", "error"), ("0.10", "pass"))
        self.cases("shop.rs:single", ("in x 0..3", "out y = x", "pass"))  # Integer rows alone.
        self.cases("shop.rs:single", ("in x 16777217..16777217", "out y = x", "error"))
        self.takes("shop.rs:small", ("16777216", "pass"), ("16777217", "error"), ("0.1", "pass"), ('"0.1"', "error"))

    @unittest.skipUnless(shutil.which("swiftc"), "requires Swift")
    def test_swift_results(self):
        shapes = r"""import Foundation
enum Shape { case circle(Int), square(side: Int), both(Int, String), empty }
enum Loud: CustomStringConvertible { case low, high(Int); var description: String { "medium" } }
enum Grade: String { case top = "A" }
enum Size { case big }
enum Choice { case none, some(Int) }
class Base { private let cost = 1 }
class Twice: Base { private let cost = 2 }
class Sum: Base { let total = 2 }
struct Liar: CustomReflectable { let cost = 1; var customMirror: Mirror { Mirror(self, children: ["cost": 5]) } }
struct Money: LosslessStringConvertible { let description: String; init(_ text: String) { description = text } }
"""
        self.fields("{}.swift", lambda some: shapes + "struct Results { " + "; ".join(f"let {name}: {kind} = {value}" for name, kind, value in some)
                    + " }\nfunc results(_ n: Int) -> Results { Results() }\n", (
            ("Shape", ".circle(1)", '{"circle":1}'), ("Shape", ".square(side: 1)", '{"square":{"side":1}}'),
            ("Shape", '.both(1, "a")', '{"both":[1,"a"]}'), ("Shape", ".empty", '"empty"'), ("Loud", ".low", '"low"'),
            ("Loud", ".high(1)", '{"high":1}'), ("Grade", ".top", '"A"'), ("Choice", ".none", '"none"'), ("Choice?", "Choice.none", '"none"'),
            ("Choice", ".some(5)", '{"some":5}'), ("Sum", "Sum()", '{"total":2,"cost":1}'), ("Twice", "Twice()", None), ("Liar", "Liar()", None),
            ("Double", "20", 20), ("Double", "1152921504606846976", 1152921504606846976), ("Double", "1e22", 10 ** 22), ("Double", "-0.0", 0),
            ("Double", "1e-7", "0.0000001"), ("Double", "-1.5e-9", "-0.0000000015"), ("Double", "123456.75", "123456.75"),
            ("Double", "Double(Float(0.1))", "0.10000000149011612"), ("Float", "123456792", 123456792), ("Float", "0.1", "0.1"),
            ("CGFloat", "0.1", "0.1"), ("Double", ".infinity", None), ("Decimal", 'Decimal(string: "1.50")!', "1.5"), ("Decimal", ".nan", None),
            ("Money", 'Money("1.50")', "1.50"), ("Set<String>", '["d", "b", "a", "c"]', '["a","b","c","d"]'), ("NSSet", "[2, 1, 3]", "[1,2,3]"),
            ("[Int: Int]", "[1: 2]", '{"1":2}'), ("[Size: Int]", "[.big: 2]", '{"big":2}'), ("[[Int]: Int]", "[[1]: 2]", None),
            ("[AnyHashable: Int]", '[1: 9, "1": 5]', None), ("[String: String]", '["$decimal": "1.5"]', None),
            ("[[String: Any]]", '[["$text": "x"]]', None),
            ("Int??", ".some(.none)", None), ("Int??", ".none", "null"), ("[Int?]", "[nil, 1]", "[null,1]"),
            ("String", r'String(decoding: [0x61, 0xff], as: UTF8.self)', None), ("NSString", "NSString(characters: [0xd800], length: 1)", None),
            ("Any", "NSNumber(value: 1)", 1), ("Any", "NSNumber(value: true)", "true"), ("Any", "NSNumber(value: 0.5)", "0.5"),
            ("Any", 'try! JSONSerialization.jsonObject(with: Data(#"{"a":[1,true,null,"b"]}"#.utf8))', '{"a":[1,true,null,"b"]}'),
            ("Data", "Data([1])", None), ("() -> Void", "{}", None), ("Character", '"é"', '"é"')))

    @unittest.skipUnless(shutil.which("swiftc"), "requires Swift")
    def test_swift_inputs(self):
        (self.root / "Shop.swift").write_text(r"""import Foundation
/* func pick(_ x: Double) -> Int { 1 } */ let note = "func pick(_ x: Double) -> Int { 1 }"; let long = QUOTES
func pick(_ x: Double) -> Int { 1 }
QUOTES
struct Order: Decodable { let amount: Int; let isGift: Bool?; var rate: Double? = 1; var fee: Decimal? }
struct Pair: Decodable {
    let first: Int, second: Int
    init(from decoder: Decoder) throws {
        var list = try decoder.unkeyedContainer()
        (first, second) = (try list.decode(Int.self), try list.decode(Int.self))
    }
}
enum Move: Decodable { case charge(cents: Int), stop }
struct Either: Decodable {
    let text: String
    init(from decoder: Decoder) throws {
        if let list = try? decoder.unkeyedContainer() { text = "\(list.count!)"; return }
        let one = try decoder.singleValueContainer()
        text = try (try? "\(one.decode(Int.self))") ?? one.decode(String.self)
    }
}
enum Refusal: Error, CustomStringConvertible { case late, low(Int); var description: String { "invalid currency" } }
struct Loud: Error, CustomStringConvertible { let description = "late" }
func real(_ x: Double) -> Int { x == 16777217 || x == 0.1 ? 0 : 1 }
func small(_ x: Float) -> Int { x == 16777216 || x == 0.1 ? 0 : 1 }
func word(_ x: String) -> Int { x == "a" || x == "0.10" ? 0 : 1 }
func money(_ x: Decimal) -> Int { x == Decimal(string: "0.10")! || x > 5 ? 0 : 1 }
func whole(_ x: Int8) -> Int { x == 5 ? 0 : 1 }
func order(_ x: Order) -> Int { x.amount == 5 && x.isGift != true ? 0 : 1 }
func pair(_ x: Pair) -> Int { 0 }
func move(_ x: Move) -> Int { if case .charge(cents: 5) = x { 0 } else { 1 } }
func either(_ x: Either) -> String { x.text }
func set(_ x: Set<Int>) -> Int { x.count - 2 }
func link(_ x: URL) -> String { x.absoluteString }
func refuse(_ x: Int) throws -> Int { throw x == 0 ? Refusal.late : x == 1 ? Refusal.low(1) : Loud() as Error }
""".replace("QUOTES", '"' * 3))
        self.takes("Shop.swift:real", ("16777217", "pass"), ("9007199254740993", "error"), ("0.10", "pass"), ("true", "error"))
        self.takes("Shop.swift:small", ("16777216", "pass"), ("16777217", "error"), ("0.1", "pass"), ('"0.1"', "error"))
        self.takes("Shop.swift:word", ('"a"', "pass"), ("0.10", "pass"), ("true", "error"), ("null", "error"))
        self.takes("Shop.swift:money", ("0.1", "pass"), ('"0.1"', "error"))
        self.takes("Shop.swift:whole", ("5", "pass"), ("5.0", "pass"), ("5.5", "error"), ("300", "error"))
        self.takes("Shop.swift:order", ('{"amount":5}', "pass"), ('{"amount":5,"isGift":false,"fee":0.1}', "pass"),
                   ('{"amount":5,"gift":true}', "error"), ('{"isGift":false}', "error"), ('{"amount":"5"}', "error"),
                   ('{"amount":5,"rate":9007199254740993}', "error"), ('{"amount":5,"fee":0.%s}' % ("1" * 38), "pass"),
                   ('{"amount":5,"fee":0.%s}' % ("1" * 39), "error"))
        self.takes("Shop.swift:pair", ("[1,2]", "pass"), ("[1,2,3]", "error"), ("[1]", "error"))
        self.takes("Shop.swift:move", ('{"charge":{"cents":5}}', "pass"), ('{"charge":{"cents":5,"tax":1}}', "error"),
                   ('{"stop":{}}', "fail"), ('{"Charge":{"cents":5}}', "error"))
        self.takes("Shop.swift:set", ("[1,2]", "pass"), ("[1,2,2]", "error"))
        self.cases("Shop.swift:either", ("in x 5..5", 'out y = "5"', "pass"), ('in x "b"', "out y = x", "pass"), ("in x [1]", 'out y = "1"', "error"))
        self.cases("Shop.swift:link", ('in x "https://a.b/c"', "out y = x", "pass"))
        self.cases("Shop.swift:refuse", *((f"in x {i}..{i}", f'fails x >= 0 "{name}"\nout y = 0', "pass")
                                          for i, name in enumerate(("late", "low", "Loud"))))

    @unittest.skipUnless(shutil.which("swiftc"), "requires Swift")
    def test_swift_overloads(self):
        source = """protocol Priced { func total(_ x: Int) -> Int }
struct Shop: Priced {
    let rate: Int
    init(rate: Int = 2) { self.rate = rate }
    func total(_ x: Int) -> Int { func total(cents x: Int) -> Int { x }; return x * rate }
    func total(_ x: Int, _ y: Int) -> Int { -1 }
    func twice(_ x: Int8) -> Int { -1 }
    func some(_ x: Int, times: Int = 2, plus: Int = 0) -> Int { x * times + plus }
}
extension Shop { func twice(_ x: Double) -> Int { Int(x) * 2 } }
struct Other { func total(cents x: Int) -> Int { -1 } }
func make() -> Shop { Shop() }
func label(cents x: Int) -> Int { x * 2 }
func labels(cents x: Int) -> Int { x * 2 }
func labels(_ x: Int) -> Int { -1 }
func fee(_ x: Double) -> Int { Int(x) * 2 }
func fee(_ x: Int8) -> Int { -1 }
func most(_ x: Int, by: Int = 2) -> Int { x * by }
func any(_ x: Int...) -> Int { x[0] * 2 }
func pair(_ x: Int, _ y: Int) -> Int { x }
let bound = { (x: Int) in x * 2 }
"""
        (self.root / "Shop.swift").write_text(source)
        for hook in ("make:total", "Shop:total", "label", "most", "bound", "make:some"):
            with self.subTest(hook):
                self.cases(f"Shop.swift:{hook}", ("in x 0..9", "out y = x * 2", "pass"))
        for hook in ("make:twice", "labels", "fee", "any", "pair"):
            with self.subTest(hook), self.assertRaisesRegex(ValueError, "no pair takes 1" if hook == "pair" else "of your own"):
                self.cases(f"Shop.swift:{hook}", ("in x 0..9", "out y = x * 2", "error"))

    @unittest.skipUnless(shutil.which("c++"), "requires a C++ compiler")
    def test_cpp(self):
        # A field's type, its value and the JSON that must match it. None must not be described.
        fields = (
            ("double", "20.0", "20.00"), ("double", "1152921504606846976.0", 1152921504606846976), ("double", "1e-7", "0.0000001"),
            ("double", "0.1f", "0.10000000149011612"), ("double", "-0.0", 0), ("float", "123456792", 123456792), ("float", "0.1f", "0.1"),
            ("std::optional<int>", "{}", "null"), ("std::shared_ptr<int>", "std::make_shared<int>(4)", 4),
            ("std::optional<std::optional<int>>", "std::optional<int>()", None), ("int*", "new int(4)", None),
            ("std::map<double, int>", "{{1.0 / 3, 9}, {0.3333332, 5}}", '{"0.3333333333333333":9,"0.3333332":5}'),
            ("std::map<bool, int>", "{{true, 1}}", '{"true":1}'), ("std::map<Id, int>", "{{Id{7}, 1}}", '{"id 7":1}'),
            ("std::multimap<std::string, int>", '{{"a", 9}, {"a", 5}}', None),
            ("std::map<Loose, int>", "{{Loose{1}, 9}, {Loose{2}, 5}}", None), ("std::map<Quote, int>", "{{Quote{7}, 1}}", None),
            ("std::map<std::string, std::string>", '{{"$decimal", "1.5"}}', None),
            ("std::map<std::string, std::string>", '{{"$text", "x"}}', None),
            ("std::vector<std::map<std::string, std::string>>", '{{{"$unsupported", "x"}}}', None),
            ("std::map<std::string, int>", '{{"$text", 1}}', '{"$text":1}'),
            ("std::unordered_set<std::string>", '{"d", "b", "a", "c"}', '["a","b","c","d"]'), ("std::vector<int>", "{2, 1}", "[2,1]"),
            ("std::string", r'"caf\xc3\xa9"', '"caf\u00e9"'), ("std::string", r'"\xff"', None), ("char", r"'\xe9'", None),
            ("Raw", r'{"\xff"}', None), ("std::map<std::string, int>", r'{{"\xff", 1}}', None), ("Quote", "{7}", None),
            ("Extra", "Extra{}", None), ("Price", "{100.0000001}", "100.0000001"), ("Fixed<2>", "{150}", "1.50"),
            ("std::string", '"1.50"', "1.50"), ("std::string", '"1.50"', '"1.50"'),
            ("std::pair<std::string, int>", '{"1.50", 1}', '["1.50",1]'), ("std::variant<int, long>", "4", None))
        source = r"""#include <iomanip>
#include <iostream>
#include <map>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <unordered_set>
#include <variant>
#include <vector>
static bool loud = (std::cout << "[{\"$return\":0}]\n" << std::flush, true);
struct Quote { long count; operator bool() const { return count > 0; } bool operator<(const Quote& q) const { return count < q.count; } };
struct Id { long id; bool operator<(const Id& i) const { return id < i.id; }
    friend std::ostream& operator<<(std::ostream& out, const Id& i) { return out << "id " << i.id; } };
struct Loose { long id; bool operator<(const Loose& l) const { return id < l.id; } };
std::ostream& operator<<(std::ostream& out, const Loose&) { return out << "same"; }
struct Raw { std::string text; friend std::ostream& operator<<(std::ostream& out, const Raw& r) { return out << r.text; } };
struct Plain { friend std::ostream& operator<<(std::ostream& out, const Plain&) { return out << "plain"; } };
struct Extra : Plain { long extra = 9; };
struct Price { double value; friend std::ostream& operator<<(std::ostream& out, const Price& p) { return out << p.value; } };
template <int N> struct Fixed { long value; };
template <int N> std::ostream& operator<<(std::ostream& out, const Fixed<N>& f) {
    return out << std::fixed << std::setprecision(N) << f.value / 100.0;
}
"""
        self.fields("{}.cpp", lambda some: source + "struct Results { " + " ".join(f"{kind} {name} = {value};" for name, kind, value in some)
                    + " };\nResults results(int n) { return {}; }\n", fields)
        (self.root / "shop.cpp").write_text(source + r"""
int longest(std::vector<std::string> x) { return x[0].size(); }
std::tuple<std::string, int> two(int n) { return {"1.50", 1}; }
Quote quote(long x) { return {7}; }
struct Shape { virtual ~Shape() = default; virtual long sides() const { return 0; } };
struct Square : Shape { long sides() const override { return 4; } };
const Shape& shape(int n) { static Square square; return square; }
std::optional<int> nothing(int x) { return {}; }
struct Late { long left; Late(long n) : left(n) {} Late(Late&& from) : left(from.left) { from.left = 0; }
    ~Late() noexcept(false) { if (left) throw std::runtime_error("late"); } };
Late late(int n) { return Late(1); }
long real(double x) { return x == 16777217 || x == 0.1 ? 0 : 1; }
long small(float x) { return x == 16777216 || x == 0.1f ? 0 : 1; }
struct Word { std::string text; Word(bool) : text("bool") {} Word(const std::string& t) : text(t) {} };
long word(Word w) { return w.text == "bool"; }
int thrown(int n) { struct Local : std::runtime_error { using runtime_error::runtime_error; };
    if (n) throw std::string("\xff"); throw Local("x"); }
struct Quiet { bool on; Quiet(bool v) : on(v) {} };
int quiet(Quiet q) { return q.on; }
long twice(long x) { return x * 2; }
long twice(int x) { return -1; }
template <class T> long any(T x) { return x; }
long both(long x) { return x; }
template <class T> long both(T x) { return -1; }
""")
        self.cases("shop.cpp:two", ("in x 0..0", "out y = 1.50\nout z = 1", "pass"), ("in x 0..0", 'out y = "1.50"\nout z = 1', "pass"))
        self.cases("shop.cpp:quote", ("in x 1..1", "out count = 1", "fail"), ("in x 1..1", "out count = 7", "pass"))
        self.cases("shop.cpp:shape", ("in x 0..0", "out sides = 4", "pass"))
        self.cases("shop.cpp:nothing", ("in x 0..0", "out y = null", "pass"))
        self.cases("shop.cpp:late", ("in x 0..0", 'fails x == 0 "runtime_error"\nout left = 0', "error"))
        self.takes("shop.cpp:real", ("16777217", "pass"), ("9007199254740993", "error"), ("0.10", "pass"))
        self.takes("shop.cpp:small", ("16777216", "pass"), ("16777217", "error"), ("0.1", "pass"), ('"0.1"', "error"))
        self.cases("shop.cpp:longest", (f"in x [0.{'1' * 39}]", "out y = 41", "pass"))
        self.takes("shop.cpp:word", ('"a"', "pass"), ("5", "pass"), ("true", "error"))
        self.cases("shop.cpp:thrown", ("in x 0..0", 'fails x >= 0 "Local"\nout y = 0', "pass"),
                   ("in x 1..1", 'fails x >= 0 "Local"\nout y = 0', "fail"))
        for name in ("twice", "any", "both", "quiet"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "constructor from std::string" if name == "quiet" else "of your own"):
                self.cases(f"shop.cpp:{name}", ("in x 0..9", "out y = x * 2", "error"))



# Names that a language would write differently keep the rule's spelling somewhere.
ACCOUNTS = {
    ".go": """package shop
import "fmt"
type ShortError struct{}
func (ShortError) Error() string { return "short" }
type Account struct { balance, seen int64 }
func NewAccount(opening int64) *Account { return &Account{balance: opening} }
func (a *Account) Deposit(amount int64) int64 { fmt.Println("noise"); a.seen++; a.balance += amount; return a.balance }
func (a *Account) withdraw(amount int64) error {
	a.seen++
	if amount > a.balance { return ShortError{} }
	a.balance -= amount
	return nil
}
func (a *Account) Count() int { return int(a.seen) }
""", ".rs": """
#[derive(Debug)] struct ShortError;
struct Account { balance: i64, seen: u8 }
impl Account {
    fn new(opening: i64) -> Self { Account { balance: opening, seen: 0 } }
    async fn deposit(&mut self, amount: i64) -> i64 { println!("noise"); self.seen += 1; self.balance += amount; self.balance }
    fn withdraw(&mut self, amount: i64) -> Result<(), ShortError> {
        self.seen += 1;
        if amount > self.balance { return Err(ShortError); }
        self.balance -= amount;
        Ok(())
    }
    fn count(&self) -> u8 { self.seen }
}
""", ".java": """
import java.util.concurrent.CompletableFuture;
class Account {
    static class ShortError extends Exception { ShortError() { super("short"); } }
    private long balance; private int seen;
    Account(long opening) { balance = opening; }
    CompletableFuture<Long> deposit(long amount) {
        System.out.println("noise"); seen++; balance += amount;
        return CompletableFuture.completedFuture(balance);
    }
    void withdraw(int amount) throws ShortError {
        seen++;
        if (amount > balance) throw new ShortError();
        balance -= amount;
    }
    int count() { return seen; }
}
""", ".csproj": """
namespace Shop;
class ShortError() : System.Exception("short");
class Account(long opening) {
    internal long balance = opening;
    public int Count { get; private set; }
    internal async System.Threading.Tasks.Task<long> Deposit(long amount) {
        System.Console.WriteLine("noise"); await System.Threading.Tasks.Task.Yield();
        Count++; return balance += amount;
    }
    internal void Withdraw(int amount) {
        Count++;
        if (amount > balance) throw new ShortError();
        balance -= amount;
    }
}
""", ".cpp": """
#include <future>
#include <iostream>
#include <stdexcept>
struct ShortError : std::runtime_error { ShortError() : runtime_error("short") {} };
class Account {
    int seen = 0;
public:
    long balance;
    explicit Account(long opening) : balance(opening) {}
    std::future<long> deposit(long amount) {
        std::cout << "noise\\n"; seen++; balance += amount;
        return std::async([this] { return balance; });
    }
    void withdraw(int amount) {
        seen++;
        if (amount > balance) throw ShortError();
        balance -= amount;
    }
    int count() const { return seen; }
};
""", ".swift": """
struct ShortError: Error, CustomStringConvertible { let description = "short" }
struct Account {
    private(set) var balance: Int, seen = 0
    init(opening: Int) { balance = opening }
    mutating func deposit(_ amount: Int) async -> Int { print("noise"); seen += 1; balance += amount; return balance }
    mutating func withdraw(amount: Int) throws {
        seen += 1
        if amount > balance { throw ShortError() }
        balance -= amount
    }
    func count() -> Int { seen }
}
""", ".c": """
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
typedef struct account { long balance; int count; } account;
account *account_new(long opening) {
    account *made = calloc(1, sizeof *made);
    if (made) made->balance = opening;
    return made;
}
long account_deposit(account *a, long amount) { puts("noise"); a->count++; return a->balance += amount; }
void withdraw(account *a, int amount) {
    a->count++;
    if (amount <= a->balance) a->balance -= amount;
}
long account_balance(const account *a) { return a->balance; }
void account_free(account *a) { free(a); }
"""}
# C raises nothing, so its rule states what a refused withdrawal leaves behind.
QUIET = ACCOUNT.replace('  fails amount > balance "ShortError"\n', "").replace(
    "set balance = balance - amount", "set balance = if(amount > balance, balance, balance - amount)")
PROJECT = """<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework>
<Nullable>enable</Nullable></PropertyGroup></Project>"""


class Sequences(Case):
    """One object for each row, and the method each action names, in every compiled language."""

    def account(self, suffix, rule, source=None):
        source = source or ACCOUNTS[suffix]
        path = self.root / ("Account" + suffix.replace("csproj", "cs"))
        path.write_text(source)
        (self.root / "Account.csproj").write_text(PROJECT)
        (self.root / "go.mod").write_text("module shop\n\ngo 1.22\n")
        self.rule.write_text(rule)
        name = {".c": "account_new", ".csproj": "Shop.Account"}.get(suffix, "Account")
        project = self.project(dict(hook=f"Account{suffix}:{name}"))
        project.trees.scan(project.flows, lambda path: path)
        project.prepare(project.flows, False, frozenset())
        project.tell("F0", rule)
        return project, project.flows["F0"]

    @unittest.skipUnless(shutil.which("c++"), "requires a C++ compiler")
    def test_cpp_constructors(self):
        rule = "flow a\nin opening 0..2\nsteps 0..1\nstate b = opening\ndo pay n 1..1\n  set b = b + n\n  out b = b\n"
        for makers, status in (("Account(long n) : b(n) {}", None), ("Account(long n) : b(n) {} Account(int n) : b(-1) {}", "of your own"),
                               ("Account(long n) : b(n) {} template <class T> Account(T) : b(-1) {}", "of your own")):
            with self.subTest(makers):
                (self.root / "bank.cpp").write_text(f"struct Account {{ long b; {makers} long pay(long n) {{ return b += n; }} }};\n")
                self.rule.write_text(rule)
                project = self.project(dict(hook="bank.cpp:Account"))
                if status:
                    with self.assertRaisesRegex(ValueError, status):
                        self.prove(project)
                else:
                    self.prove(project)

    def send(self, suffix, rows, rule=ACCOUNT, code=0, source=None):
        """Speak the wire format without an engine."""
        project, flow = self.account(suffix, rule, source)
        command = project.command(flow, "run", self.rule, "--exhaustive", values=True)
        done = subprocess.run(command[command.index("--") + 1:], cwd=self.root, input=json.dumps(rows) + "\n",
                              text=True, capture_output=True)
        self.assertEqual(done.returncode == 0, code == 0, done)
        return json.loads(done.stdout) if code == 0 else done.stderr

    def run_engine(self, suffix, rule, source=None):
        project, flow = self.account(suffix, rule, source)
        command = project.command(flow, "run", self.rule, "--exhaustive", values=True)
        return json.loads(subprocess.run(command, cwd=self.root, capture_output=True, text=True).stdout)

    def spoken(self, suffix):
        rows = [[1, [["deposit", 2], ["withdraw", 5], ["withdraw", 1]]], [0, []], [0, [["deposit", 1]]]]
        if suffix == ".c":
            self.assertEqual(self.send(suffix, rows, QUIET), [[{"balance": 3}, {"balance": 3, "count": 2},
                             {"balance": 2, "count": 3}], [], [{"balance": 1}]])
        else:
            [first, second, third] = self.send(suffix, rows)
            self.assertEqual(first[1]["$raised"], "ShortError")
            self.assertEqual(first[2], {"balance": 2, "count": 3})
            self.assertEqual((first[0], second, third), ({"$return": 3}, [], [{"$return": 1}]))
        rule = QUIET if suffix == ".c" else ACCOUNT
        self.assertIn("audit", self.send(suffix, [[0, [["audit", 1]]]], rule, 1))
        self.send(suffix, [[0, [["withdraw", None]]]], rule, 1)
        self.send(suffix, [[0, [["withdraw"]]]], rule, 1)
        self.send(suffix, [[[["deposit", 1]]]], rule, 1)

    def proved(self, suffix):
        rule, good = QUIET if suffix == ".c" else ACCOUNT, ACCOUNTS[suffix]
        report = self.run_engine(suffix, rule)
        self.assertEqual((report["status"], report["executed"]), ("pass", 42), report)
        for old, new in ((r"-= amount", "-= 1"), (r"(\bseen|[Cc]ount)(\+\+| \+= 1)(?=\W*if)", r"\1 += 0")):
            with self.subTest(new):
                changed = re.sub(old, new, good, count=1)
                self.assertNotEqual(changed, good)
                report = self.run_engine(suffix, rule, changed)
                self.assertEqual(report["status"], "fail", report)
                self.assertIn("withdraw", report["first"]["field"])


    def refused(self, suffix, source, reason):
        """A constructor that needs other inputs is never replaced by an empty object."""
        rule = "flow a\nsteps 0..1\nstate b = 0\ndo pay n 1..1\n  set b = b + n\n  out b = b\n"
        with self.assertRaisesRegex((ValueError, AssertionError), reason):
            self.account(suffix, rule, source)

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_other_constructor_go(self):
        account = """package shop
type Account struct { b int64 }
func (a *Account) Pay(n int64) int64 { a.b += n; return a.b }
"""
        self.refused(".go", account + "func NewAccount(limit int64) *Account { return &Account{b: 100} }\n",
                     "NewAccount takes other inputs")
        self.assertEqual(self.run_engine(".go", self.rule.read_text(), account)["status"], "pass")

    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_uncallable_dotnet(self):
        for method, reason in (("long Pay<T>(T n) => 1;", "type parameters"), ("long Pay(ref long n) => 1;", "no caller can pass on"),
                               ("async void Pay(long n) { await System.Threading.Tasks.Task.Yield(); }", "Return Task instead"),
                               ("long Pay(System.ReadOnlySpan<long> n) => 1;", "no caller can pass on")):
            with self.subTest(method):
                rule = "flow a\nsteps 0..1\nstate b = 0\ndo pay n 1..1\n  set b = b + n\n  out b = b\n"
                account = "namespace Shop; public class Account { public long B => 1; public %s }"
                self.assertIn(reason, self.send(".csproj", [[[["pay", 1]]]], rule, 1, account % method))


for suffix, program in NEEDS.items():
    for kind in ("spoken", "proved"):
        test = unittest.skipUnless(shutil.which(program), f"requires {program}")(
            lambda self, kind=kind, suffix=suffix: getattr(self, kind)(suffix))
        setattr(Sequences, f"test_{kind}_{suffix[1:]}", test)


if __name__ == "__main__":
    unittest.main()
