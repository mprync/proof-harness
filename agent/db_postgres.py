"""PostgreSQL's own protocol, version 3."""
import base64
from contextlib import closing
from decimal import Decimal
import hashlib
import hmac
import secrets
import struct
import unicodedata

if __package__:
    from .db_unread import LIMIT
    from .db_wire import SETTING, DatabaseError, Order, Session, need, private, words
    from .manifest import parse_value
else:
    from db_unread import LIMIT
    from db_wire import SETTING, DatabaseError, Order, Session, need, private, words
    from manifest import parse_value

SETTINGS = {"client_encoding": "UTF8", "standard_conforming_strings": "on", "DateStyle": "ISO, YMD",
            "TimeZone": "UTC", "bytea_output": "hex", "extra_float_digits": "3", "application_name": "proof-harness"}
# Every other type arrives as PostgreSQL's own text.
READ = {16: lambda t: t == "t", 17: lambda t: bytes.fromhex(t[2:]), 20: int, 21: int, 23: int, 26: int,
        700: float, 701: float, 1700: Decimal,
        114: lambda t: parse_value(t.encode(), Decimal), 3802: lambda t: parse_value(t.encode(), Decimal)}


class PostgresOrder(Order):
    def __init__(self):
        super().__init__()
        self.asked, self.prepared, self.portals = bytearray(), {}, {}

    def intercept(self, data):
        # Refuse encryption between the application and this proxy, which only listens on this machine.
        if not self.ready and len(data) == 8 and data[4:] in (b"\x04\xd2\x16\x2f", b"\x04\xd2\x16\x30"):
            return b"N"

    def harmless(self, data):
        return not self.open and (data[:1] == b"X" or data[:1] == b"Q" and self.PRIVATE.fullmatch(data[5:-1]) is not None)

    def kind(self, data):
        return data[:1] + (words(data[5:]) if data[:1] in b"QP" else b"")

    def texts(self, data):
        self.asked += data
        now, later = [], []
        while len(self.asked) >= 5 and len(self.asked) > (size := struct.unpack(">I", self.asked[1:5])[0]):
            kind, body = self.asked[:1], bytes(self.asked[5:size + 1])
            del self.asked[:size + 1]
            name, _, rest = body.partition(b"\0")
            if kind == b"Q":
                now.append(name.decode(errors="replace"))
            elif kind == b"P":
                self.prepared[name] = rest.partition(b"\0")[0].decode(errors="replace")
                later.append(self.prepared[name])
            elif kind == b"B":
                self.portals[name] = self.prepared.get(rest.partition(b"\0")[0], "")
            elif kind == b"E":
                now.append(self.portals.get(name, ""))
        return now, later

    def answer(self, data):
        if data == b"N" and not self.ready and not self.buffer:
            return data  # The server has no encryption.
        self.buffer += data
        while len(self.buffer) >= 5:
            size = struct.unpack(">I", self.buffer[1:5])[0] + 1
            if len(self.buffer) < size:
                break
            if self.buffer[:1] == b"Z":
                self.ready, self.open = True, self.buffer[5:6] != b"I"
            del self.buffer[:size]
        return data


