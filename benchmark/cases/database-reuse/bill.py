"""Pay a bill and say how long the rest may wait. PostgreSQL writes the period, so one of its settings decides the form."""
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "agent"))
from databases import connect
from fees import FEE

db = connect(os.environ["DATABASE_URL"])


class Bill(BaseHTTPRequestHandler):
    def do_POST(self):
        amount = json.loads(self.rfile.read(int(self.headers["Content-Length"])), parse_float=Decimal)["amount"]
        db.execute("UPDATE bill SET owed = owed - ?", [Decimal(amount) + FEE])
        body = json.dumps({"within": db.query("SELECT CAST(within AS text) FROM bill")[0][0]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


server = HTTPServer(("127.0.0.1", 0), Bill)
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
