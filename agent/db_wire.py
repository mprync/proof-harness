"""What every database client shares: the address, the socket, binding values into SQL and reading its requests."""
from copy import copy
from decimal import Decimal
import ipaddress
import json
import re
import socket
import ssl
from urllib.parse import parse_qsl, quote, unquote, urlsplit

if __package__:
    from .engines import ENGINES, client
else:
    from engines import ENGINES, client

MODES = ("disable", "prefer", "require", "verify-ca", "verify-full")


class DatabaseError(ValueError):
    """The message never holds an address or a password."""


def need(condition, message):
    if not condition:
        raise DatabaseError(message)


class Address:
    """A server address. Its parts are never printed: every error names the problem only."""

    def __init__(self, url, engine=None):
        try:
            parts = urlsplit(url)
            self.host, self.port = parts.hostname, parts.port
            options = dict(parse_qsl(parts.query, keep_blank_values=True, strict_parsing=bool(parts.query)))
        except ValueError:
            raise DatabaseError("the database address is not a valid URL") from None
        self.scheme = parts.scheme
        self.name(engine or self.scheme)
        need(self.scheme in self.client.SCHEMES and self.host,
             f"{self.engine} needs an address such as {self.client.SCHEMES[0]}://USER:PASSWORD@HOST:{self.client.PORT}")
        self.port = self.port or self.client.PORT
        self.user, self.password = unquote(parts.username or ""), unquote(parts.password or "")
        need((self.user or not self.client.LOGIN) and "\0" not in self.user + self.password,
             "the database address needs a user name")
        self.path, self.query = unquote(parts.path[1:]), parts.query
        # What starts every name of the run on a server that cannot keep databases apart, unless it has all of it.
        self.area, self.whole = "", False
        self.tls = options.get("sslmode") or ("prefer" if self.loopback() else "verify-full")
        need(self.tls in MODES, "sslmode must be one of " + ", ".join(MODES))
        self.roots = options.get("sslrootcert")

    def name(self, engine):
        need(engine in ENGINES, f"unknown database engine {engine!r}: expected one of {', '.join(ENGINES)}")
        self.engine, self.client = engine, client(engine)

    def but(self, **parts):
        """The same address with other parts."""
        other = copy(self)
        vars(other).update(parts)
        return other

    def loopback(self):
        if self.host == "localhost":
            return True
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return False

    def values(self, port=None):
        """What `env` may say of the address, in whatever form the application reads. A `port` is on this machine."""
        host = "127.0.0.1" if port else f"[{self.host}]" if ":" in self.host else self.host
        user, password = quote(self.user, safe=""), quote(self.password, safe="")
        login = user + (":" + password if password else "")
        port = str(port or self.port)
        url = (f"{self.scheme}://{login + '@' if login else ''}{host}:{port}"
               + (f"/{self.path}" if self.path or self.query else "") + (f"?{self.query}" if self.query else ""))
        return {"url": url, "host": host, "port": port, "name": self.area or self.path, "user": self.user,
                "password": self.password, "user_url": user, "password_url": password}

    def context(self):
        context = ssl.create_default_context(cafile=self.roots)
        if self.tls != "verify-full":
            context.check_hostname = False
        if not self.tls.startswith("verify"):
            context.verify_mode = ssl.CERT_NONE
        return context


LEVEL = rb"isolation\s+level\s+(read\s+(un)?committed|repeatable\s+read|serializable)"
SETTING = rb"set\s+(session\s+)?transaction\s+" + LEVEL + rb"|set\s+autocommit\s*=\s*[01]"
BEGINNING = (rb"(begin|start\s+transaction)(\s+(transaction|work))?(\s*,?\s+(read\s+(only|write)|" + LEVEL + rb"))*")


def private(*statements):
    """Statements that change only their own connection, as long as it has no transaction open."""
    return re.compile(rb"(?i)\s*(" + rb"|".join(statements) + rb")\s*;?\s*")


def words(text):
    """The start of a statement without its values, enough to tell one request from another."""
    return re.sub(rb"[^A-Za-z_]+", b"", text[:200])[:24]


class Order:
    """Read just enough of a connection to put its requests in order.

    `ready` is true once the application has signed in and `open` while a transaction may be."""

    PRIVATE = private(SETTING, BEGINNING)

    def __init__(self):
        self.ready, self.open, self.buffer = False, False, bytearray()

    def intercept(self, data):
        """An answer that the proxy gives itself, or None to pass the request on."""

    def harmless(self, data):
        """True if no other connection can notice this request."""
        return False

    def kind(self, data):
        """What sort of request this is, the same whenever the application repeats it."""
        return data[:1]

    def texts(self, data):
        """The SQL that these bytes make the server run now, and the SQL that a later request can run without sending it again."""
        return (), ()

    def answer(self, data):
        """Note what the server's answer says and return what the application may see of it."""
        return data


