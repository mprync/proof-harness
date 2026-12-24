"""Find plugins and enter them in the registries of the built-in parts. docs/plugins.md is their contract.

Proof Harness's own folder holds plugins like any project does: `plugins/NAME/` and `proof.lock` beside it.
"""
from functools import cached_property
from hashlib import sha256
import json
import os
from pathlib import Path
import re

if __package__:
    from . import engines, manifest, steps
    from .manifest import parse, require
else:
    import engines
    import manifest
    import steps
    from manifest import parse, require

CONTRACT = 1
CHECKS = 1  # The version of the checks that `plugin check` runs. A plugin that passed older ones has not passed.
OWN = Path(__file__).resolve().parent.parent
LOCK = "proof.lock"
LEFT = "__pycache__", ".git", ".ds_store"
HOME = "PROOF_HARNESS_PLUGINS"  # Tells the driver of a scenario which project it belongs to.
WORD = r"[a-z][a-z0-9-]*"
NEVER = "never", "may", "must"

TEXTS, FLAG = "a list of texts", "true or false"
# The fields of each part: what they hold, and whether a plugin has to give them.
PARTS = {
    "database": {"engines": (TEXTS, True), "schemes": (TEXTS, False), "port": ("a port", False), "login": (FLAG, False),
                 "whole": (NEVER, False), "fields": (TEXTS, False), "can": (("tls", "together"), False)},
    "service": {"kinds": (TEXTS, True), "status": ("a status", True), "can": (("headers", "text", "drop"), False)},
    "step": {"kinds": (TEXTS, True), "settings": (TEXTS, False), "fields": (TEXTS, False), "take": (TEXTS, False),
             "needs": (("url", "app"), False), "can": (("look", "reads", "exact", "repeat"), False)},
    "language": {"files": (TEXTS, True), "name": ("text", True), "runtime": ("text", True), "caller": ("text", True),
                 "loads": (TEXTS, False), "flags": (TEXTS, False), "names": ("a regular expression", False), "largest": ("a whole number", False),
                 "can": (("sequence", "init", "row", "kept", "threads"), False)},
}
STATUS = "usual", "least", "most", "unexpected"
_owners, _undo, _installed = {}, [], []


def listed(value):
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value) and len({*value}) == len(value)


def fits(value, kind):
    """Whether a field of plugin.json holds what it should."""
    if isinstance(kind, tuple):
        return value in kind if kind is NEVER else listed(value) and set(value) <= set(kind)
    if kind == "a regular expression":
        try:
            return isinstance(value, str) and bool(re.compile(value))
        except re.error:
            return False
    return {TEXTS: lambda: listed(value) and value != [], FLAG: lambda: type(value) is bool,
            "text": lambda: isinstance(value, str) and value.strip() == value != "",
            "a whole number": lambda: type(value) is int and value > 0,
            "a port": lambda: type(value) is int and 0 < value < 65536,
            "a status": lambda: isinstance(value, dict) and value.keys() == set(STATUS) and all(
                type(n) is int and value["least"] <= n <= value["most"] for n in value.values())}[kind]()


def tree(folder):
    """Every file of a plugin, by its path. A link could lead anywhere, so there can be none. Nor can there be what
    Python, git and macOS leave behind: a plugin could read it, and its hash would change by itself."""
    found = {}
    for here, folders, files in os.walk(folder):
        folders.sort()
        require(folders or files, f"a plugin cannot hold an empty folder: {Path(here).relative_to(folder)}")
        for name in (*folders, *sorted(files)):
            path = Path(here, name)
            require(name.lower() not in LEFT, f"a plugin cannot hold {path.relative_to(folder)}. Remove it")
            require(not path.is_symlink(), f"a plugin cannot hold a link: {path.relative_to(folder)}")
            if name in files:
                require(path.is_file(), f"a plugin holds only files: {path.relative_to(folder)}")
                found[path.relative_to(folder).as_posix()] = path
    return found


