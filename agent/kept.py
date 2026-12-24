"""Compare the application's own global data before its first call and after its last one.

Each piece of data has a name, such as `shop.CACHE`, and is written down as a list of plain facts. The walk calls nothing
that the application wrote, and keeps nothing alive that the application would have let go.
"""
import copyreg
from functools import cache
from operator import is_
import os
import sys

LIMIT = 100_000  # Objects. A walk over more would cost more than most proofs.
MOST = 1_000_000  # Values in them.
EARLY = 3  # Rows. A value that goes back and forth is away after an odd number.
SHOWN = 20  # Names in one answer.
FOLDER = os.path.dirname(os.path.realpath(__file__)) + os.sep
LIBRARY = os.path.dirname(os.path.realpath(os.__file__)) + os.sep
PACKAGES = "site-packages", "dist-packages"
OWN = set()  # Installed packages, and files of Python's library, that count as the application's own.

Function, Builtin, Module, Cell = type(lambda: 0), type(len), type(sys), type((lambda x: lambda: x)(0).__closure__[0])
Code, Proxy = type((lambda: 0).__code__), type(type.__dict__)
Bound = type(type("", (), {"f": lambda self: 0})().f)
Member = type(Function.__globals__)
FIXED = {Code, Member, type(int.__add__), type(str.join), type(Function.__code__), type(dict.__dict__["fromkeys"])}
PLAIN = {int, str, bytes, bool, type(None)}
WRITTEN = {float, complex, str, bytes, bytearray, type(...), type(NotImplemented)}
ITEMS = list, tuple
# Python and its library keep these beside the application's names. They change without a call that matters.
SKIPPED = {"__builtins__", "__spec__", "__loader__", "__cached__", "__warningregistry__", "__dict__", "__weakref__",
           "__doc__", "__slotnames__", "_abc_impl", "__conditional_annotations__"}
# A log line fills these.
LOGGER = {"_cache", "manager", "parent", "handlers", "root"}
REDUCERS = "__reduce_ex__", "__reduce__", "__getstate__", "__getnewargs_ex__", "__getnewargs__"
HEAP = 1 << 9


class Same(tuple):
    """An object that was met before: the name of that data, and where in it."""


class Unread(Exception):
    """This object can hold something that Python does not show."""


@cache
def origin(file):
    """The installed package that this file is from, or "" for Python's library and Proof Harness, or None for the application."""
    file = os.path.realpath(file)
    parts = file.split(os.sep)
    if file.startswith(FOLDER):
        return ""
    for at in range(len(parts) - 2, -1, -1):
        if parts[at] in PACKAGES:
            return parts[at + 1].partition(".")[0]
    return "" if file.startswith(LIBRARY) else None


def own(file):
    """Whether this file is the application's, rather than Python's or a package's."""
    return bool(file) and (origin(file) is None or bool(OWN) and (origin(file) in OWN or os.path.realpath(file) in OWN))


def skipped(name):
    return name in SKIPPED or type(name) is str and name.startswith("__annot")


def adds(kind):
    """The class that gave these objects room for something Python code cannot name, or `object`."""
    while kind is not object:
        base = kind.__base__
        if not kind.__flags__ & HEAP or kind.__itemsize__ != base.__itemsize__:
            return kind
        known = sum(type(value) is Member for value in vars(kind).values())
        known += kind.__dictoffset__ > 0 and not base.__dictoffset__
        known += kind.__weakrefoffset__ > 0 and not base.__weakrefoffset__
        if kind.__basicsize__ - base.__basicsize__ != known * 8:
            return kind
        kind = base
    return object