class Wire:
    """Exact reads over a socket that can turn on encryption half way."""

    def __init__(self, address, timeout):
        self.address = address
        try:
            self.stream = socket.create_connection((address.host, address.port), timeout)
        except OSError as exc:
            raise DatabaseError(f"could not reach the {address.engine} server: {exc.strerror or 'timed out'}") from None
        self.stream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.buffer = bytearray()

    def secure(self):
        # Bytes received before encryption could have been planted by someone else.
        need(not self.buffer, "the server sent data before encryption started")
        try:
            self.stream = self.address.context().wrap_socket(self.stream, server_hostname=self.address.host)
        except OSError as exc:
            raise DatabaseError(f"encryption failed: {getattr(exc, 'reason', None) or 'connection closed'}") from None

    def fill(self):
        try:
            data = self.stream.recv(65536)
        except OSError:
            raise DatabaseError("the database server did not answer in time") from None
        need(data, "the database server closed the connection")
        self.buffer += data

    def line(self):
        while (end := self.buffer.find(b"\r\n")) < 0:
            self.fill()
        return self.read(end + 2)[:-2]

    def read(self, count):
        while len(self.buffer) < count:
            self.fill()
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def send(self, data):
        try:
            self.stream.sendall(data)
        except OSError:
            raise DatabaseError("the database server closed the connection") from None

    def close(self):
        self.stream.close()


def bound(sql, args, quoted, literal):
    """Replace each ? outside quotes and comments with one value."""
    need(isinstance(sql, str), "a statement is SQL text")
    if not args:
        return sql
    values = iter(args)

    def fill(match):
        if match[0] != "?":
            return match[0]
        try:
            return literal(next(values))
        except StopIteration:
            raise DatabaseError("the statement has more ? than values") from None

    sql = re.sub(quoted + r"|--[^\n]*|/\*.*?\*/|\?", fill, sql, flags=re.S)
    need(next(values, fill) is fill, "the statement has fewer ? than values")
    return sql


class Rows:
    """How SQL engines read the one committed row that a scenario observes."""

    def read(self, query):
        need(isinstance(query, str) and query.lstrip().upper().startswith("SELECT "), "expected a SELECT observation")
        rows = self.query(query)
        need(len(rows) == 1, "expected exactly one committed row")
        return rows[0]


class Session(Rows):
    """One connection to a server that speaks SQL.

    An engine supplies the parts that `engines` lists, start() to sign in, run(sql) for its result sets,
    text(value) for a literal, batches(script), goodbye(), QUOTED for what may hide a ?, TRUE, FALSE, BEGIN
    and PATIENCE."""

    LOGIN, Order, WHOLE, identity = True, None, "never", None

    def __init__(self, address, timeout=20):
        self.address = address
        self.wire = Wire(address, timeout)
        try:
            self.start()
        except BaseException:
            self.wire.close()
            raise

    @staticmethod
    def place(address, name):
        """What the application signs in to."""
        return address.but(path=name)

    def patient(self):
        """Give up on a lock that is never freed."""
        self.run(self.PATIENCE)

    def literal(self, value):
        if value is None:
            return "NULL"
        if type(value) is bool:
            return self.TRUE if value else self.FALSE
        if isinstance(value, float):
            value = Decimal(repr(value))
        if type(value) in (int, Decimal):
            need(type(value) is int or value.is_finite(), "a number must be finite")
            # Without the brackets, a minus sign before a negative number starts a comment.
            return f"({value:f})" if type(value) is Decimal else f"({value})"
        if isinstance(value, (list, dict)):
            value = json.dumps(value, ensure_ascii=False)
        need(isinstance(value, str), "expected a JSON value")
        return self.text(value)

    def bind(self, sql, args):
        """Replace each ? outside quotes and comments with one exact literal."""
        return bound(sql, args, self.QUOTED, self.literal)

    def execute(self, sql, args=()):
        self.run(self.bind(sql, args))

    def query(self, sql, args=()):
        results = self.run(self.bind(sql, args))
        need(len(results) == 1, "expected one result set")
        return results[0]

    def apply(self, statements):
        """Run prepared changes in one transaction."""
        self.run(self.BEGIN)
        for sql, args in statements:
            self.execute(sql, args)
        self.run("COMMIT")

    def script(self, text):
        need(isinstance(text, str), "a schema entry is a file or SQL text")
        for batch in self.batches(text):
            if batch.strip():
                self.run(batch)

    def close(self):
        try:
            self.goodbye()
        except DatabaseError:
            pass
        finally:
            self.wire.close()
