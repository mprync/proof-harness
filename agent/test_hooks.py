"""Build real development hooks and prove the production application stays separate."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from . import project as projects
from .manifest import load
from .project import Project, close

ROOT = Path(__file__).resolve().parents[1]
CLI = Path(os.environ.get("PROOF_HARNESS_CLI", ROOT / "ph")).resolve()
ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()
RULE = ROOT / "examples/price/price.rf"


class HookTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "demo shop"
        self.root.mkdir()
        self.app = self.root / "app"
        self.app.mkdir()
        shutil.copyfile(RULE, self.root / "price.rf")

    def invoke(self, *args, code=0, data="", cwd=None):
        # A NuGet helper can inherit stderr long after an ordinary publish exits.
        with tempfile.TemporaryFile("w+t", encoding="utf-8", errors="replace") as log:
            result = subprocess.run(args, cwd=cwd or self.root, input=data, text=True,
                                    stdout=subprocess.PIPE, stderr=log, timeout=150)
            log.seek(0)
            result.stderr = log.read()
        self.assertEqual(result.returncode, code, (args, result.stdout, result.stderr))
        return result

    def prove(self, target, *, code=0, rows=1001, checks=None):
        result = self.invoke(CLI, "prove", "price.rf", "--hook", target, code=code)
        reply = json.loads(result.stdout)
        self.assertEqual(reply["status"], ["pass", "fail", "error"][code], result.stderr)
        if code:
            self.assertNotIn("proof_sha256", reply)
        else:
            self.assertEqual((reply["scope"], reply["full"], reply["final"], reply["coverage"],
                              reply["rows"], reply["checks"]),
                             ("rule", False, True, "exhaustive", rows, checks or rows))
            self.assertRegex(reply["proof_sha256"], "^[a-f0-9]{64}$")
        return reply

    def planted_defect(self, path, target, old, new):
        body = path.read_text()
        self.assertEqual(body.count(old), 1)
        mtime = path.stat().st_mtime_ns
        path.write_text(body.replace(old, new))
        os.utime(path, ns=(mtime, mtime))
        report = self.prove(target, code=1)["reports"]["rule"]
        self.assertEqual((report["failed"], report["first"]["input"], report["first"]["actual"]),
                         (1, [997], [1005]))

    def manifest(self, target):
        path = self.root / "project.json"
        path.write_text(json.dumps({"version":1, "global":[], "flows":[
            dict(id="price", contract="price.rf", hook=target, dependencies=[], watch=[],
                 count=64, seed=42, checkpoint=True)]}))
        return path

    def session(self, *ops):
        request = "".join(json.dumps(op) + "\n" for op in ops)
        result = self.invoke(CLI, "project", "project.json", data=request)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(replies), len(ops), result)
        return replies

    def project(self, manifest):
        project = Project(ENGINE, manifest)
        self.addCleanup(lambda: [close(host) for host in project.hosts.values()])
        return project

    def verify_extra_input(self, target, file, use_tree=False):
        # An isolated call can run without declarations. A stored proof must cover every reported build input.
        self.prove(target)
        manifest = self.manifest(target)
        prove = dict(op="prove")
        incomplete, = self.session(prove)
        self.assertEqual(incomplete["status"], "error", incomplete)
        self.assertIn(file.name, incomplete["reason"])
        self.assertIn("dependencies", incomplete["reason"])
        self.assertNotIn("proof_sha256", incomplete)
        doc = json.loads(manifest.read_text())
        name = str(file.relative_to(self.root))
        if use_tree:
            doc["flows"][0]["trees"] = [str(Path(name).parent)]
        else:
            doc["flows"][0]["dependencies"] = [name]
        manifest.write_text(json.dumps(doc))
        first, second = self.session(prove, prove)
        self.assertEqual(first["status"], "pass", first)
        self.assertEqual(second["checkpoint"]["reused"], 1)
        old = file.stat()
        file.write_bytes(file.read_bytes().replace(b"7", b"8"))
        os.utime(file, ns=(old.st_atime_ns, old.st_mtime_ns))
        failed, replay = self.session(dict(prove, paths=[name]), dict(op="replay", id="price"))
        self.assertEqual(failed["status"], "fail", failed)
        self.assertEqual(failed["checkpoint"]["reasons"], {"changed":1})
        self.assertEqual(replay["actual"], [8])


class Selectors(HookTest):
    def test_reject_ambiguous_and_invalid_hook_commands(self):
        path = self.manifest("app/Shop.csproj:Total")
        doc = json.loads(path.read_bytes())
        flow = doc["flows"][0]
        for change in [dict(worker=["dotnet"]), dict(build=["other"]), dict(scenario="r"),
                       dict(protocol="binary"), dict(call={"name":"price"}),
                       *(dict(hook=h) for h in (True, 1, {}, "", "app.dll:M", "p.rs:fee()", "a.rs:fee + 2",
                           "a.csproj:create:M", "p.go:one::two", "p.java:a.b", "p.rs:name/other"))]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                load(json.dumps({**doc, "flows":[{**flow, **change}]}).encode())

    def test_discovery_is_specific_and_never_compiles(self):
        folder = shutil.copytree(RULE.parent, self.root / "price",
                                 ignore=shutil.ignore_patterns(".proof-harness", "target", "bin", "obj"))
        project = self.project(folder / "hooks.json")
        for path, expected in [("native/Program.cs","net"), ("native/Cost.cs","net"), ("native/shop.go","go"),
                               ("native/Shop.java","java"), ("main.rs","rust"), ("native/go.mod","go")]:
            with self.subTest(path=path):
                reply = project.dispatch(dict(op="discover", path=path))
                self.assertEqual([f["id"] for f in reply["flows"]], ["price."+expected])
        self.assertEqual(len(project.dispatch(dict(op="discover", path="price.rf"))["flows"]), 4)
        info, = project.dispatch(dict(op="discover", id="price.net"))["flows"]
        self.assertEqual(info["hook"], "native/Shop.csproj:Total")
        self.assertEqual(info["domain_rows"], 1001)
        self.assertFalse((folder / ".proof-harness").exists())

    @unittest.skipUnless(os.name == "posix", "directory symlinks")
    def test_runtime_files_reached_through_a_linked_manifest_directory(self):
        manifest = self.manifest("app/shop.go:subtotal")
        (self.app / "shop.go").touch()
        actual = self.root / "nested/child/project"
        actual.mkdir(parents=True)
        manifest = manifest.rename(actual / manifest.name)
        self.app.rename(actual / "app")
        via = self.root / "alias"
        via.symlink_to(actual)
        project = self.project(via / manifest.name)
        for source in project.flows["price"]["sources"]:
            self.assertTrue((project.root / source).is_file(), source)


@unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
class AspNet(HookTest):
    def setUp(self):
        super().setUp()
        self.target = "app/Shop.csproj:Total"
        self.program = self.app / "Program.cs"
        (self.app / "Shop.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
    <AssemblyName>Ledger</AssemblyName>
  </PropertyGroup>
</Project>
""")
        self.program.write_text("""
var builder = WebApplication.CreateBuilder(args);
builder.Services.AddSingleton(_ => new Pricing(7));
await using var app = builder.Build();
var pricing = app.Services.GetRequiredService<Pricing>();
#if PROOF_HARNESS
if (ProofHarness.Run(pricing)) return;
#endif
Console.WriteLine("normal " + await pricing.Total(10));

sealed class Pricing(long fee) : IDisposable {
    public ValueTask<long> Total(long subtotal) =>
        ValueTask.FromResult(subtotal + fee + (subtotal == 997 ? 0 : 0));
    private long Hidden(long x) => x + fee;
    public long[] Pair(long x, long y) => [x+y, x-y];
    public void Dispose() => File.AppendAllText("events", "closed ");
}
""")

    def quiet(self):
        """An application that leaves a file behind never has a stored pass."""
        text = self.program.read_text()
        self.assertIn('File.AppendAllText("events", "closed ")', text)
        self.program.write_text(text.replace('=> File.AppendAllText("events", "closed ")', "{ }").replace("Dispose() { };", "Dispose() { }"))

    def test_registered_service_finalises_and_production_has_no_host(self):
        original = {p.name: p.read_bytes() for p in self.app.iterdir()}
        self.prove(self.target)
        self.assertEqual((self.root / "events").read_text(), "closed ")
        self.assertEqual({p.name: p.read_bytes() for p in self.app.iterdir()}, original)
        self.assertFalse((self.root / ".proof-harness").exists())
        out = self.root / "release"
        self.invoke("dotnet", "publish", "app/Shop.csproj", "-c", "Release", "-o", out,
                    "--nologo", "-p:NuGetAudit=false")
        dll = out / "Ledger.dll"
        self.assertNotIn(b"ProofHarness", dll.read_bytes())
        self.assertFalse(list(out.rglob("*Proof Harness*")))
        self.assertEqual(self.invoke("dotnet", dll, "--proof-harness=Total").stdout.strip(), "normal 17")
        self.planted_defect(self.program, self.target, "? 0 :", "? 1 :")

    def test_same_rule_and_ordered_results_on_the_hook_and_real_published_http_route(self):
        price = RULE.parent
        shutil.copyfile(price / "native/Program.cs", self.program)
        shutil.copyfile(price / "http.json", self.root / "http.json")
        output = self.root / "publish"
        artifacts = self.root / "artifacts"

        def publish():
            self.invoke("dotnet", "publish", "app/Shop.csproj", "-c", "Release", "--nologo",
                        "--artifacts-path", artifacts, "-o", output)
            return {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()}

        original = publish()
        dll = output / "Ledger.dll"
        self.assertNotIn(b"ProofHarness", original[Path("Ledger.dll")])
        manifest = self.manifest(self.target)
        doc = json.loads(manifest.read_bytes())
        doc["flows"].append(dict(id="release", contract="price.rf", dependencies=[], watch=[],
                                count=64, seed=42, scenario="http.json", worker=[
                                    "dotnet", str(dll), "--urls", "http://127.0.0.1:0", "--proof-harness=Total"]))
        manifest.write_text(json.dumps(doc))
        reply, = self.session(dict(op="prove", fresh=True))
        self.assertEqual(reply["status"], "pass", reply.get("reports", {}).get("release", reply))
        self.assertEqual(reply["checkpoint"]["executed_rows"], 2002)
        self.assertEqual(dll.read_bytes(), original[Path("Ledger.dll")])
        dev, release = reply["reports"].values()
        self.assertNotEqual(dev["worker"], release["worker"])
        for name in ("inputs", "observations", "contract"):
            self.assertEqual(dev[name], release[name], name)
        # Build both releases from scratch in the same temporary paths.
        shutil.rmtree(output)
        shutil.rmtree(artifacts)
        self.assertEqual(publish(), original)

    def test_development_host_never_inherits_production_startup(self):
        self.program.write_text(self.program.read_text().replace(
            "builder.Services.AddSingleton", """
if (!builder.Environment.IsDevelopment()) {
    File.WriteAllText("production", builder.Environment.EnvironmentName);
    return;
}
builder.Services.AddSingleton"""))
        with patch.dict(os.environ, DOTNET_ENVIRONMENT="Production", ASPNETCORE_ENVIRONMENT="Production"):
            self.prove(self.target)
        self.assertFalse((self.root / "production").exists())

    def test_pending_value_task_is_awaited_before_the_next_input(self):
        self.program.write_text("using System.Threading.Tasks.Sources;\n" +
            self.program.read_text().replace("ValueTask.FromResult(subtotal + fee + (subtotal == 997 ? 0 : 0))",
                                             "new(new Pending(subtotal + fee), 0)") + """
sealed class Pending(long result) : IValueTaskSource<long> {
    bool ready;
    public long GetResult(short token) => ready ? result : throw new InvalidOperationException("premature");
    public ValueTaskSourceStatus GetStatus(short token) =>
        ready ? ValueTaskSourceStatus.Succeeded : ValueTaskSourceStatus.Pending;
    public void OnCompleted(Action<object> continuation, object state, short token, ValueTaskSourceOnCompletedFlags flags) {
        ready = true;
        continuation(state);
    }
}
""")
        self.prove(self.target)

    def test_grouped_service_uses_one_owner_and_complete_per_rule_reports(self):
        manifest = self.manifest(self.target)
        doc = json.loads(manifest.read_bytes())
        self.quiet()
        (self.root / "more.rf").write_text("flow more\nin x 600..619\nout total=x+7\n")
        row = doc["flows"][0]
        row["group"] = "price"
        doc["flows"].append(dict(row, id="second", contract="more.rf"))
        manifest.write_text(json.dumps(doc))
        prove = dict(op="prove")
        first, repeat, fresh = self.session(prove, prove, dict(prove, fresh=True))
        for report in (first, fresh):
            self.assertEqual(report["status"], "pass", report)
            self.assertEqual(report["rows"], 1021)
            self.assertEqual(len({r["pid"] for r in report["reports"].values()}), 1)
        self.assertEqual(repeat["checkpoint"]["reused"], 2)
        self.assertEqual(first["proof_sha256"], fresh["proof_sha256"])

    def test_invalid_member_or_result_is_incomplete(self):
        for name in ("Missing", "Hidden", "GetHashCode", "Pair"):
            with self.subTest(name=name):
                self.prove("app/Shop.csproj:" + name, code=2)
        # A caller that stops is asked once more, in JSON, for the input that stopped it.
        self.assertEqual((self.root / "events").read_text(), "closed " * 8)

    def test_multiple_inputs_and_outputs(self):
        (self.root / "price.rf").write_text("flow fee\nin x -4..7\nin y 2..9\nout a=x+y\nout b=x-y\n")
        self.prove("app/Shop.csproj:Pair", rows=96, checks=192)

    def test_library_static_method_without_registration_and_no_production_entry_point(self):
        project = self.app / "Shop.csproj"
        project.write_text(project.read_text().replace("Microsoft.NET.Sdk.Web", "Microsoft.NET.Sdk"))
        self.program.write_text("""
namespace Accounts;
internal static class Prices {
    internal static long Total(long x) => x + (x == 997 ? 7 : 7);
    private static long Hidden(long x) => x + 7;
}
""")
        target = "app/Shop.csproj:Accounts.Prices.Total"
        out = self.root / "release"
        build = ["dotnet", "build", "app/Shop.csproj", "-c", "Release", "-o", out, "--nologo"]
        self.invoke(*build)
        original = (out / "Ledger.dll").read_bytes()
        self.prove(target)
        self.prove("app/Shop.csproj:Accounts.Prices.Hidden", code=2)
        self.invoke(*build, "--no-incremental")
        self.assertEqual(original, (out / "Ledger.dll").read_bytes())
        self.assertFalse((out / "Ledger.runtimeconfig.json").exists())
        self.assertNotIn(b"ProofHarness", original)
        self.planted_defect(self.program, target, "? 7 :", "? 8 :")

    def test_library_can_register_an_instance_in_a_conditional_top_level_statement(self):
        project = self.app / "Shop.csproj"
        project.write_text(project.read_text().replace("Microsoft.NET.Sdk.Web", "Microsoft.NET.Sdk"))
        self.program.write_text("""
#if PROOF_HARNESS
ProofHarness.Run(new Pricing(7));
#endif
internal sealed class Pricing(long fee) {
    public long Total(long x) => x+fee;
}
""")
        self.prove(self.target)
        self.invoke("dotnet", "build", "app/Shop.csproj", "-c", "Debug", "--nologo")
        binary = self.app / "bin/Debug/net10.0/Ledger.dll"
        self.assertNotIn(b"ProofHarness", binary.read_bytes())
        self.assertFalse(binary.with_suffix(".runtimeconfig.json").exists())

    def test_static_selector_cannot_replace_startup_in_an_application(self):
        self.program.write_text('File.WriteAllText("started", "ordinary main");\n'
                                'static class Shop { public static long Total(long x) => x+7; }')
        self.prove("app/Shop.csproj:Shop.Total", code=2)
        self.assertFalse((self.root / "started").exists())

    def test_teardown_failure_must_block_pass(self):
        self.program.write_text(self.program.read_text().replace(
            'File.AppendAllText("events", "closed ")', 'throw new Exception("failed to close")'))
        self.prove(self.target, code=2)

    def test_private_method_requires_an_explicit_delegate(self):
        self.program.write_text(self.program.read_text().replace(
            "if (ProofHarness.Run(pricing))", 'if (ProofHarness.Run("fee", PrivatePrice))').replace(
            "sealed class Pricing", 'static long PrivatePrice(long input) => input + 7;\nsealed class Pricing'))
        self.prove("app/Shop.csproj:fee")

    def test_unregistered_app_is_not_started(self):
        guard = "#if PROOF_HARNESS\nif (ProofHarness.Run(new object())) return;\n#endif\n"
        for body in ("", "/*\n" + guard + "*/\n", "#if false\n" + guard + "#endif\n"):
            with self.subTest(body=body):
                self.program.write_text(body + 'File.WriteAllText("started", "ordinary main");')
                self.prove(self.target, code=2)
                self.assertFalse((self.root / "started").exists())
                (self.root / "started").unlink(missing_ok=True)

    def test_separate_application_and_rules_directories(self):
        folder = self.root / "rules"
        folder.mkdir()
        (self.root / "price.rf").rename(folder / "price.rf")
        reply = self.invoke(CLI, "prove", "rules/price.rf", "--hook", self.target)
        self.assertEqual(json.loads(reply.stdout)["rows"], 1001)

    def test_checkpoint_includes_service_sources_across_project_restarts(self):
        self.manifest(self.target)
        prove = {"op":"prove"}
        for reply in self.session(prove, prove):
            self.assertRegex(reply["checkpoint"]["unstored"]["price"], "events (changed|behind)")
        self.quiet()
        query = {"op":"discover", "path":"app/Program.cs"}
        found, first, reused = self.session(query, prove, prove)
        self.assertEqual([f["id"] for f in found["flows"]], ["price"])
        self.assertEqual(first["status"], "pass", first)
        self.assertEqual(first["checkpoint"]["executed"], 1)
        self.assertEqual(reused["checkpoint"]["reused"], 1)
        restart, forced = self.session(prove, dict(prove, fresh=True))
        self.assertEqual(restart["checkpoint"]["reused"], 1)
        self.assertEqual(forced["checkpoint"]["executed"], 1)
        self.assertEqual(first["proof_sha256"], forced["proof_sha256"])
        mtime = self.program.stat().st_mtime_ns
        self.program.write_text(self.program.read_text().replace("? 0 :", "? 1 :"))
        os.utime(self.program, ns=(mtime, mtime))
        failed, replay = self.session(prove, {"op":"replay", "id":"price"})
        self.assertEqual(failed["status"], "fail", failed)
        self.assertEqual(failed["checkpoint"]["executed"], 1)
        self.assertEqual(replay["input"], [997])

    def test_sibling_build_preserves_pending_failure_evidence(self):
        manifest = self.manifest(self.target)
        self.program.write_text(self.program.read_text().replace("? 0 :", "? 1 :"))
        first, sibling = self.project(manifest), self.project(manifest)
        for project in (first, sibling):
            reply = project.dispatch(dict(op="prove", fresh=True))
            self.assertEqual(reply["status"], "fail", reply)
        self.assertEqual(first.dispatch(dict(op="replay", id="price"))["input"], [997])

    def test_project_reference_edit_invalidates_the_application(self):
        library = self.root / "library"
        library.mkdir()
        (library / "Pricing.csproj").write_text("""
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup>
</Project>
""")
        file = library / "Config.cs"
        file.write_text('public static class Config { public static long Fee => 7; }\n'
                        '#if PROOF_HARNESS\n#error A library must not receive the host\n#endif\n')
        app = self.app / "Shop.csproj"
        app.write_text(app.read_text().replace("</Project>",
            '<ItemGroup><ProjectReference Include="../library/Pricing.csproj" /></ItemGroup></Project>'))
        self.program.write_text(self.program.read_text().replace("new Pricing(7)", "new Pricing(Config.Fee)"))
        self.manifest(self.target)
        first, = self.session({"op":"prove"})
        self.assertEqual(first["status"], "pass", first)
        file.write_text(file.read_text().replace("=> 7", "=> 8"))
        failed, = self.session({"op":"prove"})
        self.assertEqual(failed["status"], "fail", failed)
        self.assertEqual(failed["reports"]["price"]["failed"], 1001)

    def test_msbuild_external_compile_items_require_a_source_boundary(self):
        shared = self.root / "shared"
        shared.mkdir()
        fee = shared / "Rate Sheet.cs"
        fee.write_text("static class Config { public const long Fee = 7; }")
        app = self.app / "Shop.csproj"
        self.quiet()
        app.write_text(app.read_text().replace("</Project>",
            '<ItemGroup><Compile Include="../shared/*.cs" /></ItemGroup></Project>'))
        self.program.write_text(self.program.read_text().replace("new Pricing(7)", "new Pricing(Config.Fee)"))
        self.verify_extra_input(self.target, fee, use_tree=True)


