"""What every plugin has to pass, whatever it reaches. docs/plugins.md lists the same checks.

A plugin is always a process of its own here, also one that Proof Harness loads directly when it proves a rule.
Run as a program, this file holds a plugin in use until somebody kills it.
"""
from contextlib import ExitStack, closing
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryFile
from threading import Event, Lock, Thread
import time

from .. import databases, plugged, plugins
from ..db_plugin import Settings, greet
from ..http_steps import prepared
from ..manifest import language
from ..observe import same
from ..project import STREAMS, scratch
from ..services import Service

HELD = "import sys; sys.path.insert(0, {root!r}); from agent.plugin.checks import hold; hold()"
TEXT = "Ångström; 'x' \"70.10\" 100%"
GONE = 30  # Seconds that a killed run has to leave nothing behind.
KINDS = {"decimal": lambda v: type(v) is Decimal and len(v.as_tuple().digits) >= 16 and v.as_tuple().exponent < 0,
         "integer": lambda v: type(v) is int and abs(v) > 2**53, "text": lambda v: isinstance(v, str) and "'" in v and not v.isascii(),
         "null": lambda v: v is None}


def need(condition, problem):
    if not condition:
        raise ValueError(problem)


def shown(value):
    return plugged.line(value).decode().strip()[:200]


def equal(seen, value):
    """The same value, digit for digit in worth. Text that spells a number is not that number."""
    if type(value) in (int, Decimal):
        return type(seen) is not bool and not isinstance(seen, str) and seen is not None and not isinstance(seen, (list, dict)) \
            and Decimal(str(seen)) == value
    return same(seen, value)


def only(plugin, part):
    """A plugin that says yes to anything would hide that it does not do it."""
    talk = plugged.converse(plugin, part)
    try:
        talk.ask("no such request")
    except KeyError:
        raise ValueError("it answered a request that does not exist") from None
    except plugged.Broken:
        raise
    except ValueError:
        talk.close()


# Databases

class Wire:
    """Stands between the plugin and its server, to break the connection."""

    def __init__(self, host, port):
        self.to, self.open = (host, port), []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        Thread(target=self.accept, daemon=True).start()

    def accept(self):
        try:
            while True:
                near = self.listener.accept()[0]
                far = socket.create_connection(self.to)
                self.open += near, far
                for pair in (near, far), (far, near):
                    Thread(target=self.pump, args=pair, daemon=True).start()
        except OSError:
            pass

    @staticmethod
    def pump(source, target):
        try:
            while data := source.recv(65536):
                target.sendall(data)
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def cut(self):
        for part in (self.listener, *self.open):
            try:
                part.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            part.close()


class Store:
    """One private database, reached through one process of the plugin."""

    def __init__(self, talk, name, about):
        self.talk, self.name, self.about = talk, name, about

    def ask(self, do, **fields):
        return self.talk.ask(do, name=self.name, **fields)

    def begin(self):
        self.ask("create")
        self.ask("place")
        for entry in self.about.get("schema", []):
            self.ask("load", entry=databases.named(entry, self.name))
        return self

    def write(self, value, at=None):
        command, values = prepared(databases.named((at or self.about)["write"], self.name), (value,))
        self.ask("reset", statements=[[command, values]])

    def read(self, at=None):
        at = at or self.about
        return plugged.Seen(self.ask("read", query=databases.named(at["read"], self.name))).observe(at.get("take", ""))


def open_database(plugin, address):
    talk = plugged.converse(plugin, "database")
    told = greet(plugin, talk, address)
    need(not any(secret and secret in str(told) for secret in talk.secrets), "it says a password in its answer to 'open'")
    return talk


