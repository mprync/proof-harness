"""Listen to what the tests of a product say to a service or a database, through a proxy, and pass it on unchanged."""
from collections import deque
from contextlib import contextmanager
import json
import os
import re
import struct
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode, urlsplit

from ..db_http import HttpOrder, body, head
from ..db_postgres import PostgresOrder
from ..db_wire import DatabaseError
from ..manifest import require
from ..together import UNREADABLE, Proxy
from .suites import NAMES, PRIVATE, clean

KEPT = 20  # Round trips of one test.
ROWS = 5
WORD = re.compile(r"[A-Za-z_][\w-]*")
SAID = re.compile(r"([A-Za-z_][\w-]*)\W{0,3}[:=]")  # What gives a name a value.
LITERAL = re.compile(r"""[eE]?'(?:[^']|'')*'|\$(\w*)\$.*?\$\1\$|(?<![$\w])\d[\d.]*\b""", re.S)
NUMBERS, TRUTH, TEXTS = {20, 21, 23, 26}, 16, {18, 19, 25, 1042, 1043}


def secret(name):
    return NAMES.search(name) is not None


def hidden(value, name="", plain=False):
    """The value without what looks secret or personal. `plain` is text that nothing splits into fields."""
    if value is None or type(value) is bool:
        return value
    if secret(name):
        return {"left out": name[:40]}
    if isinstance(value, dict):
        fields = {clean(k): hidden(v, k) for k, v in list(value.items())[:40]}
        return {**fields, "more": len(value) - 40} if len(value) > 40 else fields
    if isinstance(value, list):
        return [hidden(v) for v in value[:ROWS]] + ([{"more": len(value) - ROWS}] if len(value) > ROWS else [])
    text = str(value)
    for why, pattern in PRIVATE:
        if pattern.search(text):
            return {"left out": why}
    if not isinstance(value, str):
        return value
    named = next((word for word in (WORD if plain else SAID).findall(text) if secret(word)), None)
    if named:
        return {"left out": f"text that names {named[:40]}"}
    return text if len(text) <= 300 else {"text": text[:300], "length": len(text)}


def content(message):
    """The body of an HTTP message."""
    fields, data = head(message)[1], body(message)
    if not data:
        return {}
    kind = fields.get("content-type", "")
    try:
        text = data.decode()
        if "json" in kind:
            return {"json": hidden(json.loads(text))}
        if "x-www-form-urlencoded" in kind:
            return {"form": {k: hidden(v, k) for k, v in parse_qsl(text, keep_blank_values=True)}}
        return {"text": hidden(text, plain=True)}
    except ValueError:
        return {"bytes": len(data)}


class Http:
    """Requests and answers. No header is kept."""

    def __init__(self):
        self.order = HttpOrder()

    def intercept(self, data):
        return None

    def requests(self, data):
        for request in self.order.requests(data):
            request.at = time.time()

    def answers(self, data):
        for answer, request, _ in self.order.answers(data):
            if request:
                method, address, _ = head(request.data)[0].split(" ", 2)
                url = urlsplit(address)
                query = [(k, v if isinstance(hidden(v, k), str) else "left-out") for k, v in parse_qsl(url.query, keep_blank_values=True)]
                path = "/".join(part if isinstance(hidden(part), str) else "left-out" for part in url.path.split("/"))
                yield request.at, dict(sent=f"{method} {path}" + (f"?{urlencode(query)}" if query else ""), **content(request.data),
                                       answer=dict(status=int(head(answer)[0].split(" ")[1]), **content(answer)))


