"""The four plugin commands. Each prints one line of JSON."""
from contextlib import ExitStack
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shutil
import signal

from .. import plugins
from ..manifest import parse_value, require

USAGE = "usage: ph plugin new NAME PART | check [PLUGIN] | add SOURCE | list"
# The shipped plugin of each part that a new one starts from. It passes its checks before anybody changes it.
STARTS = {"database": "flatfile", "service": "line", "step": "file", "language": "perl"}


def root():
    """The project of the current folder: where its lock file is, or this folder if there is none yet."""
    return plugins.home(".") or Path.cwd()


def copy(plugin, folder):
    """The files that count, and nothing else."""
    for name, path in plugin.files.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, target)


def note(place, plugin, source, checked=0):
    """Write what a plugin is now into the lock file. What passed keeps its pass only while nothing changed."""
    entries, digest = plugins.read_lock(place), plugin.digest()
    before = entries.get(plugin.name, {})
    if before.get("sha256") == digest:
        checked = max(checked, before["checked"])
    entries[plugin.name] = {"source": source or before.get("source", "local"), "sha256": digest, "checked": checked}
    plugins.write_lock(place, entries)
    return {"plugin": plugin.name, "version": plugin.version, "sha256": digest, "checked": checked == plugins.CHECKS}


def new(name, part):
    require(re.fullmatch(plugins.WORD, name), "a name has small letters, digits and -")
    require(part in STARTS, f"a part is one of {', '.join(STARTS)}")
    place, start = root(), plugins.Plugin(plugins.OWN / "plugins" / STARTS[part])
    folder = place / "plugins" / name
    require(not folder.exists(), f"{folder.relative_to(place)} is there already")
    copy(start, folder)
    # What it reaches gets the new name too. A language keeps the name of its runtime, and its files get a new ending.
    spoken = part == "language"
    ending, own = start.parts[part]["files"][0] if spoken else None, "." + name.replace("-", "")
    old = f'"name": "{start.name}"' if spoken else f'"{start.name}"'
    for file in [path for path in folder.rglob("*") if path.is_file()]:
        text = file.read_text(encoding="utf-8").replace(old, old.replace(start.name, name))
        if spoken and file.suffix == ".json":
            text = re.sub(re.escape(ending) + r"\b", own, text)
        file.write_text(text, encoding="utf-8")
        if file.suffix == ending:
            file.rename(file.with_suffix(own))
    return {"status": "pass", **note(place, plugins.Plugin(folder), "local"), "folder": str(folder.relative_to(place)),
            "next": f"ph plugin check {name}"}


def add(source):
    from .fetch import bare, fetched

    place = root()
    with fetched(source) as found:
        plugin = plugins.Plugin(found)
        list(plugin.provides())
        folder = place / "plugins" / plugin.name
        inside = found == folder.resolve()
        if not inside:
            here = plugins.read_lock(place).get(plugin.name)
            require(not folder.exists() or here and plugins.Plugin(folder).digest() == here["sha256"],
                    f"plugins/{plugin.name} has changes of your own, which this would replace")
            fresh = folder.with_name(f".{plugin.name}.new")
            shutil.rmtree(fresh, ignore_errors=True)
            copy(plugin, fresh)
            if folder.exists():
                shutil.rmtree(folder)
            fresh.rename(folder)
        origin = None if inside else bare(source) if "://" in source or "@" in source else "local"
        return {"status": "pass", **note(place, plugins.Plugin(folder), origin), "folder": f"plugins/{plugin.name}",
                "next": f"read it, because it runs with your rights. Then: ph plugin check {plugin.name}"}


def named(word):
    """A plugin by its name or its folder, of this project or of Proof Harness."""
    folders = [Path(word), *(place / "plugins" / word for place in (root(), plugins.OWN) if re.fullmatch(plugins.WORD, word))]
    found = next((folder for folder in folders if (folder / "plugin.json").is_file()), None)
    require(found, f"there is no plugin {word}")
    return plugins.Plugin(found.resolve())


class Place:
    """Where the plugin's own cases run: a private project that holds the plugin and one case."""

    def __init__(self, project, launcher, keeper, server):
        self.project, self.launcher, self.keeper, self.server = project, launcher, keeper, server

    def run(self, command, cwd, within, env=(), input=""):
        from benchmark.keeper import run_program
        from benchmark.needs import environment
        return run_program(command, cwd, within, self.keeper, environment() | dict(env), input)


def cases(plugin, about, place):
    """Run the cases of a plugin. Each has a correct application and at least one planted fault that has to fail."""
    from benchmark import cases as benchmark, needs
    folder = place.project / "plugins" / plugin.name / plugin.cases
    names = sorted(path.parent.name for path in folder.glob("*/case.json"))
    require(names, f"{plugin.cases} holds no case. Without a planted fault nobody knows whether the plugin can show one")
    passed = {}
    for name in names:
        try:
            case = benchmark.load((folder / name / "case.json").read_text(encoding="utf-8"), needs.known)
            require(not case.keys() & {"folder", "server"} and not case["inputs"] and not case["needs"],
                    "a plugin's case uses only its own folder, and check.json says what it needs")
        except (OSError, ValueError) as exc:
            raise ValueError(f"case {name}: {exc}") from None
        # Beside the plugin and not in it, because a planted fault must not change the plugin's hash.
        shutil.copytree(folder / name, place.project / "cases" / name)
        result = benchmark.runs(case, f"cases/{name}")(place)
        require(result["status"] == "pass", f"case {name}: {result.get('reason')}")
        passed[name] = result["counts"]
    return passed