class Walk:
    def __init__(self, extra, awaited):
        self.found, self.unread = {}, {}
        self.seen, self.known, self.alive = {}, set(), []
        self.files, self.solid, self.modules = {}, {}, set()
        self.awaited, self.items = awaited, 0
        self.queue = []
        for module in list(sys.modules.values()):
            if isinstance(module, Module):
                self.module(module)
        self.queue.extend(extra)
        try:
            for name, value in self.queue:
                self.data(name, value)
        except OverflowError:
            self.unread["the data"] = f"more than {LIMIT:,} objects"
        # Keep nothing alive that the application would let go.
        del self.seen, self.known, self.alive, self.queue

    def own(self, module):
        """The name of this module if it is the application's."""
        file = vars(module).get("__file__")
        if file not in self.files:
            self.files[file] = type(file) is str and own(file)
        if not self.files[file]:
            return None
        name = vars(module).get("__name__")
        return os.path.splitext(os.path.basename(file))[0] if name in ("_proof_harness_app", "__main__") else str(name)

    def module(self, module):
        if id(module) in self.known:
            return
        self.keep(module)
        if name := self.own(module):
            self.modules.add(name)
            self.names(name, module)

    def names(self, owner, holder):
        self.queue.extend((f"{owner}.{name}", value) for name, value in list(vars(holder).items()) if not skipped(name))

    def keep(self, value):
        """Note a module or class that was searched."""
        self.alive.append(value)
        self.known.add(id(value))

    def see(self, value, fact):
        # A freed object would give its identity to another one.
        self.alive.append(value)
        self.seen[id(value)] = fact
        if len(self.alive) > LIMIT:
            raise OverflowError

    def data(self, name, value):
        facts = self.found.setdefault(name, [])
        pending = [value]
        while pending:
            value = pending.pop()
            kind = type(value)
            if kind in PLAIN:
                facts.append((kind, value))
                continue
            if known := self.seen.get(id(value)):
                facts.append(known)
                continue
            try:
                if (fixed := self.fixed(value, kind)) is not None:
                    facts.append((kind, fixed))
                    continue
                self.see(value, Same((name, len(facts))))
                fact, inside = self.look(value, kind)
            except OverflowError:
                raise
            except Unread:
                self.unread.setdefault(name, f"{kind.__module__}.{kind.__qualname__}".removeprefix("builtins."))
            except Exception as exc:
                self.unread.setdefault(name, f"{kind.__qualname__}: {type(exc).__name__}")
            else:
                self.items += len(inside)
                if self.items > MOST:
                    raise OverflowError
                facts.append((kind, fact, len(inside)))
                pending.extend(reversed(inside))

    def fixed(self, value, kind):
        """What names this object if it holds nothing itself. The application's modules and classes show theirs by name."""
        if kind in FIXED:
            return value
        if value is sys.stdout or value is sys.stderr:
            return "a standard stream"  # What it wrote changes no answer.
        if issubclass(kind, Module):
            self.module(value)
            return vars(value).get("__name__")
        if issubclass(kind, type):
            self.classes(value)
            return f"{value.__module__}.{value.__qualname__}"
        if kind is Builtin and isinstance(value.__self__, (Module, type, type(None))):
            return value.__qualname__
        if kind is Function:
            module = sys.modules.get(value.__module__)
            if module and not self.own(module) and vars(module).get(value.__name__) is value:
                return value.__qualname__

    def look(self, value, kind):
        """A plain fact about this object, and the objects it holds."""
        if kind is Function:
            return value.__code__, [*(value.__closure__ or ()), value.__defaults__, value.__kwdefaults__, value.__dict__]
        if kind is Cell:
            try:
                return "", [value.cell_contents]
            except ValueError:
                return "empty", ()
        if kind is Builtin:
            return value.__name__, [value.__self__]
        if kind is Bound:
            return "", [value.__func__, value.__self__]
        if kind is Proxy:
            return "", [dict(value)]
        if kind is property:
            return "", [value.fget, value.fset, value.fdel]
        if kind in (staticmethod, classmethod):
            return "", [value.__func__]
        solid = self.solid.get(kind)
        if solid is None:
            solid = self.solid[kind] = adds(kind)
            self.classes(kind)
        logging = sys.modules.get("logging")
        if logging and issubclass(kind, logging.Logger):
            return "", [part for item in vars(value).items() if item[0] not in LOGGER for part in item]
        if kind.__module__ == "_proof_harness_awaits":  # The event loop of a threads rule, with what the application gave it.
            return "", [part for item in vars(value).items() if item[0] not in value.own for part in item]
        return self.solidly(value, kind, solid)

    def classes(self, kind):
        """An application's class shows each of its attributes by name."""
        for base in (*kind.__mro__, *type(kind).__mro__):
            if id(base) in self.known:
                continue
            self.keep(base)
            module = sys.modules.get(base.__module__)
            if module and (name := self.own(module)):
                self.names(f"{name}.{base.__qualname__}", base)

    def solidly(self, value, kind, solid):
        """An object whose type, or the built-in type under it, is known to show everything."""
        name = f"{solid.__module__}.{solid.__name__}"
        if solid is object:
            fact, inside = "", ()
        elif solid is dict:
            fact, inside = "", [part for item in dict.items(value) for part in item]
        elif solid in (set, frozenset):  # The order says nothing.
            fact, inside = "", sorted(solid.__iter__(value), key=lambda item: repr(item) if type(item) in PLAIN else "")
        elif solid in ITEMS:
            fact, inside = "", solid.__iter__(value)
        elif solid is int:
            fact, inside = int.__add__(value, 0), ()
        elif solid in WRITTEN:
            fact, inside = solid.__repr__(value), ()
        elif name == "functools._lru_cache_wrapper":
            # A hit changes no answer.
            info = value.cache_info()
            fact, inside = (info.misses, info.currsize), ()
        elif name in ("_thread.lock", "_thread.RLock"):
            fact, inside = solid.__repr__(value).startswith("<locked"), ()
        elif name in ("weakref.ReferenceType", "weakref.ref"):
            fact, inside = "", [solid.__call__(value)]
        elif name == "_thread._local":
            fact, inside = "", [part for item in solid.__getattribute__(value, "__dict__").items() for part in item]
        elif name == "_struct.Struct":
            fact, inside = value.format, ()
        elif name == "_contextvars.ContextVar" and not self.awaited:
            return value.name, [value.get(Unread)]
        else:
            return self.reduced(value, kind)
        return fact, [*inside, *self.attributes(value, kind)]

    def attributes(self, value, kind):
        found = []
        for base in kind.__mro__:
            if not base.__flags__ & HEAP:
                continue
            for name, slot in vars(base).items():
                if type(slot) is Member:
                    try:
                        found += name, slot.__get__(value)
                    except AttributeError:
                        found += name, Unread
        if kind.__dictoffset__:
            for item in object.__getattribute__(value, "__dict__").items():
                found += item
        return found

    def reduced(self, value, kind):
        """What Python would store to make this object again. An object that cannot be stored cannot be read."""
        for name in REDUCERS:
            owner = next((base for base in kind.__mro__ if name in vars(base)), object)
            if (module := sys.modules.get(owner.__module__)) and self.own(module):
                raise Unread  # The application's own method can leave something out.
        reducer = copyreg.dispatch_table.get(kind)
        try:
            parts = reducer(value) if reducer else value.__reduce_ex__(4)
        except Exception:
            raise Unread from None
        if isinstance(parts, str):
            return parts, ()
        first, items = parts[:3], parts[3:5]
        return "", [*first, *(list(part) for part in items if part is not None)]


