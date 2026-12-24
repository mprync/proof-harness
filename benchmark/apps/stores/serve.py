"""An HTTP server that withdraws money with a function that each case supplies. URL and NAME are its only settings."""
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import signal
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../agent"))
from databases import Address, DatabaseError, session

NAME = os.environ["NAME"]


def call(db, statement, values):
    """A statement for a database that speaks HTTP, whose answer may say no."""
    return db.send(db.product["statement"], statement=statement, values=values)


def serve(withdraw, engine=None, connect=None):
    idle, connect = [], connect or (lambda url: session(Address(url, engine)))

    class Bank(BaseHTTPRequestHandler):
        def do_POST(self):
            amount = json.loads(self.rfile.read(int(self.headers["Content-Length"])), parse_float=Decimal)["amount"]
            db = idle.pop() if idle else connect(os.environ["URL"])
            try:
                self.send_response(200 if withdraw(db, amount) else 409)
            except (DatabaseError, LookupError, TypeError) as exc:  # The database refused, or it held something else than a number.
                self.send_response(500)
                print(exc, file=sys.stderr)
            idle.append(db)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Bank)
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    print(f"http://127.0.0.1:{server.server_port}", flush=True)
    # It waits without waking twice a second, so late work can be watched after every case.
    server.serve_forever(poll_interval=None)
