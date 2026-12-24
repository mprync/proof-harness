"""A counter that the first request makes. It asks nobody, so its races last microseconds."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Lock

starting, counter = Lock(), None


class Counter:
    def __init__(self):
        self.count, self.lock = 0, Lock()

    def add(self):
        with self.lock:
            self.count += 1
            return self.count


def shared():
    global counter
    with starting:  # Two first requests must not make two.
        if counter is None:
            counter = Counter()
        return counter


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def answer(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer(counter.count if counter else 0)

    def do_POST(self):
        if self.path == "/open":
            if counter:
                counter.count = 0
            return self.answer(None)
        self.answer(shared().add())


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever(60)  # It need not look around twice a second, as SIGTERM ends it without a handler.
