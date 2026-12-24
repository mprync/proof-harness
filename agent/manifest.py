"""Only a trusted startup manifest supplies commands and filesystem paths."""
from collections import namedtuple
import json
import os
from pathlib import Path
import re

MAX_ROWS = 100_000_000


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_value(raw, number=None):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"duplicate key {key!r}")
            result[key] = value
        return result

    def invalid(value):
        raise ValueError(f"invalid number {value}")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid,
                      parse_float=number)


def parse(raw):
    obj = parse_value(raw)
    require(isinstance(obj, dict), "expected a JSON object")
    return obj


def string(value):
    return isinstance(value, str) and value.strip() and "\0" not in value


def parent_target(root, prefix):
    folder = root / prefix
    if not os.path.isdir(folder):
        return None
    return os.path.relpath(os.path.realpath(folder, strict=True), os.path.realpath(root, strict=True))


def path(value, root=None, parents=None, *, dependency=False):
    require(string(value) and not os.path.isabs(value), "expected a relative path")
    normal = os.path.normpath(value)
    # A link followed by '..' walks up from its target. Resolve only that
    # prefix, keeping the file itself visible to normal link and edit checks.
    if root is not None and normal != value and ".." in value:
        parts = Path(value).parts
        if ".." in parts[1:]:
            cut = len(parts) - parts[::-1].index("..")
            prefix = Path(*parts[:cut])
            target = parent_target(root, prefix)
            if parents is not None:
                parents.setdefault((root, prefix), target)
            if target is None:
                # Preserve the failing path for the selected build's snapshot.
                # Other builds can still run without this input.
                require(dependency, f"missing directory: {root / prefix}")
                return value
            normal = os.path.normpath(os.path.join(target, *parts[cut:]))
    return value if normal == value else normal


def paths(values, root=None, parents=None, *, dependency=False):
    require(isinstance(values, list), "expected a path list")
    names = [path(v, root, parents, dependency=dependency) for v in values]
    require(len(set(names)) == len(names), "duplicate path")
    return names


def identifier(value):
    return string(value) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value)


def domain_size(bounds):
    count = 1
    for lo, hi in bounds:
        require(-(2**63) <= lo <= hi < 2**63, "invalid input range")
        count *= hi - lo + 1
        if count > MAX_ROWS:
            return None
    return count


QUOTED = r'"(?:[^"\\]|\\.)*"'
_BODY = re.compile(rf'(?:[^"#]|{QUOTED})*')
_TYPED = re.compile(r'["{\[]|\d\.\d|\b(?:null|bool|true|false|fails|round)\b|\b(?:text|list)\s*\('
                    r'|\bany\s+(?:int|decimal|text)\b|(?m:^)\s*(?:(?:steps|see|check)\b|in\s+\w+\s+-?\d+(?=\s|$))')


def statements(source):
    for line in source.split("\n"):
        # A quoted '#' belongs to its value.
        yield (_BODY.match(line)[0] if '"' in line else line.partition("#")[0]).strip()


def typed(source):
    """True if a rule may name anything except integers. JSON carries either kind safely."""
    return _TYPED.search(source) is not None and any(map(_TYPED.search, statements(source)))


def json_value(text):
    try:
        value, end = json.JSONDecoder().raw_decode(text)
    except ValueError as exc:
        raise ValueError(f"expected a range, bool, list(...), text(...) or JSON values: {exc}") from exc
    return value, text[end:].lstrip()


def lengths(low, high, choices):
    """How many sequences have a length in the range. More than MAX_ROWS is only a refusal."""
    total = 0
    for length in range(low, high + 1):
        total += choices ** length
        if total > MAX_ROWS:
            return MAX_ROWS + 1
    return total


_RANGE = re.compile(r"(-?\d+)(?:\.(\d+))?\.\.(-?\d+)(?:\.(\d+))?(?=[\s)]|$)\s*")
_LENGTHS = re.compile(r"(list|text)\(\s*(\d{1,4})\s*\.\.\s*(\d{1,4})\s*,\s*")
_VALUE = re.compile(r'["{\[]|-?\d|(?:null|true|false)\b')