class Plugin:
    """A folder with a plugin.json that keeps to the contract."""

    def __init__(self, folder):
        self.folder = Path(folder)
        try:
            about = parse((self.folder / "plugin.json").read_bytes())
        except (OSError, ValueError) as exc:
            raise ValueError(f"plugin {self.folder.name}: cannot read plugin.json: {getattr(exc, 'strerror', None) or exc}") from None
        name = about.get("name")
        require(isinstance(name, str) and re.fullmatch(WORD, name), f"plugin {self.folder.name}: a name has small letters, digits and -")
        self.name = name
        self.need(about.get("contract") == CONTRACT, f"it is written for contract {about.get('contract')!r}, and this is {CONTRACT}")
        self.need(about.keys() <= {"name", "version", "contract", "run", "seconds", "parts", "cases"},
                  "plugin.json has an unknown field")
        self.version, self.cases, self.seconds = about.get("version"), about.get("cases", "cases"), about.get("seconds", 20)
        self.need(isinstance(self.version, str) and self.version.strip(), "plugin.json needs a version")
        self.need(type(self.seconds) in (int, float) and 0 < self.seconds <= 600, "seconds must be at most 600")
        self.need(isinstance(self.cases, str) and re.fullmatch(r"[\w-]+", self.cases), "cases names a folder in the plugin")
        self.parts, self.run = about.get("parts"), about.get("run", [])
        self.need(isinstance(self.parts, dict) and self.parts and self.parts.keys() <= PARTS.keys(),
                  f"parts are {', '.join(PARTS)}")
        self.need(listed(self.run) and (self.run or self.parts.keys() == {"language"}), "run must be a command, as a list")
        for part, fields in self.parts.items():
            self.need(isinstance(fields, dict) and fields.keys() <= PARTS[part].keys(), f"unknown field in the part {part}")
            for field, (kind, needed) in PARTS[part].items():
                self.need(field in fields or not needed, f"the part {part} needs {field}")
                self.need(field not in fields or fits(fields[field], kind), f"{field} of the part {part} must be "
                          + (("one of " if kind is NEVER else "a list from ") + ", ".join(kind) if isinstance(kind, tuple) else kind))
        served = self.parts.get("database", {})
        self.need(("schemes" in served) == ("port" in served) and not ("schemes" in served and "fields" in served),
                  "a database has either schemes and a port, or fields")

    def need(self, condition, problem):
        require(condition, f"plugin {self.name}: {problem}")

    def provides(self):
        """Each registered name, with the part it belongs to."""
        for part, field in ("database", "engines"), ("service", "kinds"), ("step", "kinds"), ("language", "files"):
            for name in self.parts.get(part, {}).get(field, ()):
                self.need(re.fullmatch(r"\.\w+" if part == "language" else r"[a-z][a-z0-9_-]*", name), f"{name!r} cannot name a {part}")
                yield part, name
        # The scheme of an address names its engine too.
        for name in {*self.parts.get("database", {}).get("schemes", ())} - {*self.parts.get("database", {}).get("engines", ())}:
            yield "database", name

    def can(self, part, ability):
        return ability in self.parts[part].get("can", ())

    @cached_property
    def files(self):
        return tree(self.folder)

    def digest(self):
        """One hash of every file, whatever folder the plugin is in."""
        found = sha256()
        for name, path in sorted(tree(self.folder).items()):
            found.update(json.dumps([name, sha256(path.read_bytes()).hexdigest()]).encode() + b"\n")
        return found.hexdigest()

    @cached_property
    def own(self):
        """A plugin that came with Proof Harness."""
        return self.folder.parent == OWN / "plugins"

    def verified(self):
        """What a result says about this plugin. One that is not the locked one is an error."""
        root = self.folder.parent.parent
        entry = read_lock(root).get(self.name)
        again = f"ph plugin add plugins/{self.name}"
        self.need(entry is not None, f"it is not in {LOCK}. Read it, then run: {again}")
        digest = self.digest()
        self.need(digest == entry["sha256"], f"its files are not the ones in {LOCK}. If the change is yours, run: {again}")
        return {"version": self.version, "sha256": digest, "checked": entry["checked"] == CHECKS}


