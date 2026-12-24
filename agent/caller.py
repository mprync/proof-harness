"""Invoke the selected application export in a child process."""
import struct
import sys

_HEADER = struct.Struct("<4sIIIQ")


def _read(stream, size, *, boundary=False):
    data = bytearray()
    while len(data) < size:
        block = stream.read(min(size - len(data), 65536))
        if block == b"":
            if boundary and not data:
                return None
            raise EOFError("truncated Proof Harness frame")
        data.extend(block)
    return data


def _write(stream, data):
    pending = memoryview(data)
    while pending:
        n = stream.write(pending)
        if n is None or not 0 < n <= len(pending):
            raise OSError("incomplete Proof Harness response")
        pending = pending[n:]
    stream.flush()


def serve(observe, source, sink, single=None, over=iter):
    request = inputs = None
    while (header := _read(source, _HEADER.size, boundary=True)) is not None:
        magic, count, ni, no, seq = _HEADER.unpack(header)
        if inputs is None:
            inputs, outputs = ni, no
            if outputs == 1 and single:
                observe = single
        if (magic != b"RFI1" or count > 65536 or (ni, no) != (inputs, outputs)
                or not 1 <= ni <= 256 or not 1 <= no <= 256):
            raise ValueError("invalid Proof Harness header or unexpected dimensions")
        if request is None:
            request = struct.Struct(f"<Q{inputs}q")
            response = struct.Struct(f"<Q{outputs}q")
        rows = _read(source, count * request.size)
        reply = bytearray(_HEADER.pack(b"RFO1", count, ni, no, seq))
        for row in over(request.iter_unpack(rows)):
            key = row[0]
            values = observe(*row[1:])
            if not isinstance(values, (tuple, list)) or len(values) != outputs:
                raise ValueError(f"row {key} requires {outputs} observations")
            # Struct checks range in native code. Reject bool and integer-like objects first.
            for value in values:
                if type(value) is not int:
                    raise ValueError(f"row {key} requires signed 64-bit integers")
            try:
                reply.extend(response.pack(key, *values))
            except struct.error as exc:
                raise ValueError(f"row {key} requires signed 64-bit integers") from exc
        _write(sink, reply)
        del rows, reply  # Release large batches before waiting for the next header.


class _Marker(dict):
    """A form this caller wrote. An application's own object never has this type."""


def _described(value, reason):
    import re
    return _Marker({"$unsupported": f"{type(value).__name__}: {re.sub('0x[0-9a-fA-F]+', '0x', str(reason))[:200]}"})


def _is_record(value):
    """An instance of an application's own class, whose attributes are its fields."""
    from enum import Enum
    from types import SimpleNamespace

    kind = type(value)
    return isinstance(value, SimpleNamespace) or not (
        kind.__module__.partition(".")[0] in sys.stdlib_module_names
        or isinstance(value, (Enum, BaseException)) or callable(value))


def _plain(value):
    """Describe values JSON has no notation for, without rounding or guessing."""
    from dataclasses import fields, is_dataclass
    from decimal import Decimal
    from enum import Enum

    if isinstance(value, Decimal):
        return _Marker({"$decimal": format(value, "f") if value.is_finite() and abs(value.adjusted()) < 400
                        else str(value)})
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=_text)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name) for f in fields(value)}
    if callable(form := getattr(value, "isoformat", None)) and not isinstance(value, type):
        return form()
    if _is_record(value) and (public := {k: v for k, v in getattr(value, "__dict__", {}).items() if k[0] != "_"}):
        return public
    return _described(value, repr(value))


def _genuine(value):
    """Refuse an application's object that would read as a form only a caller may write."""
    if isinstance(value, _Marker) or value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, dict):
        (key, item), = value.items() if len(value) == 1 else [(None, None)]
        if key in ("$decimal", "$text", "$unsupported") and isinstance(item, str):
            return _described(value, f"the key {key}")
        return {k: _genuine(v) for k, v in value.items()}
    return [_genuine(v) for v in value] if isinstance(value, (list, tuple)) else _genuine(_plain(value))


def _text(value):
    # A value that cannot be written is the caller's problem. It must never look like the application's error.
    import json
    import re

    try:
        text = json.dumps(value, default=_plain, allow_nan=False)
        if "\\ud" in text:
            json.dumps(value, default=_plain, ensure_ascii=False).encode()  # Raises for half a character.
        if re.search(r'\{"\$(decimal|text|unsupported)": "', text):
            text = json.dumps(_genuine(value), allow_nan=False)
    except Exception as exc:
        return json.dumps(_described(value, exc))
    return re.sub(_EXPONENT, _digits, text) if re.search(r"\de[+-]\d", text) else text


