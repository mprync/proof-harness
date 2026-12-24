"""Compile a private development caller. The Rust engine owns the application process."""
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import NamedTuple
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent


class Host(NamedTuple):
    compiler: str
    caller: str
    threads: tuple = ()  # What runs two callers at once, in a language that can.


HOSTS = {".csproj": Host("dotnet", "hook.cs.in", ("threads.cs.in", "points.cs.in")), ".go": Host("go", "hook.go.in", ("threads.go.in", "points.go.in")),
         **dict.fromkeys((".java", ".jar"), Host("javac", "hook.java.in", ("threads.java.in", "points-9.java.in", "points-24.java.in"))),
         ".rs": Host("rustc", "hook.rs.in", ("threads.rs.in", "threads.c.in")), ".toml": Host("cargo", "hook.rs.in", ("threads.rs.in", "threads.c.in")),
         ".c": Host("cc", "hook.c.in", ("threads.c.in",)), **dict.fromkeys((".cc", ".cpp", ".cxx"), Host("c++", "hook.cpp.in", ("threads.c.in",))),
         ".swift": Host("swiftc", "hook.swift.in", ("threads.swift.in", "threads.c.in"))}
DOTTED = (".csproj", ".rs", ".toml", ".jar", ".cc", ".cpp", ".cxx", ".swift")  # A dot reaches into a type, module or package.
# Two callers at once, for each row: up to this many steps at which a caller stops, pairs of them, and stops for each caller in a
# new copy of the application, of which so many at steps that a later call comes to as well.
STEPS, PAIRS, STARTS, REST = 250, 250, 50, 10
STUCK = 5000  # Milliseconds without an end that make a deadlock.
EXE = "run.exe" if os.name == "nt" else "run"


def configure(item, root, parents, destination):
    from .manifest import path, require, string

    target = item["hook"]
    require(string(target), "expected a development hook")
    place, *members = target.split(":")
    root = root or Path.cwd()
    physical = root.resolve(strict=True)
    places = [path(name, root, parents) for name in place.split(",")]
    project = places[0]
    suffix = language(project)
    require(suffix != ".jar" or project.endswith(".jar") or (physical / project).is_dir(), "unsupported hook project")
    require(suffix != ".toml" or Path(project).name == "Cargo.toml", "unsupported hook project")
    require(len(places) == 1 or suffix in (".java", ".jar"), "only Java and class files take a classpath")
    if suffix == ".csproj":
        require(len(members) == 1, "expected PROJECT.csproj:METHOD or LIBRARY.csproj:TYPE.METHOD")
    name = r"[A-Za-z][A-Za-z0-9_]*"
    if suffix in DOTTED:
        name += rf"(?:\.{name})*"
    require(len(members) in (1, 2) and all(re.fullmatch(name, member) for member in members),
            "expected PROJECT:METHOD or FILE:FACTORY:METHOD")
    host = HOSTS[suffix]
    source = Path(os.path.normpath(physical / project))
    base = destination or root / ".proof-harness" / "hooks"
    item["hook"] = {"source": project, "target": target}
    classpath = [os.path.normpath(physical / name) for name in
                 (places[1:] if suffix == ".java" else places if suffix == ".jar" else ())]
    if classpath:
        item["hook"]["classpath"] = classpath
    # A registered .NET service can serve many method selectors from one build.
    selector = [] if suffix == ".csproj" and "." not in members[0] else members
    identity = [str(source), selector, item.get("cwd", "."), *classpath]
    folder = base / sha256(json.dumps(identity).encode()).hexdigest()[:24]
    item["hook"]["folder"] = str(folder)
    if classpath:
        selector = ["--classpath=" + os.pathsep.join(classpath), *selector]
    item["build"] = [sys.executable, "-B", str(HERE / "hooks.py"), str(source), str(folder),
                     shutil.which(host.compiler) or host.compiler, *selector]
    if suffix == ".csproj":
        item["worker"] = ["dotnet", "--proof-harness=" + members[0].rpartition(".")[2]]
    elif suffix in (".java", ".jar"):
        item["worker"] = ["java"]
    else:
        item["worker"] = [str(folder / "bin" / EXE)]
    # Trees watch class folders. Name only files here.
    named = [name for name in places if not (physical / name).is_dir()]
    return [*named, *(os.path.relpath(HERE / f, physical) for f in (host.caller, *host.threads, "hooks.py", "hook_sources.py"))]


def language(source):
    """A directory of class files needs no suffix. Everything else names its toolchain."""
    suffix = Path(source).suffix
    return suffix if suffix in HOSTS else ".jar"


def private_folder(folder):
    for path in (folder.parent.parent, folder.parent, folder):
        if path.is_symlink():
            raise ValueError(f"unexpected link in a development build: {path}")


def product_files(folder):
    """Validate the same private file set at publication, reuse and replay."""
    private_folder(folder)
    if set(os.listdir(folder)) - {"entry", "bin"}:
        raise ValueError(f"unrecognised files in a development build: {folder}")
    entry = folder / "entry"
    info = entry.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"expected a private development entry: {entry}")
    yield entry
    pending = [folder / "bin"]
    while pending:
        parent = pending.pop()
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise ValueError(f"expected a private development directory: {parent}")
        with os.scandir(parent) as entries:
            for item in sorted(entries, key=lambda item: item.name):
                if item.is_symlink():
                    raise ValueError(f"unexpected link in a development build: {item.path}")
                if item.is_dir():
                    pending.append(Path(item.path))
                elif item.is_file() and item.stat().st_nlink == 1:
                    yield Path(item.path)
                else:
                    raise ValueError(f"expected a private development file: {item.path}")


def files(flow):
    yield from map(str, product_files(Path(flow["hook"]["folder"])))
    for name in flow["hook"].get("classpath", ()):
        if os.path.isfile(name):
            yield name
        for parent, _, names in os.walk(name):
            yield from (os.path.join(parent, file) for file in names)


def java_path(names):
    """A directory can hold class files, jars or both."""
    return [part for name in names for part in ((name,) if name.endswith(".jar") else (name, os.path.join(name, "*")))]


def command(flow, program, args):
    folder = Path(flow["hook"]["folder"])
    entry = (folder / "entry").read_text(encoding="utf-8").strip()
    suffix = language(flow["hook"]["source"])
    if suffix not in (".csproj", ".java", ".jar"):
        if entry != EXE:
            raise ValueError("invalid native development worker")
        return [program]
    if suffix != ".csproj":
        if not re.fullmatch(r"(?:[A-Za-z_]\w*\.)*ProofHarness", entry):
            raise ValueError("invalid development class")
        places = [str(folder / "bin"), *java_path(flow["hook"].get("classpath", ()))]
        return [program, "-cp", os.pathsep.join(places), entry]
    if not entry or Path(entry).name != entry or not entry.endswith(".dll"):
        raise ValueError("invalid development assembly name")
    return [program, folder / "bin" / entry, *args]


