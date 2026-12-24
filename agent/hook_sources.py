"""Source boundaries for the built-in compilers. Extra inputs stay in the manifest."""
import json
import os
from pathlib import Path
import re
import shlex

C_FAMILY = (".c", ".cc", ".cpp", ".cxx")
JSON_ONLY = (*C_FAMILY, ".swift")
# These callers read integer rows only when every rule of the hook is about integers.
ONE_FORM = (".rs", ".toml", ".java", ".jar")
# The system and its toolchain are not part of the project.
SYSTEM = ("/dev/", "/proc/", "/sys/", "/etc/", "/private/etc/", "/private/var/db/", "/usr/include/", "/usr/lib/",
          "/usr/share/", "/System/", "/Library/", "/Applications/Xcode")
# Compiler options whose value is the next word. Any other word without a dash is a file to link.
VALUED = {"-D", "-F", "-I", "-MF", "-MQ", "-MT", "-U", "-Xclang", "-Xpreprocessor", "-arch", "-idirafter", "-iframework",
          "-imacros", "-include", "-include-pch", "-iprefix", "-iquote", "-isysroot", "-isystem", "-iwithprefix",
          "-iwithprefixbefore", "-mllvm", "-target", "-x", "--param", "--sysroot"}
LINKS = r"[^-]|-l|-L|-B|-T|-Wl,|-Xlinker|-fuse-ld|-fplugin|-specs|--config|-\w*framework|-(?:weak|needed|reexport|force|file|hidden)"


def plan(suffix, texts):
    """What a compiled caller must know about its rules. Integer rules need only their input count."""
    from .hooks import HOSTS, language
    from .manifest import require, sequence, statements, typed
    shapes, threads = [], None
    for text in texts:
        names = {"in": [], "out": [], "see": []}
        for line in statements(text):
            kind, *rest = re.findall(r"\w+", line)[:2] or [""]
            if kind in names:
                names[kind] += rest
        steps = sequence(text)
        calls = steps.calls if steps else {}
        if steps and steps.switches is not None:
            require(HOSTS[language("hook" + suffix)].threads, f"a {suffix or '.class'} hook cannot run two callers at once")
            require(threads in (None, steps.after), "rules that share an object must agree on the actions that change nothing")
            threads = steps.after
        actions = {name: [len(given), *seen] for name, (given, seen) in calls.items()}
        # Outside a sequence every observation belongs to the one call.
        shapes.append((len(names["in"]), [] if actions else names["out"] + names["see"], actions))
    given = names["in"]
    inputs, outputs, actions = shapes[0]
    require(all(shape[0] == inputs for shape in shapes), "one hook method requires matching input widths")
    if not any(shape[2] for shape in shapes):
        if suffix not in JSON_ONLY and not any(map(typed, texts)):
            return str(inputs)
        actions = None
    else:
        for _, plain, others in shapes:
            require(others and not plain and all(actions.setdefault(name, value) == value
                                                 for name, value in others.items()),
                    "rules that share an object must agree on its actions and their observations")
    result = {"in": inputs}
    if suffix == ".swift":
        result["names"] = given
    if actions:
        result["do"] = [[name, count, names] for name, (count, *names) in actions.items()]
        if threads:
            result["threads"] = threads
    elif suffix in C_FAMILY:
        require(all(shape[1] == outputs for shape in shapes), "one hook method requires matching observations")
        result["out"] = outputs
    return json.dumps(result, separators=(",", ":"))


def source_file(suffix, name):
    if suffix == ".go":
        return (name.endswith((".go", ".s", ".S", ".c", ".h", ".cc", ".cpp", ".cxx", ".syso"))
                or name in ("go.mod", "go.sum", "go.work", "go.work.sum"))
    if suffix == ".swift":
        return name.endswith(".swift")
    if suffix in C_FAMILY:
        return name.endswith((*C_FAMILY, ".h", ".hh", ".hpp", ".hxx", ".inc", ".inl", ".ipp"))
    if suffix in (".rs", ".toml"):
        return name.endswith((".rs", ".toml")) or name in ("Cargo.lock", "rust-toolchain")
    if suffix == ".java":
        return name.endswith((".java", ".jar"))
    if suffix == ".csproj":
        return name.lower().endswith((".cs", ".csproj", ".props", ".targets", ".resx", ".razor",
                                      ".cshtml", ".config", ".json", ".editorconfig"))
    return suffix == ".jar"


