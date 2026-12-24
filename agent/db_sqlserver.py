"""SQL Server's Tabular Data Stream, version 7.4. The whole session is encrypted."""
from datetime import date, timedelta
from decimal import Decimal
import json
import re
import ssl
import struct
import uuid

if __package__:
    from .db_unread import LIMIT
    from .db_wire import Order, Session, need, words
else:
    from db_unread import LIMIT
    from db_wire import Order, Session, need, words

BATCH, LOGIN, PRELOGIN = 1, 16, 18
SIZE = 4096
FIXED = {0x30: 1, 0x32: 1, 0x34: 2, 0x38: 4, 0x3A: 4, 0x3B: 4, 0x3C: 8, 0x3D: 8, 0x3E: 8, 0x7A: 4, 0x7F: 8}
SHORT = {0x24, 0x26, 0x68, 0x6A, 0x6C, 0x6D, 0x6E, 0x6F}
TIMES = {0x28, 0x29, 0x2A, 0x2B}
TEXT, BINARY, XML = {0xA7, 0xAF, 0xE7, 0xEF}, {0xA5, 0xAD}, 0xF1
MONTHLESS = date(1900, 1, 1)


class Tunnel:
    """TLS over a socket. The handshake alone travels inside TDS packets."""

    def __init__(self, sock, context, host, wrap, unwrap):
        self.sock, self.inward, self.outward = sock, ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = context.wrap_bio(self.inward, self.outward, server_hostname=host)
        while True:
            try:
                self.tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                wrap(self.outward.read())
                self.inward.write(unwrap())
        if self.outward.pending:
            wrap(self.outward.read())

    def recv(self, size):
        while True:
            try:
                return self.tls.read(size)
            except ssl.SSLWantReadError:
                data = self.sock.recv(65536)
                if not data:
                    return b""
                self.inward.write(data)

    def sendall(self, data):
        self.tls.write(data)
        self.sock.sendall(self.outward.read())

    def close(self):
        self.sock.close()


class Reader:
    def __init__(self, data):
        self.data, self.at = data, 0

    def take(self, count):
        self.at += count
        need(self.at <= len(self.data), "truncated SQL Server reply")
        return self.data[self.at - count:self.at]

    def number(self, size):
        return int.from_bytes(self.take(size), "little")

    def text(self, width):
        return self.take(2 * self.number(width)).decode("utf-16-le")


def clock(units, scale):
    whole, part = divmod(units, 10**scale)
    text = f"{whole // 3600:02}:{whole // 60 % 60:02}:{whole % 60:02}"
    return f"{text}.{part:0{scale}}" if scale else text


def moment(kind, raw, scale):
    """Dates and times are text, in the form SQL Server prints them."""
    number = lambda part: int.from_bytes(part, "little")
    if kind == 0x28:
        return date.fromordinal(number(raw) + 1).isoformat()
    if kind == 0x29:
        return clock(number(raw), scale)
    if kind == 0x2A:
        return f"{date.fromordinal(number(raw[-3:]) + 1)} {clock(number(raw[:-3]), scale)}"
    offset = struct.unpack("<h", raw[-2:])[0]
    units = number(raw[:-5]) + offset * 60 * 10**scale
    days, units = divmod(units, 86400 * 10**scale)
    sign = "-" if offset < 0 else "+"
    return (f"{date.fromordinal(number(raw[-5:-2]) + 1 + days)} {clock(units, scale)} "
            f"{sign}{abs(offset) // 60:02}:{abs(offset) % 60:02}")


def legacy(raw):
    if len(raw) == 4:
        days, minutes = struct.unpack("<HH", raw)
        return f"{MONTHLESS + timedelta(days)} {clock(minutes * 60, 0)}"
    days, ticks = struct.unpack("<iI", raw)
    # The server counts in 1/300 s and prints the nearest millisecond.
    return f"{MONTHLESS + timedelta(days)} {clock((ticks * 10 + 1) // 3, 3)}"