def dotnet(source, temp, output, compiler, verify, *args):
    member = next((name for name in args if "." in name), None)
    plan, together = args[-1:] != (member,), args[-1:] == ("threads",)
    # The target is imported into project references too. Only the selected app receives the hook.
    targets = temp / "ProofHarness.targets"
    targets.write_text("""<Project>
  <PropertyGroup Condition="'$(MSBuildProjectFullPath)' == '$(ProofHarnessProject)'">
    <DefineConstants>$(DefineConstants);PROOF_HARNESS</DefineConstants>
    <DefineConstants Condition="Exists('$(MSBuildThisFileDirectory)threads.cs')">$(DefineConstants);PROOF_HARNESS_THREADS</DefineConstants>
    <_RFLibrary Condition="'$(OutputType)' == 'Library'">true</_RFLibrary>
    <OutputType Condition="'$(_RFLibrary)' == 'true'">Exe</OutputType>
    <GenerateRuntimeConfigurationFiles>true</GenerateRuntimeConfigurationFiles>
  </PropertyGroup>
  <Target Name="ProofHarnessDev" BeforeTargets="CoreCompile"
          Condition="'$(MSBuildProjectFullPath)' == '$(ProofHarnessProject)'">
    <Error Condition="'$(Configuration)' != 'Debug' Or '$(OutputType)' != 'Exe'"
           Text="Proof Harness needs a Debug executable project." />
    <Error Condition="Exists('$(MSBuildThisFileDirectory)Entry.cs') And '$(_RFLibrary)' != 'true'"
           Text="Use a qualified static selector only with a class library. Register application services with ProofHarness.Run." />
    <ItemGroup><Compile Include="$(MSBuildThisFileDirectory)ProofHarness.cs" /></ItemGroup>
    <ItemGroup Condition="Exists('$(MSBuildThisFileDirectory)threads.cs')">
      <Compile Include="$(MSBuildThisFileDirectory)threads.cs;$(MSBuildThisFileDirectory)points.cs" />
    </ItemGroup>
    <ItemGroup Condition="Exists('$(MSBuildThisFileDirectory)Entry.cs')">
      <Compile Include="$(MSBuildThisFileDirectory)Entry.cs" />
    </ItemGroup>
    <WriteLinesToFile File="$(MSBuildThisFileDirectory)assembly" Lines="$(TargetPath)" Overwrite="true" />
  </Target>
  <Target Name="ProofHarnessInputs" BeforeTargets="CoreCompile" Condition="'$(ProofHarnessVerifyInputs)' == 'true'">
    <ItemGroup>
      <_RFSource Include="@(Compile);@(EmbeddedResource);@(AdditionalFiles);@(Analyzer);@(ReferencePath)" />
      <_RFSource Include="@(ReferenceCopyLocalPaths)" Condition="'%(Extension)' != '.pdb' And '%(Extension)' != '.xml'" />
      <_RFCopied Include="@(Content);@(None)" />
      <_RFSource Include="@(_RFCopied)" Condition="'%(_RFCopied.CopyToOutputDirectory)' != '' And '%(_RFCopied.CopyToOutputDirectory)' != 'Never'" />
    </ItemGroup>
    <WriteLinesToFile File="$(MSBuildThisFileDirectory)installed" Lines="$(NetCoreRoot);$(NuGetPackageRoot)" Overwrite="true" />
    <WriteLinesToFile File="$(MSBuildThisFileDirectory)inputs-$([System.Guid]::NewGuid()).txt"
                     Lines="$(MSBuildProjectFullPath);@(_RFSource->'%(FullPath)')" Overwrite="true" />
  </Target>
</Project>""", encoding="utf-8")
    shutil.copyfile(HERE / HOSTS[source.suffix].caller, temp / "ProofHarness.cs")
    if together:
        for name in HOSTS[source.suffix].threads:
            (temp / name.removesuffix(".in")).write_text(render(source, threads({"threads": ()}), name), encoding="utf-8")
    if member:
        name = member.rsplit(".", 1)[-1]
        (temp / "Entry.cs").write_text(f"""ProofHarness.Run("{name}", ProofHarness.Maker("{member}"));
""" if plan else f"""var entry = global::{member};
if (entry.Method.DeclaringType?.Assembly != typeof(ProofHarness).Assembly ||
    !entry.Method.IsStatic || entry.Method.Name != "{name}")
    throw new System.ArgumentException("Expected a static method from the selected library");
ProofHarness.Run("{name}", entry);
""", encoding="utf-8")
    subprocess.run([compiler, "build", source, "--configuration", "Debug", "--nologo", "-v:q",
                    "--artifacts-path", temp / "artifacts", "-p:UseAppHost=false",
                    f"-p:PathMap={temp}=/__proof_harness",
                    "-p:UseSharedCompilation=false", "-nodeReuse:false",
                    f"-p:ProofHarnessVerifyInputs={str(verify).lower()}",
                    f"-p:CustomAfterMicrosoftCommonTargets={targets}",
                    f"-p:ProofHarnessProject={source}",
                    # The build log keeps a copy of every project file that MSBuild read.
                    *([f"-bl:{temp / 'build.binlog'};ProjectImports=ZipFile"] if verify else [])], check=True)
    if verify:
        from hook_sources import check_inputs
        paths = [Path(name) for file in temp.glob("inputs-*.txt")
                 for name in file.read_text(encoding="utf-8-sig").splitlines() if name]
        with ZipFile(temp / "build.ProjectImports.zip") as read:
            imports = [Path("/", name.replace("\\", "/")) for name in read.namelist()]
        if source not in paths or source not in imports:
            raise ValueError("missing MSBuild source inventory")
        # A project file that the environment names is the machine's own set-up, like the SDK.
        paths += [path for path in imports if str(path) not in os.environ.values()]
        # The SDK and the package cache hold fixed versions.
        installed = [Path(line).resolve() for line in (temp / "installed").read_text(encoding="utf-8-sig").splitlines() if line]
        check_inputs([path for path in paths if path.is_file()
                      and not any(path.resolve().is_relative_to(folder) for folder in installed)], temp)
    assembly = Path((temp / "assembly").read_text(encoding="utf-8-sig").strip())
    if not assembly.is_file() or not assembly.resolve().is_relative_to(temp.resolve()):
        raise ValueError("expected a private build of the application")
    if together:
        subprocess.run([compiler, assembly, "--proof-harness-points", temp / "points.dll"], check=True)
        os.replace(temp / "points.dll", assembly)
    shutil.copytree(assembly.parent, output / "bin", symlinks=True)
    (output / "entry").write_text(assembly.name, encoding="utf-8")


def render(source, fields, template=None):
    text = (HERE / (template or HOSTS[language(source)].caller)).read_text(encoding="utf-8")
    return re.sub(r"(?:// )?PROOF_HARNESS_[A-Z]+\b", lambda m: fields.get(m[0], m[0]), text)


REFUSED = "!!"


def either(*lines):
    """One line the compiler chooses: it keeps the first alternative that compiles.
    A last alternative that starts with REFUSED is the reason to stop."""
    return "@@" + json.dumps(lines)


def compiled(text, path, argv, errors, alike=False, **options):
    """Compile a caller. An error on a chosen line moves that line to its next alternative, and with `alike` every other line
    that has the same alternatives left."""
    lines = text.split("\n")
    choices = {i: json.loads(line.strip()[2:]) for i, line in enumerate(lines) if line.lstrip().startswith("@@")}
    while True:
        path.write_text("\n".join(choices[i][0] if i in choices else line for i, line in enumerate(lines)),
                        encoding="utf-8")
        result = subprocess.run(argv, stderr=subprocess.PIPE, text=True, errors="replace", **options)
        failed = {int(line) - 1 for line in re.findall(errors, result.stderr)}
        refused = [choice for i, choice in choices.items() if i in failed]
        failed = [i for i, choice in choices.items() if (i in failed or alike and choice in refused) and len(choice) > 1]
        if result.returncode == 0 or not failed:
            sys.stderr.write(result.stderr)
            if result.returncode:
                first = next((line for line in result.stderr.splitlines() if "error" in line), "")
                raise ValueError(f"build failed: {first or 'see the compiler output'}")
            return
        for i in failed:
            del choices[i][0]
            if choices[i][0].startswith(REFUSED):
                raise ValueError(choices[i][0].removeprefix(REFUSED))


def counted(plan, most=256):
    if not 0 <= plan["in"] <= most or any(count > most for _, count, _ in plan.get("do", ())):
        raise ValueError(f"expected at most {most} inputs")
    return plan["in"]


def threads(plan):
    """What a caller must know to run two sequences at once."""
    after = json.dumps([[name] for name in plan["threads"]])
    return {"PROOF_HARNESS_AFTER": json.dumps(after), "PROOF_HARNESS_STEPS": str(STEPS),
            "PROOF_HARNESS_PAIRS": str(PAIRS), "PROOF_HARNESS_STARTS": str(STARTS), "PROOF_HARNESS_REST": str(REST), "PROOF_HARNESS_STUCK": str(STUCK)}


def threads_library(source, temp, plan, compiler, **fields):
    """threads.c.in for a hook that is not written in C."""
    runner = temp / "driver.c"
    fields = {**threads(plan), "PROOF_HARNESS_WIDTH": str(plan["in"]), "PROOF_HARNESS_LIBRARY": "1", **fields}
    runner.write_text(render(source, fields, "threads.c.in"), encoding="utf-8")
    subprocess.run([compiler, "-std=gnu17", "-O1", "-g", "-fno-omit-frame-pointer", "-Wno-attributes",
                    "-c", runner, "-o", runner.with_suffix(".o")], check=True)
    return runner.with_suffix(".o")


