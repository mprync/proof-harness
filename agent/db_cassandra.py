"""CQL's own binary protocol, version 4, for Cassandra, ScyllaDB and servers like them."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import ipaddress
import re
import struct
import uuid

if __package__:
    from .db_store import ENCRYPTED, Frames, Request, for_application, statements
    from .db_wire import DatabaseError, Session, need, words
else:
    from db_store import ENCRYPTED, Frames, Request, for_application, statements
    from db_wire import DatabaseError, Session, need, words

ERROR, STARTUP, READY, AUTHENTICATE, OPTIONS, QUERY, RESULT, PREPARE, EXECUTE, REGISTER, BATCH, CHALLENGE, ANSWER, SUCCESS = (
    0, 1, 2, 3, 5, 7, 8, 9, 10, 11, 13, 14, 15, 16)
ONE = 1
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def whole(raw):
    return int.from_bytes(raw, "big", signed=True)


def double(raw):
    return struct.unpack(">d", raw)[0]


def single(raw):
    """The shortest number that is this 32-bit float, because Python would show the digits of a 64-bit one."""
    value, = struct.unpack(">f", raw)
    shorter = (float(f"{value:.{digits}g}") for digits in range(6, 9))
    return next((short for short in shorter if struct.pack(">f", short) == raw), value)


def moment(raw):
    milliseconds = whole(raw)
    try:
        return (EPOCH + timedelta(milliseconds=milliseconds)).strftime("%Y-%m-%d %H:%M:%S.") + f"{milliseconds % 1000:03}+0000"
    except OverflowError:
        need(False, "a timestamp is outside the years 1 to 9999")


def day(raw):
    return (date(1970, 1, 1) + timedelta(days=int.from_bytes(raw, "big") - 2**31)).isoformat()


def clock(raw):
    seconds, rest = divmod(whole(raw), 10**9)
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}.{rest:09}"


def duration(raw):
    parts, at = [], 0
    for _ in range(3):
        extra = 0
        while extra < 8 and raw[at] << extra & 0x80:
            extra += 1
        number = int.from_bytes(raw[at:at + extra + 1], "big") & (1 << 7 * (extra + 1) + (extra == 8)) - 1
        parts.append(number >> 1 ^ -(number & 1))
        at += extra + 1
    months, days, nanoseconds = parts
    sign = "-" if min(parts) < 0 else ""
    return f"{sign}{abs(months)}mo{abs(days)}d{abs(nanoseconds)}ns"


READ = {1: bytes.decode, 2: whole, 3: lambda raw: "0x" + raw.hex(), 4: lambda raw: raw != b"\0", 5: whole,
        6: lambda raw: Decimal(whole(raw[4:])).scaleb(-whole(raw[:4])), 7: double, 8: single, 9: whole,
        0x0B: moment, 0x0C: lambda raw: str(uuid.UUID(bytes=raw)), 0x0D: bytes.decode, 0x0E: whole,
        0x0F: lambda raw: str(uuid.UUID(bytes=raw)), 0x10: lambda raw: str(ipaddress.ip_address(raw)), 0x11: day,
        0x12: clock, 0x13: whole, 0x14: whole, 0x15: duration}


class Reader:
    """Reads the parts of one message in turn."""

    def __init__(self, raw):
        self.raw, self.at = raw, 0

    def take(self, size):
        need(0 <= size <= len(self.raw) - self.at, "invalid CQL message")
        self.at += size
        return self.raw[self.at - size:self.at]

    def int(self):
        return whole(self.take(4))

    def short(self):
        return int.from_bytes(self.take(2), "big")

    def string(self):
        return self.take(self.short()).decode()

    def value(self):
        size = self.int()
        return None if size < 0 else self.take(size)

    def kind(self):
        """A function that reads one value of the column type described here."""
        kind = self.short()
        if kind == 0:
            name = self.string().partition("(")[0].rpartition(".")[2]
            need(name == "DurationType", f"a value of type {name} cannot be read: leave its column out")
            return duration
        if kind in (0x20, 0x22):
            item = self.kind()
            return lambda raw: items(raw, item)
        if kind == 0x21:
            key, value = self.kind(), self.kind()
            return lambda raw: pairs(raw, key, value)
        if kind == 0x30:
            self.string(), self.string()
            fields = [(self.string(), self.kind()) for _ in range(self.short())]
            return lambda raw: dict(zip([name for name, _ in fields], parts(raw, [kind for _, kind in fields])))
        if kind == 0x31:
            kinds = [self.kind() for _ in range(self.short())]
            return lambda raw: parts(raw, kinds)
        need(kind in READ, f"a CQL value of type {kind} cannot be read")
        return READ[kind]


def cell(raw, kind):
    return None if raw is None else kind(raw)


def items(raw, kind):
    reader = Reader(raw)
    return [cell(reader.value(), kind) for _ in range(reader.int())]


def pairs(raw, key, value):
    reader, found = Reader(raw), {}
    for _ in range(reader.int()):
        name = key(reader.value())
        found[name if isinstance(name, str) else str(name)] = cell(reader.value(), value)
    return found


def parts(raw, kinds):
    reader = Reader(raw)
    # A field that was added to the type later is missing at the end.
    return [cell(reader.value(), kind) if reader.at < len(raw) else None for kind in kinds]


def long_string(text):
    raw = text.encode()
    return struct.pack(">i", len(raw)) + raw


def string_map(values):
    body = struct.pack(">H", len(values))
    for part in (part for pair in values.items() for part in pair):
        body += struct.pack(">H", len(part)) + part.encode()
    return body


class CassandraOrder(Frames):
    SHARED = True

    def request_size(self, data):
        return frame_size(data, 9 if data[0] & 127 < 5 else None)

    def answer_size(self, data):
        return frame_size(data, 9)

    def requests(self, data):
        if not self.asked and not self.sent and data[0] & 127 > 4 and data[:2] != ENCRYPTED:
            # Version 5 packs several requests together. Saying what a version 4 server says makes a client step down.
            text = (b"Invalid or unsupported protocol version (%d); the lowest supported version is 3 and the greatest is 4"
                    % (data[0] & 127))
            body = struct.pack(">iH", 0x000A, len(text)) + text
            self.reply = b"\x84\0" + data[2:4] + b"\0" + struct.pack(">i", len(body)) + body
            return
        yield from super().requests(data)

    def request(self, data):
        stream, code = data[2:4], data[4]
        need(not data[1] & 1, "together cannot read compressed requests: turn compression off in the client")
        kind = bytes([code])
        several = code == BATCH and int.from_bytes(data[10:12], "big") > 1
        if code in (QUERY, PREPARE):
            text = data[13:13 + whole(data[9:13])]
            kind += words(text)
            several = re.match(rb"(?i)\s*begin\s+((un)?logged\s+|counter\s+)?batch\b", text) is not None
            if code == PREPARE or b" system" in text.lower().split(b"where")[0] and text.lstrip()[:6].upper() == b"SELECT":
                kind = None
        elif code not in (EXECUTE, BATCH):
            kind = None
        return Request(data, kind, stream=stream, several="the statements of one batch" if several else None)

    def match(self, answer):
        found = next((request for request in self.sent if request.stream == answer[2:4]), None)
        if found:
            self.sent.remove(found)
        return found  # The server also tells about nodes and tables that changed.

    def refused(self, request, answer):
        """A conditional change that found something else says so in its first column."""
        return request.kind is not None and answer[4] == RESULT and b"\0\x09[applied]\0\x04" in answer \
            and result(answer[9:])[0][0] is False


def frame_size(data, head):
    need(head, "together cannot order this version of CQL's protocol: use version 4 in the client")
    size = head + whole(data[head - 4:head]) if len(data) >= head else 0
    return size if head <= size <= len(data) else None


def result(body):
    """The rows of a result, or None if it has none."""
    return rows(Reader(body))[0]


def rows(reader):
    if reader.int() != 2:
        return None, None
    flags, columns = reader.int(), reader.int()
    more = reader.value() if flags & 2 else None
    if flags & 1:
        reader.string(), reader.string()
    kinds = []
    for _ in range(columns):
        if not flags & 1:
            reader.string(), reader.string()
        reader.string()
        kinds.append(reader.kind())
    return [tuple(cell(reader.value(), kind) for kind in kinds) for _ in range(reader.int())], more


class Cassandra(Session):
    SCHEMES, PORT, Order, LOGIN = ("cassandra", "scylladb", "cassandras"), 9042, CassandraOrder, False
    QUOTED = r"""'(?:[^']|'')*'|"[^"]*"|\$\$.*?\$\$|//[^\n]*"""
    TRUE, FALSE = "true", "false"

    def start(self):
        if self.address.scheme == "cassandras":
            self.wire.secure()
        else:
            need(self.address.loopback() or self.address.tls == "disable",
                 "the server is not on this machine: use an encrypted address")
        code, reader = self.ask(STARTUP, string_map({"CQL_VERSION": "3.0.0"}))
        if code == AUTHENTICATE:
            need(self.address.user, "the server needs a user name and password")
            secret = b"\0" + self.address.user.encode() + b"\0" + self.address.password.encode()
            code, _ = self.ask(ANSWER, struct.pack(">i", len(secret)) + secret)
            need(code == SUCCESS, "the server offers no supported sign-in method")
        else:
            need(code == READY, "unexpected CQL message")
        if self.address.path:
            self.run(f'USE "{self.address.path}"')

    @staticmethod
    def place(address, name):
        return address.but(path=name, query=for_application(address))

    def ask(self, code, body):
        self.wire.send(struct.pack(">BBHBi", 4, 0, 0, code, len(body)) + body)
        version, flags, _, code, size = struct.unpack(">BBhBi", self.wire.read(9))
        need(version == 0x84 and 0 <= size <= 1 << 28 and not flags & 3, "unexpected CQL message")
        reader = Reader(self.wire.read(size))
        if flags & 8:
            for _ in range(reader.short()):
                reader.string()
        if code == ERROR:
            number = reader.int()
            raise DatabaseError(f"CQL {number & 0xFFFF:04x}: {reader.string()}")
        return code, reader

    def run(self, cql):
        found, more = [], b""
        while more is not None:
            # A page at a time, and only what this one server has stored.
            paging = struct.pack(">i", len(more)) + more if more else b""
            body = long_string(cql) + struct.pack(">HBi", ONE, 0x04 | (0x08 if more else 0), 5000) + paging
            code, reader = self.ask(QUERY, body)
            need(code == RESULT, "unexpected CQL message")
            page, more = rows(reader)
            if page is None:
                return []
            found += page
        return [found]

    def text(self, value):
        return "'" + value.replace("'", "''") + "'"

    def literal(self, value):
        written = super().literal(value)
        return written if isinstance(value, str) else written.strip("()")  # CQL takes no brackets round a number.

    def apply(self, statements):
        """One at a time: Cassandra has no transactions."""
        for cql, args in statements:
            self.execute(cql, args)

    def batches(self, script):
        return statements(script, self.QUOTED)

    def patient(self):
        """CQL has no locks. A conditional change says at once that it did not apply."""

    def protect(self):
        """A read is a SELECT, which cannot change anything."""

    def waiting(self):
        return 0

    def names(self):
        try:
            self.query("SELECT version FROM system.versions")
            return ["scylladb"]
        except DatabaseError:
            return ["cassandra"]

    @staticmethod
    def create(admin, name):
        admin.run(f"CREATE KEYSPACE \"{name}\" WITH replication = {{'class': 'SimpleStrategy', 'replication_factor': 1}}")

    @staticmethod
    def drop(admin, name):
        admin.run(f'DROP KEYSPACE IF EXISTS "{name}"')

    def goodbye(self):
        pass
