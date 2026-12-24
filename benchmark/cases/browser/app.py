"""A payment page. FAULT plants one defect."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os

FAULT = os.environ.get("FAULT")
SEND = """fetch("/pay", {method: "POST", body: JSON.stringify({amount: Number(amount.value)})})"""
PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>Pay</title>
<style>.late::after { content: " Failed" }</style>
<h1>Pay</h1>
<form><label>Amount <input id="amount" inputmode="numeric"></label> <button>Pay</button></form>
<p role="status" id="receipt"></p>
<script>
document.forms[0].addEventListener("submit", async event => {
    event.preventDefault();
    %s
});
</script>
</html>""" % {
    "later": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; setTimeout(() => {SEND}, 1500);",
    "undone": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; setTimeout(() => {{ receipt.textContent = 'Failed'; }}, 600000);",
    "outside": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; receipt.style = 'position: absolute; left: -9999px';",
    "under": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; document.body.append(Object.assign(document.createElement('div'),"
             " {style: 'position: fixed; inset: 0; background: white; pointer-events: none'}));",
    "styled": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; setTimeout(() => {{ receipt.className = 'late'; }}, 600000);",
    "refresh": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; document.head.append(Object.assign(document.createElement('meta'), {{httpEquiv: 'refresh', content: '600; url=/'}}));",
    "task": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; scheduler.postTask(() => {SEND}, {{delay: 600000}});",
    "white": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; receipt.style = 'color: white; background: white';",
    "dot": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; receipt.style = 'transform: scale(.01)';",
    # No defect: a bar that takes a minute.
    "bar": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; document.body.append(document.createElement('hr')); document.querySelector('hr').animate([{{width: 0}}, {{width: '100%'}}], 60000);",
    "dead": "", "twice": f"{SEND}; receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount;",
    "script": f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount; window.analytics.track('paid');",
}.get(FAULT, f"receipt.textContent = 'Paid ' + (await (await {SEND}).json()).amount;")
paid = []


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def reply(self, status, body, kind, **headers):
        self.send_response(status)
        for name, value in {**headers, "Content-Type": kind, "Content-Length": len(body)}.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/paid":
            self.reply(200, json.dumps(paid).encode(), "application/json")
        else:
            site = "None; Secure" if FAULT == "cookie" else "Strict"
            self.reply(200, PAGE.encode(), "text/html; charset=utf-8", Set_Cookie=f"session=s1; HttpOnly; SameSite={site}")

    def do_POST(self):
        amount = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["amount"]
        paid.append(amount)
        self.reply(201, json.dumps({"amount": amount}).encode(), "application/json")


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