class Snapshot(Walk):
    """The data as it is now, which `restore` puts back in the same objects."""

    def __init__(self):
        self.holders, self.objects = [], []
        self.hidden = False  # Whether some of it could change without `same` seeing it.
        super().__init__((), False)
        self.loaded, self.count = self.imported(), len(sys.modules)

    def imported(self):
        return {name: module for name, module in sys.modules.items() if isinstance(module, Module) and self.own(module)}

    def names(self, owner, holder):
        super().names(owner, holder)
        self.holders.append((holder, dict(vars(holder))))

    def look(self, value, kind):
        fact, inside = super().look(value, kind)
        inside = list(inside)
        solid = self.solid.get(kind)
        name = solid and f"{solid.__module__}.{solid.__name__}"
        if kind is Function:
            self.objects.append((value, Function, (value.__defaults__, value.__kwdefaults__, value.__code__), value.__dict__,
                                 dict(value.__dict__), ()))
        elif kind is Cell:
            self.objects.append((value, Cell, inside, None, None, ()))
        elif solid is not None:
            content = CONTENT[name][0](solid, value) if name in CONTENT else None
            slots = [(slot, _held(slot, value)) for base in kind.__mro__ if base.__flags__ & HEAP
                     for slot in vars(base).values() if type(slot) is Member]
            own = object.__getattribute__(value, "__dict__") if kind.__dictoffset__ else None
            if content is not None or slots or own is not None:
                self.objects.append((value, solid, content, own, own and dict(own), slots))
            self.hidden |= name not in CONTENT and name not in STILL and solid not in WRITTEN
        return fact, inside

    def same(self):
        """Whether every object still holds the very same objects."""
        if len(sys.modules) != self.count:
            if self.imported().keys() != self.loaded.keys():
                return False
            self.count = len(sys.modules)
        for holder, before in self.holders:
            now = vars(holder)
            if len(now) != len(before) or not all(map(is_, map(now.get, before), before.values())):
                return False
        for value, solid, content, own, attributes, slots in self.objects:
            if own is not None and not (len(own) == len(attributes or ()) and all(map(is_, own.values(), (attributes or own).values()))):
                return False
            if any(_held(slot, value) is not item for slot, item in slots):
                return False
            if solid is Function:
                if value.__defaults__ is not content[0] or value.__kwdefaults__ is not content[1] or value.__code__ is not content[2]:
                    return False
            elif solid is Cell:
                if (value.cell_contents if content else None) is not (content[0] if content else None):
                    return False
            elif content is not None and not alike(CONTENT[f"{solid.__module__}.{solid.__name__}"][0](solid, value), content):
                return False
        return not self.hidden or self.found == Walk((), False).found

    def restore(self):
        """Put everything back. False when something cannot be."""
        for name in self.imported().keys() - self.loaded.keys():
            del sys.modules[name]
        sys.modules.update(self.loaded)
        try:
            for holder, before in self.holders:
                now, kind = vars(holder), type if isinstance(holder, type) else Module
                for name in [name for name in now if name not in before]:
                    kind.__delattr__(holder, name)
                for name, value in before.items():
                    if now.get(name, Unread) is not value:
                        kind.__setattr__(holder, name, value)
            for value, solid, content, own, attributes, slots in self.objects:
                if own is not None:
                    _put(own, attributes or {})
                for slot, item in slots:
                    if _held(slot, value) is not item:
                        slot.__delete__(value) if item is Unread else slot.__set__(value, item)
                if solid is Function:
                    value.__defaults__, value.__kwdefaults__, value.__code__ = content
                elif solid is Cell:
                    if content:
                        value.cell_contents = content[0]
                    else:
                        del value.cell_contents
                elif content is not None:
                    read, put = CONTENT[f"{solid.__module__}.{solid.__name__}"]
                    if not alike(read(solid, value), content):
                        put(solid, value, content)
        except (AttributeError, TypeError, ValueError):
            pass  # The comparison says what is different.
        return self.same()