def source_folder(suffix, name):
    if suffix == ".csproj" and name in {"obj", "bin", "node_modules"}:
        return False
    if suffix in (".rs", ".toml") and name == "target":
        return False
    return name not in {".git", ".proof-harness"}


def java_package(source):
    info = re.search(r"(?m)^\s*package\s+([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*;",
                     source.read_text(encoding="utf-8"))
    package = info.group(1) if info else ""
    base = source.parent
    parts = tuple(package.split("."))
    if package and parts == base.parts[-len(parts):]:
        base = base.parents[len(parts)-1]
    return package, base


def dotnet_projects(source):
    from xml.etree import ElementTree as xml

    pending, seen = [source], set()
    while pending:
        project = pending.pop()
        if project in seen:
            continue
        seen.add(project)
        yield project
        try:
            doc = xml.parse(project)
        except xml.ParseError as exc:
            raise ValueError(f"invalid project {project}: {exc}") from exc
        for reference in doc.iterfind(".//{*}ProjectReference"):
            for name in reference.get("Include", "").split(";"):
                target = project.parent / name.strip().replace("\\", "/")
                if target.suffix == ".csproj" and target.is_file():
                    pending.append(target.resolve(strict=True))


def jar_links(names):
    """The files that a jar's own manifest adds to the class path. Java reads them without being told."""
    from urllib.parse import unquote
    from zipfile import ZipFile

    pending, seen = [Path(name) for name in names if name.endswith(".jar")], set()
    pending += [jar for name in names if not name.endswith(".jar") for jar in Path(name).glob("*.jar")]
    while pending:
        jar = pending.pop()
        if jar in seen:
            continue
        seen.add(jar)
        with ZipFile(jar) as archive:
            text = archive.read("META-INF/MANIFEST.MF").decode() if "META-INF/MANIFEST.MF" in archive.namelist() else ""
        named = re.search(r"(?mi)^Class-Path: *(.*)$", re.sub(r"\r?\n ", "", text.replace("\r\n", "\n")))
        for word in named[1].split() if named else ():
            path = jar.parent / unquote(word.removeprefix("file:"))
            if path.is_dir():
                raise ValueError(f"{jar} adds the folder {path} to the class path. Name it in the hook instead")
            if path.is_file():
                yield path
                pending.append(path)


def tag(hook):
    """Name the files behind a hook. Everything beside class files can be read at run time."""
    source, classpath = hook["source"], hook.get("classpath", ())
    return (source, ".jar" if classpath else Path(source).suffix, *classpath)


