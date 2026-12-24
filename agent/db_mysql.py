"""The MySQL and MariaDB client protocol, version 10."""
import base64
from decimal import Decimal
import hashlib
import re
import secrets
import struct
import time

if __package__:
    from .db_unread import LIMIT
    from .db_wire import SETTING, Order, Session, need, private, words
    from .manifest import parse_value
else:
    from db_unread import LIMIT
    from db_wire import SETTING, Order, Session, need, private, words
    from manifest import parse_value

LONG_PASSWORD, WITH_DB, PROTOCOL_41, SSL = 1, 8, 0x200, 0x800
TRANSACTIONS, SECURE, MULTI_STATEMENTS, MULTI_RESULTS, PLUGIN = 0x2000, 0x8000, 0x10000, 0x20000, 0x80000
WHOLE = 0xFFFFFF
INTEGERS, DECIMALS, TIMES = {1, 2, 3, 8, 9, 13}, {0, 246}, {7, 10, 11, 12}


def xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def native(password, nonce):
    if not password:
        return b""
    once = hashlib.sha1(password).digest()
    return xor(once, hashlib.sha1(nonce + hashlib.sha1(once).digest()).digest())


def caching(password, nonce):
    if not password:
        return b""
    once = hashlib.sha256(password).digest()
    return xor(once, hashlib.sha256(hashlib.sha256(once).digest() + nonce).digest())


METHODS = {"mysql_native_password": native, "caching_sha2_password": caching}