def go_steps(plan, target, sources):
    """Go can read parameters while it runs, but only source code reaches unexported names."""
    count = counted(plan)
    kinds = [f"A{i}" for i in range(count)]
    args = ", ".join(f"_proofHarnessRead[{kind}](cells[{i}])"
                     for i, kind in enumerate(kinds))
    kinds = ", ".join(kinds)
    generic = f"[{kinds}{', ' if count else ''}T any]"
    helpers = f"""
func _proofHarnessMake{generic}(make func({kinds}) T, cells []json.RawMessage) T {{
	return make({args})
}}

func _proofHarnessTry{generic}(make func({kinds}) (T, error), cells []json.RawMessage) T {{
	owner, err := make({args})
	if err != nil {{
		panic(err)
	}}
	return owner
}}
"""
    def spelt(name):
        return dict.fromkeys((name, name[0].upper() + name[1:]))

    made = [f"_proofHarness{how}({name}, _row)" for name in (target, "New" + target) for how in ("Make", "Try")]
    maker = re.compile(rf"^(?:func|var)\s+(New{target}|{target})\b", re.M)
    found = next((match[1] for path in sources for match in maker.finditer(path.read_text(encoding="utf-8"))), None)
    if not found and count:
        raise ValueError(f"no function New{target} takes the rule's {count} inputs")
    # A constructor that needs something else is never replaced by an empty object.
    closes = not any(name.lower() == "close" for name, *_ in plan["do"])
    steps = [f"return _proofHarnessSequence(_row, {count}, {json.dumps(closes)}, func(_row []json.RawMessage) (any, func(_proofHarnessAction) any) {{",
             either(*(f"_owner := {make}" for make in made),
                    f"{REFUSED}{found} takes other inputs than the rule's {count}" if found else f"_owner := new({target})"),
             "return _owner, func(_step _proofHarnessAction) any {",
             "switch _step.name {"]
    for name, count, names in plan["do"]:
        steps += [f'case "{name}/{count}":', "return _proofHarnessStep(_step, _proofHarnessMembers{"]
        steps += [either(*(f'"{seen}": func() any {{ return _owner.{name} }},' for name in spelt(seen)),
                         f'"{seen}": nil,') for seen in names]
        steps += ["},", either(*(f"_owner.{name})" for name in spelt(name)))]
    steps += ["}", 'panic("Proof Harness caller was not built for the action " + _step.name)', "}", "})"]
    return "\n".join(steps), helpers


def go(source, temp, output, compiler, verify, plan, name, factory=None):
    from hook_sources import check_inputs, go_c_inputs, go_inputs, go_local, go_packages

    env = dict(os.environ, PWD=str(source.parent))  # Go names files below PWD, which may be a symlink.
    if not any((p / "go.mod").is_file() for p in source.parents):
        env["GO111MODULE"] = "off"
    opts = ["-tags=proof_harness", "-buildvcs=false"]
    if env.get("GO111MODULE") != "off" and not any((p / "vendor/modules.txt").is_file() for p in source.parents):
        opts.append("-mod=readonly")  # A vendored copy is what ships, so Go must read it.
    fields = ("Dir,Name,Module,Standard,GoFiles,CgoFiles,CFiles,CXXFiles,HFiles,SFiles,SysoFiles,"
              "MFiles,FFiles,SwigFiles,SwigCXXFiles,EmbedFiles,CgoLDFLAGS,CgoPkgConfig")
    data = subprocess.check_output([compiler, "list", "-json="+fields, *opts, "-deps", "."],
                                   cwd=source.parent, env=env, text=True)
    packages = list(go_packages(data))
    package = packages[-1]
    if (not source.parent.samefile(package["Dir"]) or
            source.name not in package.get("GoFiles", []) + package.get("CgoFiles", [])):
        raise ValueError("expected an active Go source file")
    c_packages = [package for package in filter(go_local, packages) if package.get("CgoFiles")]
    if verify:
        check_inputs(go_inputs(packages), temp)
    # Require a first-class function, never a conversion or a Go built-in.
    width = counted(plan)
    fields = {"PROOF_HARNESS_PACKAGE": package["Name"], "PROOF_HARNESS_WIDTH": str(width), "PROOF_HARNESS_CALL": "row",
              "PROOF_HARNESS_ROW": "return _proofHarnessCall(reflect.ValueOf(_invoke), _proofHarnessAction{row: _row})"}
    if "do" in plan:
        fields["PROOF_HARNESS_ROW"], fields["// PROOF_HARNESS_HELPERS"] = go_steps(
            plan, name, [Path(package["Dir"], file) for file in package.get("GoFiles", []) + package.get("CgoFiles", [])])
    else:
        fields["// PROOF_HARNESS_SETUP"] = (
            f"_owner := {factory}(); defer _proofHarnessClose(_owner); _invoke := _owner.{name}"
            if factory else f"_invoke := {name}")
        if plan.get("integers"):
            fields["PROOF_HARNESS_CALL"] = f"_invoke({', '.join(f'row[{i}]' for i in range(width))})"
    path = temp / "driver.go"
    ours = {source.parent / "zz_proof_harness_dev_test.go": path}
    if "threads" in plan:
        opts.append("-race")
        ours[source.parent / "zz_proof_harness_threads_test.go"] = temp / "threads.go"
        (temp / "threads.go").write_text(render(source, {**fields, **threads(plan)}, "threads.go.in"), encoding="utf-8")
    overlay = temp / "overlay.json"
    # Only application sources and our caller belong in this binary.
    mapping = {str(p): "" for p in source.parent.glob("*_test.go")}
    for injected, file in ours.items():
        if injected.exists() or injected.is_symlink():
            raise ValueError(f"Go overlay would hide an existing file: {injected}")
        mapping[str(injected)] = str(file)
    for i, c_package in enumerate(c_packages):
        # Go's build cache does not notice a header in another folder. New source text makes it compile again.
        file = Path(c_package["Dir"], c_package["CgoFiles"][0])
        fresh = temp / f"c{i}.go"
        fresh.write_text(f"{file.read_text(encoding='utf-8')}\n// {temp.name}\n", encoding="utf-8")
        mapping[str(file)] = str(fresh)
    if "threads" in plan:
        go_points(compiler, temp, list(filter(go_local, packages)), mapping)
    headers = temp / "headers.txt"
    if verify and c_packages:
        env.update(CC_PRINT_HEADERS="1", CC_PRINT_HEADERS_FILE=str(headers))
    overlay.write_text(json.dumps({"Replace": mapping}), encoding="utf-8")
    compiled(render(source, fields), path, [compiler, "test", "-c", "-vet=off", *opts, "-trimpath", "-overlay", overlay, "-o",
             output / "bin" / EXE, "."], r"(?:zz_proof_harness_dev_test|driver)\.go:(\d+):",
             cwd=source.parent, env=env)
    if verify and c_packages:
        check_inputs(go_c_inputs(packages, headers), temp)
    return EXE


def go_points(compiler, temp, packages, mapping):
    """Give every statement of the application a point where its caller can be stopped."""
    files = {}
    for i, package in enumerate(packages):
        home = Path(package["Dir"])
        # A function for every type needs Go 1.18 in the module that has it.
        version = re.match(r"1\.(\d+)", package.get("Module", {}).get("GoVersion", ""))
        generic = not version or int(version[1]) >= 18
        for name in package.get("GoFiles", []) + package.get("CgoFiles", []):
            file = str(home / name)
            to = str(temp / f"p{len(files)}.go")
            files[mapping.get(file, file)] = {"to": to, "between": generic}
            mapping[file] = to
        pause = temp / f"pause{i}.go"
        # Every package shares one variable, which a race detector must not see.
        pause.write_text(f"""package {package["Name"]}

import _ "unsafe"

//go:linkname _proofHarnessPoint proof_harness.point
var _proofHarnessPoint func()

//go:norace
func _proofHarnessPause() {{
	if _proofHarnessPoint != nil {{
		_proofHarnessPoint()
	}}
}}
""" + """
//go:norace
func _proofHarnessBetween[T any](value T) T {
	_proofHarnessPause()
	return value
}
""" * generic, encoding="utf-8")
        mapping[str(home / "zz_proof_harness_pause.go")] = str(pause)
    tool = temp / "points" / "main.go"
    tool.parent.mkdir()
    shutil.copyfile(HERE / "points.go.in", tool)
    subprocess.run([compiler, "run", tool], cwd=tool.parent, env=dict(os.environ, GO111MODULE="off", GOFLAGS=""),
                   input=json.dumps(files), text=True, check=True)


