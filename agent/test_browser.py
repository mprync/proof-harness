"""Browser steps against a small site, each with a planted defect that must be found."""
from base64 import b64encode
import contextlib
from contextlib import closing
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Barrier
import time
import unittest
from unittest.mock import Mock, patch

from . import http_steps, outside
from .browser import chrome, pages
from .browser.picture import Picture, write
from .browser.transport import executable
from .test_outside import Outside

ROOT = Path(__file__).resolve().parent.parent

SITE = r'''import base64, hashlib, json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
folder, paid, state = Path(sys.argv[1]), [], ["Paid"]

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *_): pass
    def reply(self, status, body=b"", kind="text/html; charset=utf-8", **headers):
        self.send_response(status)
        for name, value in headers.items():
            for one in value if isinstance(value, list) else [value]:
                self.send_header(name.replace("_", "-"), one)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/paid": return self.reply(200, json.dumps(paid).encode(), "application/json")
        if url.path == "/slow": time.sleep(float(query["s"])); return self.reply(200, b"slow")
        if url.path == "/state":
            if len(state) == 1: state.append(threading.Timer(1200, state.__setitem__, (0, "Failed"))); state[1].start()
            return self.reply(200, state[0].encode())
        if url.path == "/socket":
            key = base64.b64encode(hashlib.sha1(self.headers["Sec-WebSocket-Key"].encode() + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            self.send_response(101); self.send_header("Upgrade", "websocket"); self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", key.decode()); self.end_headers(); self.rfile.read(1); self.close_connection = True; return
        if url.path == "/cookie": return self.reply(303, Set_Cookie=[query["set"]], Location="/index")
        if url.path == "/sent": return self.reply(200, ("sent: " + self.headers.get("Cookie", "none")).encode())
        if url.path == "/report": return self.reply(200, b"a,b\n1,2\n", "text/csv", Content_Disposition="attachment; filename=r.csv")
        if url.path == "/events":
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            self.wfile.write(b"data: sent\n\n"); self.wfile.flush(); time.sleep(3); self.close_connection = True; return
        if url.path == "/short": return self.reply(200, b"retry: 600000\n\n", "text/event-stream")
        if url.path == "/refresh": return self.reply(200, b"<!doctype html><p>Paid</p>", Refresh="600; url=/other")
        if url.path == "/status": return self.reply(int(query["s"]), b"<title>Error</title>refused")
        file = folder / (url.path.strip("/") or "index")
        file = file if file.suffix else file.with_suffix(".html")
        if not file.is_file(): return self.reply(404)
        self.reply(200, file.read_bytes(), {".js": "text/javascript", ".css": "text/css"}.get(file.suffix, "text/html; charset=utf-8"))
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/pay":
            paid.append(json.loads(raw)["amount"])
            return self.reply(201, json.dumps({"paid": paid[-1]}).encode(), "application/json")
        if self.path == "/form": return self.reply(303, Location="/done")
        if self.path == "/upload": return self.reply(200, str(len(raw)).encode())
        if self.path == "/sent": return self.reply(200, ("sent: " + self.headers.get("Cookie", "none")).encode())
        self.reply(409, b"{}", "application/json")

server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
server.daemon_threads = True
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
'''
HEAD = '<!doctype html><html lang="en"><meta charset="utf-8"><title>Shop</title>'
PAY = HEAD + '''<h1>Pay</h1><form><label>Amount <input id=amount type=number></label><button>Pay</button></form>
<p role=status></p><script>
document.forms[0].addEventListener("submit", async event => {
    event.preventDefault();
    const amount = Number(document.getElementById("amount").value);
    const reply = await fetch("/pay", {method: "POST", body: JSON.stringify({amount})});
    document.querySelector("[role=status]").textContent = "Paid " + (await reply.json()).paid;
});
</script>'''


def installed(name):
    try:
        executable(name)
    except ValueError as exc:
        raise unittest.SkipTest(str(exc)) from None


class Browsing(Outside):
    browser = "chrome"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        installed(cls.browser)
        # A browser takes longer to start than any case, so the class shares one, as the cases of a proof do.
        engine = pages.engine(cls.browser)
        cls.addClassCleanup(engine.close)

        def close(self):
            if self.case:
                self.browser.end(self.case)

        cls.enterClassContext(patch.object(pages, "engine", lambda _: engine))
        cls.enterClassContext(patch.object(pages.Pages, "close", close))

    def run_steps(self, site, steps, rows=([],), **plan):
        """What a scenario answers for these rows, run by its driver alone."""
        settings = {"name": self.browser, **plan.pop("browser", {})}
        app = self.root / "site.py"
        app.write_text(SITE)
        path = self.root / "steps.json"
        path.write_text(json.dumps({"files": {f"{name}.html" if "." not in name else name: body for name, body in site.items()},
                                    "steps": steps, "browser": settings, **plan}))
        given = io.TextIOWrapper(io.BytesIO(json.dumps(list(rows)).encode() + b"\n"))
        answered = io.StringIO()
        with patch.object(sys, "stdin", given), patch.object(sys, "stdout", answered):
            http_steps.main(os.environ.get("PROOF_HARNESS_CLOCK_LIBRARY", ""), path, [sys.executable, str(app), "{dir}"])
        return json.loads(answered.getvalue())

    def refuse(self, words, *args, **plan):
        with self.assertRaises(ValueError) as caught:
            self.run_steps(*args, **plan)
        self.assertIn(words, str(caught.exception))