def database(plugin, about, done, limit):
    places = [about, *about.get("more", [])]  # A column with a type holds one kind of value only.
    for at in places[1:]:
        need({"write", "read", "values"} <= at.keys() <= {"write", "read", "values", "take"}, "check.json: more needs write, read and values")
    missing = [kind for kind, test in KINDS.items() if not any(test(value) for at in places for value in at["values"])]
    cannot = about.get("cannot", [])
    need(set(missing) <= set(cannot), f"check.json: values needs an example of {', '.join(missing)}, or cannot has to name it")
    for kind in cannot:
        limit(f"it cannot hold this kind of value: {kind}")
    spec = {**about["scenario"], "env": "DATABASE"}
    databases.check(spec)
    _, address = databases.find(spec)
    apart = not address.whole
    names = [databases.PREFIX + f"check{number}{os.urandom(8).hex()}" for number in range(2 if apart else 1)]
    talk = open_database(plugin, address)
    stores = [Store(talk, name, about) for name in names]
    try:
        one = stores[0].begin()
        for at in places:
            for value in at["values"]:
                one.write(value, at)
                seen = one.read(at)
                need(equal(seen, value), f"it wrote {shown(value)} and read {shown(seen)}")
                need(equal(one.read(at), value), f"the same request gave another answer than {shown(value)}")
        done("every value comes back exactly")
        first, second = about["values"][:2]
        one.write(first)
        if apart:
            two = stores[1].begin()
            two.write(second)
            need(equal(one.read(), first) and equal(two.read(), second), "two runs share their data")
            done("two runs stay apart")
        else:
            limit("a run needs a whole server to itself")
        one.read()
        other = Store(open_database(plugin, address), names[0], about)
        other.write(second)
        need(equal(one.read(), second), "it did not see a change that another process made. It must not keep what it read")
        done("a change by another process is seen")
        refuses(lambda: one.ask("reset", statements=[prepared(databases.named(about["wrong"], names[0]), ())]),
                "it accepted the statement that must fail")
        need(equal(one.read(), second), "a statement that failed changed what is stored")
        done("a wrong statement is an error")
        if not isinstance(address, Settings):
            lost(plugin, address, Store(None, names[0], about))
            done("a lost connection is an error")
        if getattr(address, "password", ""):
            refuses(lambda: open_database(plugin, address.but(password="wrong" + os.urandom(6).hex())), "it opened the server with a wrong password")
            done("a wrong password is an error")
    finally:
        for name in names:
            if talk.alive():
                talk.ask("drop", name=name)
    if apart:
        need(not remains(stores[0]), "its data is still there after 'drop'")
    held = held_by("database", plugin, {"database": {**spec, "schema": about.get("schema", [])}, "write": about["write"]}, about["values"])
    if not apart:
        stores[0].ask("create")  # Refused if the server is not empty.
    need(not remains(Store(talk, held if apart else names[0], about)), "a killed run left its data behind")
    if not apart:
        talk.ask("drop", name=names[0])
    done("a killed run leaves nothing")


def refuses(action, problem):
    try:
        action()
    except plugged.Broken:
        raise
    except ValueError:
        return
    raise ValueError(problem)


def remains(store):
    """Whether anything at all can still be read."""
    try:
        return store.read() is not None
    except plugged.Broken:
        raise
    except (ValueError, LookupError):
        return False


class Keeper(databases.Keeper):
    """Remembers the name of the database, which the check looks for once the run is dead."""

    def create(self):
        self.name = super().create()
        return self.name


def lost(plugin, address, store):
    wire = Wire(address.host, address.port)
    store.talk = open_database(plugin, address.but(host="127.0.0.1", port=wire.port))
    store.read()
    wire.cut()
    refuses(store.read, "it read a value after the connection was lost")


# Services