def domain(text):
    """Count one declared domain and return the unread text."""
    if span := _RANGE.match(text):
        lo, low, hi, high = span.groups(default="")
        require(len(low) == len(high), "bounds need the same decimal places")
        lo, hi = int(lo + low), int(hi + high)
        require(-(2**63) <= lo <= hi < 2**63, "invalid input range")
        return hi - lo + 1, text[span.end():]
    if generated := _LENGTHS.match(text):
        kind, low, high = generated[1], int(generated[2]), int(generated[3])
        choices, text = (domain if kind == "list" else json_value)(text[generated.end():])
        if kind == "text":
            require(isinstance(choices, str), "expected the characters in quotes")
            choices = len(choices)
        require(low <= high and choices and text.startswith(")"), f"invalid {kind} domain")
        return lengths(low, high, choices), text[1:].lstrip()
    if re.match(r"bool(?=[\s)]|$)", text):
        return 2, text[4:].lstrip()
    count = 0
    while not count or _VALUE.match(text):
        _, text = json_value(text)
        count += 1
    require(not text.startswith("."), "invalid input range")
    return count, text


class Steps(namedtuple("Steps", "low high choices compared outputs calls switches after", defaults=(None, ()))):
    """Every sequence of calls. `compared` totals the observations over all choices of one step.
    `calls` holds the parameters of each action and what its application returns.
    With `switches`, two callers each run a sequence at once, and the `after` actions show what they left."""
    def rows(self):
        """How many sequences one caller can run."""
        return lengths(self.low, self.high, self.choices)

    def sizes(self):
        return [self.rows()] * (1 if self.switches is None else 2)

    def checks(self, rows):
        """All observations of an exhaustive run. An empty sequence compares its empty reply."""
        each = sum(n * self.choices ** (n - 1) * self.compared for n in range(max(1, self.low), self.high + 1))
        return rows // self.rows() * (each + (self.low == 0))


_STEPS = re.compile(r"(?m)^\s*steps\b")


def sequence(source):
    """Read the actions of a sequence rule, or None for any other rule."""
    if not _STEPS.search(source):
        return None
    span, switches, actions, outputs, calls, changes = None, None, [], [], {}, set()
    for line in statements(source):
        word, rest = (*line.split(None, 1), "", "")[:2]
        if word == "steps":
            span = re.fullmatch(r"(\d{1,4})\s*\.\.\s*(\d{1,4})", rest)
        elif word == "threads":
            callers = re.fullmatch(r"2(?:\s+switches\s+([0-4]))?", rest)
            require(callers, "expected threads 2, or threads 2 switches N with N up to 4")
            switches = int(callers[1] or 2)
        elif word == "set" and actions:
            changes.add(actions[-1][0])
        elif word == "do":
            name, *rest = rest.split(None, 1)
            size, text = 1, rest[0] if rest else ""
            calls[name] = [], []
            while text:
                param = text.split(None, 1)
                require(len(param) == 2, "expected do NAME [PARAMETER DOMAIN ...]")
                calls[name][0].append(param[0])
                count, text = domain(param[1])
                size = min(size * count, MAX_ROWS + 1)
            actions.append((name, size, []))
        elif word in ("out", "see", "check", "fails") and actions:
            name, _, names = actions[-1]
            label = "error" if word == "fails" else re.match(r"\w*", rest)[0]
            if label not in names:
                names.append(label)
                outputs.append(f"{name}.{label}")
                if word in ("out", "see"):
                    calls[name][1].append(label)
    require(span and actions, "expected steps MIN..MAX and actions")
    low, high = map(int, span.groups())
    require(low <= high <= 1000 and high, "expected steps MIN..MAX and actions")
    return Steps(low, high, sum(size for _, size, _ in actions),
                 sum(size * len(names) for _, size, names in actions), outputs, calls, switches,
                 [name for name, (params, _) in calls.items() if not params and name not in changes])


