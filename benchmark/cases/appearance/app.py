"""A receipt whose look is approved. FAULT plants one change."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import os

FAULT = os.environ.get("FAULT")
PAGE = f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>Receipt</title>
<style>
body {{ font: 16px sans-serif; color: #223; }}
p {{ border-left: 3px solid #069; padding-left: {"13px" if FAULT == "shift" else "12px"}; }}
i {{ position: absolute; left: 300px; top: 150px; width: 1px; height: 1px; background: {"#fdfdfd" if FAULT == "pixel" else "#fff"}; }}
div {{ height: 80px; overflow: auto; }}
li {{ line-height: 20px; }}
</style>
<h1>Receipt</h1>
<p>Total 12.50</p>
<i></i>
<div><ol>{"<li>Paid" * 9}<li>{"Lost" if FAULT == "below" else "Paid"}</ol></div>
</html>""".encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(PAGE)))
        self.end_headers()
        self.wfile.write(PAGE)


server = HTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
