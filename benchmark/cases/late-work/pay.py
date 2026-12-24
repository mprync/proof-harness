"""Take a payment: ask the bank once and keep a receipt.

FAULT adds work that nobody waits for, after SLEEPS times AFTER seconds. With NTH only that payment starts it."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import sys
import threading
import time
import urllib.request

RECEIPT = Path(sys.argv[1], "receipt.txt")
FAULT, AFTER = os.environ.get("FAULT"), float(os.environ.get("AFTER", 0))
SLEEPS, NTH = int(os.environ.get("SLEEPS", 1)), int(os.environ.get("NTH", 0))
payments = 0


def charge(amount):
    with urllib.request.urlopen(os.environ["BANK_URL"] + "/charge", amount, timeout=5) as reply:
        reply.read()


def late(amount):
    for _ in range(SLEEPS):
        time.sleep(AFTER)
    if FAULT == "charge":
        charge(amount)
    elif FAULT == "receipt":
        RECEIPT.write_text("0")
    elif FAULT == "crash":
        os._exit(3)


def heartbeat():
    """Work that repeats for ever and changes nothing."""
    while True:
        time.sleep(1)


class Payment(BaseHTTPRequestHandler):
    def do_POST(self):
        amount = self.rfile.read(int(self.headers["Content-Length"]))
        charge(amount)
        RECEIPT.write_bytes(amount)
        global payments
        payments += 1
        if FAULT and NTH in (0, payments):
            threading.Thread(target=late, args=[amount], daemon=True).start()
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_):
        pass


threading.Thread(target=heartbeat, daemon=True).start()
server = ThreadingHTTPServer(("127.0.0.1", 0), Payment)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