class Compiled(HookTest):
    @unittest.skipUnless(shutil.which("rustc"), "requires rustc")
    def test_rule_edits_reuse_verified_caller_but_never_a_failed_proof(self):
        (self.app / "shop.rs").write_text("fn total(x:i64) -> i64 { x+7 }")
        manifest = self.manifest("app/shop.rs:total")
        project = self.project(manifest)
        rule = self.root / "price.rf"
        original = rule.read_bytes()
        before = rule.stat()
        request = dict(op="prove", paths=["price.rf"])
        with patch.object(projects, "build_worker", wraps=projects.build_worker) as compile_app:
            first = project.dispatch(request)
            self.assertEqual(first["status"], "pass", first)
            self.assertEqual(compile_app.call_count, 1)
            # A new session may start from the verified disk pass.
            project = self.project(manifest)
            self.assertEqual(project.dispatch(request)["checkpoint"]["reused"], 1)
            rule.write_bytes(original.replace(b"+ 7", b"+ 8"))
            os.utime(rule, ns=(before.st_atime_ns, before.st_mtime_ns))
            for reason in ("changed", "new"):
                result = project.dispatch(request)
                self.assertEqual(result["status"], "fail", result)
                self.assertEqual(result["checkpoint"]["executed_rows"], 1001)
                self.assertEqual(result["checkpoint"]["reasons"], {reason: 1})
                self.assertEqual(result["reports"]["price"]["failed"], 1001)
                replay = project.dispatch(dict(op="replay", id="price"))
                self.assertEqual((replay["expected"], replay["actual"]), ([8], [7]))
            rule.write_bytes(original)
            repaired = project.dispatch(request)
            self.assertEqual(repaired["checkpoint"]["executed_rows"], 1001)
            self.assertEqual(first["proof_sha256"], repaired["proof_sha256"])
            self.assertEqual(compile_app.call_count, 1)
            self.assertEqual(project.dispatch(dict(request, fresh=True))["checkpoint"]["executed"], 1)
            self.assertEqual(compile_app.call_count, 2)
            self.assertTrue(project.dispatch(dict(op="prove", paths=["unknown"]))["fallback"])
            self.assertEqual(compile_app.call_count, 3)

    @unittest.skipUnless(shutil.which("rustc"), "requires rustc")
    def test_hook_build_checks_environment_source_and_products(self):
        source = self.app / "shop.rs"
        source.write_text("fn total(x:i64) -> i64 { x+7 }")
        project = self.project(self.manifest("app/shop.rs:total"))
        request = dict(op="prove")
        with patch.object(projects, "build_worker", wraps=projects.build_worker) as compile_app:
            self.assertEqual(project.dispatch(request)["status"], "pass")
            with patch.dict(os.environ, PROOF_HARNESS_TEST_BUILD_INPUT="new"):
                self.assertEqual(project.dispatch(request)["checkpoint"]["executed"], 1)
            self.assertEqual(compile_app.call_count, 2)
            source.write_text(source.read_text().replace("x+7", "x+8"))
            self.assertEqual(project.dispatch(request)["status"], "fail")
            self.assertEqual(compile_app.call_count, 3)
            folder = Path(project.flows["price"]["hook"]["folder"])
            (folder / "bin" / (folder / "entry").read_text()).unlink()
            self.assertEqual(project.dispatch(request)["status"], "fail")
            self.assertEqual(compile_app.call_count, 4)

    @unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "requires a JDK")
    def test_changed_argument_count_selects_a_new_overload_on_proof_and_preview(self):
        (self.app / "Shop.java").write_text("""
class Shop {
    static long total(long x) { return x+7; }
    static long total(long x, long y) { return x+y+8; }
}
""")
        project = self.project(self.manifest("app/Shop.java:total"))
        rule = self.root / "price.rf"
        request = dict(op="prove", paths=["price.rf"])
        with patch.object(projects, "build_worker", wraps=projects.build_worker) as compile_app:
            self.assertEqual(project.dispatch(request)["status"], "pass")
            rule.write_text("flow price\nin x 0..2\nin y 0..1\nout total=x+y+8\n")
            second = project.dispatch(request)
            self.assertEqual(second["status"], "pass", second)
            self.assertEqual(second["checkpoint"]["executed_rows"], 6)
            rule.write_bytes(RULE.read_bytes())
            preview = project.dispatch(dict(request, op="recheck"))
            self.assertEqual(preview["reports"]["price"]["status"], "pass", preview)
            self.assertFalse(preview["final"])
            self.assertEqual([call.args[1][-1] for call in compile_app.call_args_list], ["1", "2", "1"])
            # The preview build has not verified the compiler inputs.
            self.assertEqual(project.dispatch(request)["checkpoint"]["executed_rows"], 1001)
            self.assertEqual(compile_app.call_count, 4)
            self.assertTrue(compile_app.call_args.kwargs["verify_inputs"])

    @unittest.skipUnless(shutil.which("rustc") and os.name == "posix", "requires rustc and filesystem links")
    def test_private_project_build_rejects_links_and_preserves_unrecognised_files(self):
        (self.app / "shop.rs").write_text("fn total(x:i64) -> i64 { x+7 }")
        project = self.project(self.manifest("app/shop.rs:total"))
        prove = dict(op="prove", summary=True)
        self.assertEqual(project.dispatch(prove)["status"], "pass")
        folder = Path(project.flows["price"]["hook"]["folder"])
        link = folder / "bin/other"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "link"):
            project.dispatch(prove)
        link.unlink()
        note = folder / "notes"
        note.write_text("keep")
        with self.assertRaisesRegex(ValueError, "unrecognised"):
            project.dispatch(prove)
        self.assertEqual(note.read_text(), "keep")
        note.unlink()
        (folder / "bin/run").unlink()
        repaired = project.dispatch(prove)
        self.assertEqual(repaired["status"], "pass", repaired)
        self.assertEqual(repaired["checkpoint"]["executed"], 1)

    @unittest.skipUnless(shutil.which("rustc"), "requires rustc")
    def test_grouped_native_proofs_keep_barriers_and_replay_the_right_rule(self):
        (self.app / "shop.rs").write_text("fn total(x:i64) -> i64 { x+7 }")
        manifest = self.manifest("app/shop.rs:total")
        doc = json.loads(manifest.read_bytes())
        shared, = doc["flows"]
        shared.pop("id")
        shared.pop("contract")
        doc["shared"] = dict(shared, group="prices")
        doc["flows"] = [dict(id=f"p{i}", contract=f"p{i}.rf") for i in range(128)]
        for i in range(128):
            (self.root / f"p{i}.rf").write_text(
                f"flow f{i}\nin x {4*i}..{4*i+3}\nout price=x+{8 if i == 89 else 7}\n")
        manifest.write_text(json.dumps(doc))
        project = self.project(manifest)
        with patch.object(projects, "_run_engine", wraps=projects._run_engine) as run:
            proof = project.dispatch(dict(op="prove"))
            self.assertEqual(proof["status"], "fail", proof["status"])
            self.assertEqual(proof["rows"], 512)
            self.assertEqual([k for k, row in proof["reports"].items() if row["failed"]], ["p89"])
            self.assertEqual(len({row["pid"] for row in proof["reports"].values()}), 1)
            self.assertIn("--pipeline", run.call_args.args[0])
        replay = project.dispatch(dict(op="replay", id="p89"))
        self.assertEqual((replay["input"], replay["actual"]), ([356], [363]))
        self.assertEqual(project.dispatch(dict(op="prove"))["checkpoint"]["reused"], 127)

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_go_embeddings_are_build_inputs(self):
        (self.app / "go.mod").write_text("module example.org/shop\n\ngo 1.22\n")
        (self.app / "data").mkdir()
        fee = self.app / "data/fee.txt"
        fee.write_text("7")
        (self.app / "shop.go").write_text("""
package shop
import _ "embed"
//go:embed data/*.txt
var fee string
func total(x int64) int64 { return x+int64(fee[0]-'0') }
""")
        self.verify_extra_input("app/shop.go:total", fee, use_tree=True)

    @unittest.skipUnless(shutil.which("rustc"), "requires rustc")
    def test_rust_files_embedded_at_compile_time_are_build_inputs(self):
        fee = self.app / "rate sheet.txt"
        fee.write_text("7")
        (self.app / "shop.rs").write_text(
            'fn total(x:i64) -> i64 { x + include_str!("rate sheet.txt").parse::<i64>().unwrap() }')
        self.verify_extra_input("app/shop.rs:total", fee)

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_go_module_scope_covers_local_imports(self):
        (self.app / "go.mod").write_text("module example.org/shop\n\ngo 1.22\n")
        (self.app / "prices").mkdir()
        (self.app / "cmd").mkdir()
        fee = self.app / "prices/fee.go"
        fee.write_text("package prices\nconst Fee = 7\n")
        (self.app / "cmd/main.go").write_text("""
package main
import "example.org/shop/prices"
func total(x int64) int64 { return x+prices.Fee }
func main() {}
""")
        manifest = self.manifest("app/cmd/main.go:total")
        project = self.project(manifest)
        self.assertEqual(project.dispatch({"op":"prove"})["status"], "pass")
        fee.write_text("package prices\nconst Fee = 8\n")
        self.assertEqual(project.dispatch({"op":"prove"})["status"], "fail")

    @unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "requires a JDK")
    def test_java_sibling_package_invalidates_checkpoint(self):
        (self.app / "pricing").mkdir()
        (self.app / "ledger").mkdir()
        fee = self.app / "pricing/Fee.java"
        fee.write_text("package pricing; public class Fee { public static final long VALUE=7; }")
        (self.app / "ledger/Shop.java").write_text("""
package ledger;
class Shop {
    static long total(long x) { return pricing.Fee.VALUE+x; }
}
""")
        project = self.project(self.manifest("app/ledger/Shop.java:total"))
        self.assertEqual(project.dispatch({"op":"prove"})["status"], "pass")
        fee.write_text(fee.read_text().replace("=7", "=8"))
        self.assertEqual(project.dispatch({"op":"prove"})["status"], "fail")

    @unittest.skipUnless(shutil.which("cargo"), "requires Cargo")
    def test_cargo_library_uses_locked_dependencies_and_private_build(self):
        (self.app / "Cargo.toml").write_text("""
[package]
name = "price-service"
version = "0.1.0"
edition = "2021"
[dependencies]
rates = {path = "rates"}
[workspace]
""")
        (self.app / "src").mkdir()
        (self.app / "rates/src").mkdir(parents=True)
        (self.app / "rates/Cargo.toml").write_text("""
[package]
name = "rates"
version = "0.1.0"
edition = "2021"
""")
        fee = self.app / "rates/src/lib.rs"
        fee.write_text("pub const FEE:i64 = 7;")
        (self.app / "src/lib.rs").write_text("""
pub struct Pricing(i64);
pub fn pricing() -> Pricing { Pricing(rates::FEE) }
impl Pricing { pub fn total(&self, x:i64) -> i64 { x+self.0 } }
""")
        self.invoke("cargo", "generate-lockfile", "--offline", cwd=self.app)
        lock = (self.app / "Cargo.lock").read_bytes()
        target = "app/Cargo.toml:pricing:total"
        self.prove(target)
        self.assertFalse((self.app / "target").exists())
        self.assertEqual((self.app / "Cargo.lock").read_bytes(), lock)
        self.manifest(target)
        first, second = self.session(dict(op="prove"), dict(op="prove"))
        self.assertEqual(first["status"], "pass", first)
        self.assertEqual(second["checkpoint"]["reused"], 1)
        fee.write_text("pub const FEE:i64 = 8;")
        failed, = self.session(dict(op="prove", paths=["app/rates/src/lib.rs"]))
        self.assertEqual(failed["status"], "fail", failed)
        (self.app / "Cargo.lock").unlink()
        self.prove(target, code=2)
        self.assertFalse((self.app / "Cargo.lock").exists())

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_go_type_conversions_and_generated_helpers_are_not_application_functions(self):
        (self.app / "nothing.go").write_text("package shop\n")
        (self.root / "price.rf").write_text("flow id\nin x 0..8\nout same=x\n")
        (self.app / "decoy_test.go").write_text("package shop\nfunc decoy(x int64) int64 { return x }\n")
        for name in ("int64", "max", "proofHarnessResult", "decoy"):
            with self.subTest(name=name):
                self.prove("app/nothing.go:" + name, code=2)

    def verify(self, source, target, old, new):
        before = {p.name:p.read_bytes() for p in self.app.iterdir()}
        self.prove(target)
        self.assertEqual({p.name:p.read_bytes() for p in self.app.iterdir()}, before)
        self.assertFalse((self.root / ".proof-harness").exists())
        self.assertEqual((self.root / "events").read_text(), "closed ")
        self.planted_defect(source, target, old, new)
        self.assertEqual((self.root / "events").read_text(), "closed closed ")
        source.write_bytes(before[source.name])
        pair = target.split(":")[0] + ":pair"
        (self.root / "price.rf").write_text("flow pair\nin x -4..7\nin y 2..9\nout a=x+y\nout b=x-y\n")
        self.prove(pair, rows=96, checks=192)
        self.prove(pair.split(":")[0] + ":missing", code=2)

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_go_overlay_calls_an_unexported_method_without_shipping_a_worker(self):
        (self.app / "go.mod").write_text("module example.org/price\n\ngo 1.22\n")
        source = self.app / "shop.go"
        source.write_text("""
package main
import ("fmt"; "os")
type pricing struct { fee int64 }
func shop() *pricing { fmt.Println("starting"); return &pricing{7} }
func (p *pricing) total(x int64) int64 {
    if x == 997 { return x + 7 }
    return x + p.fee
}
func (p *pricing) Close() error {
    f,err := os.OpenFile("events", os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
    if err != nil { return err }
    fmt.Fprint(f, "closed ")
    return f.Close()
}
func pair(x,y int64) []int64 { return []int64{x+y,x-y} }
func main(){ fmt.Println("normal",shop().total(10)) }
""")
        binary = self.root / "shop"
        self.invoke("go", "build", "-o", binary, ".", cwd=self.app)
        original = binary.read_bytes()
        self.verify(source, "app/shop.go:shop:total", "x + 7", "x + 8")
        self.invoke("go", "build", "-o", binary, ".", cwd=self.app)
        release = binary.read_bytes()
        self.assertTrue(original == release, "the ordinary Go binary changed after running a hook")
        # A checkout name can be in GOROOT. Check the compiled caller itself.
        for marker in (b"proofHarnessServe", b"Invalid Proof Harness request", b"zz_proof_harness_dev_test.go"):
            self.assertFalse(marker in release, marker)
        self.assertEqual(self.invoke(binary).stdout, "starting\nnormal 17\n")

    @unittest.skipUnless(shutil.which("rustc"), "requires rustc")
    def test_rust_local_method_in_a_private_crate(self):
        source = self.app / "shop.rs"
        source.write_text("""
struct Pricing(i64);
fn shop() -> Pricing { Pricing(7) }
impl Pricing {
    fn total(&self, x:i64) -> i64 {
        if x == 997 { x + 7 } else { x + self.0 }
    }
}
impl Drop for Pricing {
    fn drop(&mut self) {
        use std::io::Write;
        std::fs::OpenOptions::new().append(true).create(true).open("events").unwrap()
            .write_all(b"closed ").unwrap();
    }
}
fn pair(x:i64,y:i64) -> [i64;2] { [x+y,x-y] }
fn main() { println!("normal {}",shop().total(10)); }
""")
        self.verify(source, "app/shop.rs:shop:total", "x + 7", "x + 8")
        binary = self.root / "shop"
        self.invoke("rustc", "--edition=2021", "-O", source, "-o", binary)
        self.assertFalse(b"Invalid Proof Harness request" in binary.read_bytes())
        self.assertEqual(self.invoke(binary).stdout, "normal 17\n")

    @unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "requires a JDK")
    def test_java_package_service_owner_close_and_ordinary_main(self):
        source = self.app / "Shop.java"
        source.write_text("""
package example.ledger;
import java.nio.file.*;
public class Shop implements AutoCloseable {
    private final long fee;
    private Shop(long fee) { this.fee = fee; }
    static Shop open() { System.out.println("starting"); return new Shop(7); }
    long total(long x) { return x == 997 ? x + 7 : x + fee; }
    static long[] pair(long x,long y) { return new long[]{x+y,x-y}; }
    public void close() throws Exception {
        Files.writeString(Path.of("events"), "closed ", StandardOpenOption.APPEND, StandardOpenOption.CREATE);
    }
    public static void main(String[] args) { System.out.println("normal " + open().total(10)); }
}
""")
        self.verify(source, "app/Shop.java:open:total", "x + 7", "x + 8")
        dist = self.root / "dist"
        self.invoke("javac", "-d", dist, source)
        self.assertEqual([p.name for p in dist.rglob("*.class")], ["Shop.class"])
        self.assertNotIn(b"ProofHarness", (dist / "example/ledger/Shop.class").read_bytes())
        self.assertEqual(self.invoke("java", "-cp", dist, "example.ledger.Shop").stdout, "starting\nnormal 17\n")


if __name__ == "__main__":
    unittest.main()
