"""Plant one small bug at a time in private copies of a project, and report the bugs its rules miss."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import SimpleQueue
from random import Random
import re
import shutil
import subprocess
import sys
import time

from .manifest import parse, proof_size, require, single, unbounded
from .mutate import FAMILIES, REASONS, describe, edits
from .project import ERRORS, Project, close, scratch

USAGE = "usage: ph challenge MANIFEST|RULE [--source FILE]... [--limit N] [--jobs N] [--call TARGET | ...]"
MARKERS = ("package.json", "go.mod", "Cargo.toml", "pyproject.toml", "setup.py", "Gemfile", "composer.json")
SKIPPED = {".git", ".proof-harness", ".hg", ".svn"}
HERE = Path(__file__).resolve().parent
ROWS = 1000  # At most, for a rule that is sampled and has no manifest to say how many.
BROKEN = b")]} this is not a program ([{"


def options(args):
    """Split the command line into the target, the caller of a single rule and the settings."""
    args = list(args)
    require(args and not args[0].startswith("--"), USAGE)
    target, caller, sources, numbers = Path(args.pop(0)), None, [], {}
    while args:
        name = args.pop(0)
        require(args, USAGE)
        if name == "--source":
            sources.append(args.pop(0))
        elif name in ("--limit", "--jobs"):
            value = args.pop(0)
            require(name not in numbers and re.fullmatch(r"[1-9]\d{0,5}", value), f"{name} needs a positive number")
            numbers[name] = int(value)
        elif name in ("--call", "--hook") and caller is None:
            caller = [name, args.pop(0)]
        elif name in ("--jsonl", "--json-batch", "--http") and caller is None:
            caller, args = [name, *args], []  # The program takes the rest.
        else:
            raise ValueError(USAGE)
    raw = counted(target, single(target, *caller)) if caller else target.read_bytes()
    return target, raw, sources or None, numbers.get("--limit"), numbers.get("--jobs")


def counted(rule, raw):
    """A proof counts its rows itself. A `check` of the same rule needs a number of them that is of use."""
    text, doc = rule.read_text(encoding="utf-8"), parse(raw)
    size = None if unbounded(text) else proof_size(text)
    doc["flows"][0]["count"] = min(ROWS, size or ROWS)
    return json.dumps(doc).encode()


def inside(path, root):
    return path == root or root in path.parents


def project_root(paths):
    """The smallest folder that holds every declared file, or the package around it."""
    common = Path(os.path.commonpath([p if p.is_dir() else p.parent for p in paths]))
    home = Path.home().resolve()
    root = common
    for folder in (common, *common.parents):
        if inside(home, folder):
            break
        if any((folder / name).exists() for name in MARKERS):
            root = folder
        if (folder / ".git").exists():
            break
    require(not inside(home, root) and root != Path(root.anchor),
            "run this from a project folder that holds the rule and the application")
    return root


def copy(root, target):
    """Clone the project, sharing its disk blocks where the file system can."""
    names = [e.name for e in os.scandir(root) if e.name not in SKIPPED
             and not (e.is_dir(follow_symlinks=False) and (Path(e.path) / "CACHEDIR.TAG").exists())]
    target.mkdir(parents=True)
    flags = {"darwin": ["-c", "-R", "-p"], "linux": ["-a", "--reflink=auto"]}.get(sys.platform)
    if flags and names:
        done = subprocess.run(["cp", *flags, *(str(root / n) for n in names), str(target)],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)
        require(done.returncode == 0, f"cannot copy the project: {done.stderr.strip()[-300:]}")
        return
    for name in names:
        if (root / name).is_dir() and not (root / name).is_symlink():
            shutil.copytree(root / name, target / name, symlinks=True)
        else:
            shutil.copy2(root / name, target / name, follow_symlinks=False)


def private_manifest(raw, old, new, extra, serial):
    """The same rules in a copy: no stored passes, and no argument that leads back to the original."""
    doc = parse(raw)
    shared = doc.pop("shared", {})

    def moved(arg):
        return str(new) + arg[len(str(old)):] if arg == str(old) or arg.startswith(f"{old}{os.sep}") else arg

    for flow in doc["flows"]:
        flow.update(shared)
        flow.pop("checkpoint", None)
        if serial:
            flow["jobs"] = 1  # Copies already share the processor.
        for field in ("worker", "build"):
            if field in flow:
                flow[field] = [moved(arg) for arg in flow[field]]
        flow["dependencies"] = [*flow["dependencies"], *extra]
    return json.dumps(doc).encode()


class Copy:
    """One private copy of the project, which plants bugs one after another."""

    def __init__(self, engine, plan, folder, serial, root=None):
        self.root = root or folder / "project"
        if root is None:
            copy(plan.root, self.root)
        self.plan = plan
        base = self.root / plan.manifest.parent.relative_to(plan.root)
        shutil.rmtree(base / ".proof-harness", ignore_errors=True)
        raw = private_manifest(plan.raw, plan.root, self.root, plan.extra, serial)
        self.project = Project(engine, base / plan.manifest.name, inline=raw, hook_dir=folder / "hooks", home=plan.home)
        self.stamp = time.time_ns()
        self.units = {}
        for key, flow in self.project.flows.items():
            self.units.setdefault(flow.get("group", (key,)), []).append(key)
        self.times = {}
        # No proof covers a rule over every number or text. Its rows are the same every time, as are its verdicts.
        self.sampled = {unit for unit, keys in self.units.items() if any(unbounded(self.project.read_rule(key)[0]) for key in keys)}

    def close(self):
        while self.project.hosts:
            try:
                close(self.project.hosts.popitem()[1])
            except ERRORS:
                pass  # A planted bug may have stopped it. The next run starts another.

    def write(self, name, text):
        """Replace one file, and give it a time no build or cache has seen."""
        file = self.project.root / name
        require(inside(file.resolve(), self.root.resolve()), f"{name} is a link out of the project")
        file.write_bytes(text)
        self.stamp = max(self.stamp + 1_100_000_000, time.time_ns())
        os.utime(file, ns=(self.stamp, self.stamp))
        if any(name not in f["watch"] for f in self.project.flows.values()):
            self.close()  # An unwatched file cannot restart its worker.

    def run(self, unit, changed=()):
        """Prove one flow or group, or check it if no proof can cover it. Returns pass, fail or error, and why."""
        try:
            reply = self.project.check(self.units[unit], False, False, True, set(changed), prove=unit not in self.sampled)
        except ERRORS as exc:
            return "error", str(exc)
        if reply["status"] in ("partial", "preview"):
            return "pass", ""
        reports = reply["reports"].values()
        reason = next((r["reason"] for r in reports if r["status"] == "error"), "")
        if reply["status"] == "fail":
            first = next(r["first"] for r in reports if r["status"] == "fail")
            shown = first.get("values", first)
            reason = json.dumps({k: shown[k] for k in ("input", "expected", "actual")})
        return reply["status"], reason

    def baseline(self, names=()):
        """The unmodified project must prove cleanly, or a caught bug means nothing."""
        self.project.timeout_ms = None
        self.close()
        for unit in self.units:
            began = time.monotonic()
            status, reason = self.run(unit, names)
            require(status == "pass", f"the unmodified project does not prove in a private copy: {status} {reason}")
            if "build" in self.project.flows[self.units[unit][0]]:
                began = time.monotonic()
                self.run(unit)  # The first run also waited for a compiler.
            self.times[unit] = time.monotonic() - began
        self.close()
        self.project.timeout_ms = int(max(2.0, 10 * max(self.times.values())) * 1000)

    def challenge(self, name, text):
        """Plant one text. Returns caught, survived, invalid or timed_out."""
        original = self.plan.texts[name]
        self.write(name, text)
        try:
            shared = name in self.project.shared
            affected = set(self.project.flows if shared else self.project.affected(name))
            for unit in sorted((u for u, keys in self.units.items() if affected.intersection(keys)), key=self.times.get):
                self.project.asked = None
                status, reason = self.run(unit, [name])
                asked, ended = self.project.asked, time.monotonic()
                if status == "pass":
                    continue
                if status == "error" or re.search(r"raised (SyntaxError|ParseError|IndentationError)", reason):
                    built = not reason.startswith("build failed")
                    if not built:
                        self.restore(unit, name, original)  # A full disk stops a build, too.
                    if not built or not self.parses(name):
                        return "invalid"
                if status == "fail":
                    return "caught"
                # The engine reports its time limit like any other stop.
                late = asked is not None and (ended - asked) * 1000 >= self.project.timeout_ms
                # Only the planted bug may explain an error, so the original must still prove here.
                self.restore(unit, name, original)
                return "timed_out" if late else "caught"
            return "survived"
        finally:
            self.write(name, original)

    def restore(self, unit, name, original):
        self.write(name, original)
        self.close()
        again, why = self.run(unit, [name])
        require(again == "pass", f"the unmodified project stopped proving: {why}")

    def parses(self, name):
        """Whether the language accepts a file that no build checks."""
        file = self.project.root / name
        if file.suffix == ".py":
            try:
                compile(file.read_bytes(), name, "exec", dont_inherit=True)
            except (SyntaxError, ValueError):
                return False
            return True
        if file.suffix in (".ts", ".mts", ".cts"):
            check = ["node", "--no-warnings", "-e", "require('node:module').stripTypeScriptTypes("
                     "require('node:fs').readFileSync(process.argv[1], 'utf8'), {mode: 'transform'})"]
        else:
            check = {".js": ["node", "--check"], ".mjs": ["node", "--check"], ".cjs": ["node", "--check"],
                     ".rb": ["ruby", "-c"], ".php": ["php", "-l"]}.get(file.suffix)
        if not check or not shutil.which(check[0]):
            return True
        return subprocess.run([*check, file], stdin=subprocess.DEVNULL, capture_output=True).returncode == 0


class Plan:
    """What to copy, and every bug to plant. `root` is the folder to copy, when that is known."""

    def __init__(self, engine, manifest, raw, sources, root=None):
        self.manifest = manifest.absolute().parent.resolve(strict=True) / manifest.name
        self.raw = raw
        with scratch() as folder:
            project = Project(engine, self.manifest, inline=raw, hook_dir=folder)
            if project.trees:
                project.trees.scan(project.flows, lambda file: None)
        self.home = project.home  # A copy does not lie below the project, and uses the same plugins.
        base = project.root
        names = {name for flow in project.flows.values() for name in project.application(flow)}
        if sources is not None:
            chosen = {os.path.relpath(Path(s).absolute().parent.resolve() / Path(s).name, base) for s in sources}
            for name in chosen:
                require((base / name).is_file(), f"no source file {name}")
                require(Path(name).suffix in FAMILIES, f"cannot plant bugs in {name}")
            names = chosen
        require(names, "no source files to change. Name them with --source")
        self.extra = sorted(name for name in names if name not in project.shared and not project.affected(name))
        paths = [self.manifest, *(base / n for n in (*project.shared, *project.by_path, *names)),
                 *(base / f["cwd"] for f in project.flows.values()),
                 *(base / t for f in project.flows.values() for t in f.get("trees", ())),
                 *(p for f in project.flows.values() if "scenario" in f for p in project.scenario(f)[0])]
        paths = [Path(os.path.normpath(p)) for p in paths]
        paths = [p for p in paths if not inside(p, HERE)]  # The copy uses this Proof Harness.
        outside = next((p for p in paths if root and not inside(p, root)), None)
        require(outside is None, f"the rule uses a file outside the project: {outside}")
        self.root = root or project_root(paths)
        self.names = sorted(names)
        self.texts = {}
        self.bugs = []
        for name in self.names:
            self.texts[name] = data = (base / name).read_bytes()
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"{name} is not UTF-8 text") from exc
            self.bugs.extend((name, edit) for edit in edits(text, Path(name).suffix))


@contextmanager
def quiet(log):
    """Planted bugs crash noisily. Show their output only if the challenge itself cannot finish."""
    sys.stderr.flush()
    kept = os.dup(2)
    try:
        with log.open("wb") as sink:
            os.dup2(sink.fileno(), 2)
        yield
    except BaseException:
        os.dup2(kept, 2)
        print(log.read_text(encoding="utf-8", errors="replace")[-2000:], file=sys.stderr)
        raise
    finally:
        os.dup2(kept, 2)
        os.close(kept)


def challenge(engine, manifest, raw, sources=None, limit=None, jobs=None):
    """Returns a summary. Its status is pass only if at least one bug was planted and every one was noticed."""
    from concurrent.futures import ThreadPoolExecutor

    plan = Plan(engine, manifest, raw, sources)
    chosen = range(len(plan.bugs))
    if limit and limit < len(chosen):
        chosen = sorted(Random(0).sample(chosen, limit))
    jobs = min(jobs or max(1, min(4, (os.cpu_count() or 2) // 2)), max(1, len(chosen)))
    copies, idle = [], SimpleQueue()

    def prepare(n):
        copies.append(mine := Copy(engine, plan, folder.resolve() / str(n), jobs > 1))
        mine.baseline()
        idle.put(mine)

    def plant(name, text):
        mine = idle.get()
        try:
            return mine.challenge(name, text)
        finally:
            idle.put(mine)

    def bug(i):
        name, edit = plan.bugs[i]
        text = plan.texts[name].decode("utf-8")
        return plant(name, (text[:edit.start] + edit.after + text[edit.end:]).encode())

    with (scratch() as folder, quiet(folder / "log"),
          ThreadPoolExecutor(max_workers=jobs) as pool):
        try:
            list(pool.map(prepare, range(jobs)))
            # A file that can break without notice is one survivor, not hundreds.
            names = sorted({plan.bugs[i][0] for i in chosen})
            broken = pool.map(lambda name: plant(name, BROKEN), names)
            unused = {name for name, result in zip(names, broken) if result == "survived"}
            tried = [i for i in chosen if plan.bugs[i][0] not in unused]
            results = dict(zip(tried, pool.map(bug, tried)))
            # Nothing a planted bug left behind may explain a verdict.
            list(pool.map(lambda mine: mine.baseline(plan.names), copies))
        finally:
            pool.shutdown(cancel_futures=True)
            for mine in copies:
                mine.close()
    result = summary(plan, chosen, results, unused)
    sampled = [key for unit in sorted(copies[0].sampled) for key in copies[0].units[unit]]
    return dict(result, sampled=sampled) if sampled else result


def summary(plan, chosen, results, unused):
    found = len(plan.bugs)
    counts = dict.fromkeys(("caught", "survived", "invalid", "timed_out"), 0)
    survivors = []
    base = plan.manifest.parent

    def shown(name):
        return os.path.relpath(base / name, base)

    for name in sorted(unused):
        survivors.append(dict(file=shown(name), line=1, before="", after="", reason=REASONS["unused"]))
        counts["survived"] += 1
    for i, result in results.items():
        name, edit = plan.bugs[i]
        counts[result] += 1
        if result == "survived":
            line, before, after = describe(plan.texts[name].decode("utf-8"), edit)
            survivors.append(dict(file=shown(name), line=line, before=before, after=after, reason=REASONS[edit.kind]))
    result = {"status": "fail" if survivors else "pass", **counts, "planted": sum(counts.values()), "found": found,
              "coverage": "sampled" if len(chosen) < found else "every bug", "files": len(plan.names),
              "survivors": survivors}
    if not survivors and not counts["caught"] + counts["timed_out"]:
        result.update(status="error", reason="no planted bug could run, so nothing was challenged")
    return result
