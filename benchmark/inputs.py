"""What each part of the gate depends on, and the private copy it runs in.

A part sees only the project files it declares. An undeclared file is absent and an undeclared
agent module reports its own use, so a stored pass can never rest on something nobody compared.
"""
import ast
from functools import cache
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import NamedTemporaryFile

# Every proof runs these. A part that uses any other agent file names it.
CORE = ("ph", ".cargo", "Cargo.toml", "Cargo.lock", "engine/app", "engine/bridge", "engine/clock", "engine/rules",
        "engine/time", "engine/load",
        *(f"agent/{name}" for name in (
            "__init__.py", "bundle.py", "manifest.py", "project.py", "checkpoint.py", "tracking.py", "http_steps.py", "client.py",
            "observe.py", "outside.py", "watch.py", "clock.py", "steps.py", "trees.py", "hook_sources.py", "engines.py", "caller.py", "kept.py", "kept.cjs", "kept.rb", "folders.py",
            "branches.py", "branches.cjs", "branches.rb", "inputs.py", "mutate.py",
            "schedules.py", "awaits.py", "schedules.rb", "schedules.cjs", "call.py", "call.cjs", "call.rb", "plugins.py", "plugged.py",
            "step_plugin.py")))
# These decide how a part runs and what counts as a pass.
RUNNER = tuple(f"benchmark/{name}.py" for name in ("cases", "inputs", "needs", "suites", "unit"))
STUB = """with open({log!r}, "a") as log:
    log.write({name!r} + "\\n")
raise ImportError({name!r} + " is not among the declared inputs")
"""


class Snapshot:
    """The project's files as they were when the gate started, in a folder that nothing else writes to."""

    def __init__(self, root, folder):
        self.folder = folder
        names = subprocess.run(["git", "ls-files", "-coz", "--exclude-standard"], cwd=root, check=True,
                               capture_output=True).stdout.decode().split("\0")
        self.files = {}
        for name in sorted(filter(None, names)):
            source, copy = root / name, folder / name
            try:
                data, run = source.read_bytes(), os.access(source, os.X_OK)
            except (FileNotFoundError, IsADirectoryError):
                continue  # Deleted but not yet committed, or a repository inside this one.
            self.files[name] = sha256(bytes([run]) + data).hexdigest()[:32]
            # Cargo trusts modification times, so an unchanged file keeps its own and a changed one gets a new one.
            if not copy.is_file() or copy.read_bytes() != data or os.access(copy, os.X_OK) != run:
                copy.parent.mkdir(parents=True, exist_ok=True)
                copy.unlink(missing_ok=True)
                copy.write_bytes(data)
                copy.chmod(0o755 if run else 0o644)
        for folder_name, folders, found in os.walk(folder):
            if folder_name == str(folder) and "target" in folders:
                folders.remove("target")  # Cargo's own folder, where it finds what has not changed.
            for file in found:
                path = Path(folder_name, file)
                if path.relative_to(folder).as_posix() not in self.files:
                    path.unlink()

    def select(self, names):
        """The files named, or below a folder that is named."""
        chosen = set()
        for name in names:
            below = "" if name == "." else name.rstrip("/") + "/"
            found = [name] if name in self.files else [f for f in self.files if f.startswith(below)]
            if not found:
                raise ValueError(f"the declared input {name} does not exist")
            chosen.update(found)
        if any(name.startswith("plugins/") for name in chosen):
            chosen.add("proof.lock")
        return sorted(chosen)

    def read(self, name):
        return (self.folder / name).read_text()


@cache
def direct(snapshot, file):
    """The project modules that the import statements of one file name."""
    here, found = file.split("/")[:-1], []
    folder = "/".join(here)
    for node in ast.walk(ast.parse(snapshot.read(file))):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = "".join(f"{part}." for part in here[:len(here) + 1 - node.level]) if node.level else ""
            modules = [base + (node.module or "").rstrip(".")]
            modules += [f"{modules[0].rstrip('.')}.{alias.name}" for alias in node.names]
        else:
            continue
        paths = [module.replace(".", "/") + ".py" for module in modules]
        found += [other for path in paths for other in (path, f"{folder}/{path}") if other in snapshot.files]
    return found


def imported(snapshot, name):
    """Every project module that a file imports, directly or through one that is not in CORE."""
    found, todo = set(), [name]
    while todo:
        new = set(direct(snapshot, todo.pop())) - found - set(CORE)
        found |= new
        todo += new
    return found


def place(snapshot, files, folder, log):
    """Copy the declared files. Each agent file left out is replaced by one that reports its use."""
    for name in files:
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(snapshot.folder / name, target)
    for name in snapshot.files:
        if name.startswith("agent/") and "/test_" not in name and name not in files:
            stub(folder / name, name, log)


def stub(target, name, log):
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(STUB.format(log=str(log), name=name) if name.endswith(".py")
                      else f"{name} is not among the declared inputs\n")


class Passes:
    """The parts that passed, each with everything that pass depended on."""

    def __init__(self, path):
        self.path = path
        try:
            self.kept = json.loads(path.read_bytes())
            assert isinstance(self.kept, dict)
        except (OSError, ValueError, AssertionError):
            self.kept = {}  # Without a readable record everything runs.

    def find(self, name, inputs):
        """The stored result if nothing changed, and otherwise why the part runs."""
        kept = self.kept.get(name)
        try:
            before = kept["inputs"]
            changed = sorted(k for k in before.keys() | inputs.keys() if before.get(k) != inputs.get(k))
            if not changed and kept["result"]["status"] == "pass":
                return kept["result"], None
        except (TypeError, KeyError, AttributeError):
            return None, "no stored pass"
        first = changed[0] if changed else "the stored result"
        how = "is new" if first not in before else "is gone" if first not in inputs else "changed"
        return None, f"{first} {how}" + (f", and {len(changed) - 1} more" if len(changed) > 1 else "")

    def seconds(self, name):
        try:
            return float(self.kept[name]["result"]["seconds"])
        except (KeyError, TypeError, ValueError):
            return None

    def keep(self, name, inputs, result):
        self.kept[name] = dict(inputs=inputs, result=result)
        self.write()

    def forget(self, name):
        if self.kept.pop(name, None) is not None:
            self.write()

    def write(self):
        with NamedTemporaryFile("w", dir=self.path.parent, delete=False) as file:
            json.dump(self.kept, file)
        os.replace(file.name, self.path)
