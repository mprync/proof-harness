"""The parts of the gate: every case, every class of unit tests, the engine's own checks and the Rust tools."""
import ast
from dataclasses import dataclass, field
from fnmatch import fnmatch
import json
import sys

from . import cases, linux, needs, report, speed
from .inputs import CORE, RUNNER, imported
from .units import CHECKS, UNIT

RUST = {
    "cargo fmt": ["cargo", "fmt", "--all", "--check"],
    "cargo clippy": ["cargo", "clippy", "--workspace", "--all-targets", "--locked", "--", "-D", "warnings"],
    "cargo test": ["cargo", "test", "--workspace", "--locked", "--quiet"],
}


@dataclass(kw_only=True)
class Job:
    name: str
    files: list
    work: object                              # Called with the place it runs in. Returns why it failed, or its counts.
    needs: list = field(default_factory=list)
    size: dict = field(default_factory=lambda: dict(cores=1, memory=400))
    holds: tuple = ()                         # Things that only one part uses at a time.
    server: tuple | None = None               # The image, the case's own settings and its memory.
    kind: str = "suite"
    declared: dict = field(default_factory=dict)  # Its entry in units.py. Every other declaration is among its files.

    def inputs(self, snapshot):
        entry = {"its entry in benchmark/units.py": json.dumps(self.declared, sort_keys=True)} if self.declared else {}
        return {name: snapshot.files[name] for name in self.files} | entry


def shell(command):
    """A Rust tool, in the snapshot itself, where Cargo keeps its build."""
    def work(place):
        code, out, err = place.run(command, cwd=place.tree, within=1200)
        return dict(status="fail" if code else "pass", reason=f"exit {code}" if code else None, output=out + err)
    return work


def expand(snapshot, names):
    return [f for name in names for f in ([f for f in snapshot.files if fnmatch(f, name)] if "*" in name else [name])]


def used(snapshot, names):
    """The files that these names and patterns stand for, and every module that an agent file among them imports."""
    files = snapshot.select(expand(snapshot, names))
    return [*files, *(other for file in files if fnmatch(file, "agent/*.py") for other in imported(snapshot, file))]


def classes(source, name):
    """The test classes of one file. Two of the same name would silently hide the first."""
    found = [node for node in ast.parse(source).body if isinstance(node, ast.ClassDef)]
    every = [node.name for node in found]
    twice = {n for n in every if every.count(n) > 1}
    for node in found:
        methods = [n.name for n in node.body if isinstance(n, ast.FunctionDef)]
        twice |= {f"{node.name}.{m}" for m in methods if methods.count(m) > 1}
    if twice:
        raise ValueError(f"{name} defines {', '.join(sorted(twice))} twice, and Python keeps only the last")
    named = []
    for node in found:
        if any(isinstance(n, ast.FunctionDef) and n.name.startswith("test") for n in node.body) or any(
                isinstance(base, ast.Name) and base.id in named for base in node.bases):
            named.append(node.name)
    return named


def unit(module, folder, chosen, share, known, variable=None):
    def work(place):
        env = {"PROOF_HARNESS_BIN": str(place.engine), "PROOF_HARNESS_CLOCK_LIBRARY": str(place.clock), "PATH": place.shim}
        if variable:
            env[variable] = place.server
        home = place.project / ("" if "." in module else folder)
        results = dict(ran=[], skipped={}, failed=[])
        said = ""
        for name in chosen:
            code, out, err = place.run([sys.executable, "-B", place.project / "benchmark/unit.py", home, module, name,
                                        *share, *known], cwd=place.project, env=env, within=900)
            said += err
            try:
                reply = json.loads(out.splitlines()[-1])
            except (IndexError, ValueError):
                return dict(status="error", reason=(err.strip().splitlines() or [f"exit {code}"])[-1], output=said)
            results["ran"] += reply["ran"]
            results["skipped"] |= reply["skipped"]
            results["failed"] += reply["failed"]
        if results["failed"]:
            return dict(status="fail", reason=report.failures(results["failed"]), output=said)
        return dict(status="pass", counts=f"{len(results['ran'])} tests", ran=results["ran"], skipped=results["skipped"])
    return work


def tests(snapshot):
    for name in snapshot.files:
        folder, _, file = name.rpartition("/")
        if not (folder in ("agent", "benchmark") and fnmatch(file, "test_*.py")
                or folder == "engine/test" and fnmatch(file, "check*.py")):
            continue
        own = UNIT.get(name, {})
        module = file[:-3] if folder == "engine/test" else f"{folder}.{file[:-3]}"
        files = snapshot.select([*CORE, *RUNNER, name, *imported(snapshot, name), *used(snapshot, own.get("files", ())),
                                 *(["engine/test/echo.py"] if folder == "engine/test" else [])])
        known = classes(snapshot.read(name), name)
        if unknown := own.get("parts", {}).keys() - known:
            raise ValueError(f"{name} has no tests in {', '.join(sorted(unknown))}")
        short = module.removeprefix("agent.")
        servers, offline = own.get("servers", {}), own.get("offline", {})
        for variable, (image, *client) in servers.items():
            memory = needs.settings(image)[3]
            yield Job(name=f"{short} {variable.removeprefix('PROOF_HARNESS_').lower()}", declared=own,
                      files=snapshot.select([*files, *used(snapshot, client)]), needs=[f"docker:{image}"],
                      server=(image, None, memory), size=dict(cores=1, memory=400, docker=memory),
                      work=unit(module, folder, [c for c in known if c not in offline], (0, 1), known, variable))
        for chosen in known:
            if servers and chosen not in offline:
                continue
            alone, parts = snapshot.select([*files, *used(snapshot, offline.get(chosen, ()))]), own.get("parts", {}).get(chosen, 1)
            for part in range(parts):
                size = dict(cores=10**6 if own.get("alone") else 1, memory=400)
                yield Job(name=f"{short}.{chosen}" + (f" {part + 1}/{parts}" if parts > 1 else ""), files=alone, size=size, declared=own,
                          work=unit(module, folder, [chosen], (part, parts), known))
                for system in [system for system, own in linux.SYSTEMS.items() if name in own.tests and f"{module}.{chosen}" not in own.without]:
                    home = "/gate/project/" + ("" if "." in module else folder)
                    yield Job(name=f"{system} {short}.{chosen}" + (f" {part + 1}/{parts}" if parts > 1 else ""), kind="linux", declared=own,
                              needs=["rust", "c", f"docker:{linux.SYSTEMS[system].image}"],
                              size=dict(cores=1, memory=50, docker=linux.MEMORY),
                              files=[*alone, *snapshot.select(["benchmark/linux.py", linux.FILE])],
                              work=linux.unit(system, [home, module, chosen, str(part), str(parts), *known]))


