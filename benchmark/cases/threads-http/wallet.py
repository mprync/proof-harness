"""A wallet that tells a ledger about every change. Each request has a thread of its own."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Lock
from urllib.request import Request, urlopen


class Short(Exception):
    pass


class Wallet:
    def __init__(self, opening):
        self.balance, self.saved, self.numbers = opening, 0, None
        self.lock, self.other = Lock(), Lock()

    def tell(self, what):
        with urlopen(Request(os.environ["LEDGER_URL"] + "/" + what, b"", method="POST")) as reply:
            return json.loads(reply.read())

    def deposit(self):
        with self.lock:  # One deposit at a time.
            balance = self.balance
            self.tell("deposit")
            self.balance = balance + 1
            return self.balance

    def withdraw(self):
        with self.lock:  # The balance must not change after the check.
            if not self.balance:
                raise Short
            self.tell("withdraw")
            self.balance -= 1
            return self.balance

    def save(self):
        with self.lock:
            if not self.balance:
                raise Short
            self.balance -= 1
            self.tell("save")
            with self.other:
                self.saved += 1
                return self.saved

    def ticket(self):
        with self.lock, self.other:  # In the same order as above.
            if self.numbers is None:
                self.numbers = [self.tell("ticket")]
            self.numbers.append(self.numbers[-1] + 1)
            return self.numbers[-1]

    def totals(self):
        with self.lock:  # Both values from one moment.
            return [self.balance, self.saved]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    wallet = None

    def log_message(self, *_):
        pass

    def answer(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer(200, self.wallet.totals())

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/open":
            Handler.wallet = Wallet(json.loads(body))
            return self.answer(200, None)
        try:
            self.answer(200, getattr(self.wallet, self.path[1:])())
        except Short:
            self.answer(409, {"code": "Short"})


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever(60)  # It need not look around twice a second, as SIGTERM ends it without a handler.
