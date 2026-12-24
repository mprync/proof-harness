"""Run every database claim against real servers, each named by one of VARIABLES."""
from contextlib import ExitStack, closing
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

from .db_aes import decrypt, encrypt
from .databases import PREFIX, Keeper, check, connect, fill, find, identity, private, session
from .db_postgres import Cockroach, Postgres
from .db_mysql import MySQL, TiDB
from .db_oracle import Oracle, exact
from .db_inside import reached
from .db_sqlserver import SqlServer
from .db_wire import Address, DatabaseError
from .engines import ENGINES
from .manifest import proof_size
from .project import Project, close

AGENT = Path(__file__).resolve().parent
ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", AGENT.parent / "target/release/proof-harness")).resolve()
VARIABLES = ("PROOF_HARNESS_PG", "PROOF_HARNESS_MYSQL", "PROOF_HARNESS_MARIADB", "PROOF_HARNESS_MSSQL", "PROOF_HARNESS_COCKROACH",
             "PROOF_HARNESS_YUGABYTE", "PROOF_HARNESS_TIMESCALE", "PROOF_HARNESS_TIDB", "PROOF_HARNESS_ORACLE")
SERVERS = [name for name in VARIABLES if os.environ.get(name)]
LISTING = {"postgres": "SELECT datname FROM pg_database", "sqlserver": "SELECT name FROM sys.databases",
           "mysql": "SELECT schema_name FROM information_schema.schemata",
           "oracle": "SELECT lower(username) FROM all_users"}

# A bank with a connection for each request thread. DATABASE_URL is its only setting.
APP = '''import json, os, signal, sys
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, os.environ["DRIVERS"])
from databases import connect, Address
url = os.environ["DATABASE_URL"]
sqlite = url.startswith("sqlite:")
engine = "sqlite" if sqlite else Address(url).client.SCHEMES[0]
pool = []
class Bank(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_POST(self):
        amount = json.loads(self.rfile.read(int(self.headers["Content-Length"])), parse_float=Decimal)["amount"]
        db = pool.pop() if pool else connect(url.replace("sqlite:///", "sqlite:/"))
        status, body = withdraw(db, amount)
        pool.append(db)
        body = json.dumps(body, default=float).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
def withdraw(db, amount):
    BODY
app = ThreadingHTTPServer(("127.0.0.1", 0), Bank)
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
print(f"http://127.0.0.1:{app.server_port}", flush=True)
app.serve_forever()
'''
LOST = '''balance = db.query("SELECT balance FROM account WHERE id = 1")[0][0]
    if amount > balance:
        return 409, {"left": balance}
    db.execute("UPDATE account SET balance = ? WHERE id = 1", [balance - amount])
    return 200, {"left": balance - amount}'''
LOCKED = '''hint, tail = (" WITH (UPDLOCK)", "") if engine == "sqlserver" else ("", " FOR UPDATE")
    db.execute(getattr(db, "BEGIN", "BEGIN"))
    balance = db.query(f"SELECT balance FROM account{hint} WHERE id = 1{tail}")[0][0]
    if amount <= balance:
        db.execute("UPDATE account SET balance = ? WHERE id = 1", [balance - amount])
    db.execute("COMMIT")
    return (200, {"left": balance - amount}) if amount <= balance else (409, {"left": balance})'''