def cargo_library(source, compiler, target, options=()):
    """The library, and the folder of each local package whose build script does not say what it reads."""
    result = subprocess.run([compiler, "rustc", "--locked", "--lib", "--manifest-path", source,
                             "--target-dir", target, "--message-format=json-render-diagnostics", "--",
                             "--cfg", "proof_harness", "--check-cfg", "cfg(proof_harness)", *options],
                            cwd=source.parent, env=dict(os.environ, CARGO_BUILD_BUILD_DIR=str(target)),
                            check=True, stdout=subprocess.PIPE)
    items = list(map(json.loads, result.stdout.splitlines()))
    homes = {item["package_id"]: Path(item["manifest_path"]) for item in items if item["reason"] == "compiler-artifact"}
    libraries = [Path(file) for item in items
                 if item["reason"] == "compiler-artifact" and homes[item["package_id"]].samefile(source)
                 for file in item["filenames"] if file.endswith(".rlib")]
    if len(libraries) != 1 or not libraries[0].resolve().is_relative_to(target):
        raise ValueError("expected a Cargo library with one rlib in the private target")
    silent = [homes[item["package_id"]].parent for item in items
              if item["reason"] == "build-script-executed" and item["package_id"].startswith("path+")
              and not re.search(r"(?m)^cargo::?rerun-if-changed=", (Path(item["out_dir"]).parent / "output").read_text("utf-8"))]
    return libraries[0], silent


def rust_items(text, start):
    """The comma-separated parts between one bracket and its partner."""
    depth, items = 0, [""]
    for char in text[start:]:
        depth += (char in "([{<") - (char in ")]}>")
        if not depth:
            break
        if char == "," and depth == 1:
            items.append("")
        elif depth > 1 or char not in "([{<":
            items[-1] += char
    return [item.strip() for item in items if item.strip()]


def rust_shapes(files):
    """Debug text looks alike for a struct and a variant, so read which is which from the source."""
    structs, variants, enums, options, fields = set(), set(), set(), set(), {}
    noise = r"""//[^\n]*|/\*.*?\*/|\bb?r(#*)".*?"\1|"(?:[^"\\]|\\.)*"|'(?:[^'\\\n]|\\[^\n]{1,9}?)'|->|<<|\br#(?=\w)"""
    for file in files:
        text = re.sub(noise, " ", file.read_text(encoding="utf-8"), flags=re.S)
        text = re.sub(r"#!?\s*\[(?:[^][]|\[[^][]*\])*\]|\bpub\b(?:\s*\([^)]*\))?", " ", text)
        for found in re.finditer(r"\b(struct|enum)\s+([A-Za-z_]\w*)\s*(?:<(?:[^<>]|<(?:[^<>]|<[^<>]*>)*>)*>\s*)?(?:where\b[^{;]*)?([{(])?",
                                 text):
            kind, name, opened = found.groups()
            items = rust_items(text, found.start(3)) if opened else []
            if kind == "struct":
                structs.add((name, opened or ""))
                for i, item in enumerate(items):
                    field, _, given = item.partition(":") if opened == "{" else (str(i), "", item)
                    given = " ".join(given.split())
                    # Two structs with one name leave the type unknown.
                    fields[name, field.strip()] = given if fields.get((name, field.strip()), given) == given else ""
                continue
            enums.add(name)
            for variant, opened in (re.match(r"(\w*)\s*([({]?)", item).groups() for item in items):
                variants.add((variant, opened))
                if variant in ("None", "Some"):
                    options.add(name)

    def listed(rows):
        return ", ".join(re.sub(r"^\[(.*)\]$", r"(\1)", json.dumps(row, ensure_ascii=False)) for row in sorted(rows))

    return {"PROOF_HARNESS_STRUCTS": listed(structs), "PROOF_HARNESS_VARIANTS": listed(variants), "PROOF_HARNESS_ENUMS": listed(enums),
            "PROOF_HARNESS_OPTIONS": listed(options), "PROOF_HARNESS_FIELDS": listed((*key, kind) for key, kind in fields.items())}


def rust_call(count, call):
    """Read each argument as the type the application declares, then make the call."""
    names = ", ".join(f"a{i}" for i in range(count))
    if count:
        yield f"let want = rf::want{count}(|{names}| {{ let _ = {call}({names}); }});"
    yield from (f"let a{i} = (&&&&&want.{i}).rf_read(&cells[{i}]);" for i in range(count))
    yield (f"let result = rf::called(|| (&&rf::settle({call}({names}))).rf_wait())"
           ".and_then(|value| (&&rf::settle(value)).rf_result());")


def rust_steps(plan, target):
    count, together = counted(plan, 12), "threads" in plan
    # The compiler refuses an object that two threads must not share, and an action that needs it alone.
    yield "rf::together(row, |row| {" if together else "let made = {"
    yield f"let cells = &row.list()[..{count}];"
    yield " ".join(rust_call(count, target + "::new" if target.rpartition("::")[2][0].isupper() else target))
    yield 'rf::sure("the constructor", result)'
    yield "}, |owner, steps| {" if together else "};"
    if not together:
        yield f"let steps = &row.row({count + 1})[{count}];"
        yield "let mut owner = made;"
    yield "let steps = steps.list().iter().map(|step| match (step.list()[0].text(), step.list().len() - 1) {"
    for name, count, names in plan["do"]:
        yield f'("{name}", {count}) => {{'
        yield "let cells = &step.list()[1..];"
        yield from rust_call(count, "owner." + name)
        yield "let value = match result { Ok(value) => value, Err(raised) => return raised };"
        yield "let (empty, shown) = (rf::empty(&value), (&&&&&rf::Show(&value)).rf_show());"
        yield f"drop(value); rf::step(empty, shown, {len(names)}, || {{"
        yield f'rf::alone("{name}");' if together else ""
        yield "rf::map(["
        for seen in names:
            call = f'rf::sure("{seen}", (&&rf::settle((&&rf::settle(owner.{seen}())).rf_wait())).rf_result())'
            yield either(f'("{seen}", (&&&&&rf::Show(&{call})).rf_show()),',
                         f'("{seen}", (&&&&&rf::Show(&owner.{seen})).rf_show()),',
                         f'("{seen}", rf::missing("{seen}")),')
        yield "])})}"
    yield '(name, _) => rf::stop(format!("this caller was not built for the action {name}")),'
    yield "});"
    yield "rf::Json::List(steps.collect())" + " })" * together