def _held(slot, value):
    """What this slot of the object holds, or `Unread` when it is empty."""
    try:
        return slot.__get__(value)
    except AttributeError:
        return Unread


def alike(some, others):
    """Whether both are the same objects."""
    return len(some) == len(others) and all(map(is_, some, others)) if type(some) is list else some == others


def _put(now, before):
    """Give a plain dictionary its former entries, in their order."""
    if not (alike(list(now), list(before)) and alike(list(now.values()), list(before.values()))):
        now.clear()
        now.update(before)


def _pairs(solid, value):
    return [part for item in solid.items(value) for part in item]


def _refill(solid, value, before):
    solid.clear(value)
    solid.update(value, zip(before[::2], before[1::2]))


def _list(solid, value):
    return list(solid.__iter__(value))


def _extend(solid, value, before):
    solid.clear(value)
    solid.extend(value, before)


def _fill(solid, value, before):
    solid.clear(value)
    solid.update(value, before)


def _forget(solid, value, before):
    """An empty cache can be emptied again. Nothing can put back what another one held."""
    if not before[1]:
        value.cache_clear()


# How to read and to fill what a built-in type holds.
CONTENT = {
    "builtins.dict": (_pairs, _refill), "collections.OrderedDict": (_pairs, _refill), "collections.defaultdict": (_pairs, _refill),
    "builtins.list": (_list, _extend), "collections.deque": (_list, _extend), "builtins.set": (_list, _fill),
    "builtins.bytearray": (lambda solid, value: bytes(value), lambda solid, value, before: solid.__setitem__(value, slice(None), before)),
    "_random.Random": (lambda solid, value: solid.getstate(value), lambda solid, value, before: solid.setstate(value, before)),
    "functools._lru_cache_wrapper": (lambda solid, value: value.cache_info()[1::2], _forget),
    "_thread._local": (lambda solid, value: _pairs(dict, solid.__getattribute__(value, "__dict__")),
                       lambda solid, value, before: _refill(dict, solid.__getattribute__(value, "__dict__"), before)),
    "weakref.ReferenceType": (lambda solid, value: [solid.__call__(value)], lambda *_: None),
}
# Built-in types whose objects never change.
STILL = {"builtins.object", "builtins.tuple", "builtins.frozenset", "builtins.int", "_struct.Struct", "datetime.date", "datetime.datetime",
         "datetime.time", "datetime.timedelta", "datetime.timezone", "decimal.Decimal", "re.Pattern", "builtins.range",
         "functools.partial", "types.GenericAlias", "types.UnionType", "typing.Union", "typing.TypeVar"}


