"""What an agent needs to move one piece, and no more."""
import json
from pathlib import Path
import re

from . import plan as planned
from .judge import MODULE
from .reading import set_up, test_text
from .survey import RULES

ROOM = 2500  # Characters of source, and as many of tests. The rest is named by file and line.
CALLS = 10
CALLED = {".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".rb", ".php"}  # A rule calls these without a build.
EXAMPLES = json.loads((Path(__file__).resolve().parent / "examples.json").read_text(encoding="utf-8"))


def brief(product, store, piece, agent):
    source, label = product.source[piece["file"]], piece["function"]
    calls, tests = store.calls(piece["id"]), store.tests()
    answer = dict(status="pass", piece=piece["id"], file=piece["file"])
    if label == MODULE:
        lines = sorted({n for name in piece["bugs"] for n in [source.line(int(name.split(":")[-3]))]})
        answer["source"] = "\n".join(f"{n}: {source.lines[n - 1]}" for n in lines)[:ROOM]
    else:
        function = source.functions[label]
        answer["lines"] = [function.start, function.end]
        answer["source"] = shorten(source.excerpt(function.start, function.end), f"{piece['file']}:{function.start}")
        around = surroundings(source, function)
        if around:
            answer["around"] = around
    helpers = sorted({f"{f}:{l}" for name in piece["tests"] for f, l in planned.ran(product.source, tests[name]) if (f, l) != (piece["file"], label)})
    if helpers:
        answer["runs also"] = helpers[:15] + ([f"and {len(helpers) - 15} more"] if len(helpers) > 15 else [])
    answer["tests"], used = [], 0
    room = ROOM if calls else 2 * ROOM  # Then the tests are all there is.
    for name in sorted(piece["tests"], key=lambda n: len(tests[n]["pieces"])):
        text = test_text(product, name, tests[name]["file"])
        same = next((t for t in answer["tests"] if t["source"] == shorten(text, t["name"])), None)
        if same:
            same.setdefault("and", []).append(name)
        elif used + len(text) <= room or not used:
            answer["tests"].append({"name": name, "source": shorten(text, name)})
            used += len(text)
    needs = "\n\n".join(filter(None, (set_up(product, file, [t["source"] for t in answer["tests"]]) for file in sorted({tests[n]["file"] or "" for n in piece["tests"]}))))
    if needs:
        answer["the tests use"] = shorten(needs, "the test files")
    others = set(piece["tests"]) - {n for t in answer["tests"] for n in (t["name"], *t.get("and", []))}
    if others:
        answer["other tests"] = [n for n in piece["tests"] if n in others][:20]
    if calls:
        answer["calls"] = [{k: v for k, v in c.items() if k != "function"} for c in calls[:CALLS]]
        answer["calls recorded"] = len(calls)
    else:
        answer["calls"] = "none were recorded: take the values from the tests"
    if trips := [t for name in piece["tests"] for t in tests[name].get("trips", [])]:
        answer["round trips"] = few({json.dumps(t): t for t in trips}.values())
        answer["round trips recorded"] = len(trips)
    if piece.get("left_out"):
        answer["left out"] = piece["left_out"]
    if piece["note"]:
        answer["note"] = piece["note"]
    if piece.get("bugs"):
        answer["bugs to notice"] = [b for b in piece.get("shown", [])][:12]
    name = re.sub(r"\W+", "_", label.strip("<>") if label not in ("exports", "default") else piece["file"].rpartition("/")[2].partition(".")[0]).lower()
    answer["example"] = example(nearest(calls, source), piece, source.suffix, name)
    answer["write"] = f"{RULES}/{name}.rf"
    answer["then"] = f"ph adopt check {json.dumps(piece['id'])} --agent {agent} {RULES}/{name}.rf {target(piece, source, name)}"
    return answer


def few(trips):
    """The first ones that fit."""
    chosen, used = [], 0
    for trip in trips:
        used += len(json.dumps(trip))
        if chosen and used > ROOM:
            break
        chosen.append(trip)
    return chosen


def shorten(text, where):
    return text if len(text) <= ROOM else text[:ROOM] + f"\n... read the rest at {where}"


def surroundings(source, function):
    """The start of the class around a method, and the constants that it names."""
    found = []
    if function.group:
        maker = next((f for f in source.functions.values() if f.group == function.group and f.name in ("__init__", "constructor", "initialize")), None)
        if maker and maker is not function:
            found.append(source.excerpt(maker.start, min(maker.end, maker.start + 25)))
    words = set(re.findall(r"[A-Za-z_$][\w$]*", source.excerpt(function.start, function.end)))
    for at in range(1, len(source.lines) + 1):
        if at not in source.at and (made := planned.ASSIGNED.match(source.lines[at - 1])) and made[1] in words:
            found.append(source.lines[at - 1][:200])
    return "\n".join(found)[:1000]


def nearest(calls, source):
    """The example whose shape is closest to the calls."""
    if source.suffix not in CALLED:
        return "rust" if source.suffix == ".rs" else "compiled"
    if any("self after" in c or "this after" in c for c in calls):
        return "steps"
    values = [v for c in calls for v in [*c.get("in", {}).values(), c.get("out")]]
    if not calls or any(type(v) is str and len(v) > 12 or type(v) is dict for v in values):
        return "table"
    return "text" if any(type(v) in (str, list) for v in values) else "values"


def example(shape, piece, suffix, name):
    """The nearest example. Its adapter is written for this very function."""
    chosen, file = dict(EXAMPLES[shape]), piece["file"]
    adapters = chosen.pop("adapters", {})
    thing = re.split(r"\W", piece["function"].strip("<>"))[0]
    text = adapters.get(suffix) or adapters.get(".js")
    if text:
        chosen["adapter"] = text.replace("{ THING as product }", "product") if thing in ("exports", "default") else text
    meant = dict(MODULE=re.sub(r"(/__init__)?\.py$", "", file).replace("/", "."), FILE=file, THING=thing, NAME=name)
    told = {k: re.sub("|".join(meant), lambda m: meant[m[0]], v) for k, v in chosen.items()}
    return dict(told, how=told["how"].replace("_adapter.py", f"_adapter{suffix}"))


def target(piece, source, name):
    label, suffix = piece["function"], source.suffix
    plain = re.fullmatch(r"\w+", label) and label not in ("exports", "default")
    if suffix == ".rs":
        return f"--hook {RULES}/{name}.rs:{name}"
    if suffix not in CALLED:
        return f"--hook {piece['file']}:{label}"
    return f"--call {piece['file']}:{label}" if plain else f"--call {RULES}/{name}_adapter{suffix}:{name}"