def read_lock(root):
    try:
        lock = parse((root / LOCK).read_bytes())
    except FileNotFoundError:
        return {}
    good = lock.keys() == {"version", "plugins"} and lock["version"] == 1 and isinstance(lock["plugins"], dict) and all(
        isinstance(entry, dict) and entry.keys() == {"source", "sha256", "checked"} and type(entry["checked"]) is int
        and isinstance(entry["source"], str) and re.fullmatch("[0-9a-f]{64}", str(entry["sha256"])) for entry in lock["plugins"].values())
    require(good, f"{root / LOCK} is not a valid lock file")
    return lock["plugins"]


def write_lock(root, entries):
    text = json.dumps({"version": 1, "plugins": dict(sorted(entries.items()))}, indent=2) + "\n"
    new = root / (LOCK + ".new")
    new.write_text(text, encoding="utf-8")
    os.replace(new, root / LOCK)


def home(folder):
    """The nearest folder at or above this one that has a lock file, or None. It is where a project keeps its plugins."""
    folder = Path(folder).resolve()
    return next((place for place in (folder, *folder.parents) if (place / LOCK).is_file()), None)


def project():
    """The project that this driver works for."""
    return Path(os.environ[HOME]) if os.environ.get(HOME) else None


def found(root):
    """Every plugin below a project, in the order of their names."""
    folder = root / "plugins"
    return [Plugin(path.parent) for path in sorted(folder.glob("*/plugin.json"))] if folder.is_dir() else []


def install(root):
    """Make Proof Harness's own plugins and those of one project known, in place of those of any other project.

    A project's plugin replaces the one of the same name that came with Proof Harness."""
    if _installed == [root]:
        return
    while _undo:
        _undo.pop()()
    _owners.clear()
    _installed.clear()  # Until every plugin has its place, so that a refusal is not forgotten the next time.
    registries = {"database": engines.ENGINES, "service": {}, "step": steps.KINDS, "language": manifest.LANGUAGES}
    entries = {"database": lambda plugin, name: f"db_plugin.{name}", "service": lambda plugin, name: plugin,
               "step": step_entry, "language": language_entry}
    known = {plugin.name: plugin for place in (OWN, root) if place for plugin in found(place)}
    for plugin in known.values():
        for part, name in plugin.provides():
            registry = registries[part]
            require(name not in registry and not (part == "step" and name in steps.TAKEN),
                    f"plugin {plugin.name}: Proof Harness already has a {part} {name}"
                    + (f", from the plugin {_owners[part, name].name}" if (part, name) in _owners else ""))
            registry[name] = entries[part](plugin, name)
            _undo.append(lambda registry=registry, name=name: registry.pop(name))
            _owners[part, name] = plugin
    _installed[:] = [root]


def owner(part, name):
    """The plugin behind a registered name, or None for what is built in."""
    return _owners.get((part, name))


def used(plan, every):
    """The plugins behind a scenario and all its steps."""
    names = [("step", word) for step in every for word in step]
    database, played = plan.get("database"), plan.get("services")
    if isinstance(database, dict):
        server = str(database.get("server", ""))
        address = os.environ.get(server[5:], "") if server.startswith("$ENV:") else server
        names.append(("database", database.get("engine") or address.partition(":")[0]))
    if isinstance(played, dict):
        names += [("service", service.get("kind", "http")) for service in played.values() if isinstance(service, dict)]
    return sorted({owner(*name) for name in names} - {None}, key=lambda plugin: plugin.name)


def step_entry(plugin, name):
    can = plugin.parts["step"].get("can", ())
    return steps.Entry(f"step_plugin.{name}", (), tuple(ability for ability in ("exact", "repeat") if ability in can))


def language_entry(plugin, suffix):
    part = plugin.parts["language"]
    return manifest.Language(
        part["name"], re.escape(part["runtime"]) + r"[0-9.]*(?:\.exe)?", tuple(part.get("flags", ())), str(plugin.folder / part["caller"]),
        part.get("names", manifest.NAME), tuple(str(plugin.folder / name) for name in part.get("loads", ())),
        () if plugin.can("language", "threads") else None, () if plugin.can("language", "kept") else None,
        most=part.get("largest"), usual=part["runtime"], plugin=plugin)