def service(plugin, about, done, limit):
    can = {ability for ability in ("headers", "text", "drop") if plugin.can("service", ability)}
    with ExitStack() as stack:
        def play(name, *replies):
            made = stack.enter_context(closing(Service(name, {"env": "A", "kind": about["kind"], "replies": list(replies)}, Lock(), [])))
            need("127.0.0.1" in made.url, f"it listens on {made.url}, which is not only this computer")
            made.begin(())
            return made

        def reply(token, **more):
            return {"on": about["on"], **({"text": token} if "text" in can else {}), **more}

        def call(played):
            return client(plugin, about, played.url)

        one = play("one", reply("first-reply"))
        good = call(one)
        need(not one.faults, "; ".join(one.faults))
        need(len(one.requests) == 1, f"one request arrived {len(one.requests)} times")
        seen = one.requests[0].observe(about.get("take", "text"))
        need(seen == TEXT, f"{shown(TEXT)} was sent and {shown(seen)} arrived")
        need("text" not in can or "first-reply" in good[1], f"the client did not see the reply: {good[1][:200]!r}")
        done("text arrives exactly")
        call(one)
        need(len(one.requests) == 2, "two equal requests did not arrive as two")
        done("equal requests arrive one by one")
        two = play("two", reply("second-reply"))
        answer = call(two)
        need("text" not in can or "second-reply" in answer[1], "two services share their replies")
        need(len(one.requests) == 2 and two.requests, "a request arrived at the wrong service")
        done("two services stay apart")
        none = play("none")
        need(call(none) != good, "the client cannot tell the reply to an unexpected request from a good one")
        need(none.faults, "an unexpected request was no fault")
        done("the client sees which reply was given")
        if "drop" in can:
            need(call(play("cut", reply("third-reply", drop=True))) != good, "the client did not notice that its request was dropped")
            done("a dropped request has no reply")
    need(call(one) != good, "it still listens after its end")
    url = held_by("service", plugin, {"kind": about["kind"], "replies": [reply("first-reply")]})
    need(client(plugin, about, url) != good, "a killed run left it listening")
    done("a killed run leaves nothing listening")