def rust(source, temp, output, compiler, verify, plan, name, factory=None):
    from hook_sources import check_inputs, make_inputs, tree

    def local(depfile):
        return [path for path in make_inputs(depfile, source.parent) if path.suffix == ".rs"]

    prefix = ""
    sources = [source]
    silent = []
    building = ["-Copt-level=2", "-Cdebug-assertions=yes", "-Coverflow-checks=yes"]
    if together := "threads" in plan:
        runner = threads_library(source, temp, plan, "cc", PROOF_HARNESS_RACELESS="1")
        building += ["-Cdebuginfo=line-tables-only", f"-Clink-arg={runner}", "-Cpasses=sancov-module", "-Cllvm-args="
                     "-sanitizer-coverage-level=3 -sanitizer-coverage-trace-pc -sanitizer-coverage-trace-loads -sanitizer-coverage-trace-stores"]
        if sys.platform == "linux":
            building.append("-Clink-arg=-lgcc")  # Where GCC keeps the atomic operations of an ARM processor.
    if source.name == "Cargo.toml":
        library, silent = cargo_library(source, compiler, temp / "target", building if together else ())
        compiler = "rustc"
        prefix = "::proof_harness_app::"
        options = ["--extern", f"proof_harness_app={library}", "-L", f"dependency={library.parent / 'deps'}"]
        sources = local(library.with_suffix(".d"))
    else:
        options = ["--emit", f"link,dep-info={temp / 'driver.d'}"]
    fields = {}
    if together:
        fields = {"// PROOF_HARNESS_BEGIN": "threads::begin();", "// PROOF_HARNESS_END": "threads::end();",
                  "// PROOF_HARNESS_THREADS": render(source, {}, "threads.rs.in")}
    if "do" in plan:
        fields["// PROOF_HARNESS_ROW"] = "\n".join(rust_steps(plan, prefix + name))
    else:
        call = prefix + name
        if factory:
            fields["// PROOF_HARNESS_SETUP"] = ('#[allow(unused_mut)] let mut receiver = rf::sure("the factory", '
                                             f"(&&rf::settle({prefix}{factory}())).rf_result());")
            call = "receiver." + name
        if plan.get("integers"):
            width = counted(plan)
            args = ", ".join(f"rf::narrow(row[{i}])" for i in range(width))
            fields["// PROOF_HARNESS_BINARY"] = (
                f"return input.serve::<{width}>(|row, result| rf::Observe::write(rf::sure(\"the call\", "
                f"(&&rf::settle((&&rf::settle({call}({args}))).rf_wait())).rf_result()), result));")
        if plan["in"] <= 12:
            fields["// PROOF_HARNESS_ROW"] = "\n".join((
                f"let cells = row.row({plan['in']});", *rust_call(plan["in"], call),
                "match result { Ok(value) => rf::returned((&&&&&rf::Show(&value)).rf_show()), Err(raised) => raised }"))
        else:
            fields["// PROOF_HARNESS_ROW"] = 'let _ = row; rf::stop("a typed Rust hook takes at most 12 inputs")'
    path = temp / "driver.rs"
    while True:
        text = render(source, {**fields, **rust_shapes(sources)})
        if prefix:
            text = text.replace('include!(env!("PROOF_HARNESS_SOURCE"));', "")
        compiled(text, path, [compiler, "--edition=2021", "--cfg", "proof_harness", "--crate-name", "proof_harness",
                              *building, "--remap-path-prefix", f"{temp}=.", *options, path, "-o", output / "bin" / EXE],
                 r"(?m)^error[^\n]*\n\s*--> \S*driver\.rs:(\d+):",
                 cwd=source.parent, env=dict(os.environ, PROOF_HARNESS_SOURCE=str(source)))
        # The compiler has now named any further files of a single source.
        found = sources if prefix else [file for file in local(temp / "driver.d") if file.resolve() != path]
        if len(found) == len(sources):
            break
        sources = found
    if verify:
        listed = make_inputs(library.with_suffix(".d") if prefix else temp / "driver.d", source.parent)
        check_inputs((file for place in listed for file in tree(place)), temp)
        check_inputs((file for home in silent for file in tree(home)), temp,
                     "The build script does not say which files it reads, so every file of its package counts. "
                     "Print cargo:rerun-if-changed=PATH for each one, or add the package to trees")
    return EXE


def java(source, temp, output, compiler, verify, plan, name, factory=None, *, classpath=()):
    from hook_sources import check_inputs, jar_links, java_package

    if source.suffix == ".java":
        if not re.fullmatch(r"[A-Za-z_]\w*", source.stem):
            raise ValueError("expected a Java source file named after its class")
        package, base = java_package(source)
        owner = source.stem
        sources = ["-sourcepath", base, source]
    else:
        # A type is selected by its own name, a static method through its type.
        where, _, last = (factory or name).rpartition(".")
        if "do" in plan and last[0].isupper():
            where += "." * bool(where) + last
        package, _, owner = where.rpartition(".")
        name, factory = name if factory else last, last if factory else None
        sources = []
        if not owner:
            raise ValueError("expected CLASSES:PACKAGE.TYPE.METHOD")
    width = counted(plan)
    args = ", ".join(f"row[{i}]" for i in range(width))
    made = f"{owner}.{factory}()" if factory else "null"
    call = f"{'owner' if factory else owner}.{name}({args})"
    serve = "{ var owner = %s; try { serve(input, output, %d, %s); } finally { close(owner); } }"
    reflected = f"reflected(owner, {width})"
    binary = either(*("else " + serve % (made if factory else "(Object) null", width, how)
                      for how in (f"direct(owner, {width}) ? (row, result) -> write(result, {call}) : {reflected}", reflected)),
                    "else " + serve % ("owner()", width, reflected))
    path = temp / "ProofHarness.java"
    fields = {"// PROOF_HARNESS_PACKAGE": f"package {package};" if package else "", "PROOF_HARNESS_NAME": name,
              "PROOF_HARNESS_CLASS": f"{package}.{owner}" if package else owner, "PROOF_HARNESS_FACTORY": factory or "",
              "PROOF_HARNESS_PLAN": json.dumps(json.dumps(plan)), "PROOF_HARNESS_WIDTH": str(width),
              "PROOF_HARNESS_BINARY": 'throw new IOException("expected JSON rows");'}
    if "threads" in plan:
        fields.update(java_threads(source, temp, output / "bin", plan, classpath))
    text = render(source, fields)
    if plan.get("integers"):
        text = text.replace('        else throw new IOException("expected JSON rows");', binary)
    compiled(text, path, [compiler, "-J-XX:TieredStopAtLevel=1", "-J-XX:+UseSerialGC", "-encoding", "UTF-8", "-d", output / "bin", *sources, "-classpath",
                          os.pathsep.join([str(output / "bin"), *java_path(classpath)]), path, *temp.glob("Threads.java")],
             r"\bProofHarness\.java:(\d+): error")
    if "threads" in plan:
        java_points(temp, output / "bin", compiler)
    if verify:
        check_inputs(jar_links(classpath), temp)
    return package + ".ProofHarness" if package else "ProofHarness"


def java_threads(source, temp, classes, plan, classpath):
    """Copy the application's compiled classes, and return what lets two callers use one object."""
    for place in map(Path, classpath):
        if place.is_dir():
            shutil.copytree(place, classes, dirs_exist_ok=True, ignore=lambda folder, names: [
                name for name in names if not (name.endswith(".class") or Path(folder, name).is_dir())])
        elif place == source:  # Any other jar is a library.
            with ZipFile(place) as jar:
                jar.extractall(classes, [name for name in jar.namelist() if name.endswith(".class")])
    fields = threads(plan)
    (temp / "Threads.java").write_text(render(source, fields, "threads.java.in"), encoding="utf-8")
    width, after = counted(plan), fields["PROOF_HARNESS_AFTER"]
    return {"// PROOF_HARNESS_BEGIN": "proof_harness.Threads.begin();", "// PROOF_HARNESS_END": "proof_harness.Threads.end();",
            "// PROOF_HARNESS_RAISED": "proof_harness.Threads.raised(error);",
            "// PROOF_HARNESS_ALONE": "proof_harness.Threads.alone(step.get(0));",
            "// PROOF_HARNESS_TOGETHER": f"""if (row.size() == {width} + 2) return proof_harness.Threads.sample(new proof_harness.Threads.Application() {{
            public Object make() throws Exception {{ return made({width}, row); }}
            public List<Object> run(Object owner, List<?> steps) throws Exception {{ return steps(actions, owner, steps); }}
            public void close(Object owner) throws Exception {{ finish(actions, owner); }}
            public Object again(ClassLoader loader) throws Exception {{
                Method again = loader.loadClass(ProofHarness.class.getName()).getDeclaredMethod("sequence", List.class, int.class, List.class);
                again.setAccessible(true);
                return again.invoke(null, actions, {width}, row);
            }}
        }}, (List<?>) row.get({width}), (List<?>) row.get({width} + 1), (List<?>) new Parser({after}).whole(), row.toString());"""}


def java_points(temp, classes, compiler):
    """Let a caller stop before every step of the application's classes."""
    version = int(re.search(r"\d+", subprocess.check_output([compiler, "-version"], text=True))[0])
    tool = temp / "Points.java"
    shutil.copyfile(HERE / f"points-{24 if version >= 24 else 9}.java.in", tool)
    own = [] if version >= 24 else ["--add-exports", "java.base/jdk.internal.org.objectweb.asm=ALL-UNNAMED"]
    subprocess.run([compiler, *own, "-nowarn", "-implicit:none", "-cp", temp / "bin", "-d", temp, tool], check=True)
    java = Path(compiler).with_name(Path(compiler).name.replace("javac", "java"))
    subprocess.run([java, *own, "-cp", temp, "Points", classes], check=True)


BLANK = r"""//[^\n]*|/\*.*?\*/|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)+'"""


def c_members(names, choose):
    """Write one JSON object, reading each observation in the first way that compiles."""
    yield "fputc('{', rf_out);"
    for i, name in enumerate(names):
        yield either(*(f'fputs("{"," if i else ""}\\"{name}\\":", rf_out); RF_SHOW({value});' for value in choose(name)))
    yield "fputc('}', rf_out);"


