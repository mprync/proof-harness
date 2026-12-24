"""A private database for each run, on SQLite or on any server that `engines` knows.

Run as a program, this file is the keeper: a separate process that creates the databases and
drops them when its input ends, so a killed run leaves nothing behind.
"""
from contextlib import closing, contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time

if __package__:
    from . import plugged, plugins
    from .db_unread import LIMIT, Unread
    from .db_wire import Address, DatabaseError, Rows, need
    from .engines import ENGINES, FILES, client
    from .outside import note
else:
    import plugged
    import plugins
    from db_unread import LIMIT, Unread
    from db_wire import Address, DatabaseError, Rows, need
    from engines import ENGINES, FILES, client
    from outside import note

PREFIX = "proof_harness_"
FIELDS, SERVER = {"engine", "schema", "env"}, {"server", "remote", "whole"}


class Sqlite(Rows):
    """SQLite behind the same calls as the servers."""
    QUOTED = r"""'(?:[^']|'')*'|"[^"]*"|`[^`]*`|\[[^\]]*\]"""

    def __init__(self, path, read_only=False):
        self.db = sqlite3.connect(Path(path).as_uri() + "?mode=ro" if read_only else path, uri=read_only)

    def execute(self, sql, args=()):
        self.db.execute(sql, args)

    def query(self, sql, args=()):
        return self.db.execute(sql, args).fetchall()

    def script(self, text):
        self.db.executescript(text)

    def apply(self, statements):
        with self.db:
            for sql, args in statements:
                self.db.execute(sql, args)

    def state(self, skip):
        """See db_unread.Unread. The same goes for views()."""
        found = {}
        for name, in self.query("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"):
            if name not in skip:
                rows = self.query("SELECT * FROM \"" + name.replace('"', '""') + f"\" LIMIT {LIMIT + 1}")
                found[name] = None if len(rows) > LIMIT else sha256(repr(sorted(map(repr, rows))).encode()).hexdigest()
        return found

    def views(self):
        return self.query("SELECT name, sql FROM sqlite_master WHERE type = 'view'")

    def close(self):
        self.db.close()


def session(address, timeout=20):
    try:
        return address.client(address, timeout)
    except DatabaseError as exc:
        text = str(exc)
        raise DatabaseError(text.replace(address.password, "***") if address.password else text) from None


def connect(url):
    """Open sqlite:PATH or a server address. The result has execute, query, script and close."""
    if url.startswith("sqlite:"):
        return Sqlite(url[7:])
    return session(Address(url))


def own(spec, part, default):
    """A part that only some engines have."""
    engine = spec.get("engine")
    return getattr(client(engine), part, default) if isinstance(engine, str) and engine in ENGINES else default


def check(spec):
    need(isinstance(spec, dict), "database must be an object")
    engine = own(spec, "FIELDS", SERVER)
    need(spec.get("engine") != "sqlite" or spec.keys().isdisjoint(SERVER), "SQLite has no server")
    need(spec.keys() <= FIELDS | engine, "database accepts only " + ", ".join(sorted(FIELDS | engine)))
    own(spec, "accepts", dict)(spec)
    need(all(type(spec.get(name, False)) is bool for name in ("remote", "whole")), "remote and whole must be true or false")
    schema, kinds = spec.get("schema", []), str if spec.get("engine") == "sqlite" else (str, list, dict)
    need(isinstance(schema, list) and all(isinstance(s, kinds) and (s.strip() if isinstance(s, str) else s) for s in schema),
         "database schema must list files, statements or commands")
    env = spec.get("env")
    need(isinstance(env, str) and env or isinstance(env, dict) and env
         and all(isinstance(v, str) for v in env.values()),
         "database env must name the variable that carries the address")