def client(plugin, about, address):
    """What a client of this kind of service sees: its exit code and what it printed."""
    words = [word.replace("{address}", address).replace("{text}", TEXT) for word in program(plugin, about["client"])]
    ran = subprocess.run(words, cwd=plugin.folder, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    return ran.returncode, ran.stdout


def program(plugin, words):
    """A program that check.json names. A part that is a file of the plugin is written as it is."""
    first, *rest = [str(plugin.folder / word) if (plugin.folder / word).is_file() else word for word in words]
    return [sys.executable if first == "python3" else first, *rest]


# Steps

class Case:
    """One case of a step: a private folder, the application and the plugin."""

    def __init__(self, plugin, about, stack):
        self.about, self.talk = about, plugged.converse(plugin, "step")
        self.folder = Path(stack.enter_context(scratch())).resolve()
        for name, text in about.get("files", {}).items():
            (self.folder / name).write_text(text, encoding="utf-8")
        needs = plugin.parts["step"].get("needs", ())
        app, env = program(plugin, about["app"]) if "app" in about else None, {"PATH": os.environ["PATH"], "DIR": str(self.folder)}
        self.url = about.get("url")
        if "url" in needs and not self.url:
            running = subprocess.Popen(app, cwd=self.folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
            stack.callback(running.wait)
            stack.callback(running.kill)
            stack.callback(running.stdout.close)
            port = re.fullmatch(r"\w+://127\.0\.0\.1:(\d+)/?\s*", line := running.stdout.readline())
            need(port, f"check.json: the application has to print its address first, and printed {line[:200]!r}")
            self.url = f"http://127.0.0.1:{port[1]}"
        self.app = {"args": app, "env": env} if "app" in needs else None

    def begin(self):
        self.talk.ask("begin", kind=self.about["kind"], settings=self.about.get("settings", {}), dir=str(self.folder), url=self.url, app=self.app)

    def see(self, do, entry):
        seen = plugged.Seen(self.talk.ask(do, step=entry["do"])).observe(entry.get("take", ""))
        need(same(seen, entry["value"]), f"{shown(entry['do'])} gave {shown(seen)} to {do!r} instead of {shown(entry['value'])}")


def step(plugin, about, done, limit):
    need(about["steps"], "check.json: steps needs at least one")
    with ExitStack() as stack:
        cases = [Case(plugin, about, stack) for _ in range(2)]
        for again in range(2):
            for case in cases:
                case.begin()
            for entry in about["steps"]:
                for case in cases:
                    case.see("act", entry)
                    if plugin.can("step", "look"):
                        case.see("look", entry)
            for case in cases:
                case.talk.ask("end")
        done("the values are right in two cases side by side, and again in new cases")
        if plugin.can("step", "look"):
            done("looking again changes nothing")
        for case in cases:
            case.talk.close()
        # The run that dies uses this application. Only what the plugin starts is the plugin's to stop.
        held_by("step", plugin, {**about, "url": cases[0].url})
        done("a killed run leaves no process")


# Languages

# What some languages have no value for.
LOST = {"a decimal": [Decimal("0.1"), Decimal("-70.25"), [Decimal("1234567.89")]], "an empty object": [{}]}


def plain(pairs):
    """A decimal or a text in the form for languages that have none of their own."""
    found = dict(pairs)
    return Decimal(found["$decimal"]) if found.keys() == {"$decimal"} else found["$text"] if found.keys() == {"$text"} else found


def called(plugin, about, name, values):
    """What the caller reports for one batch, without an engine."""
    file = plugin.folder / about["file"]
    spoken = language(file.name)
    words = [*STREAMS, spoken.usual, spoken.driver, file.name, name, "args"]
    ran = subprocess.run(words, cwd=plugin.folder, input=plugged.line([[value] for value in values]), capture_output=True, timeout=60)
    need(ran.returncode == 0, f"the caller ended with exit {ran.returncode}: {ran.stderr.decode(errors='replace').strip()[-500:]}")
    try:
        seen = json.loads(ran.stdout.splitlines()[0], parse_float=Decimal, object_pairs_hook=plain)
        assert len(seen) == len(values)
    except (IndexError, ValueError, AssertionError, TypeError, ArithmeticError):
        raise ValueError(f"the caller did not answer with one observation for each row: {ran.stdout[:200]!r}") from None
    return seen


def language_part(plugin, about, done, limit):
    cannot = about.get("cannot", [])
    need(isinstance(cannot, list) and all(kind in LOST for kind in cannot), f"check.json: cannot of a language names {', '.join(LOST)}")
    largest = plugin.parts["language"].get("largest", 2**63 - 1)
    values = [0, -1, largest, -largest, True, None, "", TEXT, "line\nline", "007", [], [1, [2, "3"]], {"a": 1, "é": [None, {"b": False}]}]
    for kind, examples in LOST.items():
        if kind in cannot:
            limit(f"{kind} does not arrive as it is without a declared type")
        else:
            values += examples
    for value, seen in zip(values, called(plugin, about, "same", values)):
        need(isinstance(seen, dict) and seen.keys() == {"$return"} and equal(seen["$return"], value),
             f"{shown(value)} went in and {shown(seen)} came out")
    done("numbers, text, lists and objects pass exactly")
    for seen in called(plugin, about, "fail", [1, 2]):
        need(isinstance(seen, dict) and isinstance(seen.get("$raised"), str) and seen["$raised"], f"an error came out as {shown(seen)}")
    done("an error is named")
    need([seen.get("$return") for seen in called(plugin, about, "noisy", [1, 2])] == [1, 2], "what the application prints changed its answer")
    done("what the application prints is no answer")


# A run that dies

def below(pid):
    """Every process that this one started, also through others."""
    listed = subprocess.run(["ps", "-Ao", "pid=,ppid="], capture_output=True, text=True, check=True).stdout
    children = {}
    for child, parent in (map(int, line.split()) for line in listed.splitlines()):
        children.setdefault(parent, []).append(child)
    found, todo = [], [pid]
    while todo:
        found += (new := children.get(todo.pop(), []))
        todo += new
    return found


def alive(pid):
    shown = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(shown) and not shown.startswith("Z")


def held_by(part, plugin, about, values=()):
    """Kill -9 a run in the middle of its work. Return what it was using, once every process of it has gone."""
    request = {"part": part, "root": str(plugin.folder.parent.parent), "about": about, "values": list(values)[:1]}
    # A file for the complaint, because a process that stays behind would keep a pipe open for ever.
    with TemporaryFile() as complaints, subprocess.Popen([sys.executable, "-B", "-c", HELD.format(root=str(plugins.OWN))],
                                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=complaints) as run:
        run.stdin.write(plugged.line(request))
        run.stdin.flush()
        told = run.stdout.readline()
        started = below(run.pid)
        run.kill()
        run.wait()
        complaints.seek(0)
        complaint = complaints.read().decode(errors="replace").strip()
    need(told, f"it could not be used in another process: {complaint[-500:]}")
    until = time.monotonic() + GONE
    while left := [pid for pid in started if alive(pid)]:
        if time.monotonic() > until:
            for pid in left:
                os.kill(pid, signal.SIGKILL)
            raise ValueError("a killed run left a process behind. When standard input ends, stop everything and exit")
        time.sleep(0.1)
    return json.loads(told)


def hold():
    given = json.loads(sys.stdin.readline(), parse_float=Decimal)
    plugins.install(Path(given["root"]))
    about, wait = given["about"], Event().wait

    def ready(what):
        print(json.dumps(what), flush=True)
        wait()

    if given["part"] == "database":
        with Keeper(about["database"]) as keeper, databases.private(about, Path(given["root"]), None, keeper) as store:
            store.setup.apply([prepared(store.own(about["write"]), given["values"])])
            ready(keeper.name)
    if given["part"] == "service":
        played = Service("held", {"env": "A", **about}, Lock(), [])
        played.begin(())
        ready(played.url)
    with ExitStack() as stack:
        case = Case(plugins.owner("step", about["kind"]), about, stack)
        case.begin()
        for entry in about["steps"]:
            case.see("act", entry)
        ready(None)


PARTS = {"database": database, "service": service, "step": step, "language": language_part}
NEEDED = {"database": {"scenario", "write", "read", "values", "wrong"}, "service": {"kind", "on", "client"}, "step": {"kind", "steps"},
          "language": {"file"}}
ALLOWED = {"database": {"schema", "take", "cannot", "more"}, "service": {"take"}, "step": {"app", "settings", "files"}, "language": {"cannot"}}
UNSEEN = {"tls", "together", "headers", "exact", "repeat", "sequence", "init", "row", "kept", "threads"}
LEAKED = "one of its messages holds a password"


def general(plugin, about):
    """Run the checks of every part. What it passed and what it does not promise, or a ValueError with the first failure."""
    passed, limits = {}, []
    plugged.leaked.clear()
    try:
        for part in plugin.parts:
            passed[part] = []
            given = about.get(part)
            need(isinstance(given, dict) and NEEDED[part] <= given.keys() <= NEEDED[part] | ALLOWED[part],
                 f"check.json: {part} needs {', '.join(sorted(NEEDED[part]))}"
                 + (f" and can have {', '.join(sorted(ALLOWED[part]))}" if ALLOWED[part] else ""))
            try:
                if part != "language":
                    only(plugin, part)
                PARTS[part](plugin, given, passed[part].append, limits.append)
                plugged.finish()
            except (ValueError, LookupError, OSError, subprocess.SubprocessError) as exc:
                need(plugin.name not in plugged.leaked, f"{part}: {LEAKED}")
                raise ValueError(f"{part}: {str(exc).removeprefix(f'plugin {plugin.name}: ') or type(exc).__name__}") from exc
            need(plugin.name not in plugged.leaked, f"{part}: {LEAKED}")
            unseen = sorted(UNSEEN & {*plugin.parts[part].get("can", ())})
            if unseen:
                limits.append(f"only its own cases can show {', '.join(unseen)}")
    finally:
        plugged.abandon()
    return passed, limits