_EXPONENT = r'"(?:[^"\\]|\\.)*"|-?[\d.]+e[+-]\d+'


def _digits(found):
    """Write a float without an exponent. A whole one shows every digit it holds."""
    from decimal import Decimal

    text = found[0]
    return text if text[0] == '"' else format(Decimal(float(text) if "e+" in text else text), "f")


def _raised(exc):
    import json
    return json.dumps({"$raised": type(exc).__name__, "message": str(exc)})


def _adapter(kind):
    """Convert JSON to one annotated type. None passes the value unchanged, a decimal as Decimal."""
    import datetime
    import typing
    from dataclasses import MISSING, fields, is_dataclass
    from decimal import Decimal
    from enum import Enum
    from types import NoneType, UnionType
    from uuid import UUID

    origin, items = typing.get_origin(kind), typing.get_args(kind)
    if origin in (typing.Union, UnionType):
        rest = [item for item in items if item is not NoneType]
        return _adapter(rest[0]) if len(rest) == 1 else None
    box = origin or kind
    if box in (tuple, set, frozenset, list):
        fixed = [_adapter(item) for item in items] if box is tuple and items and items[-1] is not Ellipsis else None
        inner = _adapter(items[0]) if items else None
        if box is list and inner is None:
            return None

        def collect(value):
            if type(value) is not list:
                return value
            if fixed is not None:
                if len(fixed) != len(value):
                    raise ValueError(f"expected {len(fixed)} items")
                return tuple(_convert(f, v) for f, v in zip(fixed, value))
            return box(_convert(inner, v) for v in value)
        return collect
    if box is dict and len(items) == 2 and (inner := _adapter(items[1])):
        return lambda value: {k: _convert(inner, v) for k, v in value.items()} if type(value) is dict else value
    if not isinstance(kind, type):
        return None
    if kind is float:
        def real(value):
            if type(value) not in (int, Decimal):
                return value
            result = float(value)
            if result != value and value % 1 == 0:
                raise ValueError("a float cannot hold this number")
            return result
        return real
    if issubclass(kind, Enum):
        return kind
    if kind in (datetime.date, datetime.datetime, datetime.time):
        return lambda value: kind.fromisoformat(value) if type(value) is str else value
    if kind is UUID:
        return lambda value: UUID(value) if type(value) is str else value
    if is_dataclass(kind):
        hints = _hints(kind)
        known = {f.name: f.default is MISSING and f.default_factory is MISSING for f in fields(kind) if f.init}
        inner = {}

        def build(value):
            if type(value) is not dict:
                return value
            if value.keys() - known.keys() or any(needed and name not in value for name, needed in known.items()):
                raise ValueError(f"expected the fields {', '.join(known)}")
            for name in value.keys() - inner.keys():
                inner[name] = _adapter(hints.get(name))  # Later, so a type may refer to itself.
            return kind(**{name: _convert(inner[name], item) for name, item in value.items()})
        return build
    return None


def _convert(adapter, value):
    return value if adapter is None or value is None else adapter(value)


def _hints(target):
    import typing
    try:
        return typing.get_type_hints(target)
    except Exception:
        return {}  # An annotation may need an import that only a type checker makes.


def _arguments(target, name, width):
    """Check the number of values once, then return a converter from JSON to the annotated types."""
    import inspect

    try:
        signature = inspect.signature(target)
    except (TypeError, ValueError):
        return list
    try:
        signature.bind(*range(width))
    except TypeError as exc:
        sys.exit(f"{name} cannot take the rule's {width} values: {exc}")
    hints = _hints(target.__init__ if isinstance(target, type) else target)
    params = []
    for param in signature.parameters.values():
        if param.kind is param.VAR_POSITIONAL:
            params.extend([param.name] * (width - len(params)))
        elif param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD) and len(params) < width:
            params.append(param.name)
    adapters = [_adapter(hints.get(param)) for param in params]
    if not any(adapters):
        return list

    def convert(row):
        values = []
        for param, adapter, value in zip(params, adapters, row):
            try:
                values.append(_convert(adapter, value))
            except Exception as exc:
                sys.exit(f"{name} cannot take {_text(value)} as {param}: {type(exc).__name__}: {exc}")
        return values
    return convert