# One setting of each server that can change an answer, and how to put it back.
SETTINGS = {
    **dict.fromkeys(("postgres", "timescaledb"), (["ALTER SYSTEM SET extra_float_digits = 0", "SELECT pg_reload_conf()", "SELECT pg_sleep(0.5)"],
                                                  ["ALTER SYSTEM RESET extra_float_digits", "SELECT pg_reload_conf()", "SELECT pg_sleep(0.5)"])),
    "yugabytedb": (["ALTER ROLE yugabyte SET extra_float_digits = 0"], ["ALTER ROLE yugabyte RESET extra_float_digits"]),
    "cockroachdb": (["SET CLUSTER SETTING sql.defaults.default_int_size = 4"], ["RESET CLUSTER SETTING sql.defaults.default_int_size"]),
    **dict.fromkeys(("mysql", "mariadb", "tidb"), (["SET GLOBAL div_precision_increment = 6"], ["SET GLOBAL div_precision_increment = 4"])),
    "sqlserver": (["EXEC sp_configure 'nested triggers', 0", "RECONFIGURE"], ["EXEC sp_configure 'nested triggers', 1", "RECONFIGURE"]),
    "oracle": (["ALTER SYSTEM SET nls_length_semantics = 'CHAR'"], ["ALTER SYSTEM SET nls_length_semantics = 'BYTE'"]),
}
# What every new database gets besides its schema, each with what takes it back: PostgreSQL copies `template1` and SQL Server
# `model`, and MySQL has tables for the whole server.
ZONE = "FROM mysql.time_zone{} WHERE time_zone_id = 4242"
INHERITED = {
    # YugabyteDB takes seconds for each of these, so two of them stand for the rest.
    "yugabytedb": ("template1", [
        ("CREATE TABLE rate(id int)", "DROP TABLE rate"),
        ("COMMENT ON SCHEMA public IS 'the shop'", "COMMENT ON SCHEMA public IS 'standard public schema'")]),
    **dict.fromkeys(("postgres", "timescaledb"), ("template1", [
        ("CREATE TABLE rate(id serial)", "DROP TABLE rate"),
        ("SELECT lo_create(4242)", "SELECT lo_unlink(4242)"),
        ("GRANT CREATE ON SCHEMA public TO pg_read_all_data", "REVOKE CREATE ON SCHEMA public FROM pg_read_all_data"),
        ("CREATE TEXT SEARCH CONFIGURATION public.shop (COPY = pg_catalog.english)", "DROP TEXT SEARCH CONFIGURATION public.shop"),
        ("ALTER TEXT SEARCH CONFIGURATION pg_catalog.english ALTER MAPPING FOR asciiword WITH simple",
         "ALTER TEXT SEARCH CONFIGURATION pg_catalog.english ALTER MAPPING FOR asciiword WITH english_stem"),
        ("ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO PUBLIC", "ALTER DEFAULT PRIVILEGES REVOKE SELECT ON TABLES FROM PUBLIC"),
        ("ALTER FUNCTION pg_catalog.lower(text) CALLED ON NULL INPUT", "ALTER FUNCTION pg_catalog.lower(text) STRICT"),
        ("COMMENT ON SCHEMA public IS 'the shop'", "COMMENT ON SCHEMA public IS 'standard public schema'")])),
    "sqlserver": ("model", [
        ("GRANT CREATE TABLE TO public", "REVOKE CREATE TABLE FROM public"),
        ("CREATE TYPE money2 FROM decimal(9, 2)", "DROP TYPE money2"),
        ("CREATE ROLE clerk", "DROP ROLE clerk"),
        ("ALTER DATABASE model SET ANSI_NULL_DEFAULT ON", "ALTER DATABASE model SET ANSI_NULL_DEFAULT OFF")]),
    **dict.fromkeys(("mysql", "mariadb"), (None, [
        ("INSERT INTO mysql.time_zone_name VALUES('Mars/Base', 4242)", "DELETE " + ZONE.format("_name")),
        ("INSERT INTO mysql.time_zone_transition_type VALUES(4242, 0, 3600, 0, 'MARS')", "DELETE " + ZONE.format("_transition_type"))])),
}
# Code that uses tables, and what makes a server run it without naming it: the schema, and what is found behind each statement.
TAKE = "UPDATE account SET balance = balance - 1 WHERE id = (SELECT min(id) FROM account)"
FUNCTION = "CREATE FUNCTION {}(a numeric) RETURNS {} LANGUAGE plpgsql {} AS $$ BEGIN {}; RETURN {}; END $$"
TRIGGER = "CREATE TRIGGER t BEFORE INSERT OR UPDATE OR DELETE ON {} FOR EACH ROW EXECUTE FUNCTION noted()"
NOTED = f"CREATE FUNCTION noted() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {TAKE}; RETURN NEW; END $$"
ROUTINES = [f"CREATE FUNCTION {name}(a int) RETURNS int {{}}BEGIN {TAKE}; RETURN a; END" for name in ("take", "`with-draw`", "`Draw Cash`")]
BEHIND = {
    **dict.fromkeys(("postgres", "timescaledb"), [
        ([FUNCTION.format(name, "numeric", kind, TAKE, "a") for name, kind in (("take", ""), ('"with-draw"', "IMMUTABLE"), ('"Draw Cash"', "STABLE"))]
         + [FUNCTION.format("pure", "numeric", "", "a := a + 1", "a"),
            "CREATE FUNCTION sum(a int, b int) RETURNS int LANGUAGE sql AS 'SELECT a + b'", FUNCTION.format("wrap", "numeric", "", "a := take(a)", "a"),
            FUNCTION.format("written", "numeric", "", "EXECUTE 'SELECT ta' || 'ke(1)'", "a"),
            "CREATE FUNCTION atomic(a numeric) RETURNS numeric LANGUAGE sql BEGIN ATOMIC SELECT take(a); END",
            "CREATE FUNCTION pair(s numeric, a numeric) RETURNS numeric LANGUAGE plpgsql AS $$ BEGIN RETURN take(a); END $$",
            "CREATE AGGREGATE taken(numeric) (sfunc = pair, stype = numeric)",
            "CREATE TABLE plain(a numeric DEFAULT take(1))", "CREATE TABLE checked(a numeric CHECK (take(a) > 0))",
            "CREATE VIEW seen AS SELECT take(balance) AS a FROM account", "CREATE TABLE guarded(a numeric)",
            "CREATE POLICY own ON guarded USING (take(a) > 0)",
            "CREATE TABLE owned(a text)", "CREATE POLICY own ON owned USING (a = (SELECT current_setting('app.user')))"],
         {"SELECT take(1)": ["take"], 'SELECT "with-draw"(1)': ["with-draw"], 'SELECT "Draw Cash"(1)': ["Draw Cash"], "SELECT TAKE (1)": ["take"],
          "SELECT wrap(1)": ["take"], "SELECT written(1)": ["written"], "SELECT atomic(1)": ["atomic", "take"], "SELECT taken(1)": ["take"],
          "INSERT INTO plain DEFAULT VALUES": ["take"], "INSERT INTO checked VALUES (1)": ["take"], "SELECT a FROM seen": ["take"],
          "SELECT a FROM guarded": ["take"], "DELETE FROM owned": [], "SELECT pure(1)": [], "SELECT sum(1, 2)": [], "UPDATE account SET balance = balance - 1": [], "SELECT a FROM plain": []}),
        ([NOTED, "CREATE TABLE base(a int PRIMARY KEY)", "CREATE TABLE child() INHERITS (base)", TRIGGER.format("child"),
          "CREATE TABLE line(a int REFERENCES base ON DELETE CASCADE)", TRIGGER.format("line"), "CREATE TABLE \"my-orders\"(a int)",
          TRIGGER.format('"my-orders"'), "CREATE VIEW through AS SELECT a FROM \"my-orders\"", "CREATE TABLE ruled(a int)",
          "CREATE FUNCTION watch() RETURNS event_trigger LANGUAGE plpgsql AS $$ BEGIN PERFORM 1 FROM account; END $$",
          "CREATE EVENT TRIGGER e ON ddl_command_end EXECUTE FUNCTION watch()",
          "CREATE RULE r AS ON INSERT TO ruled DO ALSO INSERT INTO account VALUES (5, 5)", "CREATE TABLE free(a int)"],
         {"UPDATE base SET a = 1": ["child", "line"], 'INSERT INTO "my-orders" VALUES (1)': ["my-orders"], "INSERT INTO through VALUES (1)": ["my-orders"],
          "INSERT INTO ruled VALUES (1)": ["ruled"], "CREATE TABLE more(a int)": ["watch"], "INSERT INTO free VALUES (1)": [], "SELECT a FROM base": [],
          "SELECT a FROM base FOR UPDATE": []}),
        ([FUNCTION.format("take", "numeric", "", TAKE, "a"), "CREATE OPERATOR ~~> (FUNCTION = take, RIGHTARG = numeric)"], {"SELECT ~~> 1": ["take"]}),
        (["CREATE TYPE cents AS (n numeric)", FUNCTION.format("tocents", "cents", "", TAKE, "ROW(a)"),
          "CREATE CAST (numeric AS cents) WITH FUNCTION tocents(numeric)"], {"SELECT 1.5::cents": ["tocents"]}),
        ([FUNCTION.format("fits", "boolean", "", TAKE, "true"), "CREATE DOMAIN money2 AS numeric CHECK (fits(VALUE))"],
         {"SELECT 1::money2": ["fits"]})]),
    "cockroachdb": [
        ([f"CREATE FUNCTION {name}(a int) RETURNS int LANGUAGE SQL AS $$ {TAKE}; SELECT a $$" for name in ("take", '"with-draw"')]
         + ["CREATE FUNCTION pure(a int) RETURNS int LANGUAGE SQL AS $$ SELECT a + 1 $$", "CREATE TABLE plain(a int)"],
         {"SELECT take(1)": ["take"], 'SELECT "with-draw"(1)': ["with-draw"], "DELETE FROM plain": [], "SELECT pure(1)": []}),
        ([NOTED, "CREATE TABLE plain(a int)", "CREATE TRIGGER t BEFORE INSERT ON plain FOR EACH ROW EXECUTE FUNCTION noted()"],
         {"INSERT INTO plain VALUES (1)": ["noted"]})],
    **dict.fromkeys(("mysql", "mariadb"), [
        ([*(routine.format("DETERMINISTIC MODIFIES SQL DATA ") for routine in ROUTINES),
          "CREATE FUNCTION pure(a int) RETURNS int DETERMINISTIC NO SQL RETURN a + 1", "CREATE TABLE free(a int)",
          "CREATE TABLE `my-orders`(a int)", f"CREATE TRIGGER t AFTER INSERT ON `my-orders` FOR EACH ROW {TAKE}",
          "CREATE VIEW through AS SELECT a FROM `my-orders`"],
         {"SELECT take(1)": ["take"], "SELECT TAKE (1)": ["take"], "SELECT `with-draw`(1)": ["with-draw"], "SELECT `Draw Cash`(1)": ["Draw Cash"],
          "INSERT INTO `my-orders` VALUES (1)": ["my-orders"], "INSERT INTO through VALUES (1)": ["my-orders"],
          "REPLACE INTO `my-orders` VALUES (1)": ["my-orders"], "/*!50000 INSERT */ INTO `my-orders` VALUES (1)": ["my-orders"],
          "SELECT pure(1)": [], "INSERT INTO free VALUES (1)": [], "SELECT a FROM through": []})]),
    "sqlserver": [
        (["CREATE FUNCTION pure(@a int) RETURNS int AS BEGIN RETURN @a + 1 END",
          "CREATE FUNCTION held(@a int) RETURNS int AS BEGIN RETURN (SELECT count(*) FROM account WHERE balance > @a) END",
          f"CREATE PROCEDURE [with-draw] AS {TAKE}", "CREATE SYNONYM other FOR [with-draw]", "CREATE TABLE plain(a int DEFAULT dbo.held(1))",
          "CREATE TABLE base(a int PRIMARY KEY)", "CREATE TABLE line(a int REFERENCES base(a) ON DELETE CASCADE)",
          f"CREATE TRIGGER t ON line AFTER DELETE AS {TAKE}", "CREATE VIEW through AS SELECT a FROM line", "CREATE TABLE free(a int)"],
         {"EXEC [with-draw]": ["with-draw"], "EXEC other": ["with-draw"], "SELECT dbo.held(1)": ["held"], "INSERT INTO plain DEFAULT VALUES": ["held"],
          "DELETE FROM base": ["line"], "DELETE FROM through": ["line"], "SELECT dbo.pure(1)": [], "INSERT INTO free VALUES (1)": [],
          "SELECT a FROM base": []})],
}
VERSIONS = r"PostgreSQL 1\d|CockroachDB|MariaDB|\b[89]\.\d+\.\d+|SQL Server 20|Oracle"
# Neither can load a library: macOS protects its own programs, and this one is static on Linux.
PROTECTED = "/usr/bin/true" if sys.platform == "darwin" else "/sbin/ldconfig"


def protocol(url):
    return Address(url).client.SCHEMES[0]


def each_server(test):
    def run(self):
        if not SERVERS:
            self.skipTest("set " + ", ".join(VARIABLES) + " to test real database servers")
        for name in SERVERS:
            with self.subTest(server=name):
                test(self, name, os.environ[name])
    return run


def names(url):
    with closing(connect(url)) as admin:
        return {name for name, in admin.query(LISTING[protocol(url)]) if name.startswith(PREFIX)}


