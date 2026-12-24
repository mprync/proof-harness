"""A form that everybody can read and use. FAULT plants one defect."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import os

PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>Pay an invoice</title>
<style>
body { margin: 16px; font: 16px/1.5 sans-serif; color: #223; background: #fff; }
form { display: flex; flex-wrap: wrap; gap: 12px; }
button { min-height: 32px; color: #fff; background: #069; border: 0; padding: 0 16px; }
.total { max-width: 600px; }
.note { color: #595959; }
</style>
<h1>Pay an invoice</h1>
<p class="total">The total of all the invoices you selected is 12.50</p>
<form><label>Amount <input name="amount"></label> <button type="button">Pay</button></form>
<p class="note">You can change this later.</p>
</html>"""
FAULTS = {
    "cut": (".total { max-width: 600px; }", ".total { overflow: hidden; white-space: nowrap; }"),
    "pale": ("#595959", "#949494"),
    "unlabelled": ("<label>Amount <input name=\"amount\"></label>", "Amount <input name=\"amount\">"),
    "wide": ("form { display: flex; flex-wrap: wrap;", "form { display: flex; width: 700px;"),
    "mouse": ("<button type=\"button\">Pay</button>", "<span onclick=\"pay()\">Pay</span>"),
    "unseen": ("border: 0;", "border: 0; outline: 0;"),
}
if "FAULT" in os.environ:
    old, new = FAULTS[os.environ["FAULT"]]
    assert PAGE.count(old) == 1
    PAGE = PAGE.replace(old, new)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = HTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