class CSource:
    """C has neither methods nor reflection, so read the definitions of the preprocessed file."""

    def __init__(self, text):
        self.text = re.sub(BLANK, " ", text, flags=re.S)

    def find(self, name):
        for found in re.finditer(rf"([^;{{}}()]*)\b{name}\s*\(([^;{{}}]*?)\)\s*\{{", self.text):
            result = re.sub(r"\b(?:static|extern|_Noreturn|(?:__)?inline(?:__)?)\b", " ", found[1])
            items = [" ".join(item.split()) for item in found[2].split(",")]
            return " ".join(result.split()), [] if items in ([""], ["void"]) else items

    def define(self, name):
        found = self.find(name)
        if not found:
            raise ValueError(f"expected a C function named {name}, defined in the selected file")
        return found

    def call(self, name, count, owner=None, after=False, held="owner"):
        """Read each argument as the type the definition declares, then make the call."""
        result, items = self.define(name)
        if len(items) != count + (owner is not None):
            raise ValueError(f"{name} takes {len(items)} arguments, but the rule gives {count}")
        args = [] if owner is None else [passed(owner, items.pop(0), held)]
        lines = []
        for i, item in enumerate(items):
            comma = "rf_take(','); " if i or after else ""
            lines.append(f"{parameter(item)} a{i}; {comma}RF_READ(a{i});")
            args.append(f"a{i}")
        return result, lines, f"{name}({', '.join(args)})"


def parameter(item):
    """A parameter's type without its name. Only a const that stops us reading into it is dropped."""
    kind = re.sub(r"\w+$", "", item) if not item.endswith("]") else re.sub(r"\w+\s*\[[^]]*\]$", "*", item)
    return re.sub(r"\bconst\s*$" if "*" in kind else r"\bconst\b", "", kind).strip()


def passed(owner, wanted, held="owner"):
    return held if ("*" in owner) == ("*" in wanted) else f"*{held}" if "*" in owner else f"&{held}"


def c_rows(plan, source, name, factory):
    """The row, and the functions it needs before it."""
    prefix = re.sub(r"_?(?:new|open|create|init|make)$", "", factory or name)

    def named(name):
        """An object's functions often carry its name: account_deposit for deposit."""
        return next((full for full in (f"{prefix}_{name}", name) if source.find(full)), name)

    if "do" not in plan:
        owner = source.define(factory)[0] if factory else None
        result, lines, call = source.call(named(name) if factory else name, counted(plan), owner)
        if result == "void":
            raise ValueError(f"{name} returns nothing to observe")
        rows = [f"static {owner} owner; static bool made; if (!made) {{ owner = {factory}(); made = true; }}"] if factory else []
        rows += "rf_take('[');", *lines, "rf_take(']');", f"{result} value = {call};"
        whole = ["value"] if len(plan["out"]) == 1 else []
        return [*rows, *c_members(plan["out"], lambda seen: [*whole, f"value.{seen}", f"value->{seen}"])], []
    owner, lines, call = source.call(name, counted(plan))
    held, together = "(*rf_object)", "threads" in plan
    made = [f"static void rf_make({owner} *rf_object) {{", *lines, f"{held} = {call};"]
    if "*" in owner:
        made.append(f'if (!{held}) rf_stop("the factory returned no object:", "{name}");')
    made += ("}", f"static void rf_step({owner} *rf_object) {{", "rf_take('[');", "bool quoted;", "char *action = rf_value(&quoted);")

    def kept(action, seen):
        found = source.find(named(seen))
        value = f"{held}{'->' if '*' in owner else '.'}{seen}"
        if found and len(found[1]) == 1:
            value = f"{named(seen)}({passed(owner, found[1][0], held)})"
        return f'(rf_alone("{action}"), {value})' if together else value

    for action, count, names in plan["do"]:
        result, lines, call = source.call(named(action), count, owner, True, held)
        made += (f'if (!strcmp(action, "{action}")) {{', *lines, "rf_take(']');", *["rf_begin();"][:together],
                 f"{call};" if result == "void" else f"{result} value = {call};", *["rf_end();"][:together])

        def choose(seen):
            if result == "void":
                return [kept(action, seen)]
            if len(names) == 1:
                return ["value", f"value.{seen}", f"value->{seen}"]
            return [f"value.{seen}", f"value->{seen}", kept(action, seen)]

        made += (*c_members(names, choose), "return; }")
    made += ('rf_stop("this caller was not built for the action", action);', "}",
             f"static void rf_steps({owner} *rf_object) {{", "rf_take('['); fputc('[', rf_out);",
             "for (bool first = true; !rf_eat(']'); first = false) {",
             "if (!first) { rf_take(','); fputc(',', rf_out); }", "rf_step(rf_object); }", "fputc(']', rf_out); }",
             f"static void rf_close({owner} *rf_object) {{ (void)rf_object;")
    for closer in (f"{prefix}_{word}" for word in ("free", "close", "destroy", "delete")):
        if source.find(closer) and closer not in [named(action) for action, *_ in plan["do"]]:
            made.append(source.call(closer, 0, owner, held=held)[2] + ";")
            break
    made.append("}")
    if together:
        made.append(f"typedef {owner} rf_owner;")
    rows = [f"{owner} owner;", "rf_take('['); rf_make(&owner);" + " rf_take(',');" * bool(plan["in"]),
            "rf_steps(&owner); rf_close(&owner); rf_take(']');"]
    return ["if (rf_together()) return;"] * together + rows, made


def cpp_rows(plan, name, factory):
    def members(names):
        fields = " ".join(f"out += PROOF_HARNESS_MEMBER({seen});" for seen in names)
        return f'[](auto& owner) {{ std::string out; {fields} return "{{" + out + "}}"; }}'

    kind = "std::remove_reference_t<decltype(object)>"
    if "do" not in plan:
        yield "row.take('[');"
        if factory:
            yield f"static auto owner = {factory}(); auto& object = proof_harness::target(owner);"
            yield f"auto target = &{kind}::{name};"
            yield f"std::string reply = proof_harness::method(row, object, {len(plan['out'])}, {members(plan['out'])}, target);"
        else:
            yield f"auto target = &{name};"
            yield f"std::string reply = proof_harness::call(row, {len(plan['out'])}, {members(plan['out'])}, target);"
        yield "row.take(']'); return reply;"
        return
    yield either(*(f"auto make = [](proof_harness::Parser& row) {{ return proof_harness::make{how}; }};"
                   for how in (f"<{name}>(row)", f"(row, &{name})")))
    yield "return proof_harness::sequence(row, make, [](proof_harness::Parser& row, auto& object, const std::string& action) -> std::string {"
    for action, count, names in plan["do"]:
        yield f'if (action == "{action}") {{' + (" row.take(',');" if count else "")
        yield f"auto target = &{kind}::{action}; auto members = {members(names)};"
        yield f"std::string reply = proof_harness::step(row, object, {len(names)}, members, target);"
        yield "if (!reply.empty()) return reply; proof_harness::alone(action); return members(object); }"
    yield 'proof_harness::stop("this caller was not built for the action " + action); });'


def c_points(compiler, temp):
    """Watch every memory access for a race, and call back before every step of the application."""
    library = temp / "library.txt"  # C++'s own templates are no steps of the application.
    library.write_text("fun:_ZNSt*\nfun:_ZNKSt*\nfun:_ZSt*\nfun:_ZN9__gnu_cxx*\n", encoding="utf-8")
    points = ["-fsanitize-coverage=trace-pc,trace-loads,trace-stores", f"-fsanitize-coverage-ignorelist={library}"]
    known = subprocess.run([compiler, *points, "-E", "-x", "c", os.devnull], capture_output=True).returncode == 0
    return ["-O0", "-g", "-fno-omit-frame-pointer", "-pthread", "-fsanitize=thread", *(f"-Wl,{option}" for option in atomics()),
            *(points if known else ["-fsanitize-coverage=trace-pc"])]


def atomics():
    """What makes each atomic use a step: ThreadSanitizer's own functions, which threads.c.in stands in front of."""
    uses = ["load", "store", "exchange", *(f"fetch_{name}" for name in ("add", "sub", "and", "or", "xor", "nand")),
            *(f"compare_exchange_{name}" for name in ("val", "strong", "weak"))]
    names = ["_thread_fence", *(f"{bits}_{use}" for bits in (8, 16, 32, 64, 128) for use in uses)]
    return [] if sys.platform == "darwin" else [f"--wrap=__tsan_atomic{name}" for name in names]