def scope(root, name, *classpath):
    """Return the current roots and additional files without running a build."""
    physical = root.resolve(strict=True)
    source = Path(os.path.normpath(physical / name))
    dirs, files = {source.parent}, set()
    if source.suffix == ".go":
        dirs = {next((p for p in source.parents if (p / "go.mod").is_file()), source.parent)}
        for parent in source.parents:
            if (parent / "go.work").is_file():
                files.add(parent / "go.work")
                if (parent / "go.work.sum").is_file():
                    files.add(parent / "go.work.sum")
                break
    if source.suffix == ".java" and source.is_file():
        dirs = {java_package(source)[1]}
    elif str(source) in classpath:
        dirs = set()
    for place in map(Path, classpath):
        (files if place.suffix == ".jar" else dirs).add(place)
    if source.suffix == ".toml":
        dirs = {next((p for p in source.parents if (p / "Cargo.lock").is_file()
                      and (p / "Cargo.toml").is_file()), source.parent)}
    if source.suffix in (".rs", ".toml"):
        # Cargo and rustup read these from every folder above, and from the person's own.
        homes = [Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo"), *(parent / ".cargo" for parent in source.parents)]
        files.update(path for path in (*(home / name for home in homes for name in ("config", "config.toml")),
                                       *(parent / name for parent in source.parents
                                         for name in ("rust-toolchain", "rust-toolchain.toml"))) if path.is_file())
    if source.suffix == ".csproj" and source.is_file():
        for project in dotnet_projects(source):
            dirs.add(project.parent)
            for parent in project.parents:
                for file in ("Directory.Build.props", "Directory.Build.targets", "Directory.Packages.props",
                             "Directory.Build.rsp", "global.json", "NuGet.Config"):
                    if (parent / file).is_file():
                        files.add(parent / file)

    def relative(path):
        return os.path.relpath(path, physical)

    return (frozenset(relative(d) for d in dirs if dirs.isdisjoint(d.parents)),
            frozenset(map(relative, files)))


def tree(place):
    """A build script may watch a whole directory."""
    if not place.is_dir():
        yield place
    for parent, folders, names in os.walk(place):
        folders[:] = [name for name in folders if source_folder(".rs", name)]
        yield from (Path(parent, name) for name in names)


def check_inputs(paths, temp, advice="Add the file to dependencies or its directory to trees before reusing proofs"):
    """Compare the compiler's local inputs with the pre-build proof snapshot."""
    inventory = Path(os.environ["PROOF_HARNESS_BUILD_INPUTS"])
    declared = {Path(p).resolve(strict=True) for p in json.loads(inventory.read_bytes())}
    missing = {str(p) for path in paths if (p := path.resolve(strict=True)) not in declared
               and not p.is_relative_to(temp)}
    if missing:
        raise ValueError(f"Untracked compiler input. {advice}: " + ", ".join(sorted(missing)[:8]))


def go_packages(data):
    # go list emits a stream of adjacent JSON objects, dependencies first.
    decoder = json.JSONDecoder()
    start = 0
    while start < len(data):
        item, start = decoder.raw_decode(data, start)
        while start < len(data) and data[start].isspace():
            start += 1
        yield item


def go_local(package):
    """Whether a Go package can change. The standard library and the version-pinned module cache cannot."""
    module = package.get("Module", {})
    # A vendored module has a version but no folder of its own.
    return not package.get("Standard") and not (module.get("Dir") and module.get("Replace", module).get("Version"))


def go_c_inputs(packages, headers):
    """The headers clang names for the local packages. Go lists only those in a package's own folder."""
    if not headers.is_file():
        raise ValueError("only clang can list the headers of a Go package that calls C. "
                         "Set CC=clang or turn checkpoint off for this flow")
    local = [Path(package["Dir"]) for package in filter(go_local, packages) if package.get("CgoFiles")]
    # With an empty cache, Go compiles its own C packages too.
    standard = [Path(package["Dir"]) for package in packages if package.get("Standard") and package.get("CgoFiles")]
    for name in set(headers.read_text(encoding="utf-8").splitlines()):
        # A relative name does not say which package it belongs to.
        found = [path for folder in local if (path := folder / name).is_file()]
        if (Path(name).name.startswith("_cgo_") or os.path.realpath(name).startswith(SYSTEM)
                or not found and any((folder / name).is_file() for folder in standard)
                or any(path.is_relative_to(folder) for folder in standard for path in found)):
            continue
        yield from found or [local[0] / name]


def go_inputs(packages):
    for package in filter(go_local, packages):
        module = package.get("Module", {})
        if module.get("GoMod"):
            yield Path(module["GoMod"])
        flags = shlex.split(os.environ.get("CGO_LDFLAGS", "")) if package.get("CgoFiles") else []
        linked = [flag for flag in flags + package.get("CgoLDFLAGS", []) + package.get("CgoPkgConfig", [])
                  if flag not in ("-lm", "-ldl", "-lpthread", "-g", "-O2")]
        if linked:
            raise ValueError(f"{package['Dir']} links {' '.join(linked)}, and a stored proof cannot list what that "
                             "reads. Turn checkpoint off for this flow")
        for field, names in package.items():
            if field.endswith("Files"):
                for name in names:
                    yield Path(package["Dir"]) / name


def c_inputs(name, flags, base):
    """The files a C compiler's flags read. Those that it links are not in its list of inputs."""
    before = ""
    for flag in flags:
        if before not in VALUED and re.match(LINKS, flag):
            raise ValueError(f"{name} links {flag}, and a stored proof cannot list what that reads. "
                             "Turn checkpoint off for this flow")
        yield from (path for word in (flag, flag.partition("=")[2]) if word and (path := base / word).is_file())
        before = flag


def make_inputs(depfile, base):
    # The first Make rule names every included file, for Rust, C and C++ alike.
    rule = depfile.read_text(encoding="utf-8").replace("\\\n", " ").splitlines()[0]
    _, separator, deps = rule.partition(": ")
    if not separator or not deps:
        raise ValueError("missing compiler dependency list")
    for name in re.split(r"(?<!\\)\s+", deps.strip()):
        yield base / re.sub(r"\\([ #])", r"\1", name).replace("$$", "$")