class Offline(unittest.TestCase):
    def bind(self, driver, sql, *args):
        return driver.bind(object.__new__(driver), sql, args)

    def test_values_replace_only_real_placeholders(self):
        self.assertEqual(self.bind(Postgres, "SELECT ?, '?', \"?\", $a$?$a$ -- ?\n/* ? */, ?", 1, None),
                         "SELECT (1), '?', \"?\", $a$?$a$ -- ?\n/* ? */, NULL")
        self.assertEqual(self.bind(Postgres, "SELECT ?", "it's \\"), "SELECT 'it''s \\'")
        self.assertEqual(self.bind(MySQL, r"SELECT '\'?', `?`, ? # ?", "'"), r"SELECT '\'?', `?`, _utf8mb4 X'27' # ?")
        self.assertEqual(self.bind(SqlServer, "SELECT [?], ?", "a"), "SELECT [?], CAST(0x6100 AS nvarchar(1))")
        self.assertEqual(self.bind(MySQL, "SELECT 1-?", -2), "SELECT 1-(-2)")
        self.assertEqual(self.bind(Postgres, "SELECT ?", 0.1), "SELECT (0.1)")
        self.assertEqual(self.bind(Postgres, "SELECT a ? 'b'"), "SELECT a ? 'b'")
        for sql, args in (("SELECT ?", (1, 2)), ("SELECT ?, ?", (1,)), ("SELECT '?'", (1,))):
            with self.subTest(sql=sql), self.assertRaises(DatabaseError):
                self.bind(Postgres, sql, *args)
        with self.assertRaises(DatabaseError):
            self.bind(Postgres, "SELECT ?", float("inf"))

    def test_a_scenario_can_name_every_engine(self):
        for engine in ENGINES:
            spec = {"engine": engine, "env": "DATABASE_URL"}
            if engine == "command":
                spec |= {"run": ["client", "{dir}"], "read": ["client", "{dir}"]}
            with self.subTest(engine):
                check(spec)

    def test_only_requests_that_no_other_connection_can_notice_go_unordered(self):
        def mysql(*packets):
            return b"".join(len(p).to_bytes(3, "little") + b"\0" + p for p in packets)

        def postgres(text):
            return b"Q" + (len(text) + 5).to_bytes(4, "big") + text + b"\0"

        def begins(*packets):
            return b"".join(b"\x0e\1" + (16).to_bytes(2, "big") + bytes(4) + (4).to_bytes(4, "little")
                            + p + bytes(2) for p in packets)

        def oracle(text, call=b"\x5e"):
            body = b"\0\0\3" + call + b"\1\2\x80\x21\0" + bytes([len(text)]) + text + b"\1\1\0"
            return (len(body) + 8).to_bytes(4) + b"\6\0\0\0" + body
        level = b"TRANSACTION ISOLATION LEVEL READ COMMITTED"
        for reader, harmless, data in (
                (MySQL.Order, True, mysql(b"\3BEGIN")),
                (MySQL.Order, True, mysql(b"\3\0\1BEGIN")),
                (MySQL.Order, True, mysql(b"\3\0\1SET " + level)),
                (MySQL.Order, True, mysql(b"\3SET autocommit=0")),
                (MySQL.Order, True, mysql(b"\2bank")),
                (MySQL.Order, True, mysql(b"\x16SELECT 1")),
                (MySQL.Order, False, mysql(b"\x16DELETE FROM t", b"\x17" + bytes(9))),
                (MySQL.Order, False, mysql(b"\x0e", b"\3DELETE FROM t")),
                (MySQL.Order, False, mysql(b"\3START TRANSACTION WITH CONSISTENT SNAPSHOT")),
                (MySQL.Order, False, mysql(b"\3SET GLOBAL " + level)),
                (Postgres.Order, True, postgres(b"BEGIN " + level)),
                (Postgres.Order, False, postgres(b"BEGIN; DELETE FROM t")),
                (Postgres.Order, False, postgres(b"BEGIN") + postgres(b"DELETE FROM t")),
                (TiDB.Order, True, mysql(b"\3SET autocommit=0")),
                (TiDB.Order, False, mysql(b"\3BEGIN")),
                (Cockroach.Order, True, postgres(b"SET " + level)),
                (Cockroach.Order, False, postgres(b"BEGIN")),
                (SqlServer.Order, True, begins(b"\5\0")),
                (SqlServer.Order, False, begins(b"\7\0")),
                (SqlServer.Order, False, begins(b"\5\0", b"\7\0")),
                (Oracle.Order, True, oracle(b"SET " + level)),
                (Oracle.Order, True, oracle(b"", b"\x09")),
                (Oracle.Order, True, b"\0\0\0\x0b\x0c\0\0\0\1\0\2"),
                (Oracle.Order, False, b"\0\0\0\x0b\x0c\0\0\0\1\0\2" + oracle(b"COMMIT")),
                (Oracle.Order, False, oracle(b"SET " + level) + oracle(b"COMMIT")),
                (Oracle.Order, False, oracle(b"/*.SET " + level + b"*/ DELETE FROM t")),
                (Oracle.Order, False, oracle(b"BEGIN SET " + level + b"; DELETE FROM t; END;")),
                (Oracle.Order, False, oracle(b"SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")),
                (Oracle.Order, False, oracle(b"COMMIT")),
                (Oracle.Order, False, oracle(b"", b"\x0e"))):
            with self.subTest(reader=reader.__name__, data=data):
                self.assertIs(reader().harmless(data), harmless)
        busy = MySQL.Order()
        busy.open = True
        self.assertFalse(busy.harmless(mysql(b"\3BEGIN")))

    def test_only_a_named_local_server_is_accepted_and_no_error_shows_the_password(self):
        env = {"PG": "postgres://me:s3cret@127.0.0.1:1/x", "FAR": "postgres://me:s3cret@db.example.com/x",
               "BAD": "postgres://me:s3cret@127.0.0.1:port/x", "ODD": "gopher://me:s3cret@127.0.0.1/0"}
        good = {"server": "$ENV:PG", "env": "DATABASE_URL"}
        with patch.dict(os.environ, env):
            self.assertEqual(find(good)[1].tls, "prefer")
            self.assertEqual(find({**good, "server": "$ENV:FAR", "remote": True})[1].tls, "verify-full")
            for change in ({"server": "$ENV:FAR"}, {"server": "$ENV:BAD"}, {"server": "$ENV:ODD"},
                           {"server": "$ENV:UNSET"}, {"server": env["PG"]}, {"engine": "mysql"}, {"server": None}):
                with self.subTest(change=change), self.assertRaises(DatabaseError) as caught:
                    find({**good, **change})
                self.assertNotIn("s3cret", str(caught.exception))
        for bad in ({"env": ""}, {"env": {}}, {}, {"env": "A", "other": 1}, {"env": "A", "schema": "x.sql"},
                    {"env": "A", "remote": 1}, {"env": "A", "engine": "sqlite", "server": "x"}):
            with self.subTest(bad=bad), self.assertRaises(DatabaseError):
                check(bad)

    def test_the_address_takes_the_form_the_application_reads(self):
        address = Address("postgresql://me:p%40ss@localhost:5433/postgres?sslmode=disable")
        self.assertEqual(fill("DATABASE_URL", address.but(path="db1").values()),
                         {"DATABASE_URL": "postgresql://me:p%40ss@localhost:5433/db1?sslmode=disable"})
        env = {"ConnectionStrings__Shop": "Host={host};Port={port};Database={name};Username={user};Password={password}",
               "JDBC_URL": "jdbc:postgresql://{host}:{port}/{name}?user={user_url}&password={password_url}",
               "ODBC": "Driver={ODBC Driver 18 for SQL Server};Database={name}"}
        self.assertEqual(fill(env, address.but(path="db1").values(9)), {
            "ConnectionStrings__Shop": "Host=127.0.0.1;Port=9;Database=db1;Username=me;Password=p@ss",
            "JDBC_URL": "jdbc:postgresql://127.0.0.1:9/db1?user=me&password=p%40ss",
            "ODBC": "Driver={ODBC Driver 18 for SQL Server};Database=db1"})
        with self.assertRaises(DatabaseError):
            fill({"A": "{pasword}"}, address.but(path="db1").values(9))

    def test_client_programs_commands_split_a_schema_file(self):
        mysql, server = object.__new__(MySQL), object.__new__(SqlServer)
        script = "SELECT 1;\nDELIMITER //\nCREATE A; B //\nCREATE C//\ndelimiter ;\nSELECT 2;"
        self.assertEqual([b.strip() for b in mysql.batches(script) if b.strip()],
                         ["SELECT 1;", "CREATE A; B", "CREATE C", "SELECT 2;"])
        self.assertEqual([b.strip() for b in server.batches("A\ngo\nB -- GO\nGO;\r\nC")], ["A", "B -- GO", "C"])
        block = "-- One.\nCREATE OR REPLACE TRIGGER t BEFORE INSERT ON a BEGIN x := 1; y := 8 / 2; END;"
        file = ("INSERT INTO a VALUES ('x;', q'[it's;]', \"b;\") -- c;\n; DELETE FROM a;\n"
                f"{block}\n/\nSELECT 1 /* ; */;\r\n / \r\n")
        self.assertEqual([b.strip() for b in object.__new__(Oracle).batches(file) if b.strip()],
                         ["INSERT INTO a VALUES ('x;', q'[it's;]', \"b;\") -- c;", "DELETE FROM a"]
                         + [block, "SELECT 1 /* ; */"])

    def test_oracle_keys_values_and_users(self):
        # NIST SP 800-38A F.2.5, with its first vector moved into the text.
        key = bytes.fromhex("603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4")
        text = bytes(a ^ b for a, b in zip(range(16), bytes.fromhex("6bc1bee22e409f96e93d7e117393172a")))
        self.assertEqual(encrypt(key, text)[:16].hex(), "f58c4c04d6e5f1ba779eabfb5f7bfbd6")
        self.assertEqual(decrypt(key, encrypt(key, text))[:16], text)
        for raw, scale, value in (("80", 0, "0"), ("c102", 0, "1"), ("3e6466", 0, "-1"), ("c10a18", 2, "9.23"),
                                  ("c1020b", 2, "1.10"), ("c20b", 0, "1000"), ("bf0d", -127, "0.0012"),
                                  ("3e645b66", 2, "-1.10")):
            with self.subTest(raw=raw):
                self.assertEqual(str(exact(bytes.fromhex(raw), scale)), value)
        self.assertEqual(object.__new__(Oracle).text("'" + "é" * 2000),
                         "TO_CLOB('''" + "é" * 1999 + "')||TO_CLOB('é')")
        address = Address("oracle://system:s3cret@127.0.0.1/FREEPDB1")
        mine, other = Oracle.place(address, "proof_harness_a"), Oracle.place(address, "proof_harness_b")
        self.assertEqual((mine.user, mine.path), ("PROOF_HARNESS_A", "FREEPDB1"))
        self.assertNotEqual(mine.password, other.password)
        self.assertNotIn("s3cret", mine.password)