def refused(reason):
    return lambda place: dict(status="error", reason=reason)


def case(snapshot, folder):
    """The jobs for one case. A case that cannot be used becomes a job that reports why."""
    name = folder.rsplit("/", 1)[-1]
    try:
        spec = cases.load(snapshot.read(f"{folder}/case.json"), needs.known)
        start = spec.get("folder", folder)
        image = next((n.removeprefix("docker:") for n in spec["needs"] if n.startswith("docker:")), None)
        memory = spec.get("memory", needs.settings(image, spec.get("server"))[3] if image else 400)
        files, parts = snapshot.select([*CORE, *RUNNER, folder, start, *used(snapshot, spec["inputs"])]), spec.get("parts", 1)
        return [Job(name=name + (f" {part + 1}/{parts}" if parts > 1 else ""), kind="case", needs=spec["needs"], files=files,
                    work=cases.runs(dict(spec, runs=spec["runs"][part::parts]), start),
                    server=(image, spec.get("server"), memory) if image else None,
                    size=dict(cores=spec.get("cores", 1), memory=400 if image else memory, docker=memory if image else 0))
                for part in range(parts)]
    except (ValueError, OSError) as exc:
        reason = "case.json is missing" if isinstance(exc, FileNotFoundError) else str(exc)
        return [Job(name=name, kind="case", files=[], work=refused(reason))]


def speeds(snapshot):
    for name, own in speed.PARTS.items():
        files = expand(snapshot, own["files"])
        files += [other for file in files if fnmatch(file, "agent/*.py") for other in imported(snapshot, file)]
        yield Job(name=f"speed {name}", kind="speed", needs=["macos", *own.get("needs", [])], work=speed.part(name),
                  size=dict(cores=2, memory=400), files=snapshot.select([*CORE, *RUNNER, "benchmark/speed.py", "benchmark/work.py", speed.FILE, *files]))


def plugin(snapshot, name):
    """The job for one plugin: the checks that everybody's plugins have to pass, and its own cases."""
    folder = f"plugins/{name}"

    def work(place):
        # Its hash has to be the one in the lock file, so nobody forgets to check a changed plugin.
        code, out, err = place.run([place.launcher, "plugin", "check"], cwd=place.project, within=1200)
        try:
            reply = json.loads(out)["plugins"][0]
        except (ValueError, LookupError):
            return dict(status="error", reason=(out + err).strip()[-500:] or f"exit {code}")
        if reply["status"] != "pass":
            return dict(status=reply["status"], reason=reply["reason"], output=err)
        return dict(status="pass", counts=f"{sum(map(len, reply['checks'].values()))} checks, {len(reply['cases'])} cases")
    try:
        about = json.loads(snapshot.read(f"{folder}/check.json"))
        needed = about.get("needs", [])
        image = next((need.removeprefix("docker:") for need in needed if need.startswith("docker:")), None)
        memory = needs.settings(image, about.get("server"))[3] if image else 0
        files = snapshot.select([*CORE, *RUNNER, folder, *used(snapshot, CHECKS)])
    except (ValueError, OSError) as exc:
        return Job(name=f"plugin {name}", kind="case", files=[], work=refused(str(exc)))
    return Job(name=f"plugin {name}", kind="case", files=files, needs=needed, work=work,
               holds=("heavy server",) if memory > needs.HEAVY else (), size=dict(cores=1, memory=400, docker=memory))


def every(snapshot, folders=(cases.FOLDER,)):
    """All jobs, in no order: the cases in each of these folders and the project's own suites."""
    found = [job for folder in folders for name in cases.names(snapshot, folder) for job in case(snapshot, f"{folder}/{name}")]
    found += [plugin(snapshot, name) for name in cases.names(snapshot, "plugins")]
    try:
        found.extend(tests(snapshot))
    except (ValueError, SyntaxError) as exc:
        found.append(Job(name="unit tests", files=[], work=refused(str(exc))))
    found.extend(speeds(snapshot))
    rust = [f for f in snapshot.files if f.startswith(("engine/", ".cargo/", "Cargo."))]
    for name, command in RUST.items():
        found.append(Job(name=name, files=snapshot.select([*rust, *RUNNER]), work=shell(command), holds=("cargo",),
                         needs=["rust"], size=dict(cores=1 if name == "cargo fmt" else 4, memory=1500)))
    for job in found:
        if job.server and job.server[2] > needs.HEAVY:
            job.holds += ("heavy server",)
    twice = {j.name for j in found if sum(j.name == other.name for other in found) > 1}
    if twice:
        raise ValueError(f"two parts are called {', '.join(sorted(twice))}")
    return found
