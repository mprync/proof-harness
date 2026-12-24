"""What a stored pass cannot notice is named, whatever the statement looks like, and nothing else is."""
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from .db_asked import Asked, Relay, read
from .db_postgres import Postgres
from .db_wire import Address
from .outside import NOTES

USES = {
    "clock": ("SELECT now()", "select NOW ( )", "INSERT INTO t VALUES (CURRENT_TIMESTAMP)", "SELECT pg_catalog.now()", "SELECT clock_timestamp()",
              "CREATE TABLE t (at timestamptz DEFAULT now())", "SELECT getdate()", "SELECT SYSDATETIMEOFFSET()", "SELECT sysdate FROM dual",
              "SELECT unix_timestamp()", "SELECT utc_date", "SELECT CURDATE()", "SELECT age(born) FROM t", "SELECT 'now'::timestamp",
              "SELECT date 'today'", "SELECT a<current_date", "CREATE FUNCTION f() RETURNS int AS $$ SELECT 1 WHERE now() > $1 $$ LANGUAGE sql"),
    "random numbers": ("SELECT random()", "SELECT RAND(3)", "SELECT gen_random_uuid()", "SELECT uuid()", "SELECT NEWID()", "SELECT sys_guid() FROM dual",
                       "SELECT dbms_random.value FROM dual", "SELECT * FROM t TABLESAMPLE system (1)"),
    "files": ("SELECT pg_read_file('/x')", "SELECT LOAD_FILE('/x')", "COPY t FROM '/x'", "COPY t (a, b) FROM PROGRAM 'ls'",
              "LOAD DATA INFILE '/x' INTO TABLE t", "BULK INSERT t FROM 'x'"),
    "load": ("SELECT count(*) FROM pg_stat_activity", "SHOW PROCESSLIST", "SELECT * FROM sys.dm_exec_requests", "SELECT * FROM v$session"),
    "links to other servers": ("SELECT * FROM dblink('x', 'y')", "CREATE FOREIGN TABLE t (n int) SERVER s", "SELECT * FROM OPENQUERY(s, 'x')"),
}
NOTHING = ("SELECT known, nowhere, t.now, \"now\", `current_date` FROM t", "SELECT unix_timestamp(at) FROM t", "SELECT age(a, b) FROM t",
           "SELECT 'now' AS word", "UPDATE t SET random = 1, at = ?", "SELECT uuid FROM t", "SELECT id::uuid, uuid('x') FROM t", "COPY t FROM STDIN",
           "LOAD DATA LOCAL INFILE 'x' INTO TABLE t", "SELECT pages(1), brand(2) FROM storage", "SELECT load, processed FROM jobs")


def framed(kind, body):
    return kind + struct.pack(">I", len(body) + 4) + body


READY = framed(b"R", bytes(4)) + framed(b"Z", b"I")


def startup(name):
    body = b"\0\3\0\0user\0u\0database\0" + name + b"\0\0"
    return struct.pack(">I", len(body) + 4) + body


class Setup:
    OTHERS = "the names"


class Server:
    name, setup = "proof_harness_own", Setup()

    def ask(self, question):
        return question(self)

    def query(self, sql):
        return [(name,) for name in ("Shop", "proof_harness_own", "mysql")]


class Said(unittest.TestCase):
    def notes(self, asked):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {NOTES: f"{folder}/notes"}):
            asked.tell()
            file = Path(folder, "notes")
            found = [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []
        self.assertTrue(all(stored is True for _, stored in found), "a stored pass says it again")
        return "\n".join(said for said, _ in found)

    def test_every_way_to_ask(self):
        for what, statements in USES.items():
            for text in statements:
                with self.subTest(text):
                    self.assertEqual({kind for kind, _ in read(text)[0]}, {what})
        for text in NOTHING:
            with self.subTest(text):
                self.assertEqual(read(text)[0], set())

    def test_another_database_is_one_that_the_server_has(self):
        for text, named in (("SELECT v FROM shop.rate", True), ("SELECT 1 FROM a, `Shop`.`rate`", True), ("SELECT 1 FROM [shop].dbo.rate", True),
                            ("USE shop", True), ("DELETE FROM proof_harness_own.rate", False), ("SELECT shop.v FROM rate shop", False),
                            ("SELECT v FROM shopping.rate", False), ("SELECT v FROM shop", False)):
            with self.subTest(text):
                self.assertEqual(self.notes(Asked(Server(), [text])),
                                 "the server was asked for another database (shop). A stored pass does not notice a change there: "
                                 "use --fresh, or no checkpoint, if it can change an answer" if named else "")

    def relayed(self, *talk):
        """What is said after a connection on which these bytes went to the server and came back."""
        got = []

        def serve():
            with server.accept()[0] as end:
                for asked, answer in talk:
                    got.append(end.recv(len(asked), socket.MSG_WAITALL))
                    end.sendall(answer)
        with socket.create_server(("127.0.0.1", 0)) as server:
            thread = Thread(target=serve, daemon=True)
            thread.start()
            address = Address(f"postgres://u:p@127.0.0.1:{server.getsockname()[1]}/x")
            self.assertIs(address.client, Postgres)
            asked = Asked(Server())
            with closing(Relay(address, asked.database, asked)) as relay, \
                    patch.object(asked, "tell"), socket.create_connection(("127.0.0.1", relay.port), 5) as end:
                for sent, answer in talk:
                    end.sendall(sent)
                    self.assertEqual(end.recv(len(answer), socket.MSG_WAITALL), answer, "nothing is changed on the way")
                relay.close()
            thread.join(5)
        self.assertEqual(got, [sent for sent, _ in talk])
        return self.notes(asked)

    def test_a_relay_reads_along_and_changes_nothing(self):
        own, encryption = startup(b"proof_harness_own"), b"\0\0\0\x08\x04\xd2\x16\x2f"
        ask = framed(b"Q", b"SELECT now()\0"), framed(b"Z", b"I")
        prepared = framed(b"P", b"s\0SELECT random()\0\0\0") + framed(b"S", b""), framed(b"Z", b"I")
        self.assertRegex(self.relayed((own, READY), ask), r"asked for its clock \(now\)\. ")
        self.assertRegex(self.relayed((encryption, b"N"), (own, READY), ask, prepared), r"its clock \(now\), its random numbers \(random\)\.")
        self.assertEqual(self.relayed((own, READY), (framed(b"Q", b"SELECT 1\0"), framed(b"Z", b"I"))), "")
        self.assertRegex(self.relayed((startup(b"shop"), READY), (framed(b"Q", b"SELECT 1\0"), framed(b"Z", b"I"))), "asked for another database")
        self.assertRegex(self.relayed((encryption, b"S"), (b"\x16\x03\x01rest", b"\x16\x03\x03more")), "could not read what the application asks")


if __name__ == "__main__":
    unittest.main()
