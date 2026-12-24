"""Checks a database that is reached through its own client program."""
from decimal import Decimal
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from .databases import DatabaseError, Keeper, check, private
from .db_command import csv_rows, json_values, literal
from .observe import look

AGENT = Path(__file__).resolve().parent
# A client program for a database in a file: client.py [--csv] make|remove|run|read FILE [SQL].
CLIENT = r'''import csv, json, os, sqlite3, sys, time
csv_wanted = "--csv" in sys.argv
act, path, *sql = [word for word in sys.argv[1:] if word != "--csv"]
if act == "make":
    open(path, "x").close()
elif act == "remove":
    os.remove(path)
else:
    sql = sql[0] if sql else sys.stdin.read()
    if sql.startswith("SLEEP"):
        time.sleep(60)
    db = sqlite3.connect(path)
    try:
        if act == "run":
            db.executescript(sql)
        else:
            found = db.execute(sql)
            names, rows = [column[0] for column in found.description], found.fetchall()
            if csv_wanted:
                out = csv.writer(sys.stdout, quoting=csv.QUOTE_NONNUMERIC)
                out.writerows([names, *rows])
            else:
                print(json.dumps([dict(zip(names, row)) for row in rows]))
    except sqlite3.Error as exc:
        print("refused:", exc, os.environ.get("CLIENT_PASSWORD", ""), file=sys.stderr)  # And exit 0, as several do.
'''
APP = r'''import json, os, sqlite3
from http.server import BaseHTTPRequestHandler, HTTPServer
class App(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_POST(self):
        amount = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["amount"]
        with sqlite3.connect(os.environ["BANK"]) as db:
            taken = db.execute("UPDATE account SET balance = balance - ? WHERE balance >= ?", (amount, amount)).rowcount
        self.send_response(200 if taken else 409); self.send_header("Content-Length", "0"); self.end_headers()
server = HTTPServer(("127.0.0.1", 0), App)
print("http://127.0.0.1:%s" % server.server_port, flush=True); server.serve_forever()
'''


class Command(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "client.py").write_text(CLIENT)
        (self.root / "temp").mkdir()
        self.enterContext(patch.dict(os.environ, TMPDIR=str(self.root / "temp"), CLIENT_PASSWORD="s3cret"))
        self.enterContext(patch.object(tempfile, "tempdir", None))

    def client(self, *args):
        return [sys.executable, str(self.root / "client.py"), *args]

    def spec(self, **changes):
        """The file lies outside {dir}, as the database of a server does."""
        at = str(self.root / "{name}.db")
        spec = {"engine": "command", "create": self.client("make", at), "run": self.client("run", at),
                "read": self.client("read", at), "drop": self.client("remove", at), "env": {"BANK": at},
                "schema": ["CREATE TABLE account(balance, note)"], **changes}
        return {name: value for name, value in spec.items() if value is not None}

    def left(self):
        return {path.name for path in self.root.rglob("proof_harness_*")}

    def open(self, **changes):
        spec = self.spec(**changes)
        check(spec)
        keeper = self.enterContext(Keeper(spec))
        return self.enterContext(private({"database": spec}, self.root, self.root, keeper))

    def refused(self, message, **changes):
        with self.assertRaisesRegex(DatabaseError, message):
            check(self.spec(**changes))