class Postgres:
    """Statements with their values and rows. Nothing of the sign-in is kept."""

    def __init__(self):
        self.order, self.asked, self.told, self.started = PostgresOrder(), bytearray(), bytearray(), False
        self.statements, self.portals, self.columns, self.types = {}, {}, {}, {}
        self.described, self.waiting = deque(), deque()  # None in `waiting` is the end of one batch.
        self.last = ""

    def intercept(self, data):
        return None if self.started else self.order.intercept(data)

    @staticmethod
    def messages(buffer):
        while len(buffer) >= 5 and len(buffer) > (size := struct.unpack(">I", buffer[1:5])[0]):
            message = bytes(buffer[:1]), bytes(buffer[5:size + 1])
            del buffer[:size + 1]
            yield message

    def requests(self, data):
        self.asked += data
        if not self.started:
            if len(self.asked) < 4 or len(self.asked) < (size := struct.unpack(">I", self.asked[:4])[0]):
                return
            del self.asked[:size]
            self.started = True
        for kind, text in self.messages(self.asked):
            if kind == b"Q":
                self.waiting.append(self.statement(text[:-1].decode(), whole=True))
            elif kind == b"P":
                name, sql, types = text.split(b"\0", 2)
                self.types[name] = self.numbers(types)
                self.statements[name] = self.last = sql.decode()
                self.columns.pop(name, None)
            elif kind == b"D":
                name = text[1:-1]
                self.described.append(name if text[:1] == b"S" else self.portals.get(name, b""))
            elif kind == b"B":
                portal, name, rest = text.split(b"\0", 2)
                self.portals[portal] = name
                self.waiting.append(self.statement(self.statements.get(name, "?"), name=name, **self.bound(rest, self.types.get(name, ()))))
            elif kind == b"S":
                self.waiting.append(None)

    @staticmethod
    def statement(sql, name=None, whole=False, values=(), formats=()):
        return SimpleNamespace(at=time.time(), sql=sql, name=name, whole=whole, values=values, formats=formats, columns=[], rows=[], count=0, tags=[])

    @staticmethod
    def numbers(data):
        """The types of the values of a statement."""
        return struct.unpack_from(f">{struct.unpack('>h', data[:2])[0]}I", data, 2)

    @classmethod
    def bound(cls, data, types):
        """The values of a statement and the form that it wants its rows in."""
        at = 0

        def number(form):
            nonlocal at
            found = struct.unpack_from(form, data, at)[0]
            at += struct.calcsize(form)
            return found
        forms, values = [number(">h") for _ in range(number(">h"))], []
        for i in range(number(">h")):
            size = number(">i")
            part = None if size < 0 else data[at:at + size]
            at += max(size, 0)
            binary = forms[i if len(forms) > 1 else 0] if forms else 0
            values.append(cls.read(part, types[i] if i < len(types) else 0, binary))
        return dict(values=values, formats=[number(">h") for _ in range(number(">h"))])

    def answers(self, data):
        self.told += data
        for kind, text in self.messages(self.told):
            now = self.waiting[0] if self.waiting else None
            if kind == b"t" and self.described:
                self.types[self.described[0]] = self.numbers(text)
            elif kind in b"Tn" and not (now and now.whole):
                name = self.described.popleft() if self.described else b""
                self.columns[name] = self.described_as(text) if kind == b"T" else []
            elif kind == b"T":
                now.columns = self.described_as(text)
            elif kind == b"D" and now:
                now.count += 1
                if now.count <= ROWS:
                    now.rows.append(self.row(now, text))
            elif kind in b"CsI" and now:
                now.tags.append(text[:-1].decode() if kind == b"C" else "")
                if not now.whole:
                    yield self.trip(self.waiting.popleft())
            elif kind == b"E":
                parts = {part[:1]: part[1:].decode("utf-8", "replace") for part in text.split(b"\0") if part}
                yield self.trip(now or self.statement(self.last), f"{parts.get(b'C')} {parts.get(b'M')}")
                self.described.clear()  # The server skips the rest of the batch.
                if now:
                    now.sql = None  # Told already.
            elif kind == b"Z":
                while self.waiting:
                    done = self.waiting.popleft()
                    if done is None or done.whole:
                        if done and done.sql:
                            yield self.trip(done)
                        break

    @staticmethod
    def described_as(text):
        """The name and type of each column, and the form it comes in."""
        found, at = [], 2
        for _ in range(struct.unpack(">h", text[:2])[0]):
            end = text.index(b"\0", at)
            kind, form = struct.unpack_from(">6xI6xh", text, end + 1)
            found.append((text[at:end].decode(), kind, form))
            at = end + 19
        return found

    def row(self, now, text):
        columns, at, found = now.columns or self.columns.get(now.name, []), 2, {}
        for i in range(struct.unpack(">h", text[:2])[0]):
            size = struct.unpack_from(">i", text, at)[0]
            part = None if size < 0 else text[at + 4:at + 4 + size]
            at += 4 + max(size, 0)
            if i >= len(columns):
                found[f"column {i + 1}"] = {"left out": "the server did not say its name"}
                continue
            name, kind, form = columns[i]
            if now.formats:
                form = now.formats[i if len(now.formats) > 1 else 0]
            found[name] = hidden(self.read(part, kind, form), name)
        return found

    @staticmethod
    def read(part, kind, form):
        if part is None:
            return None
        if kind in NUMBERS:
            return int.from_bytes(part, "big", signed=True) if form else int(part)
        if kind == TRUTH:
            return part in (b"t", b"\1")
        return part.decode("utf-8", "replace") if not form or kind in TEXTS else {"binary": part[:40].hex()}

    @staticmethod
    def trip(now, error=None):
        named, sent = next((word for word in WORD.findall(now.sql) if secret(word)), None), now.sql
        if named or clean(sent) != sent:
            sent = clean(LITERAL.sub("'left out'", sent))
        found = dict(sent=" ".join(sent.split())[:600])
        if now.values:
            found["values"] = {"left out": f"values of a statement that names {named[:40]}"} if named else [hidden(v) for v in now.values]
        if now.rows:
            found["rows"] = now.rows + ([{"more": now.count - ROWS}] if now.count > ROWS else [])
        if error:
            found["error"] = hidden(error, plain=True)
        elif any(now.tags):
            found["answer"] = "; ".join(filter(None, now.tags))[:200]
        return now.at, found


