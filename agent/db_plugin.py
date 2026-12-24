"""A database that a plugin reaches. The plugin moves values, and everything it says is checked before it is used."""
from base64 import b64decode, b64encode
from contextlib import contextmanager
from copy import copy
from functools import cache
import os
from urllib.parse import parse_qsl

if __package__:
    from . import plugins
    from .db_store import MANY, Found, Frames, Request, Text, for_application
    from .db_wire import DatabaseError, need
    from .outside import note
    from .plugged import converse
else:
    import plugins
    from db_store import MANY, Found, Frames, Request, Text, for_application
    from db_wire import DatabaseError, need
    from outside import note
    from plugged import converse

LONGEST = 1 << 20  # The longest message that `together` holds back while more of it arrives.


def setting(value):
    """A setting may name a variable, so that no password stands in the scenario."""
    if not (isinstance(value, str) and value.startswith("$ENV:")):
        return value, False
    need(os.environ.get(value[5:]), f"set {value[5:]}, which the scenario names")
    return os.environ[value[5:]], True


class Settings:
    """Stands where a server has its address: what the scenario says instead of one."""

    host, password, whole, area, tls = None, "", False, "", "disable"

    def __init__(self, spec, client):
        self.engine, self.client = spec["engine"], client
        found = {name: setting(spec[name]) for name in client.FIELDS if name in spec}
        self.settings = {name: value for name, (value, _) in found.items()}
        self.secrets = {value for value, secret in found.values() if secret}

    def name(self, engine):
        need(engine == self.engine, f"the scenario expects {self.engine} but this is {engine}")

    def loopback(self):
        return True


@contextmanager
def refusing():
    """The keeper of databases expects every refusal to be a DatabaseError."""
    try:
        yield
    except DatabaseError:
        raise
    except ValueError as exc:
        raise DatabaseError(str(exc)) from None


def greet(plugin, talk, address):
    """The first request: where the database is. No later message may show what is secret in it."""
    if isinstance(address, Settings):
        talk.secrets |= address.secrets
        return talk.ask("open", engine=address.engine, server=None, settings=address.settings)
    need(plugin.can("database", "tls") or address.tls == "disable" or address.loopback() and address.tls == "prefer",
         f"the plugin {plugin.name} cannot encrypt, and this address asks for it")
    talk.secrets.add(address.password)
    return talk.ask("open", engine=address.engine, settings={}, server={
        "scheme": address.scheme, "host": address.host, "port": address.port, "user": address.user, "password": address.password,
        "path": address.path, "options": dict(parse_qsl(for_application(address), keep_blank_values=True)),
        "tls": address.tls, "roots": address.roots})


class Database:
    """One session. All sessions of a run use one process of the plugin, and every request names its database."""

    WHOLE, LOGIN, Order, talk, opened = "never", False, None, None, None

    def __init__(self, address, timeout=20):
        self.address = address
        self.link(address)

    @classmethod
    def link(cls, address):
        """Start the plugin, once for each address and again after it broke."""
        about = address.settings if isinstance(address, Settings) else (
            address.scheme, address.host, address.port, address.user, address.password)
        if cls.talk and cls.talk.alive() and cls.opened == about:
            return
        cls.talk, cls.opened = converse(cls.plugin, "database"), about
        with refusing():
            told = greet(cls.plugin, cls.talk, address)
        cls.engine, cls.version = told["engine"], told.get("version")

    @classmethod
    def ask(cls, do, **fields):
        with refusing():
            return cls.talk.ask(do, **fields)

    def names(self):
        if self.version:
            note(f"the database is {self.engine} {self.version}")
        return [self.engine]

    @classmethod
    def place(cls, address, name):
        cls.link(address)
        other = copy(address)
        other.area = name

        def values(port=None):
            return {"name": name, **cls.ask("place", name=name, **({"port": port} if port else {}))}

        other.values = values
        return other

    @classmethod
    def create(cls, admin, name):
        cls.ask("create", name=name)

    @classmethod
    def drop(cls, admin, name):
        cls.ask("drop", name=name)

    def script(self, entry):
        self.ask("load", name=self.address.area, entry=entry)

    def apply(self, statements):
        if statements:
            self.ask("reset", name=self.address.area, statements=[[command, list(args)] for command, args in statements])

    def read(self, query):
        seen = self.ask("read", name=self.address.area, query=query)
        if "value" in seen:
            return Found(seen["value"], isinstance(seen["value"], list) and not seen.get("one"))
        return Found(None) if seen["base64"] is None else Text(b64decode(seen["base64"]))

    def waiting(self):
        return self.ask("waiting", name=self.address.area)["count"] if self.Order else 0

    def patient(self):
        """The time limit of a request ends a wait for a lock."""

    def protect(self):
        """Only the plugin can promise that `read` changes nothing."""

    def close(self):
        """The process of the plugin serves the other sessions too."""


class Messages(Frames):
    """Asks the plugin where a message ends. Proof Harness keeps the bytes and decides the order."""

    def request_size(self, data):
        need(len(data) <= LONGEST, "together cannot hold a request of more than 1 MiB")
        told = self.engine.ask("asked", data=b64encode(data).decode())
        self.sort, self.many = told["kind"], told.get("several")
        return self.within(told["size"], data)

    def request(self, data):
        return Request(data, None if self.sort is None else self.sort.encode(), several=MANY if self.many else None)

    def answer_size(self, data):
        need(self.sent, "the server sent an answer that nothing asked for")
        need(len(data) <= LONGEST, "together cannot hold an answer of more than 1 MiB")
        told = self.engine.ask("told", data=b64encode(data).decode(), request=b64encode(self.sent[0].data).decode())
        size = self.within(told["size"], data)
        if size:
            self.turned_down, self.open = told["refused"], told["open"]
        return size

    def refused(self, request, answer):
        return self.turned_down

    @staticmethod
    def within(size, data):
        need(size is None or size <= len(data), "the plugin counts more bytes than there are")
        return size


@cache
def engine(plugin):
    part = plugin.parts["database"]
    made = type(plugin.name, (Database,), {
        "plugin": plugin, "SCHEMES": tuple(part.get("schemes", ())), "PORT": part.get("port"), "LOGIN": part.get("login", False),
        "WHOLE": part.get("whole", "never")})
    if not made.SCHEMES:
        made.FIELDS = frozenset(part.get("fields", ()))
        made.locate = lambda spec: Settings(spec, made)
    if plugin.can("database", "together"):
        made.Order = type("Order", (Messages,), {"engine": made})
    return made


def __getattr__(name):
    """The class behind the name of an engine, which `engines` asks for."""
    plugin = plugins.owner("database", name)
    if not plugin:
        raise AttributeError(name)
    return engine(plugin)
