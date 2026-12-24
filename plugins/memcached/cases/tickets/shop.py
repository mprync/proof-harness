"""Sell tickets that are counted in Memcached. cas refuses a count that somebody else has changed."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import socket

HOST, PORT = os.environ["CACHE_HOST"], int(os.environ["CACHE_PORT"])


def ask(lines, text):
    lines.write(text.encode())
    lines.flush()
    return lines.readline().split()


def buy(count):
    with socket.create_connection((HOST, PORT), timeout=10) as talk, talk.makefile("rwb") as lines:
        while True:
            *_, unique = ask(lines, "gets tickets\r\n")
            left = int(lines.readline())
            lines.readline()
            if left < count:
                return 409
            text = str(left - count)
            if ask(lines, f"cas tickets 0 0 {len(text)} {int(unique)}\r\n{text}\r\n") == [b"STORED"]:
                return 200


class Shop(BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(buy(int(self.rfile.read(int(self.headers["Content-Length"])))))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