class Postgres(Session):
    SCHEMES, PORT, Order = ("postgres", "postgresql"), 5432, PostgresOrder
    QUOTED = r"""[eE]'(?:[^'\\]|\\.|'')*'|'(?:[^']|'')*'|"[^"]*"|\$(\w*)\$.*?\$\1\$"""
    TRUE, FALSE, settings = "TRUE", "FALSE", SETTINGS

    def start(self):
        if self.address.tls != "disable":
            self.wire.send(struct.pack(">II", 8, 80877103))
            if self.wire.read(1) == b"S":
                self.wire.secure()
            else:
                need(self.address.tls == "prefer", "the server does not offer encryption")
        settings = {"user": self.address.user, "database": self.address.path or "postgres", **self.settings}
        body = b"".join(part.encode() + b"\0" for pair in settings.items() for part in pair) + b"\0"
        self.wire.send(struct.pack(">II", len(body) + 8, 196608) + body)
        while True:
            kind, body = self.message()
            if kind == b"Z":
                return
            self.check(kind, body)
            if kind == b"R":
                self.authenticate(struct.unpack(">I", body[:4])[0], body[4:])

    def message(self):
        kind, size = struct.unpack(">cI", self.wire.read(5))
        need(size >= 4, "invalid PostgreSQL message")
        return kind, self.wire.read(size - 4)

    def send(self, kind, body):
        self.wire.send(kind + struct.pack(">I", len(body) + 4) + body)

    def check(self, kind, body):
        if kind == b"E":
            fields = {part[:1]: part[1:].decode(errors="replace") for part in body.split(b"\0") if part}
            need(False, f"PostgreSQL {fields.get(b'C')}: {fields.get(b'M')}")

    def authenticate(self, method, data):
        password = self.address.password.encode()
        if method == 5:
            inner = hashlib.md5(password + self.address.user.encode()).hexdigest().encode()
            self.send(b"p", b"md5" + hashlib.md5(inner + data).hexdigest().encode() + b"\0")
        elif method == 10:
            need(b"SCRAM-SHA-256" in data.split(b"\0"), "the server offers no supported sign-in method")
            self.scram()
        else:
            # Anything else here would send the password readably or need another library.
            need(method == 0, f"PostgreSQL sign-in method {method} is not supported: use scram-sha-256, md5 or trust")

    def scram(self):
        def reply(kind):
            got, body = self.message()
            self.check(got, body)
            need(got == b"R" and struct.unpack(">I", body[:4])[0] == kind, "unexpected sign-in reply")
            return body[4:], dict(item.split(b"=", 1) for item in body[4:].split(b","))

        nonce = base64.b64encode(secrets.token_bytes(18))
        first = b"n=,r=" + nonce
        start = b"n,," + first
        self.send(b"p", b"SCRAM-SHA-256\0" + struct.pack(">I", len(start)) + start)
        challenge, fields = reply(11)
        need(fields[b"r"].startswith(nonce) and fields[b"r"] != nonce, "the server reused a sign-in challenge")
        secret = unicodedata.normalize("NFKC", self.address.password).encode()
        salted = hashlib.pbkdf2_hmac("sha256", secret, base64.b64decode(fields[b"s"]), int(fields[b"i"]))

        def mac(key, data):
            return hmac.digest(key, data, "sha256")

        final = b"c=biws,r=" + fields[b"r"]
        signed = b",".join((first, challenge, final))
        key = mac(salted, b"Client Key")
        proof = bytes(a ^ b for a, b in zip(key, mac(hashlib.sha256(key).digest(), signed)))
        self.send(b"p", final + b",p=" + base64.b64encode(proof))
        _, fields = reply(12)
        server = mac(mac(salted, b"Server Key"), signed)
        need(hmac.compare_digest(base64.b64decode(fields[b"v"]), server), "the server failed to prove its identity")

    def text(self, value):
        need("\0" not in value, "PostgreSQL text cannot hold a zero character")
        return "'" + value.replace("'", "''") + "'"

    def batches(self, script):
        return [script]

    def run(self, sql):
        need("\0" not in sql, "a statement cannot hold a zero character")
        self.send(b"Q", sql.encode() + b"\0")
        results, readers, problem = [], [], None
        while True:
            kind, body = self.message()
            if kind == b"T":
                readers, at = [], 2
                for _ in range(struct.unpack(">H", body[:2])[0]):
                    at = body.index(b"\0", at) + 1
                    readers.append(READ.get(struct.unpack(">I", body[at + 6:at + 10])[0], str))
                    at += 18
                results.append([])
            elif kind == b"D":
                row, at = [], 2
                for read in readers:
                    size = struct.unpack(">i", body[at:at + 4])[0]
                    at += 4
                    row.append(None if size < 0 else read(body[at:at + size].decode()))
                    at += max(size, 0)
                results[-1].append(tuple(row))
            elif kind == b"E":
                problem = problem or body
            elif kind == b"G":
                self.send(b"f", b"COPY needs a file\0")
            elif kind == b"Z":
                self.check(b"E", problem) if problem else None
                return results
            else:
                need(kind in b"CNSIAHdc", "unexpected PostgreSQL message")

    def goodbye(self):
        self.send(b"X", b"")

    def protect(self):
        self.execute("SET default_transaction_read_only = on")

    def state(self, skip):
        """See db_unread.Unread. The same goes for views() and unfinished()."""
        tables = [(name, whole) for name, whole in self.query("""
            SELECT CASE nspname WHEN 'public' THEN '' ELSE nspname || '.' END || relname, quote_ident(nspname) || '.' || quote_ident(relname)
              FROM pg_class c JOIN pg_namespace n ON n.oid = relnamespace
             WHERE relkind IN ('r', 'p') AND nspname !~ '^(pg_|_timescaledb|information_schema$)'
               AND NOT EXISTS (SELECT FROM pg_inherits WHERE inhrelid = c.oid)
               AND NOT EXISTS (SELECT FROM pg_depend WHERE objid = c.oid AND classid = 'pg_class'::regclass AND deptype = 'e')""")
                  if name not in skip]
        # The sum does not depend on the order of the rows.
        rows = self.query(" UNION ALL ".join(f"SELECT {n}, count(*), sum(hashtextextended(t::text, 0))::text FROM (SELECT * FROM {whole}"
                                             f" LIMIT {LIMIT + 1}) t" for n, (_, whole) in enumerate(tables))) if tables else []
        return {tables[n][0]: None if count > LIMIT else [count, digest] for n, count, digest in rows}

    def views(self):
        return self.query("""
            SELECT viewname::text, definition FROM pg_views WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
            UNION ALL SELECT matviewname::text, definition FROM pg_matviews
            UNION ALL SELECT proname::text, prosrc FROM pg_proc WHERE oid >= 16384""")

    def unfinished(self):
        """The tables that an open transaction changed whose application does nothing."""
        return [name for name, in self.query("""
            SELECT DISTINCT relname::text FROM pg_locks l JOIN pg_stat_activity a USING (pid) JOIN pg_class c ON c.oid = l.relation
             WHERE a.datname = current_database() AND a.state LIKE 'idle in transaction%' AND l.mode = 'RowExclusiveLock'
               AND c.relkind IN ('r', 'p') AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())""")]

    def code(self):
        """See db_inside.reached. What is written in C runs as one step if it belongs to a known extension, or if an operator or
        a type uses it. A view, a default, a check, a policy or a function leads to every function that it depends on, and
        so does each statement for an operator, a cast, a domain or an index, which have no name of their own in it."""
        return self.query(f"""
            WITH code AS (
                SELECT p.oid, proname::text AS name, lanname AS language,
                       prorettype = 'trigger'::regtype AS triggered,
                       CASE WHEN lanname IN ('sql', 'plpgsql', 'internal') THEN nullif(prosrc, '')
                            WHEN EXISTS (SELECT FROM pg_depend d JOIN pg_extension e ON e.oid = d.refobjid WHERE d.classid = 'pg_proc'::regclass
                                                 AND d.objid = p.oid AND d.deptype = 'e' AND extname IN {ONE_STEP}) THEN '' END AS source
                  FROM pg_proc p JOIN pg_language l ON l.oid = prolang),
            tables AS (SELECT oid, relname::text AS name, relkind FROM pg_class),
            users(id, kind, change, name) AS (
                SELECT r.oid, 'pg_rewrite'::regclass::oid, false, name FROM pg_rewrite r JOIN tables c ON c.oid = ev_class
                UNION ALL SELECT p.oid, 'pg_policy'::regclass::oid, false, name FROM pg_policy p JOIN tables c ON c.oid = polrelid
                UNION ALL SELECT a.oid, 'pg_attrdef'::regclass::oid, true, name FROM pg_attrdef a JOIN tables c ON c.oid = adrelid
                UNION ALL SELECT x.oid, 'pg_constraint'::regclass::oid, true, name FROM pg_constraint x JOIN tables c ON c.oid = conrelid
                UNION ALL SELECT t.oid, 'pg_trigger'::regclass::oid, true, name FROM pg_trigger t JOIN tables c ON c.oid = tgrelid
                UNION ALL SELECT oid, 'pg_proc'::regclass::oid, false, name FROM code)
            SELECT 'routine', name, source FROM code WHERE oid >= 16384 AND NOT triggered
            UNION ALL
            SELECT DISTINCT CASE WHEN change THEN 'change' ELSE 'leads' END, users.name, code.name
              FROM pg_depend d JOIN code ON code.oid = d.refobjid LEFT JOIN users ON id = objid AND kind = classid
             WHERE d.refclassid = 'pg_proc'::regclass AND d.classid <> 'pg_event_trigger'::regclass AND code.oid >= 16384
               AND (users.name IS NOT NULL OR language NOT IN ('c', 'internal'))
            UNION ALL
            SELECT 'trigger', c.name, source FROM pg_trigger t JOIN tables c ON c.oid = tgrelid JOIN code ON code.oid = tgfoid WHERE NOT tgisinternal
            UNION ALL
            SELECT 'trigger', name, NULL FROM pg_rewrite r JOIN tables c ON c.oid = ev_class WHERE rulename <> '_RETURN' AND r.oid >= 16384
            UNION ALL
            SELECT 'trigger', name, concat(pg_get_expr(polqual, polrelid), ' ', pg_get_expr(polwithcheck, polrelid))
              FROM pg_policy JOIN tables c ON c.oid = polrelid
            UNION ALL
            SELECT 'leads', word, name FROM pg_event_trigger JOIN code ON code.oid = evtfoid, unnest(ARRAY['create', 'alter', 'drop', 'grant']) word
            UNION ALL
            SELECT 'routine', name, NULL FROM tables WHERE relkind = 'f'
            UNION ALL
            SELECT 'leads', viewname::text, definition FROM pg_views WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
            UNION ALL
            SELECT 'change', one.name, other.name FROM pg_inherits JOIN tables one ON one.oid IN (inhrelid, inhparent)
              JOIN tables other ON other.oid IN (inhrelid, inhparent) AND other.oid <> one.oid
            UNION ALL
            SELECT 'change', one.name, other.name FROM pg_constraint JOIN tables one ON one.oid = confrelid JOIN tables other ON other.oid = conrelid
             WHERE contype = 'f' AND NOT (confdeltype IN ('a', 'r') AND confupdtype IN ('a', 'r'))""")

    def waiting(self):
        return self.query("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                          " AND wait_event_type = 'Lock' AND backend_type = 'client backend'")[0][0]

    def names(self):
        version = self.query("SELECT version()")[0][0]
        if "CockroachDB" in version:
            return ["cockroachdb"]
        if "-YB-" in version:
            return ["yugabytedb"]
        extended = self.query("SELECT count(*) FROM pg_available_extensions WHERE name = 'timescaledb'")[0][0]
        return ["timescaledb"] * extended + ["postgres", "postgresql"]

    def plain(self, *queries):
        """What a session finds that asks for no settings of its own, as this one does. Those would hide the server's."""
        class Plain(type(self)):
            settings = {}

        with closing(Plain(self.address)) as session:
            return list(map(session.query, queries))

    HELD = "pg_relation_size(c.oid) > 0"  # A user without rights may not read some tables. They only count if they hold anything.

    def identity(self):
        # A new database is a copy of the server's template: everything in every table counts, also in the system's own.
        tables = self.query("SELECT c.oid::regclass::text, has_table_privilege(c.oid, 'SELECT') FROM pg_class c"
                            f" WHERE relkind IN ('r', 'S', 'm') AND (NOT relisshared OR relname IN {SHARED})"
                            f" AND c.oid::regclass::text NOT IN {STATISTICS} AND {self.HELD} ORDER BY 1")
        for table, readable in tables:
            need(readable, f"this user may not read {table}, which every new database gets")
        rows = {"pg_class": f"to_jsonb(t) - ARRAY{MOVING}"}
        # A setting with a name of the application's own is not in pg_settings. The files and the command that started the server have it.
        need(self.query("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")[0][0],
             "only a superuser may read the settings with names of their own, such as app.mode, in the server's files")
        pending, = self.query("SELECT count(*) FROM (SELECT sourcefile FROM pg_file_settings UNION SELECT current_setting('config_file')"
                              " UNION SELECT current_setting('data_directory') || '/postgresql.auto.conf') f(name),"
                              " pg_stat_file(name, true) s WHERE s.modification > pg_conf_load_time()")
        need(not pending[0], "a settings file of the server changed since the server read it: reload it")
        return self.plain(
            " UNION ALL ".join(f"SELECT {self.text(table)}, sum(hashtextextended(({rows.get(table, 't')})::text, 0)::numeric)::text FROM (TABLE {table}) t"
                               " HAVING count(*) > 0" for table, _ in tables) + " ORDER BY 1",
            "SELECT version()",
            "SELECT name, setting FROM pg_settings ORDER BY name",
            "SELECT DISTINCT name, current_setting(name, true) FROM pg_file_settings ORDER BY name",
            "SELECT pg_read_file('postmaster.opts', 0, 1000000, true)",
            "SELECT setrole, setconfig FROM pg_db_role_setting WHERE setdatabase = 0 ORDER BY setrole",
            "SELECT to_jsonb(d) - ARRAY['oid', 'datname', 'datfrozenxid', 'datminmxid'] FROM pg_database d"
            " WHERE datname = current_database()",
            "SELECT to_jsonb(r) - 'oid' FROM pg_roles r ORDER BY rolname",
            "SELECT name, default_version, installed_version FROM pg_available_extensions ORDER BY name")

    BEGIN, PATIENCE = "BEGIN", "SET lock_timeout = '10s'"

    @staticmethod
    def create(admin, name):
        admin.execute(f'CREATE DATABASE "{name}"')

    @staticmethod
    def drop(admin, name):
        admin.execute(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{name}'")
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')


# Extensions whose functions in C read no table of the application, or do so in one step.
ONE_STEP = ("pgcrypto", "uuid-ossp", "pg_trgm", "citext", "hstore", "ltree", "unaccent", "btree_gin", "btree_gist", "fuzzystrmatch", "intarray",
            "cube", "earthdistance", "isn", "seg", "vector", "moddatetime", "timescaledb", "postgis", "postgis_topology", "postgis_raster",
            "pg_stat_statements", "dict_int", "dict_xsyn", "tsm_system_rows", "tsm_system_time", "bloom", "pgrowlocks", "pageinspect")
# Tables of the whole server that change what a database allows.
SHARED = "pg_auth_members", "pg_parameter_acl", "pg_tablespace"
# What the server writes by itself when it cleans up. It can change how fast an answer comes, but not what it is.
STATISTICS = "pg_statistic", "pg_statistic_ext_data"
MOVING = ["relpages", "reltuples", "relallvisible", "relallfrozen", "relfrozenxid", "relminmxid", "relfilenode"]


class CockroachOrder(PostgresOrder):
    PRIVATE = private(SETTING)  # BEGIN decides which commits the transaction will see.


class Cockroach(Postgres):
    Order = CockroachOrder
    state = None  # It has no digest of a row as PostgreSQL has. See db_unread.Unread.

    def protect(self):
        super().protect()
        try:
            self.execute("SET allow_unsafe_internals = on")  # Recent versions hide the lock table without it.
        except DatabaseError:
            pass  # An older version shows it anyway.

    def code(self):
        """Its catalogue does not say which table a trigger watches, so a function for triggers counts for every statement."""
        functions = self.query("SELECT proname, prosrc FROM pg_proc WHERE prorettype = 'trigger'::regtype")
        return [*super().code(), *(row for name, source in functions for row in (("routine", name, source), ("leads", None, name)))]

    def waiting(self):
        return self.query("SELECT count(DISTINCT txn_id) FROM crdb_internal.cluster_locks"
                          " WHERE NOT granted AND database_name = current_database()")[0][0]

    def identity(self):
        session, *found = self.plain("SHOW ALL", "SELECT version()", "SHOW ALL CLUSTER SETTINGS", "SHOW ROLES", "SHOW SYSTEM GRANTS",
                                     "SELECT role_name, settings FROM system.database_role_settings WHERE database_id = 0 ORDER BY 1")
        return [[row for row in session if row[0] not in ("database", "session_id")], *found]

    @staticmethod
    def drop(admin, name):
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" CASCADE')


class Yugabyte(Postgres):
    HELD = "true"  # It says that its own tables have no size.
    state = None  # Reading every table would take too long. See db_unread.Unread.

    def protect(self):
        super().protect()
        self.execute("SET yb_locks_min_txn_age = 0")  # It hides the locks of a young transaction otherwise.

    def waiting(self):
        # A lone statement waits without a transaction.
        return self.query("SELECT count(DISTINCT coalesce(ybdetails->>'transactionid', waitstart::text)) FROM pg_locks"
                          " WHERE NOT granted AND database ="
                          " (SELECT oid FROM pg_database WHERE datname = current_database())")[0][0]
