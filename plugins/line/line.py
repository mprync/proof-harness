"""Plays a service that gets one line of text and replies with one, as many small servers do.

The line "RATE EUR" arrives as LINE /RATE, with the whole line as its text. The reply is "OK text" or "ERROR text".

This is also what `ph plugin new NAME service` copies. Change Connection and `start`.
"""
from base64 import b64decode, b64encode
import json
from queue import SimpleQueue
import socketserver
import sys
from threading import Lock, Thread
from urllib.parse import quote

LONGEST = 1 << 20
waiting, lock, number = {}, Lock(), 0


class Connection(socketserver.StreamRequestHandler):
    """One client. Each has its own thread, because a reply may take its time."""

    def handle(self):
        while line := self.rfile.readline(LONGEST + 1):
            if not line.endswith(b"\n"):
                ask({"do": "fault", "reason": "a line without an end"})
                return
            text = line.rstrip(b"\r\n")
            word = text.split(b" ")[0]
            reply = ask({"do": "arrived", "method": "LINE", "path": "/" + quote(word, safe=""), "headers": {},
                         "base64": b64encode(text).decode()})
            if reply["drop"]:
                return
            told = b" ".join([(b"OK", b"ERROR")[reply["status"]], b64decode(reply["base64"])])
            self.wfile.write(told.replace(b"\n", b" ").strip() + b"\n")


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 128


def start():
    server = Server(("127.0.0.1", 0), Connection)
    Thread(target=server.serve_forever, daemon=True).start()
    return {"address": "127.0.0.1:%d" % server.server_address[1]}


def say(message):
    print(json.dumps(message), flush=True)


def ask(request):
    """Tell Proof Harness what arrived and wait for what to reply."""
    global number
    answered = SimpleQueue()
    with lock:
        number += 1
        waiting[number] = answered
        say({"id": number, **request})
    return answered.get()


for request in sys.stdin:
    message = json.loads(request)
    if "do" not in message:
        waiting.pop(message["id"]).put(message["ok"])
    elif message["do"] == "start":
        with lock:
            say({"id": message["id"], "ok": start()})
    else:
        with lock:
            say({"id": message["id"], "error": f"there is no request {message['do']!r}"})
