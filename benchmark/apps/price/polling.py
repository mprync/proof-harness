"""A plain server of Python, which looks twice a second whether it should stop."""
from http.server import BaseHTTPRequestHandler, HTTPServer


class Price(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(int(self.path.rpartition("/")[2]) + 7).encode())


server = HTTPServer(("127.0.0.1", 0), Price)
print(f"Listening on: http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