def encrypt(pem, message):
    """RSA with OAEP padding, the way MySQL receives a password without TLS."""
    der = base64.b64decode(b"".join(pem.strip().splitlines()[1:-1]))

    def item(data):
        size, at = data[1], 2
        if size & 0x80:
            at += size & 0x7F
            size = int.from_bytes(data[2:at])
        return data[at:at + size], data[at + size:]

    _, bits = item(item(der)[0])
    modulus, rest = item(item(item(bits)[0][1:])[0])
    n, e = int.from_bytes(modulus), int.from_bytes(item(rest)[0])
    width = (n.bit_length() + 7) // 8

    def mask(seed, size):
        blocks = (hashlib.sha1(seed + i.to_bytes(4)).digest() for i in range(size // 20 + 1))
        return b"".join(blocks)[:size]

    need(len(message) <= width - 42, "the password is too long to encrypt")
    block = hashlib.sha1().digest() + bytes(width - len(message) - 42) + b"\1" + message
    seed = secrets.token_bytes(20)
    hidden = xor(block, mask(seed, len(block)))
    return pow(int.from_bytes(b"\0" + xor(seed, mask(hidden, 20)) + hidden), e, n).to_bytes(width)


class Reader:
    def __init__(self, data):
        self.data, self.at = data, 0

    def take(self, count):
        self.at += count
        need(self.at <= len(self.data), "truncated MySQL packet")
        return self.data[self.at - count:self.at]

    def number(self, size):
        return int.from_bytes(self.take(size), "little")

    def count(self):
        first = self.number(1)
        return first if first < 0xFB else self.number({0xFC: 2, 0xFD: 3, 0xFE: 8}[first])

    def string(self):
        end = self.data.index(b"\0", self.at)
        return self.take(end + 1 - self.at)[:-1]


class MySQLOrder(Order):
    greeted = False

    def __init__(self):
        super().__init__()
        self.asked = bytearray()

    def harmless(self, data):
        self.buffer.clear()
        command = data[4:5]
        self.preparing = command == b"\x16"
        if len(data) != int.from_bytes(data[:3], "little") + 4:
            return False  # Several requests at once: the first may be harmless, the next may not.
        return (command in (b"\2", b"\x0e", b"\x16", b"\x19") or self.open is False
                and (command in (b"\1", b"\x1f") or command == b"\3" and self.PRIVATE.fullmatch(self.text(data)) is not None))

    def texts(self, data):
        self.asked += data
        now, later = [], []
        while len(self.asked) > 4 and len(self.asked) >= (size := int.from_bytes(self.asked[:3], "little") + 4):
            packet = bytes(self.asked[:size])
            del self.asked[:size]
            if packet[3] == 0 and packet[4:5] in b"\3\x16":
                (now if packet[4] == 3 else later).append(self.text(packet).decode(errors="replace"))
        return now, later

    @staticmethod
    def text(data):
        # Newer clients say first that the statement has no attributes.
        return data[5:].removeprefix(b"\0\1")

    def kind(self, data):
        return data[4:5] + (words(self.text(data)) if data[4:5] in b"\3\x16" else b"")

    def answer(self, data):
        if not self.ready:
            return self.sign_in(data)
        # The last packet of an answer says whether a transaction is open.
        self.buffer += data
        end, first = bytes(self.buffer[-11:]), bytes(self.buffer[:5])
        if not self.preparing:
            status = None
            if end[-9:-6] == b"\5\0\0" and end[-5:-4] == b"\xfe":
                status = end[-2]
            elif end[:3] == b"\7\0\0" and end[4:7] == b"\xfe\0\0":
                status = end[-4]
            elif first[4:5] == b"\0" and len(self.buffer) == int.from_bytes(first[:3], "little") + 4:
                at = 5
                for _ in range(2):
                    at += {0xFC: 3, 0xFD: 4, 0xFE: 9}.get(self.buffer[at], 1)
                status = self.buffer[at]
            self.open = None if status is None else bool(status & 1)
        del self.buffer[:-11 if len(self.buffer) > 1 << 16 else 0]
        return data

    def sign_in(self, data):
        self.buffer += data
        ready = b""
        while len(self.buffer) >= 4 and len(self.buffer) >= (size := int.from_bytes(self.buffer[:3], "little") + 4):
            packet = self.buffer[:size]
            del self.buffer[:size]
            if not self.greeted:
                # Hide the offer of encryption, so the proxy can read the requests.
                if packet[4] == 10:
                    packet[packet.index(b"\0", 5) + 15] &= ~8 & 255
                self.greeted = True
            elif packet[4] == 0:
                self.ready, self.preparing = True, False
            ready += packet
        return ready


class MySQL(Session):
    SCHEMES, PORT, Order = ("mysql", "mariadb"), 3306, MySQLOrder
    OTHERS = "SELECT schema_name FROM information_schema.schemata WHERE schema_name <> 'information_schema'"
    QUOTED = r"""'(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.|"")*"|`[^`]*`|\#[^\n]*"""
    TRUE, FALSE = "TRUE", "FALSE"
    # Names of time zones only work once somebody has loaded them, and functions of C libraries once they are declared.
    SHARED = "CHECKSUM TABLE mysql.func, " + ", ".join(
        f"mysql.time_zone{part}" for part in ("", "_name", "_transition", "_transition_type", "_leap_second")),
    # These differ in every session, after every start or after every change.
    MOVING = re.compile("(pseudo_thread|connection|statement)_id|server_uid|rand_seed.*|timestamp|gtid_.*(executed|purged|pos|state)")

    def start(self):
        greeting = Reader(self.packet())
        self.check(greeting.data)
        need(greeting.number(1) == 10, "unsupported MySQL protocol")
        greeting.string()
        greeting.take(4)
        nonce = greeting.take(8)
        greeting.take(1)
        offered = greeting.number(2)
        greeting.take(3)
        offered |= greeting.number(2) << 16
        size = greeting.number(1)
        greeting.take(10)
        nonce += greeting.take(max(13, size - 8))[:12]
        plugin = greeting.string().decode() if offered & PLUGIN else "mysql_native_password"
        need(offered & PROTOCOL_41 and offered & SECURE, "the MySQL server is too old")
        flags = (LONG_PASSWORD | PROTOCOL_41 | TRANSACTIONS | SECURE | MULTI_STATEMENTS | MULTI_RESULTS
                 | offered & PLUGIN | (WITH_DB if self.address.path else 0))
        hello = struct.pack("<IIB23x", flags, WHOLE, 45)
        self.secure = bool(offered & SSL) and self.address.tls != "disable"
        need(self.secure or self.address.tls in ("disable", "prefer"), "the server does not offer encryption")
        if self.secure:
            flags |= SSL
            hello = struct.pack("<IIB23x", flags, WHOLE, 45)
            self.send(hello)
            self.wire.secure()
        proof = METHODS.get(plugin, native)(self.address.password.encode(), nonce)
        body = hello + self.address.user.encode() + b"\0" + bytes([len(proof)]) + proof
        body += self.address.path.encode() + b"\0" if self.address.path else b""
        self.send(body + (plugin.encode() + b"\0" if flags & PLUGIN else b""))
        self.sign_in(plugin, nonce)
        self.run("SET NAMES utf8mb4, time_zone = '+00:00'")

    def sign_in(self, plugin, nonce):
        password = self.address.password.encode()
        while True:
            reply = self.packet()
            self.check(reply)
            if reply[0] == 0:
                return
            if reply[0] == 0xFE:
                switch = Reader(reply[1:])
                plugin = switch.string().decode(errors="replace")
                nonce = switch.data[switch.at:].rstrip(b"\0")
                need(plugin in METHODS, f"MySQL sign-in method {plugin} is not supported: "
                                        "use caching_sha2_password or mysql_native_password")
                self.send(METHODS[plugin](password, nonce))
                continue
            need(reply[0] == 1 and plugin == "caching_sha2_password", "unexpected MySQL sign-in reply")
            if reply[1:] == b"\4":
                if self.secure:
                    self.send(password + b"\0")
                else:
                    self.send(b"\2")
                    key = self.packet()
                    self.check(key)
                    need(key[0] == 1, "the server sent no public key")
                    whole = password + b"\0"
                    self.send(encrypt(key[1:], xor(whole, nonce * (len(whole) // len(nonce) + 1))))
            else:
                need(reply[1:] == b"\3", "unexpected MySQL sign-in reply")

    def packet(self):
        data = b""
        while True:
            header = self.wire.read(4)
            size, self.sequence = int.from_bytes(header[:3], "little"), header[3] + 1
            data += self.wire.read(size)
            if size < WHOLE:
                need(data, "empty MySQL packet")
                return data

    def send(self, data):
        while True:
            part, data = data[:WHOLE], data[WHOLE:]
            self.wire.send(len(part).to_bytes(3, "little") + bytes([self.sequence & 255]) + part)
            self.sequence += 1
            if len(part) < WHOLE:
                return

    def check(self, reply):
        if reply[0] == 0xFF:
            message = reply[3:].decode(errors="replace")
            need(False, f"MySQL {struct.unpack('<H', reply[1:3])[0]}: {re.sub('^#.{5}', '', message)}")

    def identity(self):
        # A session starts from the global settings, but not all of them show there.
        settings = [[row for row in self.query(f"SHOW {scope} VARIABLES") if not self.MOVING.fullmatch(row[0])]
                    for scope in ("GLOBAL", "SESSION")]
        return [*settings, *map(self.query, ("SHOW GRANTS", "SHOW PLUGINS", *self.SHARED))]

    def text(self, value):
        # Hexadecimal needs no escaping, whatever sql_mode says about backslashes.
        return f"_utf8mb4 X'{value.encode().hex()}'"

    def batches(self, script):
        # DELIMITER is a command of the mysql program, not of the server.
        end = ";"
        for part in re.split(r"(?im)^[ \t]*(delimiter[ \t]+\S+)[ \t]*$", script):
            if re.match(r"(?i)delimiter[ \t]", part):
                end = part.split()[1]
            elif end == ";":
                yield part
            else:
                yield from part.split(end)

    @staticmethod
    def column(definition):
        field = Reader(definition)
        for _ in range(6):
            field.take(field.count())
        field.take(1)
        charset, _, kind = field.number(2), field.number(4), field.number(1)
        # The server shortens FLOAT to six digits, which would hide a difference.
        need(kind != 4, "a FLOAT column has no exact value here: CAST it to DOUBLE or DECIMAL")
        if kind in INTEGERS:
            return int
        if kind in DECIMALS:
            return lambda raw: Decimal(raw.decode())
        if kind == 5:
            return float
        if kind == 16:
            return int.from_bytes
        if kind == 245:
            return lambda raw: parse_value(raw, Decimal)
        return bytes if charset == 63 and kind not in TIMES else bytes.decode

    def run(self, sql):
        self.sequence = 0
        self.send(b"\3" + sql.encode())
        results = []
        while True:
            reply = self.packet()
            self.check(reply)
            need(reply[0] != 0xFB, "LOAD DATA LOCAL is not supported")
            head = Reader(reply)
            if reply[0] == 0:
                head.take(1)
                head.count(), head.count()
                status = head.number(2)
            else:
                readers = [self.column(self.packet()) for _ in range(head.count())]
                self.packet()
                rows = []
                while True:
                    reply = self.packet()
                    self.check(reply)
                    if reply[0] == 0xFE and len(reply) == 5:
                        status = struct.unpack("<H", reply[3:])[0]
                        break
                    row = Reader(reply)
                    values = []
                    for read in readers:
                        if row.data[row.at:row.at + 1] == b"\xfb":
                            row.take(1)
                            values.append(None)
                        else:
                            values.append(read(row.take(row.count())))
                    rows.append(tuple(values))
                results.append(rows)
            if not status & 8:
                return results

    def goodbye(self):
        self.sequence = 0
        self.send(b"\1")

    def protect(self):
        self.execute("SET SESSION TRANSACTION READ ONLY")

    def state(self, skip):
        """See db_unread.Unread. The same goes for views() and unfinished()."""
        names = [name for name, in self.query("SELECT table_name FROM information_schema.tables"
                                              " WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE'") if name not in skip]
        if not names:
            return {}
        quoted = ["`" + name.replace("`", "``") + "`" for name in names]
        counts = self.query(" UNION ALL ".join(f"SELECT {n}, count(*) FROM (SELECT 1 FROM {name} LIMIT {LIMIT + 1}) t"
                                               for n, name in enumerate(quoted)))
        found = {names[n]: count if count <= LIMIT else None for n, count in counts}
        small = [n for n, name in enumerate(names) if found[name] is not None]
        sums = self.query("CHECKSUM TABLE " + ", ".join(quoted[n] for n in small)) if small else []
        return {**found, **{names[n]: [found[names[n]], total] for n, (_, total) in zip(small, sums)}}

    def views(self):
        return self.query("SELECT table_name, view_definition FROM information_schema.views WHERE table_schema = DATABASE()"
                          " UNION ALL SELECT routine_name, routine_definition FROM information_schema.routines WHERE routine_schema = DATABASE()")

    def transactions(self):
        """What InnoDB says about the transaction of each session. INFORMATION_SCHEMA.INNODB_TRX is cached between readers."""
        report = self.query("SHOW ENGINE INNODB STATUS")[0][2]
        return {int(m[1]): part for part in report.split("---TRANSACTION")[1:]
                for m in [re.search(r"(?:MySQL|MariaDB) thread id (\d+)", part)] if m}

    def unfinished(self):
        """The server does not say cheaply which tables an open transaction changed."""
        found = self.transactions()
        return ["rows"] if any("undo log entries" in found.get(session, "") for session, in self.query(
            "SELECT id FROM information_schema.processlist WHERE db = DATABASE() AND command = 'Sleep'")) else []

    def heard(self):
        """What the server itself noted of the statements in this database, or None if that is not all of them."""
        rows = self.query("""SELECT digest_text FROM performance_schema.events_statements_summary_by_digest
                              WHERE schema_name = DATABASE() OR digest IS NULL""")
        if rows and all(text and not text.endswith("...") for text, in rows):
            # It writes `rand` (?) for a function and NOW for CURRENT_TIMESTAMP.
            plain = (re.sub(r"`(\w+)` \(\s*", r"\1(", text) for text, in rows)
            return [re.sub(r"\b(NOW|CURDATE|CURTIME)\b(?!`|\s*\()", r"\1()", text) for text in plain]

    def code(self):
        """See db_inside.reached. What a foreign key changes in another table runs no trigger there."""
        return self.query("""
            SELECT 'routine', routine_name, routine_definition FROM information_schema.routines
             WHERE routine_schema NOT IN ('sys', 'mysql', 'information_schema')
            UNION ALL SELECT 'trigger', event_object_table, action_statement FROM information_schema.triggers WHERE trigger_schema <> 'sys'
            UNION ALL SELECT 'leads', table_name, view_definition FROM information_schema.views WHERE table_schema <> 'sys'""")

    def waiting(self):
        blocked = {session for session, said in self.transactions().items() if "LOCK WAIT" in said}
        sessions = self.query("SELECT id, state FROM information_schema.processlist WHERE db = database()")
        return sum(i in blocked or re.search(r"(?i)waiting for .*lock|user lock", state or "") is not None
                   for i, state in sessions)

    def names(self):
        version = self.query("SELECT version()")[0][0]
        return ["tidb"] if "TiDB" in version else ["mariadb"] if "MariaDB" in version else ["mysql"]

    BEGIN, PATIENCE = "START TRANSACTION", "SET innodb_lock_wait_timeout = 10, lock_wait_timeout = 10"

    @staticmethod
    def create(admin, name):
        admin.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")

    @staticmethod
    def drop(admin, name):
        for session, in admin.query(f"SELECT id FROM information_schema.processlist WHERE db = '{name}'"):
            try:
                admin.execute(f"KILL {session}")
            except ValueError:
                pass  # The session has already ended.
        admin.execute(f"DROP DATABASE IF EXISTS `{name}`")


class TiDBOrder(MySQLOrder):
    PRIVATE = private(SETTING)  # BEGIN decides which commits the transaction will see.


class TiDB(MySQL):
    Order = TiDBOrder
    state = None  # Its CHECKSUM TABLE is another statement. See db_unread.Unread.
    SHARED = "SHOW CONFIG",  # Its time zones come with its version.

    def protect(self):
        pass

    def read(self, query):
        # Read-only transactions are not enforced here, so undo whatever the statement did.
        self.run("BEGIN")
        try:
            return super().read(query)
        finally:
            self.run("ROLLBACK")

    def waiting(self):
        """A lone statement that finds a lock keeps trying to commit. A commit without a lock in its way is quick."""
        def seen(state):
            return {i for i, in self.query("SELECT id FROM information_schema.tidb_trx"
                                           " WHERE db = database() AND state = ?", [state])}
        waiting = seen("LockWaiting")
        if stuck := seen("Committing"):
            time.sleep(0.05)
            stuck &= seen("Committing")
        return len(waiting | stuck)