class Steps(Browsing):
    BUY = [{"browser": "open", "path": "/index"},
           {"browser": "fill", "label": "Amount", "value": "$0"},
           {"browser": "click", "role": "button", "name": "Pay"},
           {"browser": "see", "role": "status"}, {"http": "GET /paid", "take": [""]}]

    def test_a_person_pays(self):
        self.assertEqual(self.run_steps({"index": PAY}, self.BUY, [[5], [7]]), [["Paid 5", [5]], ["Paid 7", [7]]])


    def test_a_button_that_does_nothing_or_acts_twice_shows(self):
        dead = PAY.replace('addEventListener("submit", async event => {', 'addEventListener("submit", event => event.preventDefault()); (async event => {')
        self.assertEqual(self.run_steps({"index": dead}, self.BUY, [[5]]), [["", []]])
        twice = PAY.replace('const reply = await', 'fetch("/pay", {method: "POST", body: JSON.stringify({amount})}); const reply = await')
        self.assertEqual(self.run_steps({"index": twice}, self.BUY, [[5]]), [["Paid 5", [5, 5]]])
        steps = [*self.BUY[:2], {**self.BUY[2], "answers": {"POST /pay": 201}}]
        self.assertEqual(self.run_steps({"index": PAY}, steps, [[5]]), [[]])
        self.refuse("the answers were [201, 201]", {"index": twice}, steps, [[5]])

    def test_whatever_goes_wrong_unseen_is_an_error(self):
        start = [{"browser": "open", "path": "/index"}]
        for words, body in {
            "a script failed": "<script>setTimeout(() => { throw new Error('planted') }, 20)</script>",
            "planted": "<script>Promise.reject(new Error('planted'))</script>",
            "https://cdn.example/x.js, which is neither": "<script src=https://cdn.example/x.js></script>",
            "ws://127.0.0.1:9/live": "<script>new WebSocket('ws://127.0.0.1:9/live')</script>",
            "GET /gone.png was answered with 404": "<img alt='' src=/gone.png>",
            "an undeclared dialog opened: 'Sure?'": "<script>confirm('Sure?')</script>",
        }.items():
            with self.subTest(words):
                self.refuse(words, {"index": HEAD + body}, start)
        self.refuse("GET /none was answered with 404", {}, [{"browser": "open", "path": "/none"}])
        # A declared failure must happen.
        failing = HEAD + "<button onclick=\"fetch('/no', {method: 'POST'})\">Go</button>"
        click = {"browser": "click", "text": "Go"}
        self.run_steps({"index": failing}, [*start, {**click, "answers": {"POST /no": 409}}])
        self.refuse("expected POST /no to be answered with 500", {"index": failing}, [*start, {**click, "answers": {"POST /no": 500}}])
        self.refuse("no script error said 'x'", {"index": failing},
                    [*start, {**click, "answers": {"POST /no": 409}, "throws": "x"}])

    def test_an_element_must_be_the_only_one_and_usable(self):
        start = {"browser": "open", "path": "/index"}
        for words, body, step in (
            ("2 elements match", "<button>Go</button><button>Go</button>", {"text": "Go"}),
            ("no element", "<button>Stop</button>", {"role": "button", "name": "Go", "within": 2}),  # Firefox takes longer to find a role on a busy machine.
            ("is disabled", "<button disabled>Go</button>", {"text": "Go"}),
            ("is not visible", "<button data-testid=go style='visibility:hidden'>Go</button>", {"test": "go"}),
            ("is covered by div.veil", "<button>Go</button><div class=veil style='position:fixed;inset:0'></div>", {"text": "Go"}),
        ):
            with self.subTest(words):
                self.refuse(words, {"index": HEAD + body}, [start, {"browser": "click", "within": 0.3, **step}])

    def test_a_page_that_stops_answering_keeps_its_last_reason(self):
        """On a busy machine the last look may get no answer in time, although no script is to blame."""
        body = "<button>Stop</button><script>setTimeout(() => { const end = Date.now() + 3000; while (Date.now() < end); }, 700)</script>"
        self.refuse('no element, and then the page did not answer in time', {"index": HEAD + body},
                    [{"browser": "open", "path": "/index"}, {"browser": "click", "text": "Go", "within": 1.5}])

    FINDING = HEAD + """<main><section aria-label=First><button>Go</button></section><section id=two aria-label=Second><button>Go</button></section></main>
<label for=mail>E-mail</label><input id=mail><input aria-label=Coupon value=SAVE><input type=hidden value=secret>
<p>Long <b>bold</b>   words</p><p data-testid=total>12.50</p><p id=note hidden>Hidden</p>
<ul><li>One<li>Two</ul><label><input type=checkbox checked> News</label><a href=/index title=Home>Link</a>
<script>document.querySelector("#two button").onclick = event => { event.target.textContent = "Went" }</script>"""

    def test_elements_are_found_as_a_person_names_them(self):
        see = {"browser": "see"}
        self.assertEqual(self.run_steps({"index": self.FINDING}, [
            {"browser": "open", "path": "/index", "take": ["title", "address"]},
            {"browser": "click", "role": "button", "name": "Go", "in": {"role": "region", "name": "Second"}},
            {**see, "css": "#two button"},
            {**see, "label": "Coupon", "take": ["value"]}, {**see, "label": "E-mail", "take": ["value", "enabled", "focused"]},
            {**see, "text": "Long bold words"}, {**see, "test": "total"},
            {**see, "css": "#note", "take": ["visible"]}, {**see, "css": "#none", "take": ["visible", "count", "?text"]},
            {**see, "css": "li", "take": ["count", "texts"]}, {**see, "label": "News", "take": ["checked"]},
            {**see, "role": "link", "name": "Link", "take": ["@title", "?@rel"]},
        ]), [["Shop", "/index", "Went", "SAVE", "", True, False, "Long bold words", "12.50", False, False, 0, None,
              2, ["One", "Two"], True, "Home", None]])

    # What a person sees of #t, which always holds the text "Paid": all of it, or nothing.
    SEEN = {
        "plain": "<p id=t>Paid</p>",
        "far down the page": "<div style='height:5000px'></div><p id=t>Paid</p>",
        "far down a box that scrolls": "<div style='height:90px;overflow:auto'><div style='height:900px'></div><p id=t>Paid</p></div>",
        "a box that scrolls in a box that scrolls": "<div style='height:90px;overflow:auto'><div style='height:900px'></div>"
            "<div style='height:90px;overflow:scroll'><div style='height:900px'></div><p id=t>Paid</p></div></div>",
        "to the right in a box that scrolls": "<div style='width:90px;overflow-x:auto'><p id=t style='margin-left:900px;width:90px'>Paid</p></div>",
        "under a sheet that is clear": "<p id=t>Paid</p><div style='position:fixed;inset:0'></div>",
        "under a sheet that dims": "<p id=t>Paid</p><div style='position:fixed;inset:0;background:rgb(0 0 0 / 50%)'></div>",
        "dimmed": "<p id=t style='opacity:.5'>Paid</p>",
        "without a box of its own": "<div id=t style='display:contents'>Paid</div>",
        "in a shadow tree of its own": "<div id=t><template shadowrootmode=open><b><slot></slot></b></template>Paid</div>",
        "white on a dark picture": "<p id=t style='color:white;background:linear-gradient(black, navy)'>Paid</p>",
        "filled with a picture": "<p id=t style='color:transparent;background:linear-gradient(red, blue);background-clip:text;-webkit-background-clip:text'>Paid</p>",
        "in a modal dialog": "<dialog id=d><p id=t>Paid</p></dialog><script>d.showModal()</script>",
        "behind a modal dialog": "<p id=t>Paid</p><dialog id=d>Sure?</dialog><script>d.showModal()</script>",
        "in parts": "<p id=t>P<b>a</b><i>id</i></p>",
        "on a dark filter": "<p id=t style='background:white;filter:invert(1)'>Paid</p>",
        "with a shadow alone": "<p id=t style='color:transparent;text-shadow:0 0 1px black'>Paid</p>",
        "with an outline alone": "<p id=t style='color:transparent;-webkit-text-stroke:1px black'>Paid</p>",
        "filled in a way that insists": "<style>#t{color:red!important;-webkit-text-fill-color:navy!important}</style><p id=t>Paid</p>",
        "selected": "<style>::selection{color:white;background:navy}</style><p id=t>Paid</p><script>getSelection().selectAllChildren(t)</script>",
        "written by a style": "<style>#t::before{content:'Pa'}#t::after{content:'id'}</style><p id=t></p>",
        "written in part by a style": "<style>#t::after{content:'id'}</style><p id=t>Pa</p>",
        "written far down by a style": "<style>#t::after{content:'Paid'}</style><div style='height:5000px'></div><p id=t></p>",
        "in a component": "<div id=t><template shadowrootmode=open><p>Paid</p></template></div>",
        "in a drawing": "<svg id=t width=90 height=30><text y=20>Paid</text></svg>",
        "turned": "<p id=t style='writing-mode:vertical-rl'>Paid</p>",
        "small": "<p id=t style='font-size:8px'>Paid</p>",
        "light grey": "<p id=t style='color:#bbb'>Paid</p>",
        "red on a green as light": "<p id=t style='color:#d00000;background:#007300'>Paid</p>",
        "blinking": "<style>@keyframes k{50%{opacity:0}}</style><p id=t style='animation:k 1s infinite'>Paid</p>",
        "seen only half through a movement": "<style>@keyframes k{0%,100%{opacity:0}50%{opacity:1}}</style><p id=t style='animation:k 3s infinite'>Paid</p>",
        "on the last of five slides": "<style>@keyframes k{" + "".join(f"{20 * i}%,{20 * i + 19}%{{transform:translateX({-300 * i}px)}}" for i in range(5)) + "}"
            ".r{width:300px;overflow:hidden}.r div{display:flex;width:1500px;animation:k 9s infinite}p{width:300px}</style><div class=r><div><p>One<p>Two<p>Three<p>Four<p id=t>Paid</p></div></div>",
        "in a box that is drawn only in sight": "<div style='height:5000px'></div><div style='content-visibility:auto'><p id=t>Paid</p></div>",
        "with soft edges": "<p id=t style='filter:blur(1px)'>Paid</p>",
        "huge": "<p id=t style='font:900 200px Arial;margin:0'>Paid</p>",
        "with every change taking time": "<style>*{transition:all 1s}</style><p id=t>P<b>aid</b></p>",
        "beside a clock": "<p id=t>Paid</p><p id=c></p><script>let n=0;setInterval(()=>{c.textContent=++n},20)</script>",
        "under a bar that sticks": "<div style='position:sticky;top:0;height:80px;background:navy'></div><div style='height:900px'></div><p id=t>Paid</p><div style='height:2000px'></div>",
    }
    UNSEEN = {
        "left of the page": "<p id=t style='position:absolute;left:-9999px'>Paid</p>",
        "above the page": "<p id=t style='position:fixed;top:-99px'>Paid</p>",
        "below a window that cannot follow": "<p id=t style='position:fixed;top:9999px'>Paid</p>",
        "indented away": "<p id=t style='text-indent:-9999px;overflow:hidden'>Paid</p>",
        "clipped by a path": "<p id=t style='clip-path:inset(100%)'>Paid</p>",
        "clipped by a path around it": "<div style='clip-path:circle(0)'><p id=t>Paid</p></div>",
        "clipped the old way": "<p id=t style='position:absolute;clip:rect(0,0,0,0)'>Paid</p>",
        "in a box without height": "<div style='height:0;overflow:hidden'><p id=t>Paid</p></div>",
        "cut off below": "<div style='height:90px;overflow:hidden'><div style='height:900px'></div><p id=t>Paid</p></div>",
        "cut off below a page that cannot scroll": "<style>html{overflow:hidden}</style><div style='height:5000px'></div><p id=t>Paid</p>",
        "under a sheet": "<p id=t>Paid</p><div style='position:fixed;inset:0;background:white'></div>",
        "under a sheet that lets clicks through": "<p id=t>Paid</p><div style='position:fixed;inset:0;background:white;pointer-events:none'></div>",
        "under many sheets that each dim": "<p id=t>Paid</p>" + "<div style='position:fixed;inset:0;background:rgb(0 0 0 / 60%)'></div>" * 3,
        "under a sheet with a gradient": "<p id=t>Paid</p><div style='position:fixed;inset:0;background:linear-gradient(white, grey)'></div>",
        "in a layer below the page": "<div style='position:relative;z-index:0;background:white'><p id=t style='position:relative;z-index:-1'>Paid</p>"
            "<div style='position:absolute;inset:0;background:white'></div></div>",
        "see-through": "<p id=t style='opacity:0'>Paid</p>",
        "in a see-through box": "<div style='opacity:0'><p id=t>Paid</p></div>",
        "in two boxes nearly see-through": "<div style='opacity:.2'><p id=t style='opacity:.2'>Paid</p></div>",
        "in clear ink": "<p id=t style='color:transparent'>Paid</p>",
        "too small to have a size": "<p id=t style='font-size:0'>Paid</p>",
        "shrunk to nothing": "<p id=t style='transform:scale(0)'>Paid</p>",
        "turned off": "<p id=t style='visibility:hidden'>Paid</p>",
        "left out": "<p id=t style='display:none'>Paid</p>",
        "in a closed box": "<details><summary>More</summary><p id=t>Paid</p></details>",
        "in the colour of the page": "<p id=t style='color:white'>Paid</p>",
        "nearly in the colour of the page": "<p id=t style='color:#f8f8f8'>Paid</p>",
        "in the colour of its box": "<p id=t style='color:#234;background:#234'>Paid</p>",
        "filtered away": "<p id=t style='filter:opacity(0)'>Paid</p>",
        "filtered to white": "<p id=t style='color:#444;filter:brightness(100)'>Paid</p>",
        "blurred": "<p id=t style='filter:blur(40px)'>Paid</p>",
        "behind a clear mask": "<p id=t style='mask-image:linear-gradient(transparent,transparent)'>Paid</p>",
        "blended with the page": "<body style='background:white'><p id=t style='color:white;mix-blend-mode:multiply'>Paid</p>",
        "to be filled with a picture that is missing": "<p id=t style='color:transparent;background-clip:text;-webkit-background-clip:text'>Paid</p>",
        "filled with white": "<p id=t style='color:transparent;background:linear-gradient(white,white);background-clip:text;-webkit-background-clip:text'>Paid</p>",
        "with a white shadow alone": "<p id=t style='color:transparent;text-shadow:0 0 2px white'>Paid</p>",
        "under a border": "<p id=t style='margin:0'>Paid</p><div style='position:absolute;top:0;left:0;border:200px solid white'></div>",
        "under an outline": "<p id=t style='margin:0'>Paid</p><div style='position:absolute;top:300px;left:300px;width:9px;height:9px;outline:400px solid white'></div>",
        "under a shadow": "<p id=t style='margin:0'>Paid</p><div style='position:absolute;top:0;left:-200px;width:100px;height:100px;box-shadow:200px 0 white'></div>",
        "under what a style draws": "<style>#t{position:relative}#t::before{content:'';position:absolute;inset:0;background:white}</style><p id=t>Paid</p>",
        "under a picture that lets clicks through": "<p id=t style='margin:0'>Paid</p><img style='position:absolute;top:0;left:0;width:300px;height:300px;pointer-events:none' "
            "src=\"data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg'><rect width='999' height='999' fill='white'/></svg>\">",
        "under other text": "<div style='position:relative;font:20px Arial'><p id=t style='margin:0'>Paid</p><p style='position:absolute;inset:0;margin:0;background:white'>Lost</p></div>",
        "shrunk to a dot": "<p id=t style='transform:scale(.01)'>Paid</p>",
        "shrunk to a line": "<p id=t style='transform:scaleY(.05)'>Paid</p>",
        "in tiny letters": "<p id=t style='font-size:1px'>Paid</p>",
        "turned on its edge": "<p id=t style='transform:rotateY(90deg)'>Paid</p>",
        "blurred": "<p id=t style='filter:blur(3px)'>Paid</p>",
        "blurred to a cloud": "<p id=t style='color:transparent;text-shadow:0 0 12px black'>Paid</p>",
        "cut to a sliver": "<p id=t style='height:4px;line-height:20px;overflow:hidden'>Paid</p>",
        "selected in the colour of the page": "<style>#t{color:white}::selection{color:white;background:white}</style><p id=t>Paid</p><script>getSelection().selectAllChildren(t)</script>",
        "written by a style in the colour of the page": "<style>#t::after{content:'Paid';color:white}</style><p id=t></p>",
        "behind a dialog that fills the page": "<p id=t>Paid</p><dialog id=d style='inset:0;width:100%;height:100%;max-width:none;max-height:none;background:white'>Sure?</dialog><script>d.showModal()</script>",
    }

    def test_only_what_a_person_can_see_is_visible(self):
        rest = {**self.SEEN, **self.UNSEEN}
        steps = [{"browser": "open", "path": ["/", "$0"]}, {"browser": "see", "css": "#t", "take": ["text", "visible"]}]
        site = {f"p{i}": HEAD + body for i, body in enumerate(rest.values())}
        answers = self.run_steps(site, steps, [[name] for name in site])
        wrong = {name: answer for name, answer in zip(rest, answers) if answer != (["Paid", True] if name in self.SEEN else ["", False])}
        self.assertEqual(sorted(wrong), [])
        for style, answer in (("", ["Paid", True]), ("opacity:0", ["", False]), ("position:absolute;left:-9999px", ["", False]),
                              ("transform:scale(.5)", ["Paid", True]), ("transform:scale(2.5);transform-origin:0 0;border:9px solid;padding:7px", ["Paid", True]),
                              ("transform:scale(.05)", ["", False])):
            with self.subTest("a frame", style=style):
                self.assertEqual(self.run_steps({"index": HEAD + f"<iframe src=/in title=In style='{style}'></iframe>", "in": HEAD + "<p id=t>Paid</p>"},
                                                [{"browser": "open", "path": "/index"}, {**steps[1], "frame": {"css": "iframe"}}]), [answer])

    def test_a_pane_that_blurs_what_is_behind_it(self):
        pane = "<div style='position:fixed;inset:0;backdrop-filter:blur(%dpx)'></div>"
        paid = HEAD + "<p id=t>Paid</p>"
        see = {"browser": "see", "css": "#t", "take": ["text", "visible"]}
        for name, site, more in (("the page", {"index": paid + pane % 30}, {}), ("a frame", {"index": HEAD + "<iframe src=/in></iframe>" + pane % 30, "in": paid}, {"frame": {"css": "iframe"}})):
            with self.subTest(name):
                steps = [{"browser": "open", "path": "/index"}, {**see, **more}]
                if self.browser == "firefox":
                    self.assertRegex(self.noted(site, steps), "can be seen was not proved: Firefox/.* leaves out of its pictures what a style with backdrop-filter does")
                else:
                    self.assertEqual(self.run_steps(site, steps), [["", False]])
        clear = {"index": HEAD + "<div style='position:sticky;top:0;height:80px;backdrop-filter:blur(9px)'><b id=t>Paid</b></div><div style='height:3000px'></div>"}
        self.assertEqual(self.noted(clear, [{"browser": "open", "path": "/index"}, see]), "")

    def test_what_a_person_sees_of_a_whole_page(self):
        page = HEAD + """<style>.only{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}</style>
<a class=only href=#main>Skip</a><main id=main><button id=icon><svg width=20 height=20><rect width=20 height=20 /></svg><span class=only>Close</span></button>
<p id=t>Total <span class=only>in pounds</span><b>6</b></p><p id=empty role=status></p>
<ul><li>One<li style='opacity:0'>Two<li>Three</ul>
<label for=pick>Pick</label><select id=pick><option>Red<option selected>Blue</select></main>
<script>addEventListener("scroll", () => fetch("/pay", {method: "POST", body: '{"amount": 1}'}))</script>
<div style='height:3000px'></div><p id=far>Far</p>"""
        see = {"browser": "see"}
        self.assertEqual(self.run_steps({"index": page}, [
            {"browser": "open", "path": "/index"}, {**see, "take": ["text"]},
            {**see, "css": "#t", "take": ["text", "spoken"]}, {**see, "css": "#icon", "take": ["text", "spoken", "visible"]},
            {**see, "css": "#empty", "take": ["text"]}, {**see, "css": "li", "take": ["texts"]}, {**see, "css": "#pick", "take": ["text"]},
            {**see, "css": "#far", "take": ["text"]}, {"http": "GET /paid", "take": [""]}]),
            [["Total 6 One Three Pick Far", "Total 6", "Total in pounds 6", "", "Close", True, "", ["One", "", "Three"], "Blue", "Far", []]])

    def test_the_last_reading_must_still_hold_at_the_end(self):
        late = HEAD + "<p role=status>Saved</p><script>setTimeout(() => document.querySelector('p').textContent = 'Lost', 1500)</script>"
        steps = [{"browser": "open", "path": "/index"}, {"browser": "see", "role": "status"}]
        self.refuse("the page changed after the last observation: text was 'Saved', now 'Lost'", {"index": late}, steps, quiet=2)
        # What is due soon belongs to the step, and a later result is waited for by name.
        self.assertEqual(self.run_steps({"index": late.replace("1500", "200")}, steps), [["Lost"]])
        self.assertEqual(self.run_steps({"index": late}, [steps[0], {**steps[1], "until": {"text": "Lost"}}]), [["Lost"]])
        self.refuse("not reached within 1 seconds: text was 'Saved'", {"index": late.replace("1500", "9000")},
                    [steps[0], {**steps[1], "until": {"text": "Lost"}, "within": 1}])

    def noted(self, *args, **plan):
        """What the result says beside the answers."""
        with tempfile.NamedTemporaryFile("r") as notes, patch.dict(os.environ, {outside.NOTES: notes.name}):
            self.run_steps(*args, **plan)
            return notes.read()

    def test_what_is_read_only_in_part_is_named(self):
        for body, answer, words in (
            ("<p id=t style='width:60px;height:40px;line-height:20px;overflow:hidden'>Paid fully but later refused</p>", "Paid fully but later refused", 'only some lines of p#t "Paid fully but later refused" can be seen, and all were read'),
            ("<style>#t::before{counter-increment:n;content:counter(n) ' of '}</style><p id=t>3</p>", "of 3", 'the number that a style writes in p#t "3" was not read'),
            ("<style>#t{height:1px}#t::after{content:'Failed';position:absolute;top:3000px}</style><p id=t>Paid</p>", "Paid", 'what a style writes far away from p#t "Paid" was not looked for'),
        ):
            with self.subTest(answer), tempfile.NamedTemporaryFile("r") as notes, patch.dict(os.environ, {outside.NOTES: notes.name}):
                self.assertEqual(self.run_steps({"index": HEAD + body}, [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "#t"}]), [[answer]])
                self.assertIn(json.dumps(words)[1:-1], notes.read())

    def test_nothing_that_moves_makes_a_covered_text_visible(self):
        draw = "let n = 0; const draw = () => { const c = canvas.getContext('2d'); c.fillStyle = 'hsl(' + n++ * 77 + ' 100% 40%)'; c.fillRect(0, 0, 300, 150); requestAnimationFrame(draw); };"
        cover = HEAD + "<canvas id=c style='position:absolute;top:0;left:0'></canvas><p id=t>Paid</p><script>%s</script>"
        steps = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "#t", "take": ["text", "visible"]}]
        # The page's own scripts wait while it is looked at.
        self.assertEqual(self.run_steps({"index": cover % f"const canvas = c; {draw} draw()"}, steps), [["", False]])
        # A worker does not, so its place may never hold still.
        beside = f"new Worker(URL.createObjectURL(new Blob([`let canvas; {draw} onmessage = e => {{ canvas = e.data; draw(); }}`]))).postMessage(o, [o])"
        try:
            self.assertEqual(self.run_steps({"index": cover % f"const o = c.transferControlToOffscreen(); {beside}"}, steps), [["", False]])
        except ValueError as exc:
            self.assertRegex(str(exc), "its place never holds still|the page did not answer in time")

    def test_what_a_page_logs_as_an_error_is_told(self):
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p"}]
        page = HEAD + "<p>Paid</p><script>%s</script>"
        said = "the page logged an error, which fails nothing by itself: "
        for script, words in {"console.error('Lost', 5)": "Lost 5", "console.assert(false, 'uneven')": "uneven", "console.error(new Error('gone'))": "gone",
                              "setTimeout(() => console.error('late'), 1500)": "late",
                              "new Worker(URL.createObjectURL(new Blob([\"console.error('beside')\"])))": "beside"}.items():
            with self.subTest(script):
                notes = self.noted({"index": page % script}, start)
                self.assertIn(said, notes)
                self.assertIn(words, notes)
        self.assertEqual(self.noted({"index": page % "console.warn('odd'); console.log('so')"}, start), "")
        # A step that names the error expects it.
        named = [{**start[0], "throws": "Lost"}, start[1]]
        self.assertEqual(self.noted({"index": page % "console.error('Lost', 5)"}, named), "")
        self.refuse("no script error said 'Lost'", {"index": page % "console.error('Found')"}, named)
        self.assertEqual(self.noted({"index": page % "for (let i = 0; i < 50; i++) console.error(i)"}, start).count(said), 3)

    def test_what_a_page_does_later_is_found(self):
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p"}]
        pay = "fetch('/pay', {method: 'POST', body: JSON.stringify({amount: 5})})"
        sent, changed = "sent POST /pay by itself", "text was 'Paid', now"
        for body, words in {
            f"setTimeout(() => {pay}, 1500)": sent,
            f"setTimeout(() => {pay}, 3000000)": sent,
            f"setTimeout({json.dumps(pay)}, 1500)": sent,
            "setTimeout(() => navigator.sendBeacon('/pay', JSON.stringify({amount: 5})), 1500)": sent,
            "setTimeout(() => { const r = new XMLHttpRequest(); r.open('POST', '/pay'); r.send(JSON.stringify({amount: 5})); }, 1500)": sent,
            # In steps shorter than the half second for which a step waits.
            f"let n = 0; setInterval(() => ++n === 40 && {pay}, 100)": sent,
            f"let n = 0; const wait = () => ++n === 40 ? {pay} : setTimeout(wait, 100); wait()": sent,
            # Each step after the answer to a request, and what follows its content.
            f"let n = 0; const ask = async () => {{ await (await fetch('/index')).text(); ++n === 20 ? {pay} : setTimeout(ask, 5000); }}; ask()": sent,
            f"const end = Date.now() + 1500; const look = () => Date.now() > end ? {pay} : setTimeout(look, 700); look()": sent,
            f"const end = performance.now() + 1500; const look = () => performance.now() > end ? {pay} : requestAnimationFrame(look); look()": sent,
            "setTimeout(() => { p.textContent = 'Failed'; }, 1500)": changed,
            "setTimeout(() => p.remove(), 1500)": changed,
            "setTimeout(() => { location = '/other'; }, 1500)": changed,
            "setTimeout(() => { throw new Error('planted'); }, 1500)": "a script failed: Error: planted",
            "setTimeout(() => fetch('/none'), 1500)": "GET /none was answered with 404",
            "setTimeout(() => fetch('https://out.example/').catch(() => 0), 1500)": "https://out.example/, which is neither",
            "setTimeout(() => confirm('Sure?'), 1500)": "an undeclared dialog opened",
        }.items():
            with self.subTest(body):
                self.refuse(words, {"index": HEAD + f"<p>Paid</p><script>const p = document.querySelector('p'); {body}</script>",
                                    "other": HEAD + "<p>Other</p>"}, start)
        with self.subTest("in a frame"):
            self.refuse(sent, {"index": HEAD + "<p>Paid</p><iframe src=/inner></iframe>",
                               "inner": HEAD + f"<script>setTimeout(() => {pay}, 1500)</script>"}, start)
        with self.subTest("on the page after this one"):
            self.refuse(sent, {"index": HEAD + "<p>Paid</p><script>setTimeout(() => { location = '/next'; }, 1500)</script>",
                               "next": HEAD + f"<p>Paid</p><script>setTimeout(() => {pay}, 1500)</script>"}, start)

    # In a page with p for the text and late() for what must not go unseen.
    LATER = HEAD + "<style>@keyframes move { to { color: #010101 } } @keyframes say { to { content: ' Failed' } } %s</style><p>Paid</p>" \
        "<script>const p = document.querySelector('p'), late = () => { p.textContent = 'Failed'; }; %s</script>"

    def later(self, script, style=""):
        return {"index": self.LATER % (style, script), "other": HEAD + "<p>Failed</p>"}

    def test_every_way_a_page_acts_later_is_moved(self):
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p"}]
        for script in (
            "scheduler.postTask(late, {delay: 600000})",
            "AbortSignal.timeout(600000).onabort = late",
            "AbortSignal.timeout(600000).addEventListener('abort', () => scheduler.postTask(late, {delay: 600000}))",
            "document.head.append(Object.assign(document.createElement('meta'), {httpEquiv: 'refresh', content: '600; url=/other'}))",
            "{ let n = 0; const f = () => ++n === 200 ? late() : requestAnimationFrame(f); f(); }",
            "{ let n = 0; const f = () => ++n === 200 ? late() : requestIdleCallback(f); f(); }",
            "{ const f = at => at > 600000 ? late() : requestAnimationFrame(f); requestAnimationFrame(f); }",
            "p.style.animation = 'move 100s infinite'; let n = 0; p.onanimationiteration = () => ++n === 9 && late()",
            "setTimeout(() => { p.style.animation = 'move 600s'; p.onanimationend = late; }, 600000)",
            "Atomics.waitAsync(new Int32Array(new WebAssembly.Memory({initial: 1, maximum: 1, shared: true}).buffer), 0, 0, 600000).value.then(late)",
        ):
            with self.subTest(script):
                self.refuse("now 'Failed'", self.later(script), start)
        for script in (
            "p.animate([], {delay: 600000, duration: 1}).onfinish = late",
            "p.animate([], 600000).finished.then(() => p.animate([], 600000).finished).then(late)",
            "p.style.animation = 'move 1ms 600s'; p.onanimationend = late",
            "p.style.transition = 'color 1ms 600s'; p.offsetWidth; p.style.color = '#010101'; p.ontransitionend = late",
        ):
            with self.subTest(script):
                self.assertEqual(self.run_steps(self.later(script), start), [["Failed"]])
        with self.subTest("a meta element of the page"):
            self.refuse("now 'Failed'", {"index": "<!doctype html><meta http-equiv=Refresh content='600;URL=/other'><p>Paid</p>", "other": HEAD + "<p>Failed</p>"}, start)
        with self.subTest("a style"):
            styled = self.later("setTimeout(() => { document.body.className = 'on'; }, 600000)", ".on p::after { content: ''; animation: say 1ms 600s forwards }")
            self.refuse("now 'Paid Failed'", styled, start)
            self.assertEqual(self.run_steps({"index": styled["index"].replace("<p>", "<body class=on><p>")}, start), [["Paid Failed"]])
        with self.subTest("a drawing"):
            self.refuse("visible was True, now 'False'", self.later("document.body.insertAdjacentHTML('beforeend', '<svg width=100 height=100><set href=\"#cover\" "
                        "attributeName=\"visibility\" to=\"visible\" begin=\"600s\"/><rect id=\"cover\" visibility=\"hidden\" width=100 height=100 /></svg>')",
                        "p { position: absolute; top: 0; left: 0; margin: 0 } svg { position: absolute; top: 0; left: 0; z-index: 1 }"),
                        [start[0], {**start[1], "take": ["visible"]}])

    def test_pages_frames_and_workers_go_on_together(self):
        """Each answers the other after a minute, so the page hears an answer 60 times in the late period and the hour before it."""
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "#t"}]
        outer = HEAD + "<p id=t>Paid</p><iframe id=f src=/in %s></iframe><script>var n = 0, count = () => { if (++n === %d) t.textContent = 'Failed'; %s }</script>"
        inner = HEAD + "<script>var answer = () => setTimeout(() => { %s }, 60000); %s</script>"
        talk = "setTimeout(() => f.contentWindow.postMessage(0, '*'), 60000)", ("parent.postMessage(0, '*')", "onmessage = answer; answer()")
        worker = "<p id=t>Paid</p><script>let n = 0; const w = new Worker('/w.js'); w.onmessage = () => { if (++n === %d) t.textContent = 'Failed'; setTimeout(() => w.postMessage(0), 60000); }; w.postMessage(0)</script>"
        ways = {
            "a call": lambda n: {"index": outer % ("", n, "setTimeout(() => f.contentWindow.eval('answer()'), 60000)"), "in": inner % ("parent.count()", "answer()")},
            "a message": lambda n: {"index": (outer % ("", n, talk[0])).replace("var n", "onmessage = () => count(); var n"), "in": inner % talk[1]},
            "a message of another site": lambda n: {"index": (outer % ("sandbox=allow-scripts", n, talk[0])).replace("var n", "onmessage = () => count(); var n"), "in": inner % talk[1]},
            "a worker": lambda n: {"index": HEAD + worker % n, "w.js": "onmessage = () => setTimeout(() => postMessage(0), 60000)"},
        }
        for way, site in ways.items():
            with self.subTest(way):
                if way == "a worker" and self.browser == "firefox":
                    self.assertIn("cannot move the timers of a worker", self.noted(site(58), start))
                    continue
                self.refuse("now 'Failed'", site(58), start)
                self.assertEqual(self.run_steps(site(63), start), [["Paid"]])
        with patch.object(pages, "TURNS", 50):
            self.assertIn("late work is not proved: pages, frames and workers take more than 50 turns in the late period", self.noted(ways["a call"](63), start))

    def test_what_a_page_does_later_and_cannot_be_moved_is_named(self):
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p"}]
        for script, words in {
            "{ const f = () => requestAnimationFrame(f); f(); }": "a page keeps drawing frames",
            "{ const {port1, port2} = new MessageChannel(); port1.onmessage = () => port2.postMessage(0); port2.postMessage(0); }": "a page keeps sending messages to itself",
            "new EventSource('/short')": "a page waits to open a stream again",
            "document.cookie = 'key=1; max-age=900'; setTimeout(() => fetch('/other'), 1800000)": "the cookie key expires in that time, and a page still used it",
        }.items():
            with self.subTest(script):
                self.assertIn(f"late work is not proved: {words}", self.noted(self.later(script), start))
        with self.subTest("a header"):
            header = self.later(""), [{**start[0], "path": "/refresh"}, start[1]]
            if self.browser == "firefox":
                self.assertRegex(self.noted(*header), "late work is not proved: Firefox/.* cannot move the Refresh header")
            else:
                self.refuse("the page changed after the last observation", *header)

    def test_chromes_own_clock_finds_what_the_script_does_not_know(self):
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p"}]
        for known, script in {"AbortSignal.timeout": "AbortSignal.timeout(600000).onabort = late", "Atomics.waitAsync":
                              "Atomics.waitAsync(new Int32Array(new WebAssembly.Memory({initial: 1, maximum: 1, shared: true}).buffer), 0, 0, 600000).value.then(late)"}.items():
            with self.subTest(known), patch.object(chrome, "WATCH", chrome.WATCH.replace(f"{known} = ", "globalThis.unused = ")):
                self.assertIn("globalThis.unused", chrome.WATCH)
                # The window that is made ahead still has the whole script.
                self.run_steps({"index": HEAD + "<p>Paid</p>"}, start)
                self.refuse("now 'Failed'", self.later(script), start)
        self.run_steps({"index": HEAD + "<p>Paid</p>"}, start)

    def test_what_a_page_may_do_later_is_declared(self):
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p"}]
        beat = HEAD + "<p>Paid</p><script>setInterval(() => fetch('/pay', {method: 'POST', body: JSON.stringify({amount: 5})}), 600000); setInterval(() => fetch('/index'), 60000)</script>"
        self.assertEqual(self.run_steps({"index": beat}, start, browser={"later": ["POST /pay"]}), [["Paid"]])
        self.refuse("sent POST /pay by itself", {"index": beat}, start, browser={"later": ["POST /other"]})
        self.assertEqual(self.run_steps({"index": beat}, start, late=0), [["Paid"]])
        toast = HEAD + "<p>Saved</p><script>setTimeout(() => document.querySelector('p').remove(), 4000)</script>"
        self.assertEqual(self.run_steps({"index": toast}, [start[0], {**start[1], "passing": True}]), [["Saved"]])

    def test_a_page_with_too_many_timers_is_named_in_the_result(self):
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p"}]
        page = HEAD + "<p>Paid</p><script>setInterval(() => 0, 1000)</script>"
        self.assertEqual(self.noted({"index": page}, start), "")
        with patch.object(pages, "TIMERS", 3000):
            self.assertIn("late work is not proved: a page sets more than 3,000 timers", self.noted({"index": page}, start))

    @unittest.skipUnless(os.environ.get("PROOF_HARNESS_CLOCK_LIBRARY"), "the gate says where the clock library is")
    def test_a_page_shows_what_its_application_does_later(self):
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p"}]
        ask = HEAD + "<p>Paid</p><script>setInterval(async () => { document.querySelector('p').textContent = await (await fetch('/state')).text(); }, %d)</script>"
        for every in 5000, 1500000:
            with self.subTest(every):
                self.refuse("text was 'Paid', now 'Failed'", {"index": ask % every}, start)
        self.assertEqual(self.run_steps({"index": ask % 5000}, start, late=600), [["Paid"]])

    def test_a_page_with_a_web_socket_is_named_in_the_result(self):
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p", "until": {"text": "Open"}}]
        page = HEAD + "<p>Paid</p><script>const s = new WebSocket('ws://' + location.host + '/socket'); s.onopen = () => { document.querySelector('p').textContent = 'Open'; }%s</script>"
        self.assertIn("a page holds a WebSocket, so it was closed", self.noted({"index": page % ""}, start))
        self.refuse("text was 'Open', now 'Late'", {"index": page % "; setTimeout(() => { document.querySelector('p').textContent = 'Late'; }, 60000)"}, start)

    def test_a_worker_is_moved_or_named_in_the_result(self):
        page = HEAD + "<p>Paid</p><script>new Worker('/w.js')</script>"
        site = {"index": page, "w.js": "setTimeout(() => fetch('/pay', {method: 'POST', body: JSON.stringify({amount: 5})}), 1500)"}
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p"}]
        try:
            self.assertIn("cannot move the timers of a worker", self.noted(site, start))
        except ValueError as exc:
            self.assertEqual(self.browser, "chrome")
            self.assertIn("sent POST /pay by itself", str(exc))

    def test_a_person_opens_a_second_page(self):
        page = HEAD + """<p></p><input aria-label=Name><script>document.querySelector("p").textContent = innerWidth + document.cookie;
document.cookie = "seen=1"</script>"""
        first, late = {"browser": "open", "path": "/index"}, {"browser": "open", "path": "/index", "tab": "late"}
        self.assertEqual(self.run_steps({"index": page}, [
            first, {"browser": "fill", "label": "Name", "value": "a"}, late, {"browser": "see", "css": "p", "tab": "late"},
            {"browser": "fill", "label": "Name", "value": "b", "tab": "late"}, {"browser": "see", "label": "Name", "take": ["value", "focused"]},
            {"browser": "see", "label": "Name", "take": ["value"], "tab": "late"},
        ], browser={"size": [700, 500]}, rows=([], [])), [["700seen=1", "a", True, "b"]] * 2)
        self.refuse("no page is called 'late'", {"index": page}, [first, {"browser": "reload", "tab": "late"}])

    def test_keys_choices_dates_and_files(self):
        page = HEAD + """<form action=/form method=post><label>Name <input name=n required></label>
<label>Note <textarea></textarea></label><label>Bank <select><option value=a>First<option value=b>Second<option disabled>Third</select></label>
<label>Day <input type=date></label><label>Files <input type=file multiple></label></form><output></output>
<script>const out = document.querySelector("output"), log = text => out.textContent += text + ";";
document.addEventListener("keydown", e => { if (e.ctrlKey && e.key === "k") log("ctrl-k"); });
document.querySelector("select").onchange = e => log(e.target.value);
document.querySelector("[type=date]").onchange = e => log(e.target.value);
document.querySelector("[type=file]").onchange = async e => { for (const f of e.target.files) log(f.name + "=" + await f.text()); };</script>"""
        start = {"browser": "open", "path": "/index"}
        self.assertEqual(self.run_steps({"index": page, "a.txt": "one"}, [
            start, {"browser": "fill", "label": "Name", "value": "old"}, {"browser": "fill", "label": "Name", "value": ["né", " $w"]},
            {"browser": "fill", "label": "Note", "value": "a\nb"}, {"browser": "press", "key": "Control+k"},
            {"browser": "select", "label": "Bank", "value": "Second"}, {"browser": "fill", "label": "Day", "value": "2026-02-28"},
            {"browser": "upload", "label": "Files", "files": ["a.txt"]},
            {"browser": "see", "label": "Name", "take": ["value"]}, {"browser": "see", "label": "Note", "take": ["value"]},
            {"browser": "see", "css": "output"}, {"browser": "fill", "label": "Note", "value": ""},
            {"browser": "see", "label": "Note", "take": ["value"]},
        ]), [["né $w", "a\nb", "ctrl-k;b;2026-02-28;a.txt=one;", ""]])
        for words, step in {'the option "Third" is disabled': {"browser": "select", "label": "Bank", "value": "Third"},
                            'refuses "2026-02-31"': {"browser": "fill", "label": "Day", "value": "2026-02-31"},
                            "the private folder holds no none": {"browser": "upload", "label": "Files", "files": ["none"]}}.items():
            with self.subTest(words):
                self.refuse(words, {"index": page}, [start, step])

    def test_forms_history_and_reload(self):
        page = HEAD + "<form action=/form method=post><label>N <input name=n></label></form><a href='#part'>Part</a><a href=/done>Next</a>"
        done = "<!doctype html><title>Done</title><h1>Done</h1>"
        where = {"take": ["address"]}
        self.assertEqual(self.run_steps({"index": page, "done": done}, [
            {"browser": "open", "path": "/index?q=$0", **where}, {"browser": "click", "text": "Part", **where},
            {"browser": "click", "text": "Next", **where}, {"browser": "back", **where}, {"browser": "back", **where},
            {"browser": "forward", **where}, {"browser": "reload", **where},
            {"browser": "press", "label": "N", "key": "Enter", "answers": {"POST /form": 303, "GET /done": 200}, "take": ["title"]},
        ], [["a b"]]), [["/index?q=a%20b", "/index?q=a%20b#part", "/done", "/index?q=a%20b#part", "/index?q=a%20b",
                        "/index?q=a%20b#part", "/index?q=a%20b#part", "Done"]])

    def test_dialogs_downloads_and_new_pages(self):
        page = HEAD + """<button onclick="out.textContent = confirm('Sure?')">Ask</button><button onclick="out.textContent = prompt('Who?')">Name</button>
<output id=out></output><a href=/report>Report</a><a href=/other target=_blank>Other</a>"""
        other = HEAD + "<h1>Other</h1><button onclick=window.close()>Close</button>"
        start, out = {"browser": "open", "path": "/index"}, {"browser": "see", "css": "#out"}
        ask, name, report, new = ({"browser": "click", "text": text} for text in ("Ask", "Name", "Report", "Other"))
        self.assertEqual(self.run_steps({"index": page, "other": other}, [
            start, {**ask, "dialog": "accept", "take": ["dialog"]}, out, {**ask, "dialog": "dismiss"}, out,
            {**name, "dialog": {"answer": "$0"}}, out, {**report, "download": "got/r.csv", "take": ["download"]},
            {"file": "got/r.csv"}, {**new, "opens": "second"}, {"browser": "see", "role": "heading", "tab": "second"},
            {"browser": "click", "text": "Close", "tab": "second"}, {"browser": "see", "css": "a", "take": ["count"]},
        ], [["Zoe"]]), [["Sure?", "true", "false", "Zoe", "r.csv", "a,b\n1,2\n", "Other", 2]])
        for words, step in {"an undeclared dialog": ask, "an undeclared file was downloaded": report,
                            "an undeclared page opened": new, "no dialog opened": {**out, "browser": "hover", "css": "h1", "dialog": "accept"},
                            "no page opened": {"browser": "press", "key": "a", "opens": "x"}}.items():
            with self.subTest(words):
                self.refuse(words, {"index": page + "<h1>Shop</h1>", "other": other}, [start, step])

    def test_frames_and_shadow_trees(self):
        page = HEAD + """<iframe title=Card src=/card style="margin:900px 0 0 40px;border:7px solid;padding:5px"></iframe><x-pay></x-pay>
<script>customElements.define("x-pay", class extends HTMLElement { connectedCallback() {
    this.attachShadow({mode: "open"}).innerHTML = "<label>Code <input></label><button>Send</button><output></output>";
    this.shadowRoot.querySelector("button").onclick = () => {
        this.shadowRoot.querySelector("output").textContent = this.shadowRoot.querySelector("input").value; };
} });</script>"""
        card = HEAD + "<label>Number <input></label><button onclick=\"document.title = document.querySelector('input').value\">Check</button><h2 id=t></h2>"
        frame = {"frame": {"css": "iframe"}}
        self.assertEqual(self.run_steps({"index": page, "card": card}, [
            {"browser": "open", "path": "/index"}, {"browser": "fill", "label": "Number", "value": "42", **frame},
            {"browser": "click", "role": "button", "name": "Check", **frame}, {"browser": "see", "css": "title", **frame},
            {"browser": "fill", "label": "Code", "value": "x9"}, {"browser": "click", "role": "button", "name": "Send"},
            {"browser": "see", "css": "output"},
        ]), [["42", "x9"]])
        with self.subTest("a frame of another size"):
            page = HEAD + "<iframe src=/card style='transform:scale(.5) translate(300px, 90px);border:9px solid;padding:9px'></iframe>"
            card = HEAD + "<style>button{position:absolute;left:150px;width:40px}</style><button onclick='t.textContent += 1' style='top:20px'>One</button><button onclick='t.textContent += 2' style='top:60px'>Two</button><h2 id=t></h2>"
            self.assertEqual(self.run_steps({"index": page, "card": card}, [
                {"browser": "open", "path": "/index"}, {"browser": "click", "text": "Two", **frame}, {"browser": "see", "css": "h2", **frame}]), [["2"]])

    def test_cookies_as_the_browser_keeps_them(self):
        steps = [{"browser": "open", "path": ["/cookie?set=", "$0"], "take": ["cookie:s", "cookie:s/sameSite", "cookie:s/httpOnly",
                                                                              "cookie:s/secure", "cookie:s/domain", "?cookie:t"]},
                 {"browser": "open", "path": "/sent"}, {"browser": "see", "css": "body"}]
        rows = [["s=1; HttpOnly; SameSite=Lax"], ["s=2; Domain=shop.localhost; SameSite=Strict"], ["s=3; Secure; SameSite=None"], ["s=4"]]
        self.assertEqual(self.run_steps({"index": HEAD}, steps, rows, browser={"host": "www.shop.localhost"}), [
            ["1", "Lax", True, False, "www.shop.localhost", None, "sent: s=1"],
            ["2", "Strict", False, False, ".shop.localhost", None, "sent: s=2"],
            ["3", "None", False, True, "www.shop.localhost", None, "sent: s=3"],
            ["4", "unset", False, False, "www.shop.localhost", None, "sent: s=4"]])

    def test_another_site_cannot_send_a_strict_cookie(self):
        """A forged form on another site. The planted defect is a session cookie with SameSite=None."""
        steps = [{"browser": "open", "path": ["/cookie?set=", "$0"], "id": "app"},
                 {"service": "evil", "replies": [{"on": "GET /", "headers": {"Content-Type": "text/html"},
                                                  "text": ["<form method=post action='", "@app/site", "/sent'><button>Win</button></form>"]}]},
                 {"browser": "open", "site": "evil", "host": "evil.localhost", "path": "/", "take": ["address"]},
                 {"browser": "click", "text": "Win", "take": ["address"]}, {"browser": "see", "css": "body"},
                 {"service": "evil", "on": "GET /", "take": ["count"]}]
        rows = [["s=1; SameSite=Strict"], ["s=1; SameSite=Lax"], ["s=1; SameSite=None; Secure"]]
        self.assertEqual(self.run_steps({"index": HEAD}, steps, rows, browser={"host": "shop.localhost"},
                                        services={"evil": {"env": "EVIL"}}),
                         [["evil:/", "/sent", "sent: none", 1], ["evil:/", "/sent", "sent: none", 1], ["evil:/", "/sent", "sent: s=1", 1]])

    def test_a_service_stands_in_for_another_site(self):
        page = HEAD + """<link rel=stylesheet href="https://fonts.example/x.css"><p>Text</p><button
onclick="fetch('https://fonts.example/log', {method: 'POST', body: 'n=é', headers: {'Content-Type': 'text/plain'}}).then(r => r.text()).then(t => title = t)">Log</button>"""
        logged = {"on": "POST /log", "status": 201, "headers": {"Access-Control-Allow-Origin": "*"}, "text": "kept"}
        style = {"on": "GET /x.css", "headers": {"Content-Type": "text/css"}, "text": "p { visibility: hidden }"}
        steps = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p", "take": ["visible"]},
                 {"browser": "click", "text": "Log", "answers": {"POST https://fonts.example/log": 201}},
                 {"browser": "see", "text": "Log", "take": ["@title"]},
                 {"service": "fonts", "take": ["count", "/1/text"]}]
        given = {"services": {"fonts": {"env": "FONTS", "replies": [style, logged]}}, "browser": {"sites": {"https://fonts.example": "fonts"}}}
        self.assertEqual(self.run_steps({"index": page}, steps, **given), [[False, "kept", 2, "n=é"]])
        self.refuse("https://other.example/y.css, which is neither", {"index": page + "<link rel=stylesheet href=https://other.example/y.css>"},
                    steps, **given)

    def test_the_page_shows_the_clock_of_the_case(self):
        page = HEAD + """<p id=now></p><p id=left></p><script>
const show = () => { now.textContent = new Date().toISOString() + " " + new Date().getTimezoneOffset() + " " + (Date.now() - performance.timeOrigin > 0);
    left.textContent = Intl.DateTimeFormat("en-GB", {timeStyle: "short"}).format(); };
show(); setInterval(show, 60000); setTimeout(() => document.title = "Expired", 900000);</script>"""
        read = [{"browser": "see", "passing": True, **what} for what in ({"css": "#now"}, {"css": "#left"}, {"take": ["title"]})]
        if sys.platform != "darwin":
            # Moving on needs the application's own timers, which move on macOS only.
            seen, = self.run_steps({"index": page}, [{"browser": "open", "path": "/index"}, *read], clock="2030-01-02T03:04:05")
            return self.assertEqual([part[:24] for part in seen], ["2030-01-02T03:04:05.000Z", "03:04", "Shop"])
        first, second = self.run_steps({"index": page}, [
            {"browser": "open", "path": "/index"}, *read, {"clock": {"plus": 899}}, *read, {"clock": {"plus": 1}}, *read,
        ], [["2030-01-02T03:04:05"], ["2031-06-02T23:59:59"]], clock="$0")
        self.assertEqual([part[:24] for part in first], [
            "2030-01-02T03:04:05.000Z", "03:04", "Shop", "2030-01-02T03:18:05.000Z", "03:18", "Shop", "2030-01-02T03:19:05.000Z", "03:19", "Expired"])
        self.assertEqual(second[0][:24], "2031-06-02T23:59:59.000Z")
        # A page that is opened later starts at the time to which the clock was moved.
        seen, = self.run_steps({"index": page}, [{"browser": "open", "path": "/index"}, {"clock": {"plus": 60}},
                                                 {"browser": "open", "path": "/index", "tab": "next"}, {**read[0], "tab": "next"}], clock="2030-01-02T03:04:05")
        self.assertEqual(seen[0][:24], "2030-01-02T03:05:05.000Z")

    def test_a_sequence_keeps_one_window(self):
        plan = {"steps": [{"browser": "open", "path": "/index"}],
                "actions": {"pay": [{"browser": "fill", "label": "Amount", "value": "$0"}, self.BUY[2],
                                    {"browser": "see", "role": "status"}],
                            "count": [{"http": "GET /paid", "take": [""]}]}}
        self.assertEqual(self.run_steps({"index": PAY}, rows=[[[["pay", 3], ["pay", 4], ["count"]]], [[["count"]]]], **plan),
                         [[["Paid 3"], ["Paid 4"], [[3, 4]]], [[[]]]])

    def test_the_window_has_the_focus(self):
        page = HEAD + "<input autofocus><button>Go</button><p></p><script>setInterval(() => document.querySelector('p').textContent = document.hasFocus(), 20)</script>"
        steps = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p", "until": {"text": "true"}, "within": 1}, *[{"browser": "press", "key": "Tab"}] * 5]
        self.assertEqual(self.run_steps({"index": page}, steps, ([], [], [])), [["true"]] * 3)

    def test_cases_share_nothing(self):
        page = HEAD + "<p></p><script>document.querySelector('p').textContent = localStorage.n = Number(localStorage.n ?? 0) + 1; document.cookie = 'n=1'</script>"
        self.assertEqual(self.run_steps({"index": page}, [
            {"browser": "open", "path": "/index", "take": ["cookie:n"]}, {"browser": "see", "css": "p"}], [[], [], []], reuse=True), [["1", "1"]] * 3)

    def test_streams_and_workers(self):
        page = HEAD + """<p></p><script>const out = document.querySelector("p");
const worker = new Worker("/worker.js"); worker.onmessage = e => out.textContent = e.data; worker.postMessage(2);</script>"""
        steps = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p", "until": {"text": "4"}}]
        worker = "onmessage = async e => postMessage(e.data * 2)"
        self.assertEqual(self.run_steps({"index": page, "worker.js": worker}, steps), [["4"]])
        self.refuse("planted", {"index": page, "worker.js": worker + "; throw new Error('planted')"}, steps)
        self.refuse("https://api.example/", {"index": page, "worker.js": worker + "; fetch('https://api.example/').catch(() => 0)"}, steps)
        clocked = "onmessage = () => postMessage(new Date().getUTCFullYear())"
        steps[1]["until"] = {"text": "2031"}
        given = {"index": page, "worker.js": clocked}, steps
        try:
            self.assertEqual(self.run_steps(*given, clock="2031-01-01"), [["2031"]])
        except ValueError as exc:
            # Firefox and older versions of Chrome cannot do it, and must say so.
            self.assertIn("cannot show the clock to a worker", str(exc))
            self.assertTrue(self.browser == "firefox" or sys.platform != "darwin", exc)

    def test_a_worker_that_several_pages_share_is_watched_or_refused(self):
        start, quiet = [{"browser": "open", "path": "/index"}], "onconnect = () => 0; onfetch = () => 0"
        for script, name in {"new SharedWorker('/w.js')": "shared", "navigator.serviceWorker.register('/w.js')": "service"}.items():
            page = HEAD + f"<script>{script}</script>"
            with self.subTest(script):
                if self.browser == "firefox":
                    self.refuse(f"the page started a {name} worker, which cannot be watched", {"index": page, "w.js": quiet}, start)
                    continue
                self.run_steps({"index": page, "w.js": quiet}, start)
                for fault, words in {"fetch('https://out.example/a').catch(() => 0)": "https://out.example/a, which is neither",
                                     "throw new Error('planted')": "planted"}.items():
                    self.refuse(words, {"index": page, "w.js": f"{quiet}; {fault}"}, start)

    def test_an_open_stream_does_not_keep_a_page_busy(self):
        page = HEAD + "<p></p><script>new EventSource('/events').onmessage = e => document.querySelector('p').textContent = e.data</script>"
        self.assertEqual(self.run_steps({"index": page}, [{"browser": "open", "path": "/index"}, {
            "browser": "see", "css": "p", "until": {"text": "sent"}}]), [["sent"]])

    def test_a_sandboxed_frame_is_read_like_any_other(self):
        page = HEAD + "<iframe sandbox='allow-scripts' src=/card></iframe>"
        card = HEAD + "<button onclick='this.textContent = `Done`'>Go</button>"
        self.assertEqual(self.run_steps({"index": page, "card": card}, [
            {"browser": "open", "path": "/index"}, {"browser": "click", "text": "Go", "frame": {"css": "iframe"}},
            {"browser": "see", "css": "button", "frame": {"css": "iframe"}}]), [["Done"]])

    def test_a_call_between_browsers_reaches_nobody(self):
        """Such a call asks a server for its address in a way that no proxy sees."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
            server.bind(("127.0.0.1", 0))
            server.settimeout(0.5)
            page = HEAD + """<script>if (globalThis.RTCPeerConnection) {
const call = new RTCPeerConnection({iceServers: [{urls: "stun:127.0.0.1:%d"}]});
call.createDataChannel("x"); call.createOffer().then(offer => call.setLocalDescription(offer)); }</script>""" % server.getsockname()[1]
            self.run_steps({"index": page}, [{"browser": "open", "path": "/index"}], quiet=0.5)
            with self.assertRaises(TimeoutError):
                server.recv(100)

    def test_a_page_that_never_rests_is_an_error(self):
        page = HEAD + "<p>Text</p><script>const again = () => fetch('/index').then(again); again()</script>"
        self.refuse("the page did not settle", {"index": page}, [{"browser": "open", "path": "/index", "within": 0.5}])

    def test_a_long_animation_is_moved_to_its_end(self):
        start = [{"browser": "open", "path": "/index"}, {"browser": "see", "css": "p"}]
        for script in ("p.animate([{opacity: 0}, {opacity: 1}], 60000).onfinish = late", "p.style.animation = 'move 60s'; p.onanimationend = late",
                       "p.animate([], {duration: 20000, delay: 40000}).finished.then(() => { p.animate([], 60000).onfinish = late; })",
                       "p.animate([], {duration: 60000, iterations: 3}).onfinish = late", "const a = p.animate([], 60000); a.reverse(); a.onfinish = late"):
            with self.subTest(script):
                began = time.monotonic()
                self.assertEqual(self.run_steps(self.later(script), start), [["Failed"]])
                self.assertLess(time.monotonic() - began, 5)

    def test_a_step_ends_in_time_and_names_what_kept_it(self):
        start = [{"browser": "open", "path": "/index", "within": 1}]
        for page, words in {"<script>setTimeout(() => { const end = Date.now() + 3000; while (Date.now() < end); }, 200)</script>": "a script keeps it busy",
                            "<p>Paid</p><script>setTimeout(() => fetch('/slow?s=3'))</script>": "did not settle: GET /slow",
                            "<style>@font-face { font-family: slow; src: url('/slow?s=3') } p { font-family: slow }</style><p>Paid</p>": "did not settle: GET /slow",
                            "<img src='/slow?s=3'>": "did not settle: GET /slow"}.items():
            with self.subTest(page):
                began = time.monotonic()
                self.refuse(words, {"index": HEAD + page}, start, late=0)
                self.assertLess(time.monotonic() - began, 4.5)

    def test_navigation_is_never_read_too_early(self):
        """Every way to leave a page, with an answer that comes late."""
        page = HEAD + """<a href="/slow?s=0.15">Link</a><form action="/slow"><input type=hidden name=s value=0.15><button>Form</button></form>