def c_family(source, temp, output, compiler, verify, plan, name, factory=None):
    from hook_sources import SYSTEM, c_inputs, check_inputs, make_inputs

    asked = "CFLAGS" if source.suffix == ".c" else "CXXFLAGS"
    flags = [*shlex.split(os.environ.get(asked, "")), "-DPROOF_HARNESS"]
    read = list(c_inputs(asked, flags, source.parent)) if verify else []
    if source.suffix == ".c":
        text = subprocess.run([compiler, "-std=gnu17", *flags, "-E", "-P", source], cwd=source.parent, check=True,
                              stdout=subprocess.PIPE, text=True).stdout
        rows, helpers = c_rows(plan, CSource(text), name, factory)
        flags.insert(0, "-std=gnu17")
    else:
        rows, helpers = cpp_rows(plan, name.replace(".", "::"), factory and factory.replace(".", "::")), []
        flags.insert(0, "-std=c++20")
    path = temp / ("driver.c" if source.suffix == ".c" else "driver.cpp")
    fields = {"PROOF_HARNESS_SOURCE": str(source).replace("\\", "/"), "// PROOF_HARNESS_ROW": "\n".join(rows),
              "// PROOF_HARNESS_HELPERS": "\n".join(helpers), "PROOF_HARNESS_WIDTH": str(counted(plan)), "PROOF_HARNESS_TOGETHER": "0"}
    optimised = ["-O1"]
    if "threads" in plan:
        fields.update(threads(plan), PROOF_HARNESS_TOGETHER="1")
        fields["// PROOF_HARNESS_THREADS"] = render(source, fields, "threads.c.in")
        optimised = c_points(compiler, temp)
    text = render(source, fields)
    linked = shlex.split(os.environ.get("LDFLAGS", ""))
    if verify:
        if linked:
            raise ValueError("a stored proof cannot list the files that LDFLAGS links. Turn checkpoint off for this flow")
        flags += ["-MD", "-MF", temp / "driver.d"]
    try:
        compiled(text, path, [compiler, *flags, *optimised, path, "-o", output / "bin" / EXE,
                              *linked, *(["-lm"] if os.name != "nt" else [])],
                 r"driver\.c(?:pp)?:(\d+):\d+: (?:fatal )?error:", cwd=source.parent)
    except ValueError as error:
        if re.search(r"overloaded function type|unable to deduce|ambiguous", str(error)):
            raise ValueError(f"{error}. Overloads and templates leave a choice. Name a function of your own that calls one") from error
        raise
    if verify:
        home = Path(compiler).resolve().parents[1]
        own = SYSTEM if home in (Path("/usr"), Path("/usr/local")) else (*SYSTEM, f"{home}/")
        read += make_inputs(temp / "driver.d", source.parent)
        check_inputs([path for path in read if not os.path.realpath(path).startswith(own)], temp)
    return EXE


SWIFT_BLANK = r"""(#*)\"\"\".*?\"\"\"\1|#+"[^\n]*?"#+|""" + BLANK


def swift_functions(text):
    """Each (type, name, parameters, result) in a source, and the types that each type is built on."""
    found, parents, fields, scopes, pending, at = [], {}, {}, [], None, 0
    token = re.compile(r"\b(?P<kind>struct|class|enum|actor|extension|protocol)\s+(?!(?:func|var|let|init|subscript)\b)(?P<type>[\w.]+)"
                       r"|\bfunc\s+(?P<func>\w+)|(?<![.\w])(?P<init>init)\b[?!]?(?=\s*[(<])|\b(?P<stored>let|var)\s+(?P<names>[^\n;{}]+)|[{}]")
    while match := token.search(text, at):
        at = match.end()
        inside, body = scopes[-1] if scopes else (None, False)
        if name := (match["type"] or "").rpartition(".")[2]:
            bases = re.compile(r"\s*(?:<[^{]*>)?\s*:([^{]*)").match(text, at)
            parents.setdefault(name, []).extend(re.findall(r"\w+", re.split(r"\bwhere\b", bases[1])[0]) if bases else ())
            if match["kind"] == "struct":
                fields[name] = []
            pending = name, match["kind"] == "struct"
        elif match[0] == "{":
            scopes.append(pending or ("", False))
            pending = None
        elif match[0] == "}":
            pending = None
            if scopes:
                scopes.pop()
        elif match["stored"]:
            # A struct that declares no initialiser takes its stored fields in order.
            before = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
            given = "=" in match["names"]
            computed = not given and re.compile(r"\{(?!\s*(?:willSet|didSet)\b)").match(text, at)
            if body and inside in fields and not (computed or given and match["stored"] == "let" or re.search(r"\b(?:static|lazy)\b", before)):
                fields[inside] += [(item.partition(":")[0].strip(), "", given) for item in split(match["names"])]
        elif opened := re.compile(r"\s*(?:<[^()]*>)?\s*\(").match(text, at):
            end = closing(text, opened.end())
            rest = re.compile(r"(?:[^{}\n;]|\n\s*(?=->|where\b|throws\b|async\b))*").match(text, end + 1)
            at = rest.end()
            if inside == "":
                continue  # A function inside another.
            takes = []
            for item in split(text[opened.end():end]):
                names, _, kind = re.sub(r"@\w+(?:\([^)]*\))?", " ", item).partition(":")
                kind, default, _ = re.sub(r"\s+", " ", kind).partition(" = ")
                label = names.split()[0]
                takes.append(("" if label == "_" else label, kind.strip(), bool(default)))
            found.append((inside, match["func"] or "init", takes, " ".join(rest[0].partition("->")[2].split())))
            if match["init"] and body:
                fields.pop(inside, None)
    return found + [(name, "init", takes, "") for name, takes in fields.items()], parents


def closing(text, at):
    depth = 1
    for at in range(at, len(text)):
        depth += (text[at] in "([{") - (text[at] in ")]}")
        if not depth:
            break
    return at


def split(text):
    """The parts between the commas that no bracket holds."""
    items, depth = [""], 0
    for before, char in zip(" " + text, text):
        depth += (char in "([{<") - (char in ")]}" or char == ">" and before != "-")
        if char == "," and not depth:
            items.append("")
        else:
            items[-1] += char
    return [item for item in items if item.strip()]


def swift_ways(functions, owner, name, count):
    """The labels of the one function with this name that takes this many inputs. Swift would choose among several.

    An owner is a type, "" for no type, or None when the source does not say."""
    found, parents = functions
    kinds, waiting = [], [owner] if owner in parents else []
    while waiting:
        kind = waiting.pop()
        if kind not in kinds:
            kinds.append(kind)
            waiting += parents.get(kind, ())
    if name == "init" and any(inside == owner and own == name for inside, own, *_ in found):
        kinds = [owner]  # Such a type inherits none.
    ways = {}
    for inside, own, takes, result in found:
        known = inside in kinds if kinds else inside is None if owner == "" else inside is not None
        if own == name and known:
            most = count if any(kind.endswith("...") for _, kind, _ in takes) else len(takes)
            if sum(not given and not kind.endswith("...") for _, kind, given in takes) <= count <= most:
                way = [(label, re.sub(r"\s", "", kind)) for label, kind, _ in takes]
                ways.setdefault("" if kinds else inside, {})[str((way, result))] = takes
    labels = []
    for some in ways.values():
        if len(some) > 1:
            raise ValueError(f"several overloads of {name} take this many inputs. Name a function of your own that calls one")
        [takes] = some.values()
        if len(takes) != count:
            takes = [take for take in takes if not take[2]]
        if len(takes) != count or any(kind.endswith("...") for _, kind, _ in takes):
            raise ValueError(f"{name} can take {count} inputs in more than one way. Name a function of your own that calls it")
        labels.append(tuple(label for label, *_ in takes))
    return labels


def swift_calls(functions, owner, call, count, *names, own=None):
    """The ways this call may be written. Only the compiler knows a name that the source does not declare."""
    own = own or call.rpartition(".")[2]
    ways = swift_ways(functions, owner, own, count)
    if not ways:
        if own != "init" and owner in ("", *functions[1]) and any(
                name == own and (inside or "") == owner for inside, name, *_ in functions[0]):
            raise ValueError(f"no {own} takes {count} inputs")
        ways = [("",) * count, *names]
    return [f"{{ try await {call}({', '.join(f'{label}: ${i}' if label else f'${i}' for i, label in enumerate(way))}) }}"
            for way in dict.fromkeys(ways)]


