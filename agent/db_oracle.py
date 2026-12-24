"""Oracle's network protocol: TNS packets that carry the two-task messages of a signed-in session.

Every run gets a user of its own, because in Oracle a schema is a user."""
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import hmac
import re
import secrets
import struct

if __package__:
    from .db_aes import decrypt, encrypt
    from .db_wire import DatabaseError, Order, Session, need, words
    from .manifest import parse_value
else:
    from db_aes import decrypt, encrypt
    from db_wire import DatabaseError, Order, Session, need, words
    from manifest import parse_value

CONNECT, ACCEPT, REFUSE, REDIRECT, DATA, RESEND, MARKER = 1, 2, 4, 5, 6, 11, 12
PROTOCOL, TYPES, CALL, FAILED, HEADER, ROW, RESULT, STATUS = 1, 2, 3, 4, 6, 7, 8, 9
WARNED, DESCRIBED, FIRST, REPEATED, NEWS = 15, 16, 17, 21, 23
SIGN_IN, SIGN_ON, EXECUTE, FETCH, CLOSE, SIGN_OFF = 0x73, 0x76, 94, 5, 105, 9
PARSE, RUN, ROWS, COMMIT, DEFINE, PLAIN = 1, 0x20, 0x40, 0x100, 0x10, 0x8000
VERSION, UNIT, UTF8, LIMIT = 318, 8192, 873, 0x7FFFFFFF
TEXT, NUMBER, LONG, DATE, RAW, LONG_RAW, CHAR = 1, 2, 8, 12, 23, 24, 96
FLOAT, DOUBLE, CLOB, BLOB, JSON, STAMP, ZONED, LOCAL, BOOLEAN = 100, 101, 112, 113, 119, 180, 181, 231, 252
LARGE = {CLOB: LONG, BLOB: LONG_RAW}
NO_MORE_ROWS, SPEEDY = 1403, b"AUTH_PBKDF2_SPEEDY_KEY"
FIELDS = 17  # The newest field version this client reads: 23.1, the first with BOOLEAN.
# What this client can do, by position.
ABLE = {0: 6, 4: 0xEA, 7: FIELDS, 8: 1, 9: 1, 15: 0x29, 16: 0x90, 17: 3, 18: 7, 19: 3, 21: 1, 23: 0x01, 26: 4, 27: 1,
        31: 0x10, 34: 12, 35: 0x20, 37: 0xB0, 39: 8}
RUNTIME = {0: 2, 6: 5}


def table(places, size):
    return bytes(places.get(i, 0) for i in range(size))