def examine(plugin, launcher):
    """Run every check on a copy of the plugin. The first that fails is the reason."""
    from ..project import scratch
    from . import checks
    from benchmark import needs
    from benchmark.keeper import Keeper
    require((plugin.folder / "check.json").is_file(), "it has no check.json, which gives the examples that the checks need")
    about = parse_value((plugin.folder / "check.json").read_bytes(), Decimal)
    require(isinstance(about, dict), "check.json is not an object")
    require(about.keys() <= {"needs", "server", *plugins.PARTS}, "check.json has an unknown field")
    wanted = about.get("needs", [])
    require(isinstance(wanted, list) and all(isinstance(need, str) and needs.known(need) for need in wanted), "check.json: unknown need")
    images = [need.removeprefix("docker:") for need in wanted if need.startswith("docker:")]
    require(len(images) <= 1, "check.json: a plugin needs at most one server")
    absent = [need for need in wanted if need in needs.TOOLS and needs.version(need) is None]
    if images and not needs.Machine.docker():
        absent.append("docker")
    if absent:
        raise LookupError(f"this check needs {', '.join(absent)}")
    with ExitStack() as cleanup:
        project = Path(cleanup.enter_context(scratch())).resolve()
        copy(plugin, project / "plugins" / plugin.name)
        inside = plugins.Plugin(project / "plugins" / plugin.name)
        note(project, inside, "local", plugins.CHECKS)
        before = os.environ.get(plugins.HOME)
        cleanup.callback(lambda: os.environ.pop(plugins.HOME) if before is None else os.environ.update({plugins.HOME: before}))
        os.environ[plugins.HOME] = str(project)
        plugins.install(project)
        keeper, address = Keeper(), None
        cleanup.callback(keeper.close)
        if images:
            memory = needs.settings(images[0], about.get("server"))[3]
            cleanup.enter_context(needs.alone(memory))
            address = cleanup.enter_context(needs.server(images[0], about.get("server"), memory, keeper, plugins.OWN))
            os.environ["PROOF_HARNESS_SERVER"] = address
            cleanup.callback(os.environ.pop, "PROOF_HARNESS_SERVER")
        passed, limits = checks.general(inside, about)
        own = cases(inside, about, Place(project, launcher, keeper, address))
        require(inside.digest() == plugin.digest(), "it changed its own files while it was in use")
    return {"checks": passed, "cases": own, **({"limits": limits} if limits else {})}


def check(plugin, launcher, accept):
    """Check one plugin. A pass is noted in the lock file, tied to the hash of what passed."""
    place = plugin.folder.parent.parent
    released = (place / "bundle.json").exists()  # Nothing in a release ever changes.
    installed = plugin.folder.parent.name == "plugins" and not released
    try:
        if not accept:
            plugin.verified()
        found = examine(plugin, launcher)
    except ValueError as exc:
        return {"status": "fail", "plugin": plugin.name, "sha256": plugin.digest(), "reason": str(exc).removeprefix(f"plugin {plugin.name}: ")}
    except LookupError as exc:
        return {"status": "error", "plugin": plugin.name, "reason": str(exc)}
    told = note(place, plugin, None, plugins.CHECKS) if installed else {
        "plugin": plugin.name, "version": plugin.version, "sha256": plugin.digest(), "checked": False,
        **({} if released else {"next": f"ph plugin add {plugin.folder}"})}
    return {"status": "pass", **told, **found}


def listed():
    """Every plugin that a rule in this folder can use."""
    place = root()
    known = {plugin.name: plugin for home in (plugins.OWN, place) for plugin in plugins.found(home)}
    entries = []
    for plugin in known.values():
        entry = {"plugin": plugin.name, "parts": {part: [name for one, name in plugin.provides() if one == part] for part in plugin.parts}}
        try:
            entry |= plugin.verified()
        except ValueError as exc:
            entry |= {"version": plugin.version, "problem": str(exc)}
        entries.append({**entry, "source": "proof-harness" if plugin.own else plugins.read_lock(place).get(plugin.name, {}).get("source")})
    return {"status": "error" if any("problem" in entry for entry in entries) else "pass", "plugins": entries}


def stop(number, _):
    raise SystemExit(128 + number)


def run(args, launcher):
    """Give the reply of one command."""
    signal.signal(signal.SIGTERM, stop)
    match args:
        case ["new", name, part]:
            return new(name, part)
        case ["add", source]:
            return add(source)
        case ["list"]:
            return listed()
        case ["check", word] if not word.startswith("-"):
            return check(named(word), launcher, accept=True)
        case ["check"]:
            found = plugins.found(root())
            require(found, "this project has no plugins")
            replies = [check(plugin, launcher, accept=False) for plugin in found]
            worst = max((reply["status"] for reply in replies), key=("pass", "fail", "error").index)
            return {"status": worst, "plugins": replies}
    raise ValueError(USAGE)


def main(args, launcher):
    try:
        reply = run(args, launcher)
    except (ValueError, OSError) as exc:
        reply = {"status": "error", "reason": str(exc)}
    print(json.dumps(reply, separators=(",", ":"), ensure_ascii=False))
    return {"pass": 0, "fail": 1, "error": 2}[reply["status"]]