def unbounded(source):
    """Whether an input takes every number or text, so that no proof can cover the rule."""
    return any(re.match(r"in\s+\S+\s+any\b", line) for line in statements(source))


def proof_size(source):
    # Count from declarations independently. The compiler must agree before execution.
    sizes = []
    for line in statements(source):
        words = line.split(None, 2)
        if words and words[0] == "in":
            require(len(words) == 3, "expected input bounds")
            require(words[2].split(None, 1)[0] != "any",
                    f"input {words[1]} is {words[2]}, which can only be sampled, so use check instead of prove")
            sizes.append(domain(words[2])[0])
    steps = sequence(source)
    if steps:
        sizes += steps.sizes()
    require(1 <= len(sizes) <= 256, "invalid input count")
    count = 1
    for size in sizes:
        count *= size
        if count > MAX_ROWS:
            return None
    return count


# Each language has its name, its runtimes, the options that cannot change what runs, its caller and the files that the
# caller loads: always, to run two callers at once, to say what the application kept, and to say which branches ran. None
# there means that it cannot. `most` is the largest number that the language holds exactly, unless it holds 64 bits.
# `usual` is the runtime of `--call`. A language that a plugin added also has that plugin.
NAME = r"[^\W\d]\w*"
Language = namedtuple("Language", "name runtime flags driver names loads threads keeps branches most usual plugin",
                      defaults=(NAME, (), None, None, None, None, "", None))
PYTHON = Language("Python", r"python[0-9.tw]*(?:\.exe)?", ("-B", "-E", "-I", "-u", "-s", "-S"), "call.py",
                  loads=("caller.py",), threads=("schedules.py", "awaits.py"), keeps=("kept.py",),
                  branches=("branches.py",), usual="python3")
NODE = Language("Node", r"node(?:js|\.exe)?", ("--experimental-transform-types", "--experimental-strip-types"), "call.cjs",
                threads=("schedules.cjs",), keeps=("kept.cjs",), branches=("branches.cjs",), most=2**53 - 1, usual="node")
RUBY = Language("Ruby", r"ruby[0-9.]*(?:\.exe)?", ("--yjit",), "call.rb", r"[^\W\d]\w*(?:::[^\W\d]\w*)*[?!]?",
                threads=("schedules.rb",), keeps=("kept.rb",), branches=("branches.rb",), usual="ruby")
LANGUAGES = {".py": PYTHON, ".rb": RUBY, **dict.fromkeys((".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"), NODE)}


def language(module):
    found = LANGUAGES.get(os.path.splitext(module)[1])
    require(found, f"no direct caller for {module}")
    return found


def json_only(module):
    spoken = language(module)
    return spoken is RUBY or spoken.plugin is not None


def able(module, ability, what):
    """A plugin says what its caller can do. The callers that Proof Harness brings can do all of it."""
    spoken = language(module)
    require(not spoken.plugin or spoken.plugin.can("language", ability), f"the plugin for {spoken.name} cannot {what}")


def call_plan(flow, source):
    """What the caller must know about this rule. The command line carries it, so a change restarts the worker."""
    call, steps = flow.get("call"), sequence(source)
    if call is None:
        return json.dumps(steps.after) if "scenario" in flow and steps and steps.switches is not None else None
    ruby = flow["worker"][-1].endswith(".rb")
    if steps is None and not ruby:
        return None
    threads = steps is not None and steps.switches is not None
    require(steps is None or call.keys() - {"own"} == {"name"}, "a sequence rule calls the class itself, as MODULE:CLASS")
    require("own" not in call or threads and language(flow["worker"][-1]) in (PYTHON, RUBY, NODE),
            "own names packages for a threads rule in Python, Ruby or Node")
    if steps:
        able(flow["worker"][-1], "sequence", "run a sequence of calls")
    plan = {"do": steps.calls} if steps else {}
    if threads:
        spoken = language(flow["worker"][-1])
        require(spoken.threads is not None, f"{spoken.name} cannot run two callers at once on one object. Prove the "
                                            "application's HTTP service with a scenario instead")
        plan.update(switches=steps.switches, after=steps.after, own=call.get("own", []))
    if ruby:
        # Ruby methods often take keyword arguments, so name the inputs.
        plan["in"] = re.findall(r"(?m)^[^\S\n]*in[^\S\n]+([A-Za-z_]\w*)", source)
        plan["row"] = call.get("input") == "row"
    text = json.dumps(plan, separators=(",", ":"))
    require(len(text) <= 32768, "the rule has too many actions")
    return text