class Clients(unittest.TestCase):
    @each_server
    def test_exact_values_survive_the_round_trip(self, name, url):
        engine = protocol(url)
        with closing(connect(url)) as db:
            awkward = "é ' \\ \" ? 日本 😀\n\t"
            big = Decimal("12345678901234567890.123456789")
            self.assertEqual(db.query("SELECT ?, ?, ?, ?, ?", [awkward, -(2**63), None, "", big]),
                             [(awkward, -(2**63), None, None if engine == "oracle" else "", big)])
            self.assertEqual(db.query("SELECT ? WHERE 1 = 0", [1]), [])
            for _ in range(2):
                with self.assertRaises(DatabaseError):
                    db.query("SELECT nothing FROM nowhere")
                self.assertEqual(db.query("SELECT 7"), [(7,)])
            with self.assertRaises(DatabaseError):
                db.query("SELECT 1; SELECT 2")
            self.assertEqual(db.query("SELECT ?", ["x" * 100_000])[0][0], "x" * 100_000)
            samples = {
                "oracle": ("SELECT true, CAST(1.1 AS number(9,2)), 0.1d, -2.5f, hextoraw('00ff'), DATE'2024-02-29',"
                           " JSON_OBJECT('a' VALUE JSON_ARRAY(1.25) RETURNING JSON), 9, -0.000012, 1e30, 'x' || CHR(10),"
                           " TIMESTAMP'2024-01-02 03:04:05.6 -02:30', CAST('é' AS nvarchar2(2)), TO_CLOB('日本'),"
                           " TO_BLOB(hextoraw('0100')), TO_NCLOB('é'), TO_CLOB(NULL), CAST('x' AS char(3))",
                           (True, Decimal("1.10"), 0.1, -2.5, b"\0\xff", "2024-02-29 00:00:00", {"a": [Decimal("1.25")]},
                            9, Decimal("-0.000012"), 10**30, "x\n", "2024-01-02 03:04:05.6-02:30", "é", "日本",
                            b"\1\0", "é", None, "x  ")),
                "postgres": ("SELECT true, 1.10::numeric(9,2), 0.1::float8, '\\x00ff'::bytea, '2024-02-29'::date,"
                             " '{\"a\":[1.10]}'::jsonb, '2024-01-02 03:04:05.6+02'::timestamptz, 9::int2,"
                             " '00000000-0000-0000-0000-00000000000a'::uuid",
                             (True, Decimal("1.10"), 0.1, b"\0\xff", "2024-02-29", {"a": [Decimal("1.10")]},
                              "2024-01-02 01:04:05.6+00", 9, "00000000-0000-0000-0000-00000000000a")),
                "mysql": ("SELECT CAST(1.10 AS decimal(9,2)), 0.1e0, X'00ff', DATE'2024-02-29', b'101' + 0,"
                          " TIMESTAMP'2024-01-02 03:04:05', CAST(18446744073709551615 AS unsigned), SUM(2)",
                          (Decimal("1.10"), 0.1, b"\0\xff", "2024-02-29", 5, "2024-01-02 03:04:05", 2**64 - 1,
                           Decimal(2))),
                "sqlserver": ("SELECT CAST(1 AS bit), CAST(-1.10 AS decimal(9,2)), 0.1e0, 0x00ff, CAST('x' AS char(3)),"
                              " CAST('2024-02-29' AS date), CAST(-1.5 AS money), CAST(255 AS tinyint),"
                              " CAST(-2 AS smallint), CAST('2024-01-02 03:04:05.997' AS datetime),"
                              " CAST('2024-01-02 03:04:05.1234567' AS datetime2),"
                              " CAST('2024-01-02 01:04:05.5 -02:30' AS datetimeoffset(1)),"
                              " CAST('0000000a-000b-000c-0d0e-000000000001' AS uniqueidentifier),"
                              " CAST('é' AS varchar(9)), CAST('<a/>' AS xml), CAST(NULL AS varchar(max)),"
                              " CAST('23:59' AS time(0)), CAST('2024-01-02 03:04' AS smalldatetime),"
                              " CAST(-214748.3648 AS smallmoney)",
                              (True, Decimal("-1.10"), 0.1, b"\0\xff", "x  ", "2024-02-29", Decimal("-1.5"), 255, -2,
                               "2024-01-02 03:04:05.997", "2024-01-02 03:04:05.1234567",
                               "2024-01-02 01:04:05.5 -02:30", "0000000a-000b-000c-0d0e-000000000001", "é", "<a/>",
                               None, "23:59:00", "2024-01-02 03:04:00", Decimal("-214748.3648")))}
            sql, expected = samples[engine]
            row = db.query(sql)[0]
            self.assertEqual(row, expected)
            self.assertEqual([type(v) for v in row], [type(v) for v in expected])

    @each_server
    def test_sign_in_failures_and_encryption(self, name, url):
        address = Address(url)
        self.assertEqual(len(address.password) > 8, True)
        with self.assertRaises(DatabaseError) as caught:
            connect(url.replace("@127", "x@127"))
        self.assertNotIn(address.password, str(caught.exception))
        with self.assertRaises(DatabaseError) as caught:
            connect(url.partition("?")[0] + "?sslmode=verify-full").close()
        self.assertIn("encryption", str(caught.exception))
        with closing(connect(url.partition("?")[0] + "?sslmode=disable")) as db:
            self.assertEqual(db.query("SELECT 1"), [(1,)])