class SqlServerOrder(Order):
    """The set-up packets are recognisable even when the rest is encrypted."""

    def __init__(self):
        super().__init__()
        self.open, self.signing, self.signed = None, False, False
        self.asked, self.message = bytearray(), b""

    def intercept(self, data):
        if self.signed:
            self.ready = True
        elif data[0] != 0x12:
            self.signing = True

    def harmless(self, data):
        # A transaction request of type 5 only begins one.
        at = 8 + int.from_bytes(data[8:12], "little")
        return data[0] == 14 and int.from_bytes(data[2:4], "big") == len(data) and data[at:at + 2] == b"\5\0"

    def kind(self, data):
        if data[0] in (1, 3, 14):
            return data[:1] + (words(data[8 + int.from_bytes(data[8:12], "little"):]) if data[0] == 1 else b"")

    def texts(self, data):
        if data[0] == 0x17:
            raise ValueError("requests that it cannot read because they are encrypted")
        self.asked += data
        now, later = [], []
        while len(self.asked) >= 8 and len(self.asked) >= (size := int.from_bytes(self.asked[2:4], "big")) >= 8:
            kind, last = self.asked[0], self.asked[1] & 1
            self.message += self.asked[8:size]
            del self.asked[:size]
            if not last:
                continue
            body, self.message = self.message, b""
            body = body[int.from_bytes(body[:4], "little"):]
            if kind == 1:
                now.append(body.decode("utf-16-le", "replace"))
            elif kind == 3:
                # A call by name, or by number for the procedures that run or prepare the statement they are given.
                texts = [found.decode("utf-16-le") for found in re.findall(rb"(?:[\t\n\r\x20-\xff]\0){2,}", body)]
                number = int.from_bytes(body[2:4], "little") if body[:2] == b"\xff\xff" else None
                if number is None and texts:
                    texts[0] = "EXEC " + texts[0] if not texts[0].lower().startswith("sp_") else ""
                texts = [text for text in texts if text][:1]
                now += texts
                later += texts if number != 10 else ()
        return now, later

    def answer(self, data):
        self.signed = self.signing
        return data


# What a new database gets from `model` besides objects.
COPIED = ("database_principals", "database_role_members", "database_permissions", "schemas", "types", "extended_properties",
          "triggers", "sql_modules", "assemblies", "xml_schema_collections", "xml_schema_components", "partition_functions",
          "partition_range_values", "partition_schemes", "filegroups", "fulltext_catalogs", "fulltext_stoplists",
          "fulltext_stopwords", "registered_search_property_lists", "registered_search_properties", "symmetric_keys",
          "asymmetric_keys", "certificates", "column_master_keys", "column_encryption_keys", "database_scoped_credentials",
          "external_data_sources", "external_file_formats", "service_message_types", "service_contracts", "services", "routes",
          "remote_service_bindings", "plan_guides")
DATES = "create_date", "modify_date"
# What tells one database from another, in sys.databases.
OWN = {"name", "database_id", "create_date", "service_broker_guid", "physical_database_name", "log_reuse_wait", "log_reuse_wait_desc"}


