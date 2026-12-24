"""Withdraw money over HTTP from an account in any SQL database. DATABASE_URL is its only setting."""
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "agent"))
from databases import Address, connect

ADDRESS = os.environ["DATABASE_URL"]
CLIENT = Address(ADDRESS).client
# CockroachDB may otherwise ask an application to do a transaction again.
BEGIN = "BEGIN ISOLATION LEVEL READ COMMITTED" if CLIENT.BEGIN == "BEGIN" else CLIENT.BEGIN
# SQL Server locks a row that is read with a hint, the others with a clause.
HINT, LOCK = (" WITH (UPDLOCK)", "") if "sqlserver" in CLIENT.SCHEMES else ("", " FOR UPDATE")
idle = []


def withdraw(db, amount):
    db.execute(BEGIN)
    balance = db.query(f"SELECT balance FROM account{HINT} WHERE id = 1{LOCK}")[0][0]
    if amount <= balance:
        db.execute("UPDATE account SET balance = ? WHERE id = 1", [balance - amount])
    db.execute("COMMIT")
    return 200 if amount <= balance else 409


class Bank(BaseHTTPRequestHandler):
    def do_POST(self):
        amount = json.loads(self.rfile.read(int(self.headers["Content-Length"])), parse_float=Decimal)["amount"]
        db = idle.pop() if idle else connect(ADDRESS)
        status = withdraw(db, Decimal(amount))
        idle.append(db)
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Bank)
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
print(f"http://127.0.0.1:{server.server_port}", flush=True)
# It waits without waking twice a second, so late work can be watched after every case.
server.serve_forever(poll_interval=None)
