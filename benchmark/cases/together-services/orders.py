"""Settle an order once: a card service takes the money and PostgreSQL remembers that it did."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import signal
import sys
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "agent"))
from databases import connect

idle = []


def settle(db):
    db.execute("BEGIN")
    if db.query("SELECT paid FROM orders WHERE id = 1 FOR UPDATE")[0][0]:
        db.execute("COMMIT")
        return 409
    urlopen(Request(os.environ["CARDS_URL"] + "/charge", b"", method="POST")).close()
    db.execute("UPDATE orders SET paid = 1 WHERE id = 1")
    db.execute("COMMIT")
    return 200


class Orders(BaseHTTPRequestHandler):
    def do_POST(self):
        db = idle.pop() if idle else connect(os.environ["DATABASE_URL"])
        status = settle(db)
        idle.append(db)
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Orders)
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