<button onclick="location = '/slow?s=0.15'">Script</button><button onclick="setTimeout(() => location.href = '/slow?s=0.15', 50)">Later</button>
<button onclick="fetch('/slow?s=0.15').then(r => r.text()).then(() => location.reload())">Reload</button>"""
        for name in ("Link", "Form", "Script", "Later"):
            rows = [[]] * 4
            steps = [{"browser": "open", "path": "/index"}, {"browser": "click", "text": name, "take": ["address"]}, {"browser": "see", "css": "body"}]
            self.assertEqual(self.run_steps({"index": page}, steps, rows, reuse=True), [["/slow?s=0.15", "slow"]] * 4)
        self.run_steps({"index": page}, [steps[0], {"browser": "click", "text": "Reload", "answers": {
            "GET /slow?s=0.15": 200, "GET /index": 200}}])


class FirefoxSteps(Steps):
    browser = "firefox"
    test_chromes_own_clock_finds_what_the_script_does_not_know = None  # Firefox has no such clock.


class Looks(Browsing):
    """Approved pictures, each with a planted change."""
    PAGE = HEAD + """<style>body { margin: 0; font: 16px sans-serif; } p { width: 90px; } #mark { position: fixed; left: 200px; top: 60px;
width: 1px; height: 1px; background: #fff; } @keyframes turn { to { rotate: 1turn; } } i { display: block; width: 20px; height: 20px;
background: teal; animation: turn 1s infinite linear; }</style><h1>Pay</h1><p>Total 12.50</p><time>10:01</time><i></i><input autofocus>
<div id=mark></div>"""

    def setUp(self):
        super().setUp()
        self.enterContext(contextlib.chdir(self.root))

    def look(self, page, approve=False, rows=([],), **step):
        said = io.StringIO()
        with patch.dict(os.environ, {"PROOF_HARNESS_APPROVE": "1"} if approve else {}), contextlib.redirect_stderr(said):
            step = {"browser": "look", "as": "pay", "take": ["same", "pixels"], **step}
            answers = self.run_steps({"index": page}, [{"browser": "open", "path": "/index"}, step], rows, browser={"size": [400, 300]})
        self.assertNotIn("PROOF_HARNESS_APPROVE", os.environ)
        self.said = said.getvalue()
        return answers[0] if len(rows) == 1 else answers

    def approve(self, page, **step):
        with self.assertRaisesRegex(ValueError, "approved 1 new pictures"):
            self.look(page, True, **step)

    def test_one_changed_pixel_shows(self):
        with self.assertRaisesRegex(ValueError, r"no approved picture pay-.*-400x300\.png"):
            self.look(self.PAGE)
        self.assertFalse((self.root / "pictures").exists())
        self.approve(self.PAGE)
        file, = (self.root / "pictures").iterdir()
        kept = file.read_bytes()
        self.assertEqual(self.look(self.PAGE), [True, 0])
        self.assertEqual(self.said, "")
        changed = self.PAGE.replace("background: #fff", "background: #fffffe")
        self.assertEqual(self.look(changed), [False, 1])
        self.assertIn("differs in 1 pixels in 1 areas, the first at 200,60 to 200,60", self.said)
        self.assertEqual(self.look(changed, allow=1), [True, 1])
        self.assertEqual(file.read_bytes(), kept)
        # The picture of the difference shows both and marks the place in red.
        shown, = (self.root / ".proof-harness/pictures").glob("*-difference.png")
        drawn = Picture(shown.read_bytes())
        self.assertEqual((drawn.width, drawn.height), (3 * 400 + 2 * 8, 300))
        self.assertEqual(drawn.rows()[60][3 * (2 * 408 + 200):][:3], b"\xe0\x00\x5a")
        # A picture that is approved already needs no second look, and one that changed is never a pass at once.
        self.assertEqual(self.look(self.PAGE, True), [True, 0])
        self.approve(changed)
        self.assertEqual(self.look(changed), [True, 0])

    def test_a_part_or_everything_but_a_part(self):
        later = self.PAGE.replace("10:01", "10:59")
        self.approve(self.PAGE, without=[{"css": "time"}])
        self.assertEqual(self.look(later, without=[{"css": "time"}]), [True, 0])
        self.assertFalse(self.look(later)[0])
        self.approve(self.PAGE, css="p", **{"as": "part"})
        self.assertEqual(self.look(later, css="p", **{"as": "part"}), [True, 0])
        wider = self.PAGE.replace("90px", "91px")
        self.assertEqual(self.look(wider, css="p", take=["same"], **{"as": "part"}), [False])
        self.assertIn("is 91 by", self.said)
        with self.assertRaisesRegex(ValueError, "nothing to leave out is css 'nav'"):
            self.look(self.PAGE, without=[{"css": "nav"}])

    # A page that scrolls inside itself: a wide and tall table, a panel in front, a talk that starts at its end, a choice
    # of slides, a text field, and things that nobody can scroll to.
    BOXES = HEAD + """<style>body { margin: 0; font: 16px/20px monospace; overflow: hidden; } main { height: 300px; overflow: auto; }