def validate_call(call, module):
    kind = language(module)

    def name(value):
        return string(value) and re.fullmatch(kind.names, value)

    require(isinstance(call, dict) and name(call.get("name")), "invalid call selector")
    if "new" not in call:
        require(call.keys() - {"input", "init", "own"} == {"name"} and call.get("input", "args") in ("args", "row"),
                "invalid call selector")
        own = call.get("own", [])
        require(isinstance(own, list) and all(string(name) and re.fullmatch(r"(@[\w.-]+/)?[\w.-]+", name) for name in own),
                "own is a list of installed packages")
        if call.get("input") == "row":
            able(module, "row", "pass a whole row")
        if "init" in call:
            able(module, "init", "call a method of an object")
            require(name(call["init"]) and not call["name"].startswith("_")
                    and call["name"] != "constructor", "expected an initializer or class and a public method")
        return
    require(not json_only(module), f"use a sequence rule for a {kind.name} object")

    def reference(arg):
        return string(arg) and re.fullmatch(r"\$(0|[1-9][0-9]{0,2})", arg) and int(arg[1:]) < 256

    def arguments(args):
        require(isinstance(args, list) and len(args) <= 256 and
                all(type(v) is int and -(2**63) <= v < 2**63 or
                    string(v) and (not v.startswith("$") or reference(v)) for v in args),
                "invalid constructor or method arguments")

    require(set(call) == {"name", "new", "take"} and isinstance(call["take"], list)
            and 1 <= len(call["take"]) <= 256, "expected a constructor and observations")
    arguments(call["new"])
    for step in call["take"]:
        if isinstance(step, list) and step:
            method, *args = step
            if isinstance(method, dict):
                choices = method.get("methods")
                require(set(method) == {"by", "methods"} and reference(method["by"])
                        and isinstance(choices, list) and 1 <= len(choices) <= 256 and any(choices)
                        and all(v is None or name(v) for v in choices), "invalid method choices")
            else:
                require(name(method), "invalid method name")
            arguments(args)
        elif isinstance(step, dict):
            require(set(step) == {"sum"} and name(step["sum"]), "invalid collection")
        else:
            require(name(step), "invalid observation")
    require(len(json.dumps(call)) <= 32768, "object call exceeds 32 KiB")


def python_observer(plan):
    """Emit a function from a validated object plan. Never insert a user expression."""
    import keyword

    def argument(value):
        if isinstance(value, str) and value.startswith("$"):
            return f"row[{int(value[1:])}]"
        return ascii(value)

    def member(name):
        if name.isascii() and name.isidentifier() and not keyword.iskeyword(name):
            return "obj." + name
        return f"getattr(obj,{ascii(name)})"

    def read(step):
        if isinstance(step, str):
            return member(step)
        if isinstance(step, dict):
            return f"total({member(step['sum'])})"
        method, *args = step
        params = ",".join(map(argument, args))
        if isinstance(method, str):
            return f"{member(method)}({params})"
        key = argument(method["by"])
        names = tuple(method["methods"])
        # Small action sets are common. Inline constant-argument calls so the
        # normal path does not need to resolve a method name for every step.
        if len(names) <= 4 and not any(isinstance(v, str) and v.startswith("$") for v in args):
            choices = ["0" if name is None else f"{member(name)}({params})" for name in names]
            parts = [f"{v} if {key}=={i} else " for i, v in enumerate(choices)]
            return "(" + "".join(parts) + "invalid_choice())"
        return f"choice(obj,{key},{ascii(names)},{params})"

    initial = ",".join(map(argument, plan["new"]))
    body = ",".join(map(read, plan["take"]))
    return f"def observe(*row):\n obj=factory({initial})\n return ({body},)"