def _direct(bind, name, mode, finish):
    convert = None

    def reply(row):
        nonlocal convert
        target = bind()
        if mode == "row":
            row = [row]
        if convert is None:
            convert = _arguments(target, name, len(row))
        values = convert(row)
        try:
            value = finish(target(*values))
        except (Exception, SystemExit) as exc:
            return _raised(exc)
        return f'{{"$return":{_text(value)}}}'
    return reply


def _planned(observe):
    def reply(row):
        try:
            values = observe(*row)
        except (Exception, SystemExit) as exc:
            last = exc.__traceback__
            while last.tb_next:
                last = last.tb_next
            if last.tb_frame.f_code.co_filename == "<object plan>" and isinstance(exc, (AttributeError, TypeError)):
                exc = Unobservable(exc)  # The plan is wrong. The application raised nothing.
            return _raised(exc)
        return f"[{','.join(map(_text, values))}]"
    return reply


_MISSING = object()


def _pick(source, names, finish):
    """Read observations by name from a mapping, a record or the object under test."""
    from collections.abc import Mapping

    found = {}
    for name in names:
        try:
            if isinstance(source, Mapping):
                if name in source:
                    found[name] = _text(source[name])
            elif (value := getattr(source, name, _MISSING)) is not _MISSING:
                found[name] = _text(finish(value()) if callable(value) else value)
        except Exception as exc:
            found[name] = _text(_described(exc, exc))  # The action itself raised nothing.
    return found


def _observed(owner, value, names, finish):
    from collections.abc import Mapping

    if isinstance(value, Mapping) or _is_record(value) or hasattr(value, "_fields"):
        found = _pick(value, names, finish)
        if not found and len(names) == 1:
            found = None
    elif value is None or len(names) > 1:
        found = _pick(owner, names, finish)
        if not found and (len(names) == 1 or isinstance(value, (list, tuple))):
            found = None
    else:
        found = None
    if found is None:
        return f'{{"$return":{_text(value)}}}'
    return "{" + ",".join(f'"{name}":{text}' for name, text in found.items()) + "}"


def _sequence(factory, name, actions, finish):
    """Each row makes one new object, then calls the methods its last value names."""
    convert = None
    known = {}

    def reply(row):
        nonlocal convert
        *start, calls = row
        if convert is None:
            convert = _arguments(factory, name, len(start))
        owner = finish(factory(*convert(start)))
        if not known:
            for action, (params, _) in actions.items():
                method = getattr(owner, action, None)
                if not callable(method):
                    sys.exit(f"{name} has no method {action}")
                known[action] = _arguments(method, f"{name}.{action}", len(params))
        entries = []
        for action, *values in calls:
            method, values = getattr(owner, action), known[action](values)
            try:
                value = finish(method(*values))
            except (Exception, SystemExit) as exc:
                entries.append(_raised(exc))
            else:
                entries.append(_observed(owner, value, actions[action][1], finish))
        return f"[{','.join(entries)}]"
    return reply