class Scenario(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def scenario(self, variable, body, **changes):
        (self.root / "app.py").write_text(APP.replace("BODY", body))
        (self.root / "schema.sql").write_text("CREATE TABLE account(id int PRIMARY KEY, balance decimal(9,2));\n")
        withdraw = {"http": "POST /withdraw", "json": {"amount": "$0"}, "take": ["status", "/left"]}
        plan = {"reuse": True,
                "database": {"server": f"$ENV:{variable}", "schema": ["schema.sql"], "env": "DATABASE_URL"},
                "reset": [["DELETE FROM account"], ["INSERT INTO account VALUES(1, ?)", "$1"]],
                "steps": [withdraw, {"read": "SELECT balance FROM account WHERE id = 1"}], **changes}
        (self.root / "steps.json").write_text(json.dumps(plan))
        return dict(args=[sys.executable, "-B", str(AGENT / "http_steps.py"), "", str(self.root / "steps.json"),
                          sys.executable, str(self.root / "app.py")],
                    env=dict(os.environ, DRIVERS=str(AGENT)), text=True)

    def drive(self, rows, *args, **changes):
        run = self.scenario(*args, **changes)
        done = subprocess.run(run.pop("args"), input=json.dumps(rows) + "\n", capture_output=True, timeout=300, **run)
        return done, json.loads(done.stdout) if done.returncode == 0 else None


class Lifecycle(Scenario):
    @each_server
    def test_committed_state_is_read_from_a_new_database_that_is_always_dropped(self, name, url):
        before = names(url)
        done, rows = self.drive([[3, 10], [11, 10], [0.25, 10]], name, LOST)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([[r[0], float(r[1]["$decimal"]), float(r[2]["$decimal"])] for r in rows],
                         [[200, 7, 7], [409, 10, 10], [200, 9.75, 9.75]])
        # Without reuse each case has its own database, so this application cannot find the first one's rows.
        done, rows = self.drive([[3, 10], [4, 10]], name, LOST, reuse=False)
        self.assertEqual([float(r[2]["$decimal"]) for r in rows], [7, 6], done.stderr)
        # A step that cannot be observed ends the run.
        done, _ = self.drive([[3, 10]], name, LOST, steps=[{"read": "SELECT balance FROM account WHERE id = 2"}])
        self.assertIn("exactly one committed row", done.stderr)
        for schema, blamed in ("missing.sql", "schema missing.sql: "), ("CREATE NOTHING", "schema statement: "):
            done, _ = self.drive([[3, 10]], name, LOST, database={
                "server": f"$ENV:{name}", "schema": [schema], "env": "DATABASE_URL"})
            self.assertIn(blamed, done.stderr)
        password = Address(url).password
        self.assertNotIn(password, done.stderr + done.stdout)
        self.assertEqual(names(url), before)

    @each_server
    def test_an_uncommitted_change_is_never_observed(self, name, url):
        body = LOCKED.replace('    db.execute("COMMIT")\n', "")
        steps = [{"http": "POST /withdraw", "json": {"amount": "$0"}, "take": ["status"]},
                 {"read": "SELECT balance FROM account WHERE id = 1"}]
        done, rows = self.drive([[3, 10]], name, body, steps=steps)
        if done.returncode:
            # SQL Server makes the reader wait for the row instead of showing the old one.
            self.assertRegex(done.stderr, "(?i)lock|time")
        else:
            self.assertEqual([rows[0][0], float(rows[0][1]["$decimal"])], [200, 10])

    def told(self, *args, **changes):
        """What a run says about the database."""
        notes = self.root / "notes"
        notes.write_text("")
        with patch.dict(os.environ, PROOF_HARNESS_NOTES=str(notes)):
            done, rows = self.drive(*args, **changes)
        self.assertEqual(done.returncode, 0, done.stderr)
        return [json.loads(said) for said in dict.fromkeys(notes.read_text().splitlines()) if "clock library" not in said]

    def unread(self, name, engine):
        """An application may change what no step reads, and the result names it."""
        spec = {"server": f"$ENV:{name}"} if name else {"engine": "sqlite"}
        tables = ["schema.sql", "CREATE TABLE log(id int)", "CREATE TABLE seen(id int)", "CREATE TABLE quiet(id int)",
                  "CREATE TABLE balance(id int)", "CREATE VIEW both_logs AS SELECT id FROM seen"]
        database = {"database": {**spec, "schema": tables, "env": "DATABASE_URL"}}
        change = """db.apply([("INSERT INTO log VALUES (1)", ()), ("INSERT INTO seen VALUES (1)", ()), ("INSERT INTO balance VALUES (1)", ())])
    """ + LOST.replace('db.execute("UPDATE', 'db.apply([("UPDATE').replace("[balance - amount])", "[balance - amount])])")
        steps = [{"http": "POST /withdraw", "json": {"amount": "$0"}, "take": ["status", "/left"]},
                 {"read": "SELECT balance FROM account WHERE id = 1"}]
        rows, view = [[3, 10], [11, 10]], {"read": "SELECT COUNT(*) FROM both_logs"}
        known = engine in ("sqlite", "postgres", "timescaledb", "mysql", "mariadb", "sqlserver")
        said = "Proof Harness does not name what the application changes and no step reads: it cannot look on this kind of database"
        for reuse in True, False:
            for more, names in (([], "balance, log, seen"), ([view], "balance, log")):
                self.assertEqual(self.told(rows, name, change, steps=steps + more, reuse=reuse, **database),
                                 [[f"the application changed what no step reads: {names}" if known else said, True]])
        if not known:
            return
        both = [view, {"read": "SELECT COUNT(*) FROM log"}, {"read": "SELECT COUNT(*) FROM balance"}]
        self.assertEqual(self.told(rows, name, change, steps=steps + both, **database), [])
        many = [["DELETE FROM quiet"], *(["INSERT INTO quiet VALUES " + ", ".join("(1)" for _ in range(501))] for _ in range(2))]
        self.assertEqual(self.told(rows, name, change, steps=steps + both, **database, reset=[
            ["DELETE FROM account"], ["INSERT INTO account VALUES(1, ?)", "$1"], *many]), [[
                "no step reads these, and they hold more than 1,000 rows, so Proof Harness did not look for changes in them: quiet", True]])

    def test_what_no_step_reads_is_named_on_sqlite(self):
        self.unread(None, "sqlite")

    @each_server
    def test_what_no_step_reads_is_named(self, name, url):
        with closing(connect(url)) as db:
            engine = db.names()[0]
        self.unread(name, engine)
        if engine in ("postgres", "mysql", "mariadb"):
            body = """from databases import connect
    global kept
    kept = connect(url)
    kept.execute("BEGIN")
    kept.execute("INSERT INTO log VALUES (1)")
    """ + LOST
            told = self.told([[3, 10]], name, body, database={"server": f"$ENV:{name}", "schema": [
                "schema.sql", "CREATE TABLE log(id int)"], "env": "DATABASE_URL"})
            self.assertEqual(told, [[f"the application left a transaction open that changed {'log' if engine == 'postgres' else 'rows'}", True]])

    @each_server
    def test_only_a_change_that_is_still_open_is_called_open(self, name, url):
        with Keeper({"server": f"$ENV:{name}"}) as keeper, ExitStack() as opened:
            place = keeper.address.client.place(keeper.address, keeper.create())
            changing, asking, other = (opened.enter_context(closing(session(place))) for _ in range(3))
            if asking.names()[0] not in ("postgres", "mysql", "mariadb"):
                return
            changing.execute("CREATE TABLE log(id int)")
            changing.execute("INSERT INTO log VALUES (1)")
            for _ in range(100):
                changing.execute("UPDATE log SET id = id + 1")
                if other.names()[0] != "postgres":  # MySQL keeps this answer for later readers.
                    other.query("SELECT count(*) FROM information_schema.innodb_trx")
                self.assertEqual(asking.unfinished(), [])
                changing.execute(changing.BEGIN)
                changing.execute("UPDATE log SET id = id + 1")
                self.assertEqual(len(asking.unfinished()), 1)
                changing.execute("ROLLBACK")

    @each_server
    def test_a_killed_or_cancelled_run_leaves_no_database(self, name, url):
        for stop in (signal.SIGKILL, signal.SIGTERM):
            with self.subTest(stop=stop):
                before = names(url)
                run = self.scenario(name, LOST)
                process = subprocess.Popen(run.pop("args"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL, start_new_session=True, **run)
                with process:
                    process.stdin.write("[[3,10]]\n")
                    process.stdin.flush()
                    self.assertTrue(process.stdout.readline())
                    self.assertEqual(len(names(url) - before), 1)
                    # The engine stops a worker by signalling its whole process group.
                    os.killpg(process.pid, stop)
                    process.wait(30)
                deadline = time.monotonic() + 60
                while names(url) - before and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertEqual(names(url) - before, set())

    @each_server
    def test_workers_are_isolated_and_the_keeper_only_drops_its_own(self, name, url):
        spec = {"server": f"$ENV:{name}", "env": "URL", "schema": ["CREATE TABLE t(n int)"]}
        with Keeper(spec) as one, Keeper(spec) as two:
            with private({"database": spec}, self.root, None, one) as a, \
                    private({"database": spec}, self.root, None, two) as b:
                a.setup.apply([("INSERT INTO t VALUES(?)", [5])])
                self.assertEqual((a.read("SELECT count(*) FROM t"), b.read("SELECT count(*) FROM t")),
                                 ((1,), (0,)))
                self.assertNotEqual(a.variables(), b.variables())
                before = names(url)
                with self.assertRaises(DatabaseError):
                    two.drop(Address(a.variables()["URL"]).path)
                self.assertEqual(names(url), before)
                # An observation cannot change what it observes.
                if one.address.engine == "tidb":  # It has no functions and no read-only transactions.
                    sly = "SELECT 6; INSERT INTO t VALUES(6)"
                elif protocol(url) == "mysql":
                    a.setup.execute("CREATE FUNCTION add_row() RETURNS int DETERMINISTIC MODIFIES SQL DATA "
                                    "BEGIN INSERT INTO t VALUES(6); RETURN 1; END")
                    sly = "SELECT add_row()"
                else:
                    sly = "SELECT 6 AS n INTO copied"
                with self.assertRaises(DatabaseError):
                    a.read(sly)
                    a.setup.query("SELECT * FROM copied")
                self.assertEqual(a.setup.query("SELECT n FROM t"), [(5,)])

    @each_server
    def test_a_server_is_known_by_what_it_is_and_not_by_its_address(self, name, url):
        spec = {"server": f"$ENV:{name}", "env": "URL"}
        with Keeper(spec) as keeper:
            known = keeper.address.engine
        with Keeper({**spec, "engine": known}) as keeper:
            self.assertEqual(keeper.address.engine, known)
        other = {"mysql": {"mysql": "mariadb"}, "postgres": {"cockroachdb": "postgres"}}.get(protocol(url))
        if other is not None:
            other = other.get(known, "mysql" if protocol(url) == "mysql" else "cockroachdb")
            with self.assertRaisesRegex(DatabaseError, f"expects {other} but the server is {known}"):
                Keeper({**spec, "engine": other})
        with self.assertRaisesRegex(DatabaseError, "needs an address such as"):
            Keeper({**spec, "engine": "sqlserver" if protocol(url) == "mysql" else "mysql"})

    def test_sqlite_takes_the_same_path(self):
        body = LOST.replace('db.execute("UPDATE', 'db.apply([("UPDATE').replace("[balance - amount])", "[balance - amount])])")
        done, rows = self.drive([[3, 10], [11, 10]], "NONE", body,
                                database={"engine": "sqlite", "schema": ["schema.sql"], "env": "DATABASE_URL"},
                                reuse=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(rows, [[200, 7, 7], [409, 10, 10]])


class Together(Scenario):
    """Two withdrawals of $0 and $1 from an account that holds $2."""
    BOTH = [{"together": [[{"http": "POST /withdraw", "json": {"amount": value}, "take": ["status"]}]
                          for value in ("$0", "$1")]},
            {"read": "SELECT CAST(balance AS char(9)) FROM account WHERE id = 1"}]

    def race(self, name, body, rows, steps=None, **changes):
        changes.setdefault("reset", [["DELETE FROM account"], ["INSERT INTO account VALUES(1, ?)", "$2"]])
        done, replies = self.drive(rows, name, body, steps=steps or self.BOTH, **changes)
        if done.returncode:
            return done.stderr
        return [{o["order"]: (*o["result"][:2], float(o["result"][2])) for o in reply["$orders"]} for reply in replies]

    def raced(self, *args, **changes):
        found = self.race(*args, **changes)
        self.assertIsInstance(found, list, found)
        return found

    @staticmethod
    def right(result, a, b, start):
        """The verdict a rule reaches: money leaves once for each accepted withdrawal, and never too much."""
        taken = a * (result[0] == 200) + b * (result[1] == 200)
        return result[2] == start - taken >= 0 and (taken > 0 or min(a, b) > start)

    @each_server
    def test_a_lost_update_passes_serially_and_fails_together(self, name, url):
        serial = [step for group in self.BOTH[0]["together"] for step in group] + self.BOTH[1:]
        done, rows = self.drive([[3, 4, 10]], name, LOST, steps=serial,
                                reset=[["DELETE FROM account"], ["INSERT INTO account VALUES(1, ?)", "$2"]])
        self.assertEqual([*rows[0][:2], float(rows[0][2])], [200, 200, 3], done.stderr)
        orders, = self.raced(name, LOST, [[3, 4, 10]])
        self.assertEqual(set(orders), {"AABB", "ABAB", "ABBA", "BAAB", "BABA", "BBAA"}, orders)
        wrong = {order for order, result in orders.items() if not self.right(result, 3, 4, 10)}
        self.assertEqual(wrong, {"ABAB", "ABBA", "BAAB", "BABA"}, orders)
        self.assertEqual((orders["AABB"], orders["ABAB"]), ((200, 200, 3), (200, 200, 6)))

    @each_server
    def test_the_locked_version_passes_in_every_order(self, name, url):
        cases = [[3, 4, 10], [6, 7, 10]]
        found = self.raced(name, LOCKED, cases)
        for case, orders in zip(cases, found):
            self.assertGreaterEqual(len(orders), 2)
            self.assertTrue({"A", "B"} == {order[0] for order in orders})
            for order, result in orders.items():
                self.assertTrue(self.right(result, *case), (order, result))
        # Whoever is second finds too little money, so both answers have to appear.
        self.assertEqual({result[:2] for result in found[1].values()}, {(200, 409), (409, 200)})
        # Reading without the lock brings the fault back, unless the server itself refuses the second change.
        broken = LOCKED.replace('(" WITH (UPDLOCK)", "")', '("", "")').replace('("", " FOR UPDATE")', '("", "")')
        broken = "try:\n        " + broken.replace("\n", "\n    ") + """
    except ValueError:
        db.execute("ROLLBACK")
        return 503, {}"""
        orders, = self.raced(name, broken, [[3, 4, 10]])
        safe = all(self.right(result, 3, 4, 10) for result in orders.values())
        self.assertEqual(safe, self.refuses(url), orders)
        self.assertEqual(safe, 503 in {status for result in orders.values() for status in result[:2]}, orders)

    @each_server
    def test_what_runs_inside_the_database_is_named(self, name, url):
        with closing(connect(url)) as db:
            engine = db.names()[0]
        log, change = "CREATE TABLE log(id int)", "INSERT INTO log VALUES (1)"
        trigger = {
            "sqlserver": [f"CREATE TRIGGER noted ON account AFTER UPDATE AS {change}"],
            "oracle": [f"CREATE TRIGGER noted AFTER UPDATE ON account BEGIN {change}; END;"],
            **dict.fromkeys(("mysql", "mariadb"), [f"CREATE TRIGGER noted AFTER UPDATE ON account FOR EACH ROW {change}"]),
        }.get(engine, [f"CREATE FUNCTION noted() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {change}; RETURN NEW; END $$",
                       "CREATE TRIGGER noted AFTER UPDATE ON account FOR EACH ROW EXECUTE FUNCTION noted()"])
        batch = LOCKED.replace('db.execute("UPDATE', 'db.execute("DELETE FROM log; UPDATE')
        reading = LOCKED.replace('db.execute("UPDATE', 'db.execute("INSERT INTO log SELECT id FROM account")\n        db.execute("UPDATE')
        notes = self.root / "notes"
        behind = {"cockroachdb": "noted", "oracle": "ACCOUNT"}.get(engine, "account")
        for more, body, said in (([log], LOCKED, None), ([log], reading, "a statement that reads one thing to change another"),
                                 ([log, *trigger], LOCKED, f"the functions, procedures or triggers behind {behind}"),
                                 ([log], batch, "several statements sent at once")):
            if engine == "tidb" and more[1:] or engine == "oracle" and body == batch:
                continue  # TiDB has no triggers, and Oracle takes one statement at a time.
            if engine == "sqlserver":
                said = "because they are encrypted"  # As this client's connections always are.
            if body == batch and engine not in ("sqlserver", "oracle"):
                body = batch.replace("account SET balance = ? WHERE id = 1\", [balance - amount]",
                                     "account SET balance = balance - \" + str(amount) + \" WHERE id = 1\"")
            notes.write_text("")
            with self.subTest(said=said), patch.dict(os.environ, PROOF_HARNESS_NOTES=str(notes)):
                self.raced(name, body, [[3, 4, 10]], database={
                    "server": f"$ENV:{name}", "schema": ["schema.sql", *more], "env": "DATABASE_URL"})
                told = [json.loads(line) for line in notes.read_text().splitlines() if "together" in line]
                self.assertEqual(len(told), bool(said), told)
                if said:
                    self.assertIn(said, told[0][0])
                    self.assertEqual(told[0][1], "sampled")

    @each_server
    def test_code_that_a_statement_does_not_name_is_found(self, name, url):
        with Keeper({"server": f"$ENV:{name}"}) as keeper:
            address = keeper.address
            with closing(session(address)) as server:
                engine = server.names()[0]
            for schema, behind in BEHIND.get(engine, []):
                with closing(session(address.client.place(address, keeper.create()))) as db:
                    for text in ("CREATE TABLE account(id int, balance int)", *schema):
                        db.execute(text)
                    code = db.code()
                for text, found in behind.items():
                    with self.subTest(text):
                        self.assertEqual(reached(code, [text]), found)

    @staticmethod
    def refuses(url):
        with closing(connect(url)) as db:
            engine = db.names()[0]
            return engine == "cockroachdb" or engine == "mariadb" and bool(
                db.query("SHOW VARIABLES WHERE variable_name = 'innodb_snapshot_isolation' AND value = 'ON'"))

    @each_server
    def test_a_request_may_end_as_soon_as_its_wait_is_over(self, name, url):
        body = """change = "UPDATE account SET balance = balance - ? WHERE id = 1"
    if amount == 1:
        db.execute(db.BEGIN)
    db.execute(change, [amount])
    if amount == 1:
        db.execute("COMMIT")
    return 200, {}"""
        orders, = self.raced(name, body, [[1, 2, 10]])
        self.assertEqual(set(orders.values()), {(200, 200, 7)}, orders)
        self.assertGreater(len(orders), 2)

    @each_server
    def test_an_incomplete_exploration_is_an_error(self, name, url):
        few = [{**self.BOTH[0], "bound": 5}, self.BOTH[1]]
        self.assertIn("more than 5 orders", self.race(name, LOST, [[3, 4, 10]], few))
        # An application that ignores the address it was given would make every order look right.
        with patch(f"{__name__}.APP", APP.replace("pool.pop() if pool else", "None and")):
            self.assertIn("no group reached the database", self.race(name, "return 200, {}", [[3, 4, 10]]))
        # Work that belongs to no request cannot be put in order.
        ticking = APP.replace("app = Threading", """def tick():
    import time
    db = connect(url)
    while time.sleep(0.002) is None: db.query("SELECT 1")
import threading
threading.Thread(target=tick, daemon=True).start()
app = Threading""")
        with patch(f"{__name__}.APP", ticking):
            self.assertRegex(self.race(name, LOST, [[3, 4, 10]]), "outside the ordered|did not repeat|more than 100")

    @each_server
    def test_a_deadlock_is_an_answer_like_any_other(self, name, url):
        update = 'db.execute("UPDATE account SET balance = balance - ? WHERE id = ?", [amount, {}])'
        body = f"""first, second = (1, 2) if amount == 1 else (2, 1)
    db.execute(getattr(db, "BEGIN"))
    try:
        {update.format("first")}
        {update.format("second")}
        db.execute("COMMIT")
        return 200, {{}}
    except ValueError:
        db.execute("ROLLBACK" if engine != "sqlserver" else "IF @@TRANCOUNT > 0 ROLLBACK")
        return 503, {{}}"""
        orders = self.race(name, body, [[1, 2, 10]], reset=[
            ["DELETE FROM account"], ["INSERT INTO account VALUES(1, ?), (2, ?)", "$2", "$2"]])
        if name == "PROOF_HARNESS_COCKROACH" and isinstance(orders, str):
            # CockroachDB picks the loser of a deadlock at random, and then no order can be repeated.
            return self.assertIn("did not repeat the same database round trips", orders)
        self.assertIsInstance(orders, list, orders)
        orders, = orders
        self.assertIn("ABAB"[:3], {order[:3] for order in orders})
        for order, (a, b, left) in orders.items():
            self.assertEqual(left, 10 - (a == 200) - 2 * (b == 200), (order, orders))
        self.assertIn(503, {status for result in orders.values() for status in result[:2]})
        self.assertIn((200, 200, 7), orders.values())


class Drivers(Scenario):
    """The drivers that applications really use, with their own pools, set-up and encryption."""
    PACKAGES = {"npgsql": "10.0.0", "microsoft.data.sqlclient": "7.1.1", "mysql.data": "26.10.0"}
    TEMPLATES = {"postgres": "Host={host};Port={port};Database={name};Username={user};Password={password}",
                 "mysql": "Server={host};Port={port};Database={name};User ID={user};Password={password};"
                          "AllowPublicKeyRetrieval=true",
                 "sqlserver": "Server={host},{port};Database={name};User ID={user};Password={password};"
                              "TrustServerCertificate=true"}
    PROGRAM = """using System.Data.Common;
var engine = Environment.GetEnvironmentVariable("ENGINE");
DbProviderFactory make = engine == "postgres" ? Npgsql.NpgsqlFactory.Instance
    : engine == "mysql" ? MySql.Data.MySqlClient.MySqlClientFactory.Instance
    : Microsoft.Data.SqlClient.SqlClientFactory.Instance;
var builder = WebApplication.CreateSlimBuilder(args);
builder.WebHost.UseUrls("http://127.0.0.1:0");
builder.Logging.ClearProviders();
var app = builder.Build();
app.MapPost("/withdraw", async (Withdrawal request) => {
    await using var db = make.CreateConnection()!;
    db.ConnectionString = builder.Configuration.GetConnectionString("Bank")!;
    await db.OpenAsync();
    await using var work = await db.BeginTransactionAsync(System.Data.IsolationLevel.ReadCommitted);
    var locked = Environment.GetEnvironmentVariable("LOCKED") == "1";
    await using var read = db.CreateCommand();
    read.Transaction = work;
    read.CommandText = "SELECT balance FROM account" + (locked && engine == "sqlserver" ? " WITH (UPDLOCK)" : "")
        + " WHERE id = 1" + (locked && engine != "sqlserver" ? " FOR UPDATE" : "");
    var left = Convert.ToDecimal(await read.ExecuteScalarAsync()) - request.Amount;
    await using var write = db.CreateCommand();
    write.Transaction = work;
    write.CommandText = "UPDATE account SET balance = @left WHERE id = 1";
    var value = write.CreateParameter();
    (value.ParameterName, value.Value) = ("@left", left);
    write.Parameters.Add(value);
    await write.ExecuteNonQueryAsync();
    await work.CommitAsync();
    return Results.Ok();
});
await app.StartAsync();
Console.WriteLine(app.Urls.Single());
await app.WaitForShutdownAsync();
record Withdrawal(decimal Amount);
"""

    def test_dotnet_drivers_find_the_race_and_pass_the_fix(self):
        if not SERVERS:
            self.skipTest("set " + ", ".join(VARIABLES) + " to test real database servers")
        servers = [name for name in SERVERS if protocol(os.environ[name]) in self.TEMPLATES]
        if not servers:
            self.skipTest("has no .NET driver for " + ", ".join(SERVERS))
        cache = Path(os.environ.get("NUGET_PACKAGES", Path.home() / ".nuget/packages"))
        missing = [f"{name} {version}" for name, version in self.PACKAGES.items() if not (cache / name / version).is_dir()]
        if missing or not shutil.which("dotnet"):
            self.skipTest("needs dotnet and these packages in its cache: " + ", ".join(missing))
        references = "".join(f'<PackageReference Include="{n}" Version="{v}"/>' for n, v in self.PACKAGES.items())
        (self.root / "Bank.csproj").write_text(
            '<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net10.0</TargetFramework>'
            "<ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable><NuGetAudit>false</NuGetAudit>"
            f"</PropertyGroup><ItemGroup>{references}</ItemGroup></Project>")
        (self.root / "Program.cs").write_text(self.PROGRAM)
        built = subprocess.run(["dotnet", "build", "--nologo", "-v", "quiet", "-o", "out", "-nodeReuse:false",
                                "-p:UseSharedCompilation=false"], cwd=self.root, text=True, capture_output=True)
        self.assertEqual(built.returncode, 0, built.stdout)
        for name in servers:
            engine = protocol(os.environ[name])
            for locked in "01":
                with self.subTest(server=name, locked=locked), patch.dict(os.environ, ENGINE=engine, LOCKED=locked):
                    run = self.scenario(name, "pass", steps=Together.BOTH, reset=[
                        ["DELETE FROM account"], ["INSERT INTO account VALUES(1, ?)", "$2"]], database={
                        "server": f"$ENV:{name}", "schema": ["schema.sql"],
                        "env": {"ConnectionStrings__Bank": self.TEMPLATES[engine]}})
                    done = subprocess.run([*run.pop("args")[:5], "dotnet", str(self.root / "out/Bank.dll")],
                                          input="[[3, 4, 10]]\n", capture_output=True, timeout=120, **run)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    orders = {o["order"]: float(o["result"][2]) for o in json.loads(done.stdout)[0]["$orders"]}
                    serial = {orders[min(orders)], orders[max(orders)]}
                    self.assertEqual(serial, {3}, orders)
                    self.assertEqual(set(orders.values()), {3} if locked == "1" else {3, 6, 7}, orders)


class Proofs(Scenario):
    """The whole path: a rule, the engine, the scenario and a real server."""
    ONE = """flow withdraw
in amount 1..3
in opening 2.00..2.02
let taken = if(amount <= opening, amount, 0)
out status = if(amount <= opening, 200, 409)
out left = opening - taken
out balance = opening - taken
"""
    TWO = """flow withdraw
in first 3..4
in second 4..5
in opening 10.00..10.01
out first_status = 200
out second_status = 200
out balance = opening - first - second
"""

    def project(self, variable, body, rule=ONE, **changes):
        self.scenario(variable, body, **changes)
        (self.root / "withdraw.rf").write_text(rule)
        flow = dict(id="BANK", contract="withdraw.rf", worker=[sys.executable, "app.py"], scenario="steps.json",
                    watch=["app.py"], count=proof_size(rule), seed=42, dependencies=[], **self.extra)
        (self.root / "proof.json").write_text(json.dumps(dict(version=1, flows=[flow], **{"global": []})))
        project = Project(ENGINE, self.root / "proof.json")
        self.addCleanup(lambda: [close(host) for host in project.hosts.values()])
        return project

    def setUp(self):
        super().setUp()
        self.extra = {}
        self.enterContext(patch.dict(os.environ, DRIVERS=str(AGENT)))

    def prove(self, project, url, status):
        reply = project.dispatch({"op": "prove"})
        self.assertEqual(reply["status"], status, reply)
        self.assertNotIn(Address(url).password, json.dumps(reply, default=str))
        return reply["reports"]["BANK"]["first"] if status == "fail" else reply

    @each_server
    def test_a_rule_judges_committed_rows(self, name, url):
        before = names(url)
        project = self.project(name, LOCKED)
        self.assertEqual(self.prove(project, url, "pass")["rows"], 9)
        # It answers as if it had saved the new balance, and then does not.
        self.scenario(name, LOCKED.replace('"COMMIT"', '"ROLLBACK"'))
        first = self.prove(project, url, "fail")
        self.assertEqual(first["field"], "balance")
        self.scenario(name, LOCKED)
        self.prove(project, url, "pass")
        # A schema file is an input like any other.
        (self.root / "schema.sql").write_text("CREATE TABLE account(id int PRIMARY KEY, balance decimal(9,0));\n")
        self.assertEqual(self.prove(project, url, "fail")["field"], "left")
        (self.root / "schema.sql").write_text("CREATE TABLE account(id int, id int)")
        self.prove(project, url, "error")
        for host in project.hosts.values():
            close(host)
        self.assertEqual(names(url), before)

    def reusable(self, *args, **changes):
        self.extra = {"checkpoint": True}
        # A run that could only watch for late work is not stored either, and on Linux that is every run.
        return self.project(*args, **({} if sys.platform == "darwin" else {"late": 0}), **changes)

    def ran(self, project, url):
        """How many rows a proof ran, and why its pass was not stored."""
        found = self.prove(project, url, "pass")["checkpoint"]
        return found["executed_rows"], found.get("unstored", {}).get("BANK")

    @each_server
    def test_a_pass_is_reused_until_the_schema_a_setting_or_the_version_changes(self, name, url):
        before, project = names(url), self.reusable(name, LOCKED)
        server = self.enterContext(closing(connect(url)))
        client = Address(url, server.names()[0]).client
        self.assertEqual(self.ran(project, url), (9, None))
        self.assertEqual(self.ran(project, url), (0, None))
        # A new session knows nothing but the file.
        project = self.reusable(name, LOCKED)
        self.assertEqual(self.ran(project, url), (0, None))
        (self.root / "schema.sql").write_text("CREATE TABLE account(id int PRIMARY KEY, balance decimal(10,2));\n")
        self.assertEqual([self.ran(project, url) for _ in range(2)], [(9, None), (0, None)])
        change, restore = SETTINGS[server.names()[0]]
        try:
            for sql in change:
                server.execute(sql)
            self.assertEqual([self.ran(project, url) for _ in range(2)], [(9, None), (0, None)])
        finally:
            for sql in restore:
                server.execute(sql)
        self.assertEqual([self.ran(project, url) for _ in range(2)], [(9, None), (0, None)])
        told = client.identity
        self.assertRegex(json.dumps(identity({"server": f"$ENV:{name}"})), VERSIONS)
        with patch.object(client, "identity", lambda self: [*told(self), "a later version"]):
            self.assertEqual(self.ran(project, url), (9, None))
        self.assertEqual(self.ran(project, url), (9, None))
        self.assertEqual(names(url), before)

    @each_server
    def test_what_a_stored_pass_cannot_notice_is_said_each_time(self, name, url):
        with closing(connect(url)) as server:
            engine = server.names()[0]
            # These connections are encrypted, and the server keeps no list of the statements.
            blind = engine == "sqlserver" or engine == "mariadb" and server.query("SELECT @@have_ssl")[0][0] == "YES"
        dual = " FROM dual" if engine == "oracle" else ""
        for extra, said in ((f'db.query("SELECT CURRENT_TIMESTAMP{dual}")', r"asked for its clock \((current_timestamp|now)\)\. "), ("", "")):
            said = "could not read what the application asks" if blind else said
            project = self.reusable(name, f"{extra or 'pass'}\n    " + LOCKED)
            for ran in (9, 0):
                with self.subTest(extra=extra, ran=ran):
                    found = self.prove(project, url, "pass")
                    self.assertEqual(found["checkpoint"]["executed_rows"], ran, found)
                    notes = "\n".join(note for note in found.get("notes", {}).get("BANK", ())
                                      if "server" in note and "asked for" in note or "could not read" in note)
                    self.assertRegex(notes, said or "^$")
                    self.assertNotIn("another database", notes.partition(". ")[0])

    @each_server
    def test_a_setting_with_a_name_of_the_application_counts(self, name, url):
        server = self.enterContext(closing(connect(url)))
        if server.names()[0] not in ("postgres", "timescaledb"):
            return
        project = self.reusable(name, LOCKED)
        self.assertEqual([self.ran(project, url) for _ in range(2)], [(9, None), (0, None)])
        reload = "SELECT pg_reload_conf()", "SELECT pg_sleep(0.5)"
        self.addCleanup(lambda: [server.execute(sql) for sql in ("ALTER SYSTEM RESET app.mode", "ALTER ROLE ALL RESET app.kind", *reload)])
        server.execute("ALTER SYSTEM SET app.mode = '2'")
        self.assertRegex(str([self.ran(project, url) for _ in range(2)]), "9, .*changed since the server read it.*9, .*changed since")
        for sql in reload:
            server.execute(sql)
        self.assertEqual([self.ran(project, url) for _ in range(2)], [(9, None), (0, None)])
        server.execute("ALTER ROLE ALL SET app.kind = '2'")
        self.assertEqual([self.ran(project, url) for _ in range(2)], [(9, None), (0, None)])

    @each_server
    def test_a_pass_is_never_stored_when_something_unknown_had_a_part_in_it(self, name, url):
        with ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as other:
            Thread(target=other.serve_forever, daemon=True).start()
            self.addCleanup(other.shutdown)
            port = other.server_port
            for extra, reason in (
                    (f'__import__("socket").create_connection(("127.0.0.1", {port})).close()',
                     f"it connected to port {port} of this computer, which its scenario did not provide"),
                    ('s = __import__("socket"); s.socket(s.AF_INET, s.SOCK_DGRAM).connect(("192.0.2.1", 9))',
                     "it connected to port 9 of another computer, which its scenario did not provide"),
                    ('s = __import__("socket"); s.getnameinfo(("127.0.0.1", 80), 0)', None),
                    ("try: __import__('socket').gethostbyname('unknown.invalid')\n    except OSError: pass",
                     "it looked up a host name that its scenario did not provide"),
                    (f'__import__("subprocess").run(["{PROTECTED}", "-p"])', f"it started {PROTECTED}, which Proof Harness cannot follow")):
                with self.subTest(extra=extra):
                    project = self.reusable(name, extra + "\n    " + LOCKED)
                    self.assertEqual([self.ran(project, url) for _ in range(2)], [(9, reason), (9 if reason else 0, reason)])

    @each_server
    def test_a_server_that_cannot_be_described_or_changes_leaves_nothing_stored(self, name, url):
        with closing(connect(url)) as server:
            engine = server.names()[0]
        client = Address(url, engine).client
        project = self.reusable(name, LOCKED)
        with patch.object(client, "identity", None):
            for _ in range(2):
                rows, reason = self.ran(project, url)
                self.assertEqual(rows, 9)
                self.assertIn("does not know which settings change the answers of " + engine, reason)
        with patch.object(client, "identity", lambda self: [time.time_ns()]):
            for _ in range(2):
                self.assertEqual(self.ran(project, url), (9, "its database server changed while the proof ran"))
        self.assertEqual([self.ran(project, url) for _ in range(2)], [(9, None), (0, None)])

    @unittest.skipUnless("PROOF_HARNESS_MSSQL" in SERVERS, "needs PROOF_HARNESS_MSSQL")
    def test_a_trace_flag_is_a_setting(self):
        spec = {"server": "$ENV:PROOF_HARNESS_MSSQL"}
        before = identity(spec)
        with closing(connect(os.environ["PROOF_HARNESS_MSSQL"])) as server:
            server.execute("DBCC TRACEON(4199, -1)")
            try:
                self.assertNotEqual(identity(spec), before)
            finally:
                server.execute("DBCC TRACEOFF(4199, -1)")
        self.assertEqual(identity(spec), before)

    @each_server
    def test_everything_that_a_new_database_inherits_is_compared(self, name, url):
        """Each of these changes what the next private database holds, and nothing in the schema shows it."""
        spec = {"server": f"$ENV:{name}"}
        before = identity(spec)
        with closing(connect(url)) as server:
            template, changes = INHERITED.get(server.names()[0], (None, ()))
            place = server.place(server.address, template) if template else server.address

        def run(sql):  # Nobody may be connected to a template while it is copied.
            with closing(session(place)) as inside:
                inside.execute(sql)
        for change, undo in changes:
            with self.subTest(change=change):
                run(change)
                try:
                    self.assertNotEqual(identity(spec), before)
                finally:
                    run(undo)
                self.assertEqual(identity(spec), before)

    @unittest.skipUnless("PROOF_HARNESS_MSSQL" in SERVERS, "needs PROOF_HARNESS_MSSQL")
    def test_a_template_with_objects_of_its_own_leaves_nothing_stored(self):
        name = "PROOF_HARNESS_MSSQL"
        url = os.environ[name]
        with closing(connect(url)) as server:
            place = server.place(server.address, "model")
        project = self.reusable(name, LOCKED)
        with closing(session(place)) as inside:
            inside.execute("CREATE TABLE left_behind(id int)")
        try:
            self.assertEqual(self.ran(project, url), (9, "the template of new databases holds objects of its own"))
        finally:
            with closing(session(place)) as inside:
                inside.execute("DROP TABLE left_behind")
        self.assertEqual([self.ran(project, url) for _ in range(2)], [(9, None), (0, None)])

    @each_server
    def test_what_the_scenario_provides_is_known(self, name, url):
        """A service it declares, the proxy between requests that take turns and a new server for each row."""
        ask = '__import__("urllib.request").request.urlopen(os.environ["BANK_URL"] + "/rate").read()\n    '
        services = {"services": {"bank": {"env": "BANK_URL", "replies": [{"on": "GET /rate", "text": "1"}]}}}
        steps = [{"http": "POST /withdraw", "json": {"amount": "$0"}, "take": ["status", "/left"]},
                 {"read": "SELECT balance FROM account WHERE id = 1"}]
        both = [*Together.BOTH[:1], {"read": "SELECT balance FROM account WHERE id = 1"}]
        reset = [["DELETE FROM account"], ["INSERT INTO account VALUES(1, ?)", "$2"]]
        for body, rule, changes in (
                (ask + LOCKED, self.ONE + "out asked = 1\n", dict(services, steps=[*steps, {"service": "bank", "take": ["count"]}])),
                (LOCKED, self.ONE, {"reuse": False}), (LOCKED, self.TWO, {"steps": both, "reset": reset})):
            with self.subTest(changes=changes):
                project = self.reusable(name, body, rule, **changes)
                (rows, reason), again = self.ran(project, url), self.ran(project, url)
                if name == "PROOF_HARNESS_MSSQL" and "together" in changes.get("steps", [{}])[0]:
                    self.assertRegex(reason, "because they are encrypted")  # As this client's connections always are.
                    self.assertGreater(again[0], 0)
                else:
                    self.assertEqual((rows > 0, reason, again), (True, None, (0, None)))

    @each_server
    def test_the_engine_judges_every_order(self, name, url):
        reset = [["DELETE FROM account"], ["INSERT INTO account VALUES(1, ?)", "$2"]]
        serial = [step for group in Together.BOTH[0]["together"] for step in group] + Together.BOTH[1:]
        for body, steps, status in ((LOST, serial, "pass"), (LOST, Together.BOTH, "fail"),
                                    (LOCKED, Together.BOTH, "pass")):
            with self.subTest(status=status, together=steps != serial):
                steps = [*steps[:-1], {"read": "SELECT balance FROM account WHERE id = 1"}]
                project = self.project(name, body, self.TWO, reset=reset, steps=steps)
                found = self.prove(project, url, status)
                report = found if status == "fail" else found["reports"]["BANK"]
                if status == "fail":
                    self.assertEqual((found["field"], found["order"]), ("balance", "ABAB"))
                    # A replay and a smaller input must break the same order.
                    again = project.dispatch(dict(op="replay", id="BANK"))
                    self.assertEqual((again["order"], again["index"]), ("ABAB", found["index"]))
                    small = project.dispatch(dict(op="replay", id="BANK", budget=8))
                    self.assertEqual((small["order"], small["field"]), ("ABAB", "balance"))
                elif steps[0].get("together"):
                    self.assertGreaterEqual(report["orders"], 2 * report["executed"])
                else:
                    self.assertNotIn("orders", report)
                if status != "fail":
                    self.assertGreaterEqual(report["repeated"] + report["executed"], 100)


if __name__ == "__main__":
    unittest.main()