def number(value):
    """An integer with its length in front."""
    raw = value.to_bytes((value.bit_length() + 7) // 8)
    raw = raw.rjust({3: 4, 5: 8, 6: 8, 7: 8}.get(len(raw), len(raw)), b"\0")
    return bytes([len(raw)]) + raw


def chunk(data):
    if len(data) <= 252:
        return bytes([len(data)]) + data
    parts = (data[i:i + 32767] for i in range(0, len(data), 32767))
    return b"\xfe" + b"".join(number(len(part)) + part for part in parts) + b"\0"


def pair(name, value, flags=0):
    return b"".join(number(len(part)) + (chunk(part) if part else b"") for part in (name, value)) + number(flags)


class Reader:
    """A message that may still be arriving."""

    def __init__(self, more):
        self.data, self.at, self.more = bytearray(), 0, more

    def take(self, count):
        while len(self.data) - self.at < count:
            self.data += self.more()
        self.at += count
        return bytes(self.data[self.at - count:self.at])

    def byte(self):
        return self.take(1)[0]

    def number(self):
        size = self.byte()
        value = int.from_bytes(self.take(size & 0x7F))
        return -value if size & 0x80 else value

    def skip(self, numbers):
        for _ in range(numbers):
            self.number()

    def chunk(self):
        size = self.byte()
        if size == 0xFF:
            return b""
        if size != 0xFE:
            return self.take(size)
        parts = []
        while size := self.number():
            parts.append(self.take(size))
        return b"".join(parts)

    def sized(self):
        """Bytes that are left out when there are none."""
        return self.chunk() if self.number() else b""


def exact(raw, scale):
    """A NUMBER: base 100 with an exponent in front."""
    if raw == b"\x80":
        digits, power, sign = "0", 0, ""
    elif raw[0] & 0x80:
        digits, power, sign = "".join(f"{b - 1:02}" for b in raw[1:]), (raw[0] - 193) * 2 + 2, ""
    else:
        body = raw[1:-1] if raw[-1] == 102 else raw[1:]
        digits, power, sign = "".join(f"{101 - b:02}" for b in body), (62 - raw[0]) * 2 + 2, "-"
    value = Decimal(f"{sign}{digits}E{power - len(digits)}")
    if value == value.to_integral_value() and scale in (0, -127):
        return int(value)
    whole, _, part = f"{value:f}".partition(".")
    part = part.rstrip("0").ljust(max(scale, 0), "0")
    return Decimal(f"{whole}.{part}" if part else whole)


def floating(raw):
    raw = bytes([raw[0] & 0x7F, *raw[1:]]) if raw[0] & 0x80 else bytes(b ^ 0xFF for b in raw)
    return struct.unpack(">f" if len(raw) == 4 else ">d", raw)[0]


def moment(kind, raw):
    """A date or time as text. A time with a zone travels as UTC and its offset."""
    year = (raw[0] - 100) * 100 + raw[1] - 100
    need(year > 0, "a date is before the year 1: use TO_CHAR")
    at = datetime(year, raw[2], raw[3], raw[4] - 1, raw[5] - 1, raw[6] - 1)
    zone = ""
    if kind == ZONED:
        need(not raw[11] & 0x80, "a time has a zone with a name: use SYS_EXTRACT_UTC or TO_CHAR")
        offset = (raw[11] - 20) * 60 + raw[12] - 60
        at += timedelta(minutes=offset)
        zone = f"{'-' if offset < 0 else '+'}{abs(offset) // 60:02}:{abs(offset) % 60:02}"
    part = f".{int.from_bytes(raw[7:11]):09}".rstrip("0") if any(raw[7:11]) else ""
    return at.isoformat(" ") + part + zone


class Column:
    def __init__(self, reply, fields):
        self.kind = reply.byte()
        reply.take(2)
        self.scale = reply.number()
        self.size = reply.number()
        reply.skip(2)
        reply.sized()
        reply.skip(2)
        self.form = reply.byte()
        reply.skip(2 if fields >= 8 else 1)
        reply.take(2)
        self.name = reply.sized().decode()
        reply.sized()
        reply.sized()
        reply.skip(2)
        if fields >= 17:
            reply.sized()
            reply.sized()

    def raw(self, reply):
        if not self.size and self.kind not in (LONG, LONG_RAW):
            return b""  # Such as the text NULL: nothing travels.
        raw = reply.sized() if self.kind in LARGE else reply.chunk()
        if self.kind in (LONG, LONG_RAW):
            reply.skip(2)
        return raw

    def value(self, raw):
        if not raw:
            return None
        if self.kind in (TEXT, CHAR, LONG):
            return raw.decode("utf-16-be" if self.form == 2 else "utf-8")
        if self.kind == NUMBER:
            return exact(raw, self.scale)
        if self.kind in (FLOAT, DOUBLE):
            return floating(raw)
        if self.kind in (DATE, STAMP, ZONED, LOCAL):
            return moment(self.kind, raw)
        if self.kind == BOOLEAN:
            return raw[-1] == 1
        need(self.kind in (RAW, LONG_RAW), f"column {self.name} has a type Proof Harness cannot read: "
                                           "use TO_CHAR or CAST it to a number, varchar2 or raw")
        return raw


RIGHTS = ("CREATE SESSION, ALTER SESSION, CREATE TABLE, CREATE VIEW, CREATE SEQUENCE, CREATE PROCEDURE, CREATE TRIGGER, "
          "CREATE TYPE, CREATE SYNONYM, CREATE MATERIALIZED VIEW, CREATE JOB, UNLIMITED TABLESPACE")
BLOCK = re.compile(r"(?is)(?:\s|--[^\n]*\n|/\*.*?\*/)*(?:DECLARE|BEGIN|CREATE\s+(?:OR\s+REPLACE\s+)?"
                   r"(?:(?:NON)?EDITIONABLE\s+)?(?:FUNCTION|LIBRARY|PACKAGE|PROCEDURE|TRIGGER|TYPE))\b")


def spelt(sql, columns):
    """The same query with its JSON columns as text."""
    names = [f"c{i}" for i in range(len(columns))]
    chosen = (f"JSON_SERIALIZE({name} RETURNING CLOB) AS json_{name}" if column.kind == JSON else name
              for name, column in zip(names, columns))
    return f"WITH q({', '.join(names)}) AS ({sql}\n) SELECT {', '.join(chosen)} FROM q"


class Answer:
    def __init__(self):
        self.columns, self.rows, self.cursor, self.more = [], [], 0, False

    def describe(self, reply, fields):
        reply.number()
        if count := reply.number():
            reply.byte()
        self.columns, self.more = [Column(reply, fields) for _ in range(count)], True
        reply.sized()
        reply.skip(4)
        reply.sized()

    def row(self, reply, repeated):
        """A clear bit says that a value is the same as in the row before."""
        self.rows.append(tuple(
            column.raw(reply) if repeated is None or repeated[i // 8] >> i % 8 & 1 else self.rows[-1][i]
            for i, column in enumerate(self.columns)))


class OracleOrder(Order):
    """Clients write their integers in different ways, so this looks only for the statement itself.

    Whether a transaction is open cannot be told from that. A commit after the response is therefore an error."""

    PRIVATE = re.compile(rb"(?i)set\s+transaction\s+isolation\s+level\s+read\s+committed\s*")
    WORD = re.compile(rb"(?i)(?:select|with|insert|update|delete|merge|begin|declare|call|commit|rollback|savepoint|set|"
                      rb"alter|create|drop|truncate|lock)\b")
    signing = False

    def __init__(self):
        super().__init__()
        self.open = None

    def intercept(self, data):
        self.signing = self.signing or data[10:12] == bytes([CALL, SIGN_IN])

    @classmethod
    def statement(cls, data):
        found = cls.WORD.search(data, 11)
        if not found:
            return b""
        at = found.start()
        return data[at:at + data[at - 1]]

    def harmless(self, data):
        """Only a message by itself, whose statement is all the text it has."""
        if len(data) != int.from_bytes(data[:4]):
            return False
        return (data[4] == MARKER or data[10:12] == bytes([CALL, SIGN_OFF])
                or self.PRIVATE.fullmatch(self.statement(data)) is not None and len(self.WORD.findall(data, 11)) == 1)

    def kind(self, data):
        return words(self.statement(data)) or (data[10:12] if data[10:11] == bytes([CALL]) else b"call")

    def texts(self, data):
        """The rest of the message from its first statement on. A client can run that again without sending it."""
        found = self.WORD.search(data, 11)
        text = [re.split("[\0-\x08]", data[found.start():].decode("latin-1"))[0]] if found else []
        return text, text

    def answer(self, data):
        self.ready = self.ready or self.signing
        return data


class Oracle(Session):
    SCHEMES, PORT, Order = ("oracle",), 1521, OracleOrder
    OTHERS = "SELECT username FROM all_users WHERE oracle_maintained = 'N'"
    QUOTED = r"""[qQ]'(?:\[.*?\]|\{.*?\}|\(.*?\)|<.*?>|([^\s\[{(<]).*?\1)'|'(?:[^']|'')*'|"[^"]*\""""
    TRUE, FALSE = "TRUE", "FALSE"
    # Without this, every statement commits.
    BEGIN, PATIENCE = "SET TRANSACTION ISOLATION LEVEL READ COMMITTED", "ALTER SESSION SET DDL_LOCK_TIMEOUT = 10"

    def start(self):
        self.wide, self.sequence, self.finished, self.manual, self.watcher = False, 0, [], False, None
        service = self.address.path
        need(re.fullmatch(r"[\w.$#-]+", service), "an Oracle address ends with the service: oracle://USER:PASSWORD@HOST/SERVICE")
        if self.address.tls not in ("disable", "prefer"):
            self.wire.secure()
        self.greet(f"(DESCRIPTION=(CONNECT_DATA=(SERVICE_NAME={service})(CID=(PROGRAM=proof-harness)(HOST=proof-harness)"
                   f"(USER=proof-harness)))(ADDRESS=(PROTOCOL=tcp)(HOST={self.address.host})(PORT={self.address.port})))")
        self.agree()
        self.login()

    # Packets

    def packet(self, kind, body):
        size = len(body) + 8
        self.wire.send(struct.pack(">IBxxx" if self.wide else ">HxxBxxx", size, kind) + body)

    def receive(self):
        head = self.wire.read(8)
        size = struct.unpack(">I", head[:4])[0] if self.wide else struct.unpack(">H", head[:2])[0]
        return head[4], self.wire.read(size - 8)

    def greet(self, target):
        target = target.encode()
        apart = len(target) > 230
        head = struct.pack(">10HIBB24xII8x", VERSION, 300, 0, UNIT, 65535, 0x4F98, 0, 1, len(target), 74, 0,
                           0x84, 0x84, UNIT, 65535)
        for _ in range(3):
            self.packet(CONNECT, head + (b"" if apart else target))
            if apart:
                self.packet(DATA, bytes(2) + target)
            kind, body = self.receive()
            if kind != RESEND:
                break
        if kind == REFUSE:
            code = re.search(rb"\(ERR=(\d+)\)", body)
            need(False, "Oracle refused the connection: " + (f"TNS-{int(code[1]):05}" if code else "no reason given"))
        need(kind != REDIRECT, "the Oracle listener sends clients to another address: use that one")
        need(kind == ACCEPT, "the server does not speak Oracle's protocol")
        version = struct.unpack(">H", body[:2])[0]
        need(version >= 315, "the Oracle server is too old: 12.2 or later is needed")
        self.wide = True

    def send(self, message):
        room = UNIT - 10
        for at in range(0, len(message), room):
            self.packet(DATA, bytes(2) + message[at:at + room])

    def more(self):
        while True:
            kind, body = self.receive()
            if kind == DATA:
                return body[2:]
            need(kind == MARKER, "unexpected Oracle packet")
            # The server gave up on the call. What it has to say follows once both sides have reset.
            self.packet(MARKER, b"\1\0\2")
            while kind != MARKER or body[2] != 2:
                kind, body = self.receive()

    def call(self, function, body):
        """Start one call. Cursors that are no longer needed travel with it."""
        before = b""
        if self.finished:
            before = self.head(FIRST, CLOSE) + b"\1" + number(len(self.finished)) + b"".join(map(number, self.finished))
            self.finished = []
        self.send(before + self.head(CALL, function) + body)
        return Reader(self.more)

    def head(self, kind, function):
        self.sequence = self.sequence % 255 + 1
        return bytes([kind, function, self.sequence])

    # Signing in

    def agree(self):
        """Settle on UTF-8, on what both sides can do and on how values travel."""
        self.send(b"\1\6\0proof_harness\0")
        reply = Reader(self.more)
        need(reply.byte() == PROTOCOL, "unexpected Oracle greeting")
        reply.take(2)
        while reply.byte():
            pass
        character_set = int.from_bytes(reply.take(2), "little")
        need(character_set == UTF8, "the Oracle database must use the character set AL32UTF8")
        reply.byte()
        reply.take(5 * int.from_bytes(reply.take(2), "little"))
        reply.take(int.from_bytes(reply.take(2)))
        self.fields = min(reply.chunk()[7], FIELDS)
        reply.chunk()
        # Every type travels as itself and every integer in as few bytes as it needs.
        same = b"".join(struct.pack(">4H", kind, kind, 10 if kind in (NUMBER, DATE) else 1, 0) for kind in range(1, 671))
        self.send(b"\2" + struct.pack("<HHB", UTF8, UTF8, 3) + chunk(table(ABLE, 45)) + chunk(table(RUNTIME, 11))
                  + same + bytes(2))
        reply = Reader(self.more)
        need(reply.byte() == TYPES, "unexpected Oracle reply")
        while int.from_bytes(reply.take(2)):
            if int.from_bytes(reply.take(2)):
                reply.take(4)

    def facts(self, function, mode, pairs):
        user = self.address.user.encode()
        reply = self.call(function, b"\1" + number(len(user)) + number(mode) + b"\1" + number(len(pairs)) + b"\1\1"
                          + chunk(user) + b"".join(pairs))
        found = {}
        while True:
            kind = reply.byte()
            if kind == RESULT:
                for _ in range(reply.number()):
                    name, value = reply.sized().decode(), reply.sized()
                    found[name] = value.decode()
                    found[name + "?"] = reply.number()
            elif self.other(kind, reply):
                return found

    def login(self):
        found = self.facts(SIGN_ON, 1, [pair(b"AUTH_TERMINAL", b"unknown"), pair(b"AUTH_PROGRAM_NM", b"proof-harness"),
                                        pair(b"AUTH_MACHINE", b"proof-harness"), pair(b"AUTH_PID", b"1"),
                                        pair(b"AUTH_SID", b"proof-harness")])
        need(found.get("AUTH_VFR_DATA?") == 0x4815,
             "this Oracle account has no 12c password verifier: set its password again")
        password, salt = self.address.password.encode(), bytes.fromhex(found["AUTH_VFR_DATA"])

        def stretch(secret, salt, rounds, size):
            return hashlib.pbkdf2_hmac("sha512", secret, salt, int(found[rounds]), size)

        stretched = stretch(password, salt + SPEEDY, "AUTH_PBKDF2_VGEN_COUNT", 64)
        known = hashlib.sha512(stretched + salt).digest()[:32]
        theirs = decrypt(known, bytes.fromhex(found["AUTH_SESSKEY"]))
        ours = secrets.token_bytes(len(theirs))
        both = (ours[:32] + theirs[:32]).hex().upper().encode()
        key = stretch(both, bytes.fromhex(found["AUTH_PBKDF2_CSK_SALT"]), "AUTH_PBKDF2_SDER_COUNT", 32)

        def sealed(data):
            return encrypt(key, secrets.token_bytes(16) + data).hex().upper().encode()

        found = self.facts(SIGN_IN, 0x101, [
            pair(b"AUTH_SESSKEY", encrypt(known, ours).hex().upper().encode()[:64], 1),
            pair(SPEEDY, sealed(stretched)[:160]), pair(b"AUTH_PASSWORD", sealed(password)),
            pair(b"SESSION_CLIENT_CHARSET", b"873"), pair(b"SESSION_CLIENT_DRIVER_NAME", b"proof-harness"),
            pair(b"SESSION_CLIENT_VERSION", b"1"),
            pair(b"AUTH_ALTER_SESSION", b"ALTER SESSION SET TIME_ZONE='+00:00'\0", 1)])
        proof = decrypt(key, bytes.fromhex(found.get("AUTH_SVR_RESPONSE", "")))
        need(hmac.compare_digest(proof[16:32], b"SERVER_TO_CLIENT"), "the server could not prove that it knows the password")
        if int(found["AUTH_VERSION_NO"]) >> 24 < 23:
            self.TRUE, self.FALSE = "1", "0"  # There was no BOOLEAN before.

    # Statements

    def text(self, value):
        need("\0" not in value, "Oracle text cannot hold a zero character")
        raw, parts = value.encode(), []
        while raw:
            end = min(len(raw), 4000)
            while end < len(raw) and raw[end] & 0xC0 == 0x80:
                end -= 1
            parts.append("'" + raw[:end].decode().replace("'", "''") + "'")
            raw = raw[end:]
        return "||".join(f"TO_CLOB({part})" for part in parts) if len(parts) > 1 else (parts or ["''"])[0]

    def run(self, sql):
        """The result set of one statement, if it has one."""
        words = [word.upper() for word in re.match(r"(?:\s|--[^\n]*\n|/\*.*?\*/|\()*(\w*)\s*(\w*)", sql, re.S).groups()]
        select, ends = words[0] in ("SELECT", "WITH"), words[0] in ("COMMIT", "ROLLBACK")
        if words == ["SET", "TRANSACTION"]:
            self.manual = True
        keep = 0 if self.manual or select or ends else COMMIT
        answer = Answer()
        try:
            self.answer(self.execution(sql, PARSE | RUN | PLAIN | (ROWS if select else 0) | keep, select), answer)
            if ends:
                self.manual = False
            return [self.rows(sql, answer)] if select else []
        finally:
            if answer.cursor:
                self.finished.append(answer.cursor)

    def rows(self, sql, answer):
        columns = answer.columns
        if any(column.kind == JSON for column in columns):
            rows, = self.run(spelt(sql, columns))
            return [tuple(parse_value(value.encode(), Decimal) if column.kind == JSON and value is not None else value
                          for value, column in zip(row, columns)) for row in rows]
        if any(column.kind in LARGE for column in columns):
            # Ask again for the values themselves instead of for something to fetch them with.
            for column in columns:
                column.kind = LARGE.get(column.kind, column.kind)
                column.size = LIMIT if column.kind in (LONG, LONG_RAW) else column.size
            answer.rows.clear()
            answer.more = True
            self.answer(self.execution("", DEFINE | ROWS | PLAIN, True, answer), answer)
        while answer.more:
            self.answer(self.call(FETCH, number(answer.cursor) + number(100)), answer)
        return [tuple(column.value(raw) for column, raw in zip(columns, row)) for row in answer.rows]

    def execution(self, sql, options, select, answer=None):
        """Execute a statement, or define how the columns of an open cursor travel."""
        text, columns = sql.encode(), answer.columns if answer else []
        body = number(options) + number(answer.cursor if answer else 0) + bytes([bool(text)]) + number(len(text))
        body += b"\1" + number(13) + b"\0\0" + number(0) + number(100 if select else 1) + number(LIMIT)
        body += b"\0\0" + bytes(5) + bytes([bool(columns)]) + number(len(columns))
        body += number(0) + b"\0\1" + b"\0\0\0\0\0" + b"\0\0\0"
        body += bytes(5 * (self.fields >= 8) + 2 * (self.fields >= 9))
        body += chunk(text) if text else b""
        # Thirteen numbers: parse once, execute once, no snapshot, and whether rows come back.
        for value in (bool(text), 0 if select else 1, 0, 0, 0, 0, 0, select, 0, 0, 0, 0, 0):
            body += number(int(value))
        for column in columns:
            body += bytes([column.kind, 1, 0, 0]) + number(column.size) + number(0) + number(0) + number(0) + number(0)
            body += number(UTF8 if column.form else 0) + bytes([column.form]) + number(0)
            body += bytes(self.fields >= 8)
        return self.call(EXECUTE, body)

    def answer(self, reply, answer):
        """Read one whole answer."""
        repeated = None
        while True:
            kind = reply.byte()
            if kind == DESCRIBED:
                reply.chunk()
                answer.describe(reply, self.fields)
            elif kind == HEADER:
                reply.byte()
                reply.skip(4)
                repeated = None
                if size := reply.number():
                    reply.byte()
                    repeated = reply.take(size)
                reply.sized()
            elif kind == REPEATED:
                reply.number()
                repeated = reply.take((len(answer.columns) + 7) // 8)
            elif kind == ROW:
                answer.row(reply, repeated)
                repeated = None
            elif kind == RESULT:
                reply.skip(reply.number())
                reply.take(reply.number())
                for _ in range(reply.number()):
                    reply.sized()
                    reply.sized()
                    reply.number()
                reply.take(reply.number())
            elif self.other(kind, reply, answer):
                return

    def other(self, kind, reply, answer=None):
        """The messages that any call may get. True for the one that ends the answer."""
        if kind == STATUS:
            reply.skip(2)
            return True
        if kind == FAILED:
            reply.skip(6)
            cursor = reply.number()
            reply.number()
            reply.take(2)
            reply.number()
            reply.take(3)
            reply.skip(2)
            reply.byte()
            reply.skip(3)
            reply.take(2)
            reply.skip(2)
            reply.sized()
            need([reply.number() for _ in range(3)] == [0, 0, 0], "unexpected Oracle batch")
            code = reply.number()
            reply.skip(3 if self.fields >= 14 else 1)
            text = reply.chunk().decode(errors="replace").strip() if code else ""
            if answer:
                answer.cursor, answer.more = cursor or answer.cursor, answer.more and code != NO_MORE_ROWS
            if code and code != NO_MORE_ROWS:
                raise DatabaseError("Oracle " + text.splitlines()[0])
            return True
        if kind == NEWS:
            topic = reply.byte()
            need(topic == 5, f"unexpected Oracle news {topic}")
            # Session settings, for a client that would move its session elsewhere.
            reply.number()
            reply.byte()
            count = reply.number()
            reply.byte()
            for _ in range(count):
                reply.sized()
                reply.sized()
                reply.number()
            reply.number()
            return False
        need(kind == WARNED, f"unexpected Oracle message {kind}")
        reply.number()
        size = reply.number()
        reply.number()
        reply.take(size)
        return False

    def goodbye(self):
        self.call(SIGN_OFF, b"").byte()

    def batches(self, script):
        """Split a file as SQL*Plus does: ; ends a statement and a line with only / ends a block of PL/SQL."""
        for part in re.split(r"(?m)^[ \t]*/[ \t]*\r?$", script):
            while part.strip():
                if BLOCK.match(part):
                    yield part
                    break
                end = re.match(rf"(?:{self.QUOTED}|--[^\n]*|/\*.*?\*/|[^;])*", part, re.S).end()
                yield part[:end]
                part = part[end + 1:]

    def script(self, text):
        super().script(text)
        # A block with an error in it is stored all the same.
        wrong = self.query("SELECT name, line, text FROM user_errors WHERE attribute = 'ERROR' ORDER BY name, sequence")
        need(not wrong, "Oracle could not compile {} line {}: {}".format(*wrong[0]) if wrong else "")

    def read(self, query):
        """Oracle refuses a function that changes data here, and a lock that the statement took is freed."""
        self.run(self.BEGIN)
        try:
            return super().read(query)
        finally:
            self.run("ROLLBACK")

    def protect(self):
        pass

    def code(self):
        """See db_inside.reached. The head of a trigger only says when it runs."""
        sources = {}
        for name, kind, text in self.query("SELECT name, type, text FROM user_source ORDER BY name, type, line"):
            sources[name, kind] = sources.get((name, kind), "") + (text or "")
        tables = dict(self.query("SELECT trigger_name, table_name FROM user_triggers WHERE table_name IS NOT NULL"))
        return [*(("trigger", tables.get(name, name), re.sub(r"(?is)^.*?\b(?=(?:begin|declare|call|compound)\b)", "", text, count=1))
                  if kind == "TRIGGER" else ("routine", name, text) for (name, kind), text in sources.items()),
                *self.query("""
            SELECT 'leads', name, referenced_name FROM user_dependencies WHERE type IN ('VIEW', 'MATERIALIZED VIEW')
            UNION ALL SELECT 'leads', synonym_name, table_name FROM user_synonyms
            UNION ALL SELECT 'leads', object_name, function FROM user_policies
            UNION ALL SELECT 'change', one.table_name, other.table_name FROM user_constraints other JOIN user_constraints one
                ON one.constraint_name = other.r_constraint_name WHERE other.delete_rule IN ('CASCADE', 'SET NULL')""")]

    def waiting(self):
        """Only an administrator can see who waits, so the user of the run never gets that right."""
        return self.watch().query("SELECT count(*) FROM v$session WHERE username = ? AND state = 'WAITING'"
                                  " AND wait_class = 'Application' AND event LIKE 'enq: T%'", [self.address.user])[0][0]

    def watch(self):
        if not self.watcher:
            self.watcher = Oracle(self.address.admin)
        return self.watcher

    def identity(self):
        return [self.query("SELECT parameter, value FROM nls_session_parameters ORDER BY 1"), *map(self.watch().query, (
            "SELECT banner_full FROM v$version",
            "SELECT name, value FROM v$system_parameter ORDER BY 1",
            "SELECT property_name, property_value FROM database_properties ORDER BY 1",
            "SELECT version FROM v$timezone_file",
            "SELECT comp_id, version_full, status FROM dba_registry ORDER BY 1"))]

    def close(self):
        if self.watcher:
            self.watcher.close()
        super().close()

    def names(self):
        return ["oracle"]

    @staticmethod
    def place(address, name):
        """The user of a run. Its password follows from the administrator's, so it need not be passed on."""
        secret = hmac.digest(address.password.encode(), name.encode(), "sha256").hex()
        return address.but(user=name.upper(), password=f"Rf1_{secret[:24]}", admin=address)

    @staticmethod
    def create(admin, name):
        user = Oracle.place(admin.address, name)
        admin.run(f'CREATE USER {user.user} IDENTIFIED BY "{user.password}"')
        admin.run(f"GRANT {RIGHTS} TO {user.user}")

    @staticmethod
    def drop(admin, name):
        admin.run(f"""DECLARE
  missing EXCEPTION;
  PRAGMA EXCEPTION_INIT(missing, -1918);
BEGIN
  EXECUTE IMMEDIATE 'ALTER USER {name} ACCOUNT LOCK';
  FOR s IN (SELECT sid, serial# AS n FROM v$session WHERE username = '{name.upper()}') LOOP
    BEGIN
      EXECUTE IMMEDIATE 'ALTER SYSTEM KILL SESSION ''' || s.sid || ',' || s.n || ''' IMMEDIATE';
    EXCEPTION WHEN OTHERS THEN NULL;  -- It has just ended by itself.
    END;
  END LOOP;
  EXECUTE IMMEDIATE 'DROP USER {name} CASCADE';
EXCEPTION WHEN missing THEN NULL;
END;""")
