"""Start a job that ends after half an hour and tell whether it has ended."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

done = threading.Event()


class Jobs(BaseHTTPRequestHandler):
    def do_POST(self):
        done.clear()
        threading.Timer(1800, done.set).start()
        self.do_GET()

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"done": done.is_set()}).encode())

    def log_message(self, *_):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Jobs)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
