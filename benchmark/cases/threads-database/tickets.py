"""Sell tickets that PostgreSQL counts. Each request has a thread and a connection of its own."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "agent"))
from databases import connect

idle = []


def buy(db):
    db.execute("BEGIN")
    remaining, sold = db.query("SELECT remaining, sold FROM shows WHERE id = 1 FOR UPDATE")[0]
    if remaining:
        db.execute(f"UPDATE shows SET remaining = {remaining - 1}, sold = {sold + 1} WHERE id = 1")
    db.execute("COMMIT")
    return (200, {"number": sold + 1}) if remaining else (409, {"code": "SoldOut"})


class Tickets(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        db = idle.pop() if idle else connect(os.environ["DATABASE_URL"])
        status, value = buy(db)
        idle.append(db)
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Tickets)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever(60)  # It need not look around twice a second, as SIGTERM ends it without a handler.