class Watch:
    """Look now, and say later what is different."""

    def __init__(self, extra=(), loop=None):
        self.extra, self.loop, self.rows = extra, loop, 0
        self.before = Walk(extra, loop is not None)
        self.changed, self.unread = {}, dict(self.before.unread)

    def over(self, rows):
        """Compare early as well, because data can be back where it was after the last row, which is often the first."""
        if self.rows > EARLY:
            return rows
        return self.counted(rows)

    def counted(self, rows):
        for row in rows:
            if self.rows == EARLY:
                self.glance()
            self.rows += 1
            yield row

    def glance(self):
        before, after = self.before, Walk(self.extra, self.loop is not None)
        loaded = after.modules - before.modules
        changed = [f"{name} (loaded)" for name in sorted(loaded)]
        moved = {name for name in {**before.found, **after.found} if before.found.get(name) != after.found.get(name)}

        def settled(facts):
            """Leave out where in other changed data an object is. Those are named themselves."""
            return [fact[0] if type(fact) is Same and fact[0] in moved else fact for fact in facts or [None]]

        changed += [name for name in {**before.found, **after.found} if name in moved and name.rpartition(".")[0] not in loaded
                    and settled(before.found.get(name)) != settled(after.found.get(name))]
        self.changed.update(dict.fromkeys(changed or sorted(moved)))
        self.unread.update(after.unread)

    def close(self):
        """The last line of a worker, after its last row: the data that changed, and what could not be read."""
        self.glance()
        if len(sys._current_frames()) > 1:
            self.unread["a thread"] = "it still runs"
        if self.loop:
            import asyncio
            if asyncio.all_tasks(self.loop):
                self.unread["a task"] = "it still runs"
        return farewell([name for name in self.changed if name not in self.unread],
                        [f"{name} ({reason})" for name, reason in self.unread.items()])


def farewell(changed, unread):
    """This is written without a JSON library, which costs time to load."""
    def names(found):
        found = [*found[:SHOWN], *([f"{len(found) - SHOWN} more"] if len(found) > SHOWN else ())]
        shown = ("".join(c if c.isprintable() and c not in '"\\' else "?" for c in name[:200]) for name in found)
        return ",".join(f'"{name}"' for name in shown)

    return f'{{"$kept":{{"changed":[{names(changed)}],"unread":[{names(unread)}]}}}}\n'.encode("utf-8", "replace")