class SqlServer(Session):
    SCHEMES, PORT, Order = ("sqlserver", "mssql"), 1433, SqlServerOrder
    OTHERS = "SELECT name FROM sys.databases"
    QUOTED = r"""'(?:[^']|'')*'|"[^"]*"|\[[^\]]*\]"""
    TRUE, FALSE = "CAST(1 AS bit)", "CAST(0 AS bit)"
    LOOSE = True  # A statement may follow another without a semicolon.

    def start(self):
        self.transaction = 0
        options = ((0, bytes([16, 0, 0, 0, 0, 0])), (1, b"\1"))
        at, head, body = 5 * len(options) + 1, b"", b""
        for token, value in options:
            head += struct.pack(">BHH", token, at + len(body), len(value))
            body += value
        self.send(PRELOGIN, head + b"\xff" + body)
        reply, at, encryption = self.message(), 0, None
        while reply[at] != 0xFF:
            token, start, size = struct.unpack(">BHH", reply[at:at + 5])
            if token == 1:
                encryption = reply[start]
            at += 5
        need(encryption in (1, 3), "the SQL Server does not offer encryption")
        context = self.address.context()
        # Later versions only work with TDS 8, where encryption comes first.
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        try:
            self.wire.stream = Tunnel(self.wire.stream, context, self.address.host,
                                      lambda data: self.send(PRELOGIN, data), self.message)
        except OSError as exc:
            need(False, f"encryption failed: {getattr(exc, 'reason', None) or 'connection closed'}")
        self.login()
        self.run("SET TEXTSIZE 2147483647; SET QUOTED_IDENTIFIER, ANSI_NULLS, ANSI_WARNINGS, ANSI_PADDING ON")

    def identity(self):
        # A new database is a copy of `model`. Rows in a table of its own could be anything.
        need(not self.query("SELECT COUNT(*) FROM sys.objects WHERE is_ms_shipped = 0")[0][0],
             "the template of new databases holds objects of its own")
        found = [self.query(sql) for sql in (
            "SELECT @@VERSION, @@LANGUAGE, @@DATEFIRST, @@OPTIONS, CAST(SERVERPROPERTY('Collation') AS nvarchar(200))",
            "SELECT name, CAST(value AS nvarchar(200)), CAST(value_in_use AS nvarchar(200)) FROM sys.configurations ORDER BY name",
            "DECLARE @flags TABLE (flag int, status int, everywhere int, here int); "
            "INSERT @flags EXEC ('DBCC TRACESTATUS(-1) WITH NO_INFOMSGS'); SELECT flag, status FROM @flags ORDER BY flag",
            "SELECT (SELECT * FROM sys.database_scoped_configurations ORDER BY configuration_id FOR JSON PATH)",
            "SELECT (SELECT * FROM sys.databases WHERE database_id = DB_ID() FOR JSON PATH)")]
        [database] = json.loads(found.pop()[0][0])
        copied = self.query("SELECT " + ", ".join(f"(SELECT * FROM sys.{view} FOR JSON PATH)" for view in COPIED))[0]
        return [*found, {name: value for name, value in database.items() if name not in OWN},
                [[{name: value for name, value in row.items() if name not in DATES} for row in json.loads(rows or "[]")]
                 for rows in copied]]

    def login(self):
        password = bytes(((b << 4 | b >> 4) & 255) ^ 0xA5 for b in self.address.password.encode("utf-16-le"))
        texts = [b"proof-harness", self.address.user, password, b"proof-harness", b"", b"", b"proof-harness", b"",
                 self.address.path or "master"]
        texts = [t.encode("utf-16-le") if isinstance(t, str) else t if t is password
                 else t.decode().encode("utf-16-le") for t in texts]
        at, table, body = 94, b"", b""
        for i, text in enumerate(texts):
            table += struct.pack("<HH", at + len(body), len(text) // 2)
            body += text
            if i == 8:
                table += bytes(6)
        end = struct.pack("<HH", at + len(body), 0)
        table += end * 3 + bytes(4)
        head = struct.pack("<IIIIIBBBBiI", 0x74000004, SIZE, 0, 0, 0, 0xE0, 0x03, 0, 0, 0, 0x409)
        whole = head + table + body
        self.send(LOGIN, struct.pack("<I", len(whole) + 4) + whole)
        self.signed_in = False
        self.parse(self.message())
        need(self.signed_in, "SQL Server refused the sign-in")

    def send(self, kind, data):
        room = SIZE - 8
        parts = range(0, len(data), room)
        for i, start in enumerate(parts):
            part = data[start:start + room]
            self.wire.send(struct.pack(">BBHHBB", kind, i == len(parts) - 1, len(part) + 8, 0, i + 1 & 255, 0) + part)

    def message(self):
        data = b""
        while True:
            _, status, size, _, _, _ = struct.unpack(">BBHHBB", self.wire.read(8))
            data += self.wire.read(size - 8)
            if status & 1:
                return data

    def text(self, value):
        # Hexadecimal needs no escaping. A backslash before a line end would vanish from a quoted literal.
        raw = value.encode("utf-16-le")
        return f"CAST(0x{raw.hex()} AS nvarchar({'max' if len(raw) > 8000 else max(len(raw) // 2, 1)}))"

    def batches(self, script):
        # GO is a command of the client tools, not of the server.
        return re.split(r"(?im)^[ \t]*GO[ \t]*;?[ \t]*\r?$", script)

    def run(self, sql):
        headers = struct.pack("<IIHQI", 22, 18, 2, self.transaction, 1)
        self.send(BATCH, headers + sql.encode("utf-16-le"))
        return self.parse(self.message())

    def parse(self, data):
        reply, results, columns, problem = Reader(data), [], [], None
        while reply.at < len(data):
            token = reply.number(1)
            if token == 0x81:
                columns = [self.column(reply) for _ in range(count)] if (count := reply.number(2)) != 0xFFFF else []
                results.append([])
            elif token == 0xD1:
                results[-1].append(tuple(read(reply) for read in columns))
            elif token == 0xD2:
                empty = reply.take((len(columns) + 7) // 8)
                results[-1].append(tuple(None if empty[i // 8] >> i % 8 & 1 else read(reply)
                                         for i, read in enumerate(columns)))
            elif token in (0xFD, 0xFE, 0xFF):
                reply.take(12)
            elif token == 0x79:
                reply.take(4)
            else:
                need(token in (0xA9, 0xAA, 0xAB, 0xAD, 0xE3), "unexpected SQL Server reply")
                part = Reader(reply.take(reply.number(2)))
                if token == 0xAA:
                    number, _, level = part.number(4), part.number(1), part.number(1)
                    if level > 10 and problem is None:
                        problem = f"SQL Server {number}: {part.text(2)}"
                elif token == 0xAD:
                    self.signed_in = True
                elif token == 0xE3:
                    change = part.number(1)
                    if change == 8:
                        self.transaction = Reader(part.take(part.number(1))).number(8)
                    elif change in (9, 10):
                        self.transaction = 0
        need(problem is None, problem)
        return results

    def column(self, reply):
        reply.take(6)
        kind = reply.number(1)
        if kind in FIXED:
            size = FIXED[kind]
            read = lambda r: self.value(kind, r.take(size), 0)
        elif kind in SHORT:
            reply.take(1)
            scale = reply.take(2)[1] if kind in (0x6A, 0x6C) else 0
            read = lambda r: self.value(kind, raw, scale) if (raw := r.take(r.number(1))) else None
        elif kind in TIMES:
            scale = 0 if kind == 0x28 else reply.number(1)
            read = lambda r: moment(kind, raw, scale) if (raw := r.take(r.number(1))) else None
        else:
            need(kind in TEXT | BINARY or kind == XML,
                 "a column has a type Proof Harness cannot read: CAST it to a number, nvarchar or varbinary")
            if kind == XML:
                need(reply.number(1) == 0, "CAST a typed xml column to nvarchar(max)")
                size, decode = 0xFFFF, lambda raw: raw.decode("utf-16-le").removeprefix("\ufeff")
            else:
                size = reply.number(2)
                decode = bytes if kind in BINARY else self.decoder(kind, reply.take(5))
            read = lambda r: self.long(r, decode) if size == 0xFFFF else self.short(r, decode)
        reply.text(1)
        return read

    @staticmethod
    def decoder(kind, collation):
        if kind in (0xE7, 0xEF):
            return lambda raw: raw.decode("utf-16-le")
        info, order = int.from_bytes(collation[:4], "little"), collation[4]
        if info >> 26 & 1:
            return bytes.decode
        western = info & 0xFFFFF == 0x409 and order in (0, 51, 52, 53, 54)

        def decode(raw):
            need(western or raw.isascii(), "CAST varchar text in this collation to nvarchar")
            return raw.decode("cp1252")

        return decode

    @staticmethod
    def short(reply, decode):
        size = reply.number(2)
        return None if size == 0xFFFF else decode(reply.take(size))

    @staticmethod
    def long(reply, decode):
        if reply.number(8) == 2**64 - 1:
            return None
        parts = []
        while size := reply.number(4):
            parts.append(reply.take(size))
        return decode(b"".join(parts))

    @staticmethod
    def value(kind, raw, scale):
        if kind in (0x32, 0x68):
            return raw != b"\0"
        if kind == 0x30 or kind == 0x26 and len(raw) == 1:
            return raw[0]
        if kind in (0x34, 0x38, 0x7F, 0x26):
            return int.from_bytes(raw, "little", signed=True)
        if kind in (0x3B, 0x3E, 0x6D):
            return struct.unpack("<f" if len(raw) == 4 else "<d", raw)[0]
        if kind in (0x6A, 0x6C):
            number = int.from_bytes(raw[1:], "little")
            return Decimal(f"{number if raw[0] else -number}E-{scale}")
        if kind in (0x3C, 0x7A, 0x6E):
            number = (struct.unpack("<i", raw)[0] if len(raw) == 4
                      else (struct.unpack("<i", raw[:4])[0] << 32) + struct.unpack("<I", raw[4:])[0])
            return Decimal(f"{number}E-4")
        return str(uuid.UUID(bytes_le=raw)) if kind == 0x24 else legacy(raw)

    def goodbye(self):
        pass

    def protect(self):
        self.read_only = True

    def query(self, sql, args=()):
        if not getattr(self, "read_only", False):
            return super().query(sql, args)
        # There is no read-only session here, so undo whatever the statement did.
        return super().query(f"BEGIN TRANSACTION;\n{sql}\n;ROLLBACK", args)

    def state(self, skip):
        """See db_unread.Unread. The same goes for views()."""
        tables = [(name, whole) for name, whole in self.query(
            "SELECT CASE SCHEMA_NAME(schema_id) WHEN 'dbo' THEN '' ELSE SCHEMA_NAME(schema_id) + '.' END + name,"
            " QUOTENAME(SCHEMA_NAME(schema_id)) + '.' + QUOTENAME(name) FROM sys.tables WHERE is_ms_shipped = 0") if name not in skip]
        # Without the hint, a transaction that was left open would keep this waiting.
        rows = self.query(" UNION ALL ".join(f"SELECT {n}, COUNT(*), CHECKSUM_AGG(BINARY_CHECKSUM(*)) FROM (SELECT TOP {LIMIT + 1} * FROM {whole}"
                                             " WITH (NOLOCK)) t" for n, (_, whole) in enumerate(tables))) if tables else []
        return {tables[n][0]: None if count > LIMIT else [count, total] for n, count, total in rows}

    def views(self):
        return self.query("SELECT OBJECT_NAME(object_id), definition FROM sys.sql_modules")

    def code(self):
        """See db_inside.reached. A function that is one query (IF) and a view see only what the statement around them sees. A
        check, a default, a computed column or a policy leads to its functions, and a foreign key to the table it changes."""
        return self.query("""
            SELECT CASE WHEN o.type IN ('IF', 'V') THEN 'leads' WHEN o.type IN ('TR', 'TA') THEN 'trigger' ELSE 'routine' END,
                   COALESCE(OBJECT_NAME(NULLIF(o.parent_object_id, 0)), o.name), m.definition
              FROM sys.objects o LEFT JOIN sys.sql_modules m ON m.object_id = o.object_id
             WHERE o.is_ms_shipped = 0 AND o.type IN ('P', 'PC', 'X', 'FN', 'FS', 'TF', 'FT', 'IF', 'V', 'TR', 'TA')
            UNION ALL SELECT 'leads', name, base_object_name FROM sys.synonyms
            UNION ALL SELECT 'leads', COALESCE(OBJECT_NAME(NULLIF(o.parent_object_id, 0)), o.name), d.referenced_entity_name
              FROM sys.sql_expression_dependencies d JOIN sys.objects o ON o.object_id = d.referencing_id WHERE o.type IN ('C', 'D', 'U')
            UNION ALL SELECT 'trigger', OBJECT_NAME(target_object_id), predicate_definition FROM sys.security_predicates
            UNION ALL SELECT 'leads', OBJECT_NAME(target_object_id), predicate_definition FROM sys.security_predicates
            UNION ALL SELECT 'change', OBJECT_NAME(referenced_object_id), OBJECT_NAME(parent_object_id) FROM sys.foreign_keys
             WHERE delete_referential_action <> 0 OR update_referential_action <> 0""")

    def waiting(self):
        return self.query("SELECT count(*) FROM sys.dm_exec_requests"
                          " WHERE database_id = DB_ID() AND wait_type LIKE 'LCK%'")[0][0]

    def names(self):
        return ["sqlserver", "mssql"]

    BEGIN, PATIENCE = "BEGIN TRANSACTION", "SET LOCK_TIMEOUT 10000"

    @staticmethod
    def create(admin, name):
        admin.execute(f"CREATE DATABASE [{name}]")

    @staticmethod
    def drop(admin, name):
        admin.execute(f"IF DB_ID('{name}') IS NOT NULL BEGIN"
                      f" ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE [{name}] END")