def _together(factory, name, plan, finish, schedules, notes, streams, snapshot):
    """Each row makes a new object for every schedule, then two callers use it at once."""
    from copy import deepcopy
    from functools import partial
    from inspect import iscoroutinefunction

    actions, switches, own = plan["do"], plan["switches"], schedules.kept.OWN
    own.update(plan["own"])
    known = {}
    clean, seen = None, set()
    nothing = object()  # Another caller may change the object before it is read, so only a returned value counts.

    async def invoke(owner, action, given, caller):
        names = actions[action][1]
        try:
            value = getattr(owner, action)(*given)
            if hasattr(value, "__await__"):
                if not schedules.EXPLORER.awaits:
                    schedules.EXPLORER.fault(f"{name}.{action} returns something to await, so declare it with async def")
                value = await value
            elif hasattr(value, "gi_frame"):
                value = list(value)
        except (Exception, SystemExit) as exc:
            caller.quiet = True
            return _raised(exc)
        caller.quiet = True
        if value is None and any(hasattr(owner, field) for field in names):
            schedules.EXPLORER.fault(f"{name}.{action} returns nothing, and another caller may change {names[0]} before it is "
                           f"read. Return it, or name an observation that {name} does not have and expect null")
        return _observed(nothing, value, names, finish)

    async def read(owner, action):
        try:
            value = getattr(owner, action)()
            value = await value if hasattr(value, "__await__") else finish(value)
        except (Exception, SystemExit) as exc:
            return _raised(exc)
        return _observed(owner, value, actions[action][1], finish)

    def converted(target, called, given):
        if called not in known:
            known[called] = _arguments(target, called, len(given))
        return known[called](deepcopy(given))

    def create(start):
        return finish(factory(*converted(factory, name, start)))

    def begin(row):
        *start, first, second = row
        owner = create(start)

        async def after():
            return [await read(owner, action) for action in plan["after"]]
        return [[partial(invoke, owner, action, converted(getattr(owner, action), f"{name}.{action}", given))
                 for action, *given in calls] for calls in (first, second)], after

    def prepare(owner):
        """Whether the actions are tasks on an event loop."""
        for action, (params, _) in actions.items():
            method = getattr(owner, action, None)
            if not callable(method):
                sys.exit(f"{name} has no method {action}")
            converted(method, f"{name}.{action}", [None] * len(params))
            schedules.EXPLORER.proves(f"{name}.{action}", method)
        return any(iscoroutinefunction(getattr(owner, action)) for action in actions)

    def learn():
        """Read the signatures, and use what describes an answer, once for every copy of the process."""
        from types import FunctionType, MethodType
        _observed(nothing, deepcopy({"a": [1.5, "a", None]}), ["a"], finish)
        _raised(ValueError(""))
        for action, (params, _) in actions.items():
            method = getattr(factory, action, None)
            if type(method) is FunctionType:
                converted(MethodType(method, nothing), f"{name}.{action}", [None] * len(params))

    schedules.EXPLORER.begin = begin

    def reply(row):
        nonlocal clean
        explorer = schedules.EXPLORER
        try:
            if clean is None:
                clean = schedules.FORKS and schedules.Clean(explorer, learn, switches, streams)
                if not clean:
                    explorer.notes["this system cannot copy a process, so what starts once was met by one schedule only"] = True
                for action in actions:
                    if callable(method := getattr(factory, action, None)):
                        explorer.proves(f"{name}.{action}", method)
                first, before = schedules.State(snapshot()), len(own)
                if prepare(explorer.new(partial(create, row[:-2]))):
                    explorer = schedules.on_an_event_loop()
                if len(own) > before:
                    first = schedules.State(snapshot())  # Only the object showed whose methods are under proof.
                explorer.look(first.data)
                explorer.states.append(first)
            found = explorer.explore(row, switches)
            if clean and repr(row) not in seen:
                seen.add(repr(row))
                found = schedules.combined(clean.explore(explorer, row), found, "after earlier calls")
        except schedules.Unsupported as exc:
            sys.exit(f"{name}: {exc}")
        for text in explorer.notes:
            notes(text)
        whole = '"sampled":true' if any(explorer.notes.values()) else f'"switches":{switches}'
        return f'{{"$threads":{{{whole},"schedules":[{",".join(map(_schedule, found.values()))}]}}}}'
    return reply


def _notes(path):
    """Tell the project what a result does not cover, each thing once."""
    told = set()

    def note(text):
        if path and text not in told:
            told.add(text)
            with open(path, "a", encoding="utf-8") as out:
                print(text, file=out)
    return note


def _schedule(found):
    import json

    if "deadlock" in found:
        return json.dumps(found)
    a, b = (",".join(replies) for replies in found["replies"])
    return (f'{{"order":{json.dumps(found["order"])},"times":{found["times"]},"history":"{found["history"]}",'
            f'"replies":[[{a}],[{b}]],"after":[{",".join(found["after"])}]}}')


def serve_values(reply, source, sink, over):
    """Each line is a batch of rows. An application error is an observation, not a crash."""
    import json
    from decimal import Decimal

    for line in source:
        rows = over(json.loads(line, parse_float=Decimal))
        _write(sink, f"[{','.join(map(reply, rows))}]\n".encode())


class Unobservable(ValueError):
    """The selected value is not one the observation plan can read."""


def _object(factory, code):
    # Only the trusted launcher generates this observer, from a validated call plan.
    def total(values):
        if not isinstance(values, (dict, list, tuple)):
            raise Unobservable("expected a mapping or sequence")
        result = 0
        for value in values.values() if isinstance(values, dict) else values:
            if type(value) is not int or not -(2**63) <= value < 2**63:
                raise Unobservable("expected signed 64-bit collection entries")
            result += value
        return result

    def invalid_choice():
        raise Unobservable("method selector out of range")

    def choice(obj, index, names, *values):
        if not 0 <= index < len(names):
            invalid_choice()
        name = names[index]
        return 0 if name is None else getattr(obj, name)(*values)

    namespace = dict(__builtins__={}, factory=factory, total=total, choice=choice,
                     invalid_choice=invalid_choice, getattr=getattr)
    exec(compile(code, "<object plan>", "exec"), namespace)
    return namespace["observe"]