def swift_owner(functions, name):
    """The type that this name makes: its own, or the result of the function."""
    scope, _, last = name.rpartition(".")
    if last in functions[1]:
        return last
    results = {re.sub(r"^(?:some|any)\s+|[?!]$", "", result).partition("<")[0].rpartition(".")[2]
               for inside, own, _, result in functions[0] if own == last and (inside or "") == scope.rpartition(".")[2]}
    return results.pop() if len(results) == 1 and results <= functions[1].keys() else None


def swift_threads(source, temp, plan):
    """The files and options with which two callers can stop anywhere, watched for races."""
    ours = temp / "threads.swift"
    ours.write_text(render(source, {}, "threads.swift.in"), encoding="utf-8")
    return ["-Onone", "-g", "-sanitize=thread", *(word for option in atomics() for word in ("-Xlinker", option)),
            threads_library(source, temp, plan, "clang"), ours]


def swift(source, temp, output, compiler, verify, plan, name, factory=None):
    if source.name == "main.swift":
        raise ValueError("Swift runs main.swift itself. Move the code under test to another file")
    text = re.sub(SWIFT_BLANK, " ", source.read_text(encoding="utf-8"), flags=re.S)
    functions = swift_functions(text)
    counts = {counted(plan), *(count for _, count, _ in plan.get("do", ()))}
    helpers, together = [], "threads" in plan
    begin, end = ("proofHarnessBegin(); ", "proofHarnessEnd()") if together else ("", "")
    for count in sorted(counts):
        kinds = [f"A{i}" for i in range(count)]
        generic = ", ".join([*kinds, "R"])
        given = ", ".join(f"proofHarnessArgument(cells[{i}])" for i in range(count))
        inputs = "".join(f"let a{i}: A{i} = proofHarnessArgument(cells[{i}]); " for i in range(count))
        passed = ", ".join(f"a{i}" for i in range(count))
        call = f"_ call: ({', '.join(kinds)}) async throws ->"
        cells = "[ProofHarnessJSON]"
        helpers += [f"func proofHarnessMake{count}<{generic}>({call} R, _ cells: {cells}) async throws -> R {{",
                    f"return try await call({given}) }}",
                    f"func proofHarnessCall{count}<{generic}>({call} R, _ row: {cells}, _ members: ProofHarnessMembers?)"
                    " async throws -> String {", f"let cells = proofHarnessCells(row, {count}); {inputs}", "let value: R",
                    f"do {{ {begin}value = try await call({passed}) }} catch {{ {begin and end + '; '}return proofHarnessRaised(error) }}", end,
                    "return try await proofHarnessReply(value, members) }"]
    count = plan["in"]
    if "do" not in plan:
        call, owner = name, name.rpartition(".")[0].rpartition(".")[2]
        if factory:
            helpers.append(f"var proofHarnessOwner = try await {factory}()")
            swift_calls(functions, factory.rpartition(".")[0].rpartition(".")[2], factory, 0)
            call, owner = "proofHarnessOwner." + name, swift_owner(functions, factory)
        rows = [either(*(f"return try await proofHarnessCall{count}({how}, row, nil)"
                         for how in (*swift_calls(functions, owner, call, count), call)))]
    else:
        owner, last = swift_owner(functions, name), name.rpartition(".")[2]
        made = dict(own="init") if last == owner else {}
        make = swift_calls(functions, owner if made else name.rpartition(".")[0].rpartition(".")[2], name, count,
                           tuple(plan["names"]), **made)
        rows = [either(*(f"return try await proofHarnessSequence(row, {count}, {{ try await proofHarnessMake{count}({how}, "
                         f"Array($0.prefix({count}))) }}) {{ owner, row, action in" for how in make)), "switch action {"]
        for action, count, names in plan["do"]:
            alone = f'proofHarnessAlone("{action}"); ' if together else ""
            rows += [f'case "{action}":', f"let members = ProofHarnessMembers(count: {len(names)}) {{ {alone}return ["]
            for seen in names:
                swift_ways(functions, owner, seen, 0)
                rows.append(either(f'("{seen}", try await owner.value.{seen}()),', f'("{seen}", try await owner.value.{seen}),',
                                   f'("{seen}", proofHarnessStop("no field or method is named {seen}")),'))
            rows += ["] }", either(*(f"return try await proofHarnessCall{count}({how}, row, members)"
                                     for how in swift_calls(functions, owner, "owner.value." + action, count)))]
        rows += ['default: proofHarnessStop("this caller was not built for the action \\(action)")', "}", "}"]
    path = temp / "main.swift"
    fields, beside = {"// PROOF_HARNESS_HELPERS": "\n".join(helpers), "// PROOF_HARNESS_ROW": "\n".join(rows)}, []
    if together:
        fields["// PROOF_HARNESS_TOGETHER"] = "if let reply = proofHarnessTogether(row, make, step) { return reply }"
        beside = swift_threads(source, temp, plan)
    code = render(source, fields)
    compiled(code, path, [compiler, "-swift-version", "5", "-suppress-warnings", "-D", "PROOF_HARNESS", "-module-name",
                          "Application", "-module-cache-path", temp / "modules", *beside, source, path, "-o", output / "bin" / EXE],
             r"main\.swift:(\d+):\d+: error:", alike=True, cwd=source.parent)  # Swift may stop at the first of them.
    if verify:
        from hook_sources import check_inputs
        check_inputs([source], temp)
    return EXE


def inventory(folder):
    result = {}
    for path in product_files(folder):
        with path.open("rb") as src:
            result[str(path.relative_to(folder))] = path.stat().st_mode, file_digest(src, "sha256").digest()
    return result


def publish(output, folder):
    # Concurrent sessions may still be replaying exactly these files.
    gate = folder.with_suffix(".lock")
    if gate.is_symlink() or gate.exists() and (not gate.is_file() or gate.stat().st_nlink != 1):
        raise ValueError("expected a private hook lock")
    if folder.exists() and not gate.exists():
        raise ValueError("refusing to replace an unrecognised hook directory")
    with gate.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        if not folder.exists():
            list(product_files(output))
            output.rename(folder)
            return
        if folder.is_symlink() or not (folder / "entry").is_file() or not (folder / "bin").is_dir():
            raise ValueError("refusing to replace an unrecognised hook directory")
        if inventory(output) == inventory(folder):
            return
        previous = output.parent / "previous"
        folder.rename(previous)
        try:
            output.rename(folder)
        except OSError:
            previous.rename(folder)
            raise


def build(source, folder, compiler, *args):
    verify = args[-1:] == ("--verify-inputs",)
    if verify:
        args = args[:-1]
    private_folder(folder)
    folder.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix="build-", dir=folder.parent) as directory:
        temp = Path(directory).resolve()
        output = temp / "product"
        output.mkdir(mode=0o700)
        if source.suffix == ".csproj":
            dotnet(source, temp, output, compiler, verify, *args)
        else:
            (output / "bin").mkdir()
            from hook_sources import C_FAMILY
            driver = {".go": go, ".java": java, ".jar": java, ".rs": rust, ".toml": rust,
                      ".swift": swift, **dict.fromkeys(C_FAMILY, c_family)}[language(source)]
            *selector, plan = args
            options = {}
            if selector[0].startswith("--classpath="):
                options["classpath"] = selector.pop(0).partition("=")[2].split(os.pathsep)
            plan = {"in": int(plan), "integers": True} if plan.isdecimal() else json.loads(plan)
            entry = driver(source, temp, output, compiler, verify, plan, *reversed(selector), **options)
            (output / "entry").write_text(entry, encoding="utf-8")
        publish(output, folder)


if __name__ == "__main__":
    sys.pycache_prefix = str(Path(__file__).resolve())
    try:
        build(Path(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:])
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        inventory = os.environ.get("PROOF_HARNESS_BUILD_INPUTS")
        if inventory and isinstance(error, ValueError):  # Say what to change, not only that the build failed.
            Path(inventory).with_suffix(".error").write_text(str(error), encoding="utf-8")
        sys.exit(str(error))