def find(spec):
    """What the keeper has to know, and the address. A scenario never holds a password."""
    if own(spec, "locate", None):
        return spec, located(spec)
    server = spec.get("server")
    need(isinstance(server, str) and server, "database needs a server address, such as $ENV:PROOF_HARNESS_PG")
    secret = server.startswith("$ENV:")
    url = os.environ.get(server[5:], "") if secret else server
    need(url, f"set {server[5:]} to the address of a test database server")
    request = {**spec, "server": url}
    address = located(request)
    need(secret or not address.password, "put a server address with a password in a variable and use $ENV:NAME")
    need(address.loopback() or spec.get("remote", False),
         'the database server is not on this machine: add "remote":true to use it')
    return request, address


def located(spec):
    """The address of a server, or what stands for one."""
    locate = own(spec, "locate", None)
    address = locate(spec) if locate else Address(spec["server"], spec.get("engine"))
    whole = spec.get("whole", False)
    allowed = address.client.WHOLE
    need(whole or allowed != "must", f'{address.engine} keeps nothing apart for a run: start an empty server for the '
                                     'test and add "whole":true')
    need(not whole or allowed != "never", f'{address.engine} gives every run its own database: leave out "whole"')
    address.whole = whole
    return address


class Keeper:
    """Creates databases and drops every one of them when this process ends, however it ends."""

    def __init__(self, spec):
        request, self.address = find(spec)
        # Its own process group survives the signal that ends a cancelled or timed-out run.
        self.process = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve())], text=True,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            self.address.name(self.ask({"open": request}))
        except BaseException:
            self.__exit__()
            raise

    def ask(self, request):
        try:
            print(json.dumps(request), file=self.process.stdin, flush=True)
            reply = self.process.stdout.readline()
        except OSError:
            reply = ""
        need(reply, "the database keeper stopped")
        good, value = json.loads(reply)
        need(good, value)
        return value

    def create(self):
        name = PREFIX + secrets.token_hex(12)
        self.ask({"create": name})
        return name

    def drop(self, name):
        """What the server has to say about the run, or None."""
        return self.ask({"drop": name})

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.process.stdin.close()
        try:
            code = self.process.wait(120)
        finally:
            self.process.stdout.close()
        need(code == 0, "a test database could not be dropped: look for names that start with " + PREFIX)


def keep():
    """The keeper's side. Only names it created are ever dropped."""
    created = []

    def drop(name):
        for attempt in range(20):
            try:
                with closing(session(address, timeout=60)) as admin:
                    said = admin.drop(admin, name)
                created.remove(name)
                return said
            except DatabaseError:
                if attempt == 19:
                    raise
                time.sleep(0.1 * attempt)

    def serve(request):
        nonlocal address
        if "open" in request:
            address, expected = located(request["open"]), request["open"].get("engine")
            share(address)
            with closing(session(address)) as admin:
                names = admin.names()
            need(expected in (None, *names), f"the scenario expects {expected} but the server is {names[0]}")
            address.name(names[0])
            return names[0]
        if "drop" in request:
            need(request["drop"] in created, "only a database created here can be dropped")
            return drop(request["drop"])
        with closing(session(address, timeout=60)) as admin:
            # A lost reply may follow a successful create, so record the random name first.
            created.append(request["create"])
            admin.create(admin, request["create"])

    address = None
    plugins.install(plugins.project())
    for line in sys.stdin:
        try:
            reply = True, serve(json.loads(line))
        except DatabaseError as exc:
            reply = False, str(exc)
        try:
            print(json.dumps(reply), flush=True)
        except OSError:
            pass  # The run has gone. Its databases still have to be dropped.
    failed = False
    for name in list(created):
        try:
            drop(name)
        except DatabaseError:
            failed = True
    plugged.finish()
    return failed