def call_mode(call, module):
    if "new" not in call:
        return call.get("input", "args")
    if module.endswith(".py"):
        return python_observer(call)
    return json.dumps(call, separators=(",", ":"))


def single(contract, option, *args):
    """Use the normal manifest checks for an ephemeral, uncached single rule."""
    def relative(name, base):
        file = Path(name)
        file.stat()
        return os.path.relpath(file.parent.resolve(strict=True) / file.name, base)

    from . import plugins
    base = contract.absolute().parent.resolve(strict=True)
    plugins.install(plugins.home(base))
    flow = dict(id="rule", contract=contract.name, cwd=os.path.relpath(".", base),
                count=1, seed=0, watch=[], dependencies=[])
    if option == "--call":
        own = args[2:] if args[1:2] == ("--own",) else ()
        require(len(args) == (len(own) + 2 if own else 1), "expected MODULE:EXPORT or MODULE:INIT:METHOD, and --own PACKAGE")
        drive, target = os.path.splitdrive(args[0])
        fields = re.split(r"(?<!:):(?!:)", target)  # Ruby names can contain '::'.
        require(len(fields) in (2, 3) and all(map(string, fields)), "expected MODULE:EXPORT or MODULE:INIT:METHOD")
        module = relative(drive + fields[0], ".")
        flow["worker"] = [language(module).usual, module]
        flow["call"] = {"name": fields[-1]}
        if len(fields) == 3:
            flow["call"]["init"] = fields[1]
        if own:
            flow["call"]["own"] = list(own)
    elif option == "--hook":
        require(len(args) == 1, "expected PROJECT:METHOD")
        drive, target = os.path.splitdrive(args[0])
        module, separator, selector = target.partition(":")
        require(separator and string(module), "expected PROJECT:METHOD")
        flow["hook"] = ",".join(relative(name, base) for name in (drive + module).split(",")) + ":" + selector
    elif option == "--http":
        require(len(args) >= 2 and string(args[0]), "expected SCENARIO PROGRAM [ARGS...]")
        flow.update(scenario=relative(args[0], base), worker=args[1:])
    else:
        require(option in ("--jsonl", "--json-batch") and args, "expected a JSON command")
        flow.update(worker=args, protocol=option[2:])
    return json.dumps({"version": 1, "global": [], "flows": [flow]}).encode()