.wide { width: 300px; overflow-x: auto; } .wide div { width: 700px; height: 700px; position: relative; } b { position: absolute; }
aside { position: fixed; top: 0; right: 0; width: 90px; height: 100%; overflow-y: auto; background: #eef; } aside p { height: 500px; }
.talk { height: 60px; width: 200px; overflow: auto; display: flex; flex-direction: column-reverse; } .talk p { flex: none; }
.slides { width: 200px; overflow: auto; display: flex; scroll-snap-type: x mandatory; } .slides p { flex: none; width: 150px; scroll-snap-align: center; }
textarea { height: 40px; } .shut { height: 20px; overflow: hidden; }</style><main><div class=wide><div><b style="left: 620px; top: 650px">far</b></div></div>
<div class=talk><p>newest</p><p>.</p><p>.</p><p>.</p><p>.</p><p>oldest</p></div><div class=slides><p>one</p><p>two</p><p>three</p></div>
<textarea>1\n2\n3\n4\n5\nend</textarea><div class=shut>open<br>shut</div></main><aside><p>top<p>below</aside>
<script>let moves = 0; addEventListener("scroll", () => document.title = `moved ${++moves}`, true)</script>"""

    def test_what_a_person_can_scroll_to_is_drawn(self):
        self.approve(self.BOXES)
        self.assertEqual(self.look(self.BOXES), [True, 0])
        for word in "far", "newest", "oldest", "one", "three", "end", "below":
            with self.subTest(word):
                self.assertFalse(self.look(self.BOXES.replace(f"{word}<", f"{word[:-1]}#<"))[0])
        self.assertEqual(self.look(self.BOXES.replace("shut</div>", "SHUT</div>")), [True, 0])
        # The rest of a list that a step leaves out is left out too, and one element shows all of itself.
        self.approve(self.BOXES, css=".talk", **{"as": "talk"})
        self.assertFalse(self.look(self.BOXES.replace("oldest", "eldest"), css=".talk", **{"as": "talk"})[0])
        less = {"without": [{"css": ".talk"}], "as": "rest"}
        self.approve(self.BOXES, **less)
        self.assertEqual(self.look(self.BOXES.replace("oldest", "eldest"), **less), [True, 0])

    def test_nobody_notices_that_a_page_was_scrolled(self):
        read = {"browser": "see", "css": "output", "take": ["text"]}
        page = self.BOXES.replace("</main>", "</main><output style='position: fixed; left: 0; top: 0'></output>").replace(
            "document.title = `moved ${++moves}`", "document.querySelector('output').textContent = `moved ${++moves}`")
        seen = "[...document.querySelectorAll('*')].map(e => e.scrollLeft + e.scrollTop).join()"
        page += f"<button onclick=\"this.textContent = {seen}\">Where</button>".replace("<button", "<button style='position: fixed; left: 0; top: 40px'")
        steps = [{"browser": "open", "path": "/index"}, {"browser": "click", "role": "button"}, {"browser": "see", "role": "button", "take": ["text"]}]
        before = self.run_steps({"index": page}, steps, browser={"size": [400, 300]})
        with self.assertRaisesRegex(ValueError, "approved"), patch.dict(os.environ, {"PROOF_HARNESS_APPROVE": "1"}):
            self.run_steps({"index": page}, [steps[0], {"browser": "look", "as": "still"}], browser={"size": [400, 300]})
        after = self.run_steps({"index": page}, [steps[0], {"browser": "look", "as": "still"}, *steps[1:], read], browser={"size": [400, 300]})
        self.assertEqual(after, [[*before[0][:0], True, *before[0], ""]])

    def test_an_element_out_of_sight_and_a_frame_that_scrolls(self):
        page = HEAD + """<style>body { margin: 0; } main { height: 100px; overflow: auto; } p { margin: 0 0 300px; width: 80px; }</style>
<main><p>first</p><p class=last>last</p></main><iframe title=more srcdoc="<!doctype html><p style='height: %dpx'>x"></iframe>"""
        for css in "main", ".last":
            self.approve(page % 20, css=css, **{"as": css[-4:]})
            self.assertEqual(self.look(page % 20, css=css, **{"as": css[-4:]}), [True, 0])
            self.assertFalse(self.look(page.replace(">last", ">lost") % 20, css=css, **{"as": css[-4:]})[0])
        # What a frame holds further down is not drawn, and the result says so.
        for height, step, said in (20, {}, False), (900, {}, True), (900, {"css": "main"}, False), (900, {"without": [{"css": "iframe"}]}, False):
            with self.subTest(height=height, **step), tempfile.NamedTemporaryFile("r") as notes, patch.dict(os.environ, {outside.NOTES: notes.name}):
                with self.assertRaisesRegex(ValueError, "no approved picture"):
                    self.look(page % height, **step)
                self.assertEqual("has a frame with more than one can see at once" in notes.read(), said)

    def test_a_very_long_page_is_drawn_to_its_end(self):
        page = HEAD + "<style>body { margin: 0; width: 100px; } p { position: absolute; top: 20000px; }</style><p>end</p>"
        self.approve(page)
        self.assertFalse(self.look(page.replace(">end<", ">and<"))[0])
        long = HEAD + "<div style='height: 20px; overflow: auto'><p style='height: 9000px'>x</div>"
        with self.assertRaisesRegex(ValueError, "takes more than 100 pictures"):
            self.look(long)

    def test_two_cases_cannot_share_a_picture_that_differs(self):
        page = self.PAGE.replace("</time>", "</time><b></b><script>document.querySelector('b').textContent = Math.random()</script>")
        with self.assertRaisesRegex(ValueError, "two cases draw pay-.* differently"):
            self.look(page, True, [[], []])

    def test_a_page_that_never_holds_still_has_no_picture(self):
        page = self.PAGE + "<b></b><script>setInterval(() => document.querySelector('b').textContent = Math.random(), 1)</script>"
        with self.assertRaisesRegex(ValueError, "never holds still"):
            self.look(page, within=1)

    def test_every_pixel_of_a_picture_is_read_and_written(self):
        """The browser draws a picture written here, and its own picture of that must hold the same colours."""
        rows = [bytes((x * y * c + (x ^ y)) % 256 for x in range(120) for c in (1, 3, 7)) for y in range(90)]
        data = b64encode(write(rows, {"Note": "x"})).decode()
        page = HEAD + f"<style>body {{ margin: 0 }} img {{ display: block }}</style><img alt='' src='data:image/png;base64,{data}'>"
        self.approve(page, css="img")
        file, = (self.root / "pictures").iterdir()
        self.assertEqual(Picture(file.read_bytes()).rows(), rows)
        with self.assertRaisesRegex(ValueError, "damaged"):
            Picture(file.read_bytes()[:-20] + b"x" * 20)


class FirefoxLooks(Looks):
    browser = "firefox"


class Audits(Browsing):
    """A page without problems, and each problem planted in it."""
    PAGE = HEAD + """<meta name=viewport content="width=device-width"><style>
body { margin: 0; font: 16px/1.5 sans-serif; color: #222; background: #fff; } main { padding: 16px; } h1 { font-size: 28px; }
nav a { display: inline-block; padding: 8px; } .far { position: absolute; width: 1px; height: 1px; overflow: hidden; }
.bar { display: flex; flex-wrap: wrap; gap: 8px; } button { min-height: 32px; } .scroll { height: 60px; overflow-y: auto; }
.menu { position: absolute; top: 40px; left: 8px; width: 200px; background: #fff; z-index: 2; }
.hero { background: linear-gradient(#003, #336); color: #fff; padding: 8px; }
</style><body><nav><a href="#a">Orders</a> <a href="#b">Customers</a></nav><main><h1 id=a>Pay the invoice</h1>
<p id=b>The total is 12.50 and is <a href="#c">due on Friday</a>, as agreed.</p><p class=hero>Paid invoices are kept</p>
<form class=bar><label>Amount <input name=amount value=12></label><label><input type=checkbox> Remember</label>
<button type=button>Pay</button><button type=button disabled style="color: #aaa">Later</button><span class=far>Only spoken</span></form>
<div class=scroll tabindex=0 aria-label=History role=region><p>One</p><p>Two</p><p>Three</p><p>Four</p></div>
<img alt="A chart" width=40 height=40 src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7">
<div role=tablist><button role=tab>First</button><button role=tab tabindex=-1>Second</button></div></main></body>"""

    def audit(self, page, **step):
        return self.run_steps({"index": page}, [{"browser": "open", "path": "/index"}, {"browser": "audit", **step}])[0]

    def test_a_good_page_has_no_problems(self):
        self.assertEqual(self.audit(self.PAGE, widths=[360, 1280]), [[]])

    def test_each_planted_problem_is_named(self):
        self.maxDiff = None
        for kind, old, new, said in (
                ("clipped", "<h1 id=a>", '<h1 id=a style="width: 260px; overflow: hidden; white-space: nowrap; font-size: 40px">', 'h1#a "Pay the invoice"'),
                ("clipped", "<h1 id=a>", '<h1 id=a style="width: 150px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">', 'h1#a "Pay the invoice"'),
                ("clipped", "<p class=hero>", '<p class=hero style="height: 10px; overflow: hidden">', 'p.hero "Paid invoices are kept"'),
                ("clipped", "<p class=hero>", '<p class=hero style="margin-left: -60px">', 'p.hero "Paid invoices are kept"'),
                ("overlapping", "<h1 id=a>", '<h1 id=a style="margin-bottom: -40px">', 'h1#a "Pay the invoice" and p#b'),
                ("sideways", "<p class=hero>", '<p class=hero style="width: 1400px">', "pixels wide because of p.hero"),
                ("contrast", "<p class=hero>", '<p id=pale style="color: #949494">', 'p#pale "Paid invoices are kept" has 3.03 instead of 4.5, #949494 on #ffffff'),
                ("contrast", "<p class=hero>", '<p id=pale style="opacity: .5">', "p#pale"),
                ("contrast", "#003, #336", "#336, #aaf", "p.hero"),
                ("contrast", "<p>Four", '<p style="color: #aaa">Four', 'p "Four" has 2.32'),
                ("contrast", "name=amount value=12", "name=amount value=12 style='color: #999; background: #fff'", 'input "amount" has 2.84'),
                ("unnamed", "<label>Amount <input name=amount value=12></label>", "Amount <input name=amount placeholder=12>", 'input "amount", which has only a placeholder'),
                ("unnamed", 'alt="A chart"', "", "img"),
                ("unnamed", ">Pay</button>", "><svg width=20 height=20></svg></button>", "button"),
                ("unnamed", "<button type=button>Pay", "<button type=button aria-hidden=true>Pay", 'button "Pay", which aria-hidden hides'),
                ("targets", "nav a { display: inline-block; padding: 8px; }", "nav a { display: block; line-height: 20px; }",
                 'a "Orders" is'),
                ("keyboard", "<button type=button>Pay</button>", "<span onclick='pay()'>Pay</span>", 'span "Pay", which only a mouse can click'),
                ("keyboard", "<button type=button>Pay", "<button type=button tabindex=-1>Pay", 'button "Pay"'),
                ("keyboard", "<input type=checkbox>", "<input type=checkbox hidden>", 'label "Remember", which only a mouse can click'),
                ("focus", "<button type=button>Pay", "<button type=button style='outline: none'>Pay", 'button "Pay"'),
                ("duplicates", "<p class=hero>", "<p class=hero id=a>", '2 elements have the ID "a"'),
                ("language", ' lang="en"', "", "the page names no language"), ("language", 'lang="en"', 'lang="english"', '"english" is no language'),
                ("title", "<title>Shop</title>", "", "the page has no title")):
            with self.subTest(kind=kind, new=new):
                self.assertEqual(self.PAGE.count(old), 1, old)
                problems, one = self.audit(self.PAGE.replace(old, new), take=["problems", kind])
                self.assertEqual({p.partition(":")[0] for p in problems}, {kind}, problems)
                self.assertIn(said, one[0])
                self.assertTrue(one[0].endswith(", at 1280 pixels"), one)

    def test_what_is_easily_misjudged(self):
        body = '<style>body { font: 16px sans-serif; margin: 0; } button { min-height: 30px; }</style>'
        grey = 'contrast: p "x" has 2.84 instead of 4.5, #999999 on #ffffff'
        for name, page, wanted in (
                ("a menu lies over a text", '<p>Below it all</p><div style="position: absolute; top: 14px; left: 0; background: #fff">Menu</div>', []),
                ("a text lies on another", '<p>Below it all</p><div style="position: absolute; top: 14px; left: 0">Menu</div>', ["overlapping"]),
                ("a column is lost", '<body style="overflow-x: hidden"><div style="width: 700px"><b style="margin-left: 500px">Total</b></div>', ["clipped"]),
                ("a line is lost", '<div style="height: 20px; overflow: hidden"><p style="margin: 0">One</p><p style="margin: 0">Two</p></div>', ["clipped"]),
                ("a hidden drawer", '<div style="position: fixed; left: -300px; width: 200px">Drawer</div>', []),
                ("a scrolled list", '<div tabindex=0 style="height: 30px; overflow: auto"><p>One</p><p>Two</p><p>Three</p><p style="color: #999; height: 300px">Four</p></div>', ["contrast"]),
                ("a closed shadow", '<x-a></x-a><script>document.querySelector("x-a").attachShadow({mode: "open"}).innerHTML = "<button></button><p style=color:#999>Hi</p>"</script>',
                 ["contrast", "unnamed"]),
                ("a painted ground", '<style>p { position: relative; color: #777; } p::before { content: ""; position: absolute; inset: 0; background: #888; z-index: -1; }</style><p>Hi</p>',
                 ["contrast"]),
                ("a dark page", '<style>:root { color-scheme: dark; }</style><p>Light on dark</p>', []),
                ("a dark page, planted", '<style>:root { color-scheme: dark; }</style><p style="color: #333">Dark on dark</p>', ["contrast"]),
                ("the body paints the page", '<body style="background: #222; color: #ddd; height: 10px"><p style="margin-top: 200px">Far below</p>', []),
                ("a faded card", '<div style="opacity: .3; background: #fff"><p style="color: #000">Card</p></div>', ["contrast"]),
                ("a faint white card on black", '<body style="background: #000"><div style="opacity: .5; background: #fff"><p style="color: #000">Card</p></div>', []),
                ("a field that checks itself", """<style>button:focus { outline: none; }</style><button onblur="this.textContent = 'Name it'">Save</button>""", ["focus"]),
                ("a trap", """<button onkeydown="if (event.key === 'Tab') event.preventDefault()">One</button><button>Two</button>""", ["keyboard", "keyboard"]),
                ("a dialog", '<button>Behind</button><dialog>Sure? <button>Yes</button></dialog><script>document.querySelector("dialog").showModal()</script>', []),
                ("an endless movement", '<style>@keyframes turn { to { rotate: 1turn } } i { display: block; width: 9px; height: 9px; background: red; animation: turn 1s infinite }</style><i></i><button>Go</button>', []),
                ("a skip link", '<style>a:not(:focus) { position: absolute; left: -999px }</style><a href="#x">Skip</a><p id=x>Text</p>', []),
                ("radio buttons", '<label><input type=radio name=a> One</label> <label><input type=radio name=a> Two</label>', []),
                ("two lists of tabs, one unreachable", '<div role=tablist><button role=tab>A1</button></div><div role=tablist><button role=tab tabindex=-1>B1</button></div>', ["keyboard"])):
            with self.subTest(name):
                problems, = self.audit(HEAD + body + page, widths=[400])
                self.assertEqual([p.partition(":")[0] for p in problems], wanted, problems)
        self.assertEqual(self.audit(HEAD + body + '<p style="color: #999">x</p>', widths=[300, 400]), [[grey + ", at 300 and 400 pixels"]])

    def test_what_cannot_be_measured_is_an_error_unless_taken(self):
        for page, words in (('<iframe title=Map srcdoc="<p>Hi</p>"></iframe>', "the page inside iframe"), ("<canvas></canvas>", "what canvas draws"),
                            ("<svg width=90 height=30><text y=20>Hi</text></svg>", "the text in svg"),
                            ('<p style="filter: blur(1px)">Hi</p>', 'the contrast of p "Hi", which is filtered or blended'),
                            ('<p>Hi</p><div style="position: fixed; inset: 0; background: rgba(0, 0, 0, .5)"></div>', "half transparent")):
            with self.subTest(page):
                self.refuse("cannot measure " + words if words != "half transparent" else words, {"index": HEAD + page},
                            [{"browser": "open", "path": "/index"}, {"browser": "audit"}])
                self.assertIn(words, self.audit(HEAD + page, take=["problems", "unmeasured"])[1][0])
        self.assertEqual(self.audit(HEAD + "<canvas></canvas>", without=[{"css": "canvas"}]), [[]])
        with self.assertRaisesRegex(ValueError, "audit observes problems, unmeasured, clipped"):
            self.audit(HEAD, take=["everything"])

    def test_the_page_stays_as_it_was(self):
        page = HEAD + """<style>p { height: 900px }</style><button onblur="left()">Go</button><p>Long</p><p id=size></p><script>
let times = 0; const left = () => document.title = "Left " + ++times;
onresize = () => size.textContent = innerWidth; scrollTo(0, 500);</script>"""
        steps = [{"browser": "open", "path": "/index"}, {"browser": "audit", "widths": [360]}, {"browser": "see", "take": ["title"]},
                 {"browser": "see", "css": "#size"}, {"browser": "look", "as": "after"}]
        with self.assertRaisesRegex(ValueError, "no approved picture after-.*-1280x720"):
            self.run_steps({"index": page}, steps)
        answers, = self.run_steps({"index": page}, steps[:4])
        self.assertEqual((answers[0], answers[2]), ([], "1280"))
        # Tab leaves the button, but a picture without the focus does not.
        self.assertIn(answers[1], ("Left 1", "Left 2", "Left 3"))


class FirefoxAudits(Audits):
    browser = "firefox"


class Starts(Browsing):
    """The browsers that the rows name, without a real one."""
    browser = "$0"

    @classmethod
    def setUpClass(cls):
        super(Browsing, cls).setUpClass()

    def starts(self, *names):
        """The error of a run in which Chrome opens no window and Firefox cannot start, and the browser it started."""
        both, chrome = Barrier(2), Mock()
        chrome.begin.side_effect = ValueError("no window in Chrome")

        def engine(name):
            both.wait(20)  # Neither starts before the other has begun to.
            if name == "firefox":
                raise ValueError("no Firefox here")
            return chrome

        with patch.object(pages, "engine", engine), self.assertRaises(ValueError) as caught:
            self.run_steps({"index": PAY}, [{"browser": "open", "path": "/index"}], [[name] for name in names])
        chrome.close.assert_called_once_with()
        return str(caught.exception)

    def test_browsers_start_together_and_each_fails_only_its_own_rows(self):
        self.assertIn("no window in Chrome", self.starts("chrome", "firefox", "chrome"))
        self.assertIn("no Firefox here", self.starts("firefox", "chrome"))

    def test_a_browser_without_a_name_is_the_error_of_its_own_row(self):
        with patch.object(pages, "engine", side_effect=ValueError("no Chrome here")):
            with self.assertRaisesRegex(ValueError, "no Chrome here"):
                self.run_steps({"index": PAY}, [{"browser": "open", "path": "/index"}], [["chrome"], []])
            with self.assertRaisesRegex(ValueError, r"missing input \$0"):
                self.run_steps({"index": PAY}, [{"browser": "open", "path": "/index"}], [[], ["chrome"]])


class Proofs(Outside):
    """Whole proofs, whose driver starts and ends its own browser."""
    RULE = "flow charge\nin amount 1..3\nout shown = text(amount)\n"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        installed("chrome")

    def site(self, page, **plan):
        (self.root / "site.py").write_text(SITE)
        return self.flow(self.RULE, "site.py", "{dir}", files={"index.html": page}, steps=[
            *Steps.BUY[:3], {"browser": "see", "role": "status"}], **plan)

    def test_a_proof_drives_its_own_browser(self):
        page = PAY.replace('"Paid " + ', '"" + ')
        self.prove(self.site(page))
        self.prove(self.site(page.replace(".paid;", ".paid % 3;")), "fail")

    def test_a_picture_is_approved_only_when_asked_and_never_at_once(self):
        steps = {"steps": [{"browser": "open", "path": "/index"}, {"browser": "look", "as": ["pay-", "$0"]}], "files": {"index.html": PAY}}
        (self.root / "site.py").write_text(SITE)
        (self.root / "pay.json").write_text(json.dumps(steps))
        (self.root / "pay.rf").write_text("flow pay\nin n 1..2\nout same = true\n")

        def prove(*options):
            done = subprocess.run([ROOT / "ph", "prove", *options, "pay.rf", "--http", "pay.json", sys.executable, "site.py", "{dir}"],
                                  cwd=self.root, capture_output=True, text=True, timeout=120)
            return json.loads(done.stdout.splitlines()[-1]), done.stdout

        reply, said = prove()
        self.assertEqual(reply["status"], "error")
        self.assertIn("there is no approved picture pay-1-chrome", said)
        # This error comes after the last case.
        reply, said = prove("--approve")
        self.assertEqual(reply["status"], "error")
        self.assertIn("approved 2 new pictures", said)
        first = prove()[0]
        self.assertEqual(first["status"], "pass")
        # A picture is part of what a pass means.
        file = next((self.root / "pictures").glob("pay-1-*"))
        other = Picture(file.read_bytes())
        file.write_bytes(other.labelled({"Note": "another"}))
        second = prove()[0]
        self.assertEqual(second["status"], "pass")
        self.assertNotEqual(first["proof_sha256"], second["proof_sha256"])
        rows = [bytearray(row) for row in other.rows()]
        rows[0][0] ^= 1
        file.write_bytes(write(rows, {}))
        self.assertEqual(prove()[0]["status"], "fail")

    @unittest.skipUnless(shutil.which("lsof"), "lsof lists the connections")
    def test_a_browser_connects_to_nothing_but_this_machine(self):
        """Browsers call their makers soon after they start. The system lists every connection they really open."""
        for name in ("chrome", "firefox"):
            with self.subTest(name), closing(pages.engine(name)) as engine:
                seen, end = set(), time.monotonic() + 8
                while time.monotonic() < end:
                    group = subprocess.run(["pgrep", "-f", engine.program.folder], capture_output=True, text=True).stdout.split()
                    listed = subprocess.run(["lsof", "-nP", "-a", "-i", "-Fn", "-p", ",".join(group)], capture_output=True, text=True)
                    seen |= {line for line in listed.stdout.splitlines() if "->" in line}
                self.assertEqual([line for line in seen if "->127.0.0.1:" not in line and "->[::1]:" not in line], [])

    def test_a_killed_driver_leaves_no_browser_and_no_profile(self):
        """The driver cannot clean up after itself, so its browser and profile end without it."""
        (self.root / "steps.json").write_text(json.dumps({"steps": [{"browser": "open", "path": "/index", "take": ["title"]}]}))
        app, temporary = self.root / "site.py", self.root / "temporary"
        app.write_text(SITE)
        temporary.mkdir()
        (self.root / "index.html").write_text(HEAD)
        # On Linux this folder's address is too long for Chrome's socket, so the profile is in /tmp.
        places = [folder for folder in (temporary, Path("/tmp")) if folder == temporary or sys.platform == "linux"]
        before = {path for folder in places for path in folder.glob("browser-*")}
        driver = subprocess.Popen([sys.executable, Path(http_steps.__file__), "", self.root / "steps.json", sys.executable, app, self.root],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={**os.environ, "TMPDIR": str(temporary)}, start_new_session=True)
        with driver:
            driver.stdin.write(b"[[]]\n")
            driver.stdin.flush()
            self.assertEqual(json.loads(driver.stdout.readline()), [["Shop"]])
            profile, = {path for folder in places for path in folder.glob("browser-*")} - before
            running = ["pgrep", "-f", str(profile)]
            self.assertTrue(subprocess.run(running, capture_output=True).stdout)
            driver.kill()
        end = time.monotonic() + 15
        while (profile.exists() or subprocess.run(running, capture_output=True).stdout) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(profile.exists())
        self.assertEqual(subprocess.run(running, capture_output=True).stdout, b"")


if __name__ == "__main__":
    unittest.main()