def share(address):
    """Runs that keep to their own names can use a server together. One that needs all of it waits for the others."""
    if address.client.WHOLE == "never":
        return
    host = "localhost" if address.loopback() else address.host
    place = Path(tempfile.gettempdir(), f"{PREFIX}{sha256(f'{host}:{address.port}'.encode()).hexdigest()[:16]}.lock")
    share.held = held = place.open("a")  # Until this process ends.
    for _ in range(6000):
        try:
            return fcntl.flock(held, (fcntl.LOCK_EX if address.whole else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            time.sleep(0.1)
    need(False, "another run has used this database server for ten minutes")


def named(command, area):
    """Put the name of the run where a command says {name}."""
    if isinstance(command, dict):
        return {named(name, area): named(value, area) for name, value in command.items()}
    if isinstance(command, list):
        return [named(part, area) for part in command]
    return command.replace("{name}", area) if isinstance(command, str) else command


class Database:
    """One database, the sessions that prepare and observe it and the address the application gets."""

    def __init__(self, connect, variables, area=None):
        self.connect, self.variables, self.area = connect, variables, area
        self.setup, self.observer, self.unread = connect(), None, None
        self.name, self.scripts = None, []  # What the server calls it, and what made its schema.

    def observe(self):
        if self.observer is None:
            self.observer = self.connect(read_only=True)
        return self.observer

    def own(self, command):
        return command if self.area is None else named(command, self.area)

    def reset(self, statements):
        """The last case is over. Prepare the next one."""
        self.unread.end()
        self.setup.apply(statements)
        self.unread.begin()

    def ask(self, question):
        try:
            return question(self.observe())
        finally:
            if isinstance(self.observer, Sqlite):
                # The application may have replaced the file, so look again next time.
                self.observer.close()
                self.observer = None

    def read(self, query):
        return self.ask(lambda server: server.read(self.own(query)))

    def close(self):
        if self.unread:
            self.unread.tell()
        for opened in (self.setup, self.observer):
            if opened:
                opened.close()


@contextmanager
def private(plan, base, folder, keeper):
    """Yield a new database with the scenario's schema, and drop it afterwards."""
    spec = plan.get("database", {})
    if keeper:
        name = keeper.create()
        place = keeper.address.client.place(keeper.address, name)
        area = None if place.client.WHOLE == "never" and not place.area else place.area

        def connect(read_only=False):
            opened = session(place)
            opened.patient()
            if read_only:
                opened.protect()
            return opened

        def address(port=None):
            return fill(spec["env"], place.values(port))
    else:
        path, area = Path(folder) / "case.db", None

        def connect(read_only=False):
            return Sqlite(path, read_only)

        def address(port=None):
            return fill(spec["env"], {"path": str(path), "url": f"sqlite:///{path}"}) if spec else {}
    try:
        with closing(Database(connect, address, area)) as database:
            for entry in spec.get("schema", plan.get("schema", [])):
                file = spec and isinstance(entry, str) and entry.endswith(FILES)
                try:
                    database.scripts.append((base / entry).read_text(encoding="utf-8") if file else entry)
                    database.setup.script(database.own(database.scripts[-1]))
                except (OSError, ValueError, sqlite3.Error) as exc:
                    raise DatabaseError(f"schema {entry if file else 'statement'}: {exc}") from exc
            database.unread = Unread(database, plan)
            database.name = keeper and name
            yield database
    finally:
        if keeper and (said := keeper.drop(name)):
            note(said, stored=True)


def identity(spec):
    """What a server is and every setting that can change its answers, as an application of this scenario finds them.

    Nothing here is stored but its digest."""
    with Keeper(spec) as keeper:
        address, name = keeper.address, keeper.create()
        try:
            need(address.client.identity, f"Proof Harness does not know which settings change the answers of {address.engine}")
            with closing(session(address.client.place(address, name))) as server:
                return server.identity()
        finally:
            keeper.drop(name)


def fill(env, values):
    def field(match):
        need(match[1] in values, f"unknown address field {match[0]}")
        return values[match[1]]

    env = {env: "{url}"} if isinstance(env, str) else env
    return {name: re.sub(r"\{([a-z_]+)\}", field, text) for name, text in env.items()}


if __name__ == "__main__":
    sys.exit(keep())