def load(raw, root=None, parents=None, hook_dir=None):
    doc = parse(raw)
    shared = doc.pop("shared", {})
    require(set(doc) == {"version", "global", "flows"} and
            type(doc["version"]) is int and doc["version"] == 1, "expected version 1 manifest")
    require(isinstance(doc["flows"], list) and doc["flows"], "expected non-empty flows")
    global_paths = paths(doc["global"], root, parents)
    flows = {}
    groups = {}
    keys = {"id", "contract", "dependencies", "watch", "worker", "count", "seed"}
    optional = {"cwd", "group", "build", "protocol", "scenario", "call", "checkpoint", "trees", "hook", "jobs", "clock", "calls",
                "branches"}
    shareable = (keys | optional) - {"id", "contract"}
    require(isinstance(shared, dict) and shared.keys() <= shareable, "invalid shared fields")
    for item in doc["flows"]:
        require(isinstance(item, dict), "expected a flow object")
        if shared:
            require(shared.keys().isdisjoint(item), "duplicate field in shared and flow")
            item.update(shared)
        hook_sources = []
        if "hook" in item:
            from .hooks import configure
            require(item.keys().isdisjoint({"worker", "build", "call", "scenario", "protocol"}),
                    "a hook supplies its own worker and build")
            hook_sources = configure(item, root, parents, hook_dir)
        require(item.keys() - optional == keys, "invalid flow keys")
        key = item["id"]
        require(identifier(key), "invalid flow id")
        require(key not in flows, f"duplicate id {key}")
        require(type(item.get("checkpoint", False)) is bool, "checkpoint must be a boolean")
        require(type(item.get("jobs", 0)) is int and 0 <= item.get("jobs", 0) <= 128, "jobs must be 0 to 128")
        require(type(item.get("calls", 1)) is int and 1 <= item.get("calls", 1) <= MAX_ROWS,
                "calls must be 1 to 100000000")
        require(item.get("branches", "all") == "all", 'branches must be "all"')
        require(item.get("protocol", "binary") in ("binary", "jsonl", "json-batch"), "invalid worker protocol")
        for field in ("worker", "build"):
            if field in item:
                argv = item[field]
                require(isinstance(argv, list) and argv and all(map(string, argv)), f"invalid {field} argv")
        require(type(item["count"]) is int and 1 <= item["count"] <= MAX_ROWS, "invalid count")
        require(type(item["seed"]) is int and 0 <= item["seed"] < 2**64, "invalid seed")
        item["cwd"] = path(item.get("cwd", "."), root, parents)
        item["contract"] = path(item["contract"], root, parents)
        item["watch"] = paths(item["watch"], root, parents)
        if "trees" in item:
            item["trees"] = paths(item["trees"], root, parents)
        require(len(item.keys() & {"protocol", "scenario", "call"}) <= 1,
                "choose one of protocol, scenario and call")
        if "clock" in item:
            require("scenario" not in item, "set the clock inside the scenario")
            require(item.keys() & {"call", "hook"} or item.get("protocol", "binary") != "binary",
                    "a clock needs a direct call, a hook or a JSON command")
        require("branches" not in item or "call" in item and "clock" not in item,
                "only a direct call without a clock reports branches")
        if "call" in item:
            call = item["call"]
            require(len(item["worker"]) >= 2, "call needs a runtime and module path")
            cwd = root / item["cwd"] if root is not None and item["cwd"] != "." else root
            module = path(item["worker"][-1], cwd, parents)
            if module != item["worker"][-1]:
                item["worker"] = [*item["worker"][:-1], module]
            validate_call(call, module)
            kind = language(module)
            runtime = os.path.basename(item["worker"][0]).lower()
            require(re.fullmatch(kind.runtime, runtime), f"{module} needs another runtime than {runtime}")
            require(all(arg in kind.flags for arg in item["worker"][1:-1]), "unsupported call runtime option")
            require("branches" not in item or kind.branches, f"{kind.name} does not report branches")
            if item["cwd"] != ".":
                module = path(os.path.join(item["cwd"], module), root, parents)
            if module not in item["watch"]:
                item["watch"].append(module)
        if "scenario" in item:
            item["scenario"] = path(item["scenario"], root, parents)
            item["watch"].append(item["scenario"])
        sources = paths(item["dependencies"], root, parents, dependency=True)
        sources.extend(name for name in hook_sources if name not in sources)
        if sources or "build" in item:
            item["sources"] = sources
        dependencies = [item["contract"], *item["watch"], *sources]
        require(len(set(dependencies)) == len(dependencies), "duplicate path")
        item["dependencies"] = dependencies
        if "group" in item:
            group = item["group"]
            require(identifier(group), "invalid group id")
            config = (item["worker"], item["watch"], item["cwd"], item.get("build"),
                      item.get("protocol", "binary"), item.get("scenario"), item.get("call"), item.get("trees"), item.get("jobs"),
                      item.get("clock"), item.get("calls"), item.get("branches"))
            label, canonical = groups.setdefault(group, (group, config))
            require(canonical == config,
                    f"group {group} requires identical worker, watch, cwd and build")
            item["group"], item["watch"] = label, canonical[1]
        flows[key] = item
    return set(global_paths), flows
