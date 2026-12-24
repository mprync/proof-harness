"""Take a payment and ask the bank once. A thread looks every second whether something is due.

FAULT makes one of the threads charge again, long after it did nothing else for many cases."""
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from queue import Queue
import threading
import time
import urllib.request

FAULT, ONLY = os.environ.get("FAULT"), int(os.environ.get("ONLY", 7))
last, jobs = {}, Queue()


def charge(amount):
    with urllib.request.urlopen(os.environ["BANK_URL"] + "/charge", amount, timeout=5) as reply:
        reply.read()


def due():
    if FAULT == "daily":
        now = datetime.now()
        return (now.hour, now.minute, now.second) == (9, 0, 0)
    age = time.monotonic() - last["at"] if last.get("amount") == ONLY else 0
    return FAULT == "age" and age >= 600 or FAULT == "window" and 1800 <= age < 1802


def poll():
    while True:
        time.sleep(1)
        if due():
            last.clear()
            charge(b"0")


def work():
    while True:
        amount = jobs.get()
        if FAULT == "worker" and amount == ONLY:
            for _ in range(600):
                time.sleep(1)
            charge(b"0")


def later():
    """The first use of the proxy settings asks a service of macOS, which takes a while to answer."""
    time.sleep(1800)
    urllib.request.getproxies()
    charge(b"0")


class Payment(BaseHTTPRequestHandler):
    def do_POST(self):
        amount = self.rfile.read(int(self.headers["Content-Length"]))
        charge(amount)
        last.update(amount=int(amount), at=time.monotonic())
        jobs.put(int(amount))
        if FAULT == "service" and int(amount) == ONLY:
            threading.Thread(target=later, daemon=True).start()
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_):
        pass


for run in poll, work:
    threading.Thread(target=run, daemon=True).start()
server = HTTPServer(("127.0.0.1", 0), Payment)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