SPEAKS = {"http": (Http, 80), "postgres": (Postgres, 5432), "postgresql": (Postgres, 5432)}


class Listener(Proxy):
    """Notes each round trip on its way through the proxy that `together` uses to order them."""

    def __init__(self, name, url):
        parts = urlsplit(url)
        require(parts.scheme in SPEAKS and parts.hostname, f"{name} must hold an http:// or postgres:// address to listen to: "
                                                           "other protocols and encrypted ones are not read")
        self.name, (made, port) = name, SPEAKS[parts.scheme]
        self.trips, self.unread = [], 0
        super().__init__(SimpleNamespace(host=parts.hostname, port=parts.port or port, client=SimpleNamespace(Order=made)), None)
        login = parts.netloc.rpartition("@")[0]
        self.url = parts._replace(netloc=(login + "@" if login else "") + f"127.0.0.1:{self.port}").geturl()

    def requests(self, link, data):
        if reply := link.reader.intercept(data):
            link.client.sendall(reply)
            return
        self.note(link, link.reader.requests, data)
        link.server.sendall(data)

    def answers(self, link, data):
        self.note(link, link.reader.answers, data)
        link.client.sendall(data)

    def note(self, link, read, data):
        """What cannot be read is counted, and passes all the same."""
        if link.blind:
            return
        with self.turn:
            try:
                for at, trip in read(data) or ():
                    self.trips.append((at, dict(to=self.name, **trip)))
            except (DatabaseError, *UNREADABLE):
                link.blind = True
                self.unread += 1


@contextmanager
def listening(names):
    listeners = []
    try:
        for name in names:
            require(os.environ.get(name), f"{name} is not set, so there is no address to listen to")
            listeners.append(Listener(name, os.environ[name]))
        yield listeners
    finally:
        for listener in listeners:
            listener.close()


def shared(listeners, tests):
    """The round trips of each test, and what has to be said about the rest."""
    found, lost, notes = {}, 0, []
    for at, trip in sorted((t for each in listeners for t in each.trips), key=lambda t: t[0]):
        during = list(tests) if len(tests) == 1 else [n for n, t in tests.items() if t.when and t.when[0] <= at <= t.when[1]]
        if len(during) == 1:
            found.setdefault(during[0], []).append(trip)
        else:
            lost += 1
    if lost:
        notes.append(f"{lost} round trips happened while no test ran or while several did, so they are not shown")
    for each in listeners:
        if each.unread:
            notes.append(f"{each.unread} connections to {each.name} could not be read to their end, so their round trips are not all shown")
        elif not each.trips:
            notes.append(f"no round trip went through {each.name}: the tests do not use the address that it holds")
    return {name: list({json.dumps(t): t for t in mine}.values())[:KEPT] for name, mine in found.items()}, notes