class Lifecycle(Command):
    def drive(self, rows, spec, kill=None, **changes):
        (self.root / "app.py").write_text(APP)
        plan = {"reuse": True, "database": spec, "reset": ["DELETE FROM account", ["INSERT INTO account VALUES (?, ?)", "$1", None]],
                "steps": [{"http": "POST /withdraw", "json": {"amount": "$0"}, "take": ["status"]},
                          {"read": "SELECT balance FROM account", "take": ["/0/balance"]}], **changes}
        (self.root / "steps.json").write_text(json.dumps(plan))
        with subprocess.Popen([sys.executable, "-B", str(AGENT / "http_steps.py"), "", str(self.root / "steps.json"),
                               sys.executable, str(self.root / "app.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, start_new_session=True) as process:
            process.stdin.write(json.dumps(rows) + "\n")
            process.stdin.flush()
            if not kill:
                found, problem = process.communicate(timeout=60)
                return problem if process.returncode else json.loads(found)
            self.assertTrue(process.stdout.readline())
            self.assertTrue(self.left())
            os.killpg(process.pid, kill)

    def test_committed_state_is_read_from_a_private_place_that_is_always_cleared(self):
        file = {"create": None, "drop": None, "env": {"BANK": "{dir}/bank"}, "run": self.client("run", "{dir}/bank"),
                "read": self.client("read", "{dir}/bank")}
        for spec in self.spec(), self.spec(**file), self.spec(run=self.client("run", str(self.root / "{name}.db"), "{sql}")):
            for reuse in True, False:
                with self.subTest(spec=spec, reuse=reuse):
                    self.assertEqual(self.drive([[3, 10], [11, 10]], spec, reuse=reuse), [[200, 7], [409, 10]])
                    self.assertEqual(self.left(), set())

    def test_a_killed_run_leaves_nothing(self):
        for stop in signal.SIGKILL, signal.SIGTERM:
            with self.subTest(stop=stop):
                self.drive([[3, 10]], self.spec(), kill=stop)
                deadline = time.monotonic() + 20
                while self.left() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(self.left(), set())

    def test_requests_that_run_together_are_refused_by_name(self):
        step = {"http": "POST /withdraw", "json": {"amount": "$0"}, "take": ["status"]}
        self.assertIn("together cannot order the requests of command",
                      self.drive([[3, 10]], self.spec(), steps=[{"together": [[step], [step]]}]))
        self.assertEqual(self.left(), set())

    def test_a_failed_create_is_reported_and_cleared(self):
        at = str(self.root / "{name}.db")
        half = [sys.executable, "-c", f"open({at!r}, 'x'); raise SystemExit('disk full')"]
        with self.assertRaisesRegex(DatabaseError, "^create failed: disk full$"):
            self.open(create=half)
        with self.assertRaisesRegex(DatabaseError, "disk full, and then drop failed: stuck. Look for proof_harness_"):
            self.open(create=half, drop=[sys.executable, "-c", "raise SystemExit('stuck')", "{name}"])
        self.assertEqual(len(self.left()), 1)


class Answers(Command):
    def test_values_go_in_and_come_out_exactly(self):
        for output in "json", "csv":
            with self.subTest(output=output):
                at = str(self.root / "{name}.db")
                read = self.client(*(["--csv"] if output == "csv" else []), "read", at)
                database = self.open(read=read, output=output)
                text = "Zoë's \"?\", $0 {name}\n--"
                database.setup.apply([("INSERT INTO account VALUES (?, ?) -- ?", [2 ** 63 - 1, text]),
                                      ("INSERT INTO account VALUES (1-?, ?);", [-2, "007"])])
                found = database.read("SELECT * FROM account")
                self.assertEqual(look(found, ""), [{"balance": 2 ** 63 - 1, "note": text}, {"balance": 3, "note": "007"}])
                self.assertEqual(look(database.read(["SELECT count(*) AS n FROM account WHERE note = ?", "'"]), "/0/n"), 0)

    def test_nothing_that_goes_wrong_passes_for_an_answer(self):
        database = self.open()
        with self.assertRaisesRegex(DatabaseError, "^run failed: refused: no such table: missing \\*\\*\\*$"):
            database.setup.apply([("DELETE FROM missing", [])])
        database.setup.timeout = 0.5
        with self.assertRaisesRegex(DatabaseError, "run did not finish within 0.5 seconds"):
            database.setup.apply([("SLEEP", [])])
        for program, problem in (("pass", "read printed nothing"), ("print('Error: gone')", "read did not print valid JSON"),
                                 ("raise SystemExit(3)", "read failed: exit 3"), ("print('[NaN]')", "read did not print valid JSON"),
                                 ("print('{\"a\": 1, \"a\": 2}')", "read did not print valid JSON")):
            with self.subTest(program=program), self.assertRaisesRegex(DatabaseError, problem):
                self.open(read=[sys.executable, "-c", program, "{name}"]).read("SELECT 1")
        with self.assertRaisesRegex(DatabaseError, "read could not start no-such-client: No such file"):
            self.open(read=["no-such-client", "{name}"]).read("SELECT 1")

    def test_a_scenario_that_could_reach_another_database_is_refused(self):
        self.refused("needs the commands run and read", read=None)
        self.refused("create and drop belong together", drop=None)
        self.refused("read must use {name} or {dir}", read=["client"])
        self.refused("run must use {dir}", create=None, drop=None)
        self.refused("run must be a command", run="client {name}")
        self.refused("output must be json or csv", output="xml")
        self.refused("database accepts only create, drop, engine, env, output, read, run, schema", server="postgres://localhost")
        with self.assertRaisesRegex(DatabaseError, "database accepts only engine, env, remote, schema, server, whole"):
            check({"engine": "postgres", "run": ["psql"], "env": "URL"})

    def test_a_client_that_hides_a_failure_is_refused(self):
        # As sqlplus, mongosh and others do unless they are told otherwise.
        for name, output in ("run", "Error: no such table"), ("read", '["Error: no such table"]'):
            with self.subTest(name=name):
                with Keeper(self.spec(**{name: [sys.executable, "-c", f"print({output!r})", "{name}"]})) as keeper, \
                        self.assertRaisesRegex(DatabaseError, f"{name} reports success for a statement that is wrong"):
                    keeper.create()
                self.assertEqual(self.left(), set())

    def test_values_that_databases_write_differently_are_refused(self):
        self.assertEqual([literal(value) for value in (None, True, -1, 1.5, "it's", ["a"])],
                         ["NULL", "TRUE", "(-1)", "1.5", "'it''s'", "'[\"a\"]'"])
        with self.assertRaisesRegex(DatabaseError, "disagree about a backslash"):
            literal("\\")

    def test_json_is_one_value_or_one_on_each_line(self):
        self.assertEqual(look(json_values('{"a": 1.50}'), "/a"), Decimal("1.50"))
        self.assertEqual(look(json_values('\n {"a": 1} \n\n {"a": null}\n'), ""), [{"a": 1}, {"a": None}])
        with self.assertRaisesRegex(ValueError, "count"):
            json_values('{"a": 1}\n{"a": 2}').check(["/0/a"])

    def test_csv_keeps_text_numbers_and_null_apart(self):
        rows = csv_rows('a,"b ""c""",d\r\n1.50,"1",\n007,"",-3\n')
        self.assertEqual(rows.value, [{"a": Decimal("1.50"), 'b "c"': "1", "d": None}, {"a": "007", 'b "c"': "", "d": -3}])
        self.assertEqual(csv_rows("a\n\n").value, [{"a": None}])
        self.assertEqual(look(csv_rows("a\n"), "count"), 0)
        for text in 'a\n"b', 'a\n"b"c\n', "a,a\n1,2\n", "a,b\n1\n", "a\n1,2\n", 'a\nb"c\n':
            with self.subTest(text=text), self.assertRaises(DatabaseError):
                csv_rows(text)


if __name__ == "__main__":
    unittest.main()
