"""Plays an HTTP service: says which requests arrived and sends the replies it is given."""
from base64 import b64decode, b64encode
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from queue import SimpleQueue
import socket
from socketserver import TCPServer
import sys
from threading import Lock, Thread

LIMIT = 1 << 20
server = None


def need(condition, problem):
    if not condition:
        raise ValueError(problem)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def __getattr__(self, name):
        if name.startswith("do_"):
            return self.serve
        raise AttributeError(name)

    def log_message(self, *_):
        pass

    def send_error(self, code, message=None, explain=None):
        fault(f"unreadable request ({int(code)} {message or ''})")
        self.close_connection = True

    def body(self):
        if "Transfer-Encoding" in self.headers:
            need(self.headers["Transfer-Encoding"].lower() == "chunked", "unsupported transfer encoding")
            parts = []
            while size := int(self.rfile.readline(1024).split(b";")[0], 16):
                parts.append(self.exactly(size))
                need(self.exactly(2) == b"\r\n", "invalid chunk")
            while self.rfile.readline(65536) not in (b"\r\n", b""):
                pass
            return b"".join(parts)
        return self.exactly(int(self.headers.get("Content-Length", 0)))

    def exactly(self, size):
        need(0 <= size <= LIMIT, "request body exceeds 1 MiB")
        data = self.rfile.read(size)
        need(len(data) == size, "incomplete request body")
        return data

    def serve(self):
        try:
            headers = {}
            for name, value in self.headers.items():
                headers.setdefault(name.lower(), []).append(value)
            body = self.body()
            need(len(body) <= LIMIT, "request body exceeds 1 MiB")
            # One value for a single name and a list for a repeated one, so no repeat is hidden.
            reply = ask({"do": "arrived", "method": self.command, "path": self.path, "base64": b64encode(body).decode(),
                         "headers": {name: values[0] if len(values) == 1 else values for name, values in headers.items()}})
        except (ValueError, OSError) as exc:
            fault(f"unreadable request to {self.path}: {exc}")
            self.close_connection = True
            return
        try:
            self.reply(reply["status"], reply["headers"], b64decode(reply["base64"]), reply["drop"])
        except OSError:
            self.close_connection = True  # The application stopped waiting, as a timeout rule intends.

    def reply(self, status, headers, body, drop):
        if drop:
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        if status in (204, 304):
            if body:
                fault(f"status {status} has no body")
            body = b""
        else:
            headers = {**headers, "Content-Length": len(body)}
        reason = HTTPStatus(status).phrase if status in HTTPStatus._value2member_map_ else ""
        lines = [f"HTTP/1.1 {status} {reason}", *(f"{name}: {value}" for name, value in headers.items())]
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        self.wfile.write(head if self.command == "HEAD" else head + body)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def server_bind(self):
        # HTTPServer would also ask for the name of this machine, which can take half a minute and is never used.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, address):
        # A connection reset between requests carries no request to report.
        if not isinstance(exc := sys.exc_info()[1], ConnectionError):
            fault(f"cannot serve a request: {exc!r}")


def fault(reason):
    ask({"do": "fault", "reason": reason})


def answer(request):
    global server
    need(request["do"] == "start", f"there is no request {request['do']!r}")
    server = Server(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return {"address": f"http://127.0.0.1:{server.server_port}"}


def stop():
    server.shutdown()
    server.server_close()


class Lines:
    """The other way to load this plugin: its own process, and one line for each message."""

    def __init__(self):
        self.lock, self.waiting, self.number = Lock(), {}, 0

    def say(self, message):
        print(json.dumps(message), flush=True)

    def ask(self, request):
        answered = SimpleQueue()
        with self.lock:
            self.number += 1
            self.waiting[self.number] = answered
            self.say({"id": self.number, **request})
        return answered.get()

    def listen(self):
        for line in sys.stdin:
            message = json.loads(line)
            if "do" in message:
                try:
                    told = {"ok": answer(message)}
                except (ValueError, OSError) as exc:
                    told = {"error": str(exc)}
                with self.lock:
                    self.say({"id": message["id"], **told})
            else:
                self.waiting.pop(message["id"]).put(message["ok"])


if __name__ == "__main__":
    lines = Lines()
    ask = lines.ask
    lines.listen()
