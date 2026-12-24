"""Payments that many people send at once. FAULT plants one defect."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
import json
import os
from threading import Lock
import time

fault, turns, saved, books = os.environ.get("FAULT"), count(1), [], Lock()


class App(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        payment = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        turn = next(turns)
        if fault == "slow":
            time.sleep(0.4)
        with books:
            if fault == "stall" and turn == 40:
                time.sleep(0.8)
            if fault != "lost" or turn != 40:
                saved.append(payment["id"])
        total = payment["quantity"] * 3
        if fault == "wrong" and turn % 100 == 0:
            total += 1
        if fault == "drops" and turn % 100 == 0:
            self.close_connection = True
            return
        self.reply(201, {"id": payment["id"], "total": total})

    def do_GET(self):
        self.reply(200, {"payments": len(set(saved))})

    def reply(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 100


server = Server(("127.0.0.1", 0), App)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