def _explorer():
    """Load the explorer before the application, which may keep a copy of what it replaces."""
    import importlib.util
    import os

    setting = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("_proof_harness_schedules",
                                                  os.path.join(os.path.dirname(__file__), "schedules.py"))
    schedules = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(schedules)
    sys.dont_write_bytecode = setting
    schedules.install()
    return schedules


def run(watcher, module, name, mode, init=None):
    import importlib.util
    import os

    # The child owns the protocol streams. Keep the app and its own children off them.
    source, sink = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    run.streams = source, sink  # The engine stops this process once they close, even before it has said why.
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    folder = os.environ.pop("PROOF_HARNESS_INSTALLED", None)
    if folder:
        # A stored pass does not check Python's own library. Load nothing that the application could replace.
        with open(os.path.join(folder, str(os.getpid())), "w", encoding="utf-8") as out:
            out.write(os.path.dirname(os.__file__))
    schedules = None
    notes = _notes(os.environ.pop("PROOF_HARNESS_NOTES", None))
    # An action may have this name as well.
    if mode.startswith("{") and any(part.lstrip()[:1].isdigit() for part in mode.split('"switches":')[1:]):
        schedules = _explorer()
    sys.path.insert(0, os.path.dirname(os.path.abspath(module)))
    spec = importlib.util.spec_from_file_location("_proof_harness_app", module)
    if spec is None or spec.loader is None:
        sys.exit("expected a Python source module")
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)
    target = vars(app).get(init or name)
    if not callable(target):
        sys.exit("expected a callable export")

    runner = owner = factory = single = None

    def finish(value):
        nonlocal runner
        if hasattr(value, "__await__"):
            if runner is None:
                import asyncio
                runner = asyncio.Runner()
            return runner.run(value)
        if hasattr(value, "gi_frame"):
            return list(value)
        return value

    def bind():
        return target if factory is None else getattr(factory(), name)

    try:
        if init and isinstance(target, type):
            import inspect
            method = inspect.getattr_static(target, name, None)
            if not callable(getattr(target, name, None)):
                sys.exit(f"{init} has no method {name}")
            if isinstance(method, (staticmethod, classmethod)):
                target = getattr(target, name)
            else:
                factory = target
        elif init:
            services = []
            owner = finish(target(services.append))
            if len(services) != 1:
                sys.exit("initializer must register exactly one service")
            target = getattr(services[0], name, None)
            if not callable(target):
                sys.exit("expected a registered service method")

        if mode.startswith("def observe(*row):"):
            invoke = _object(target, mode)
            reply = _planned(invoke)
        elif mode.startswith("{"):
            import json
            invoke = None
            plan = json.loads(mode)
            reply = _together(target, name, plan, finish, schedules, notes, run.streams, watcher.Snapshot) if schedules else _sequence(
                target, name, plan["do"], finish)
        elif mode in ("args", "row"):
            call = target if factory is None else lambda *args: bind()(*args)

            def invoke(*args):
                result = call(*args) if mode == "args" else call(list(args))
                if type(result) not in (int, tuple, list):
                    result = finish(result)
                return (result,) if type(result) is int else result

            def single(*args):
                # A list of one item is not the item itself.
                result = call(*args) if mode == "args" else call(list(args))
                return (result if type(result) is int else finish(result),)
            reply = _direct(bind, name, mode, finish)
        else:
            sys.exit("unexpected call mode")
        if hasattr(watcher, "explore"):
            watcher.explore(reply, source, sink)
            return
        watch = watcher.Watch([("the service", target)] if init and factory is None else (), runner and runner.get_loop())
        # A binary request starts with its magic. A batch of JSON rows starts with a bracket.
        if source.peek(1)[:1] == b"[":
            serve_values(reply, source, sink, watch.over)
        elif invoke is None:
            sys.exit("a sequence rule needs the JSON protocol")
        else:
            serve(invoke, source, sink, single, watch.over)
        _write(sink, watch.close())
    finally:
        try:
            if callable(close := getattr(owner, "close", None)):
                finish(close())
        finally:
            if runner is not None:
                runner.close()

