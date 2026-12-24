"""Answers that a careful HTTP client reads, and those that it must refuse."""
import gzip
import io
import json
import os
import sys
import unittest
from unittest.mock import patch
import zlib

from . import http_steps
from .test_outside import Outside

# Writes the bytes that a row gives, each after so many seconds, and then waits for the client or ends the connection.
RAW = '''
import json, os, socket, sys, threading, time
from urllib.request import Request, urlopen
def one(line, parts=None):
    file = line.makefile("rb")
    while head := file.readline():
        size = 0
        while name := file.readline().strip().lower():
            if name.startswith(b"content-length:"): size = int(name[15:])
        body = file.read(size)
        if size: parts = json.loads(body)
        if "forward" in parts:
            headers, content = parts["forward"]
            with urlopen(Request(os.environ["OTHER_URL"] + "/in", bytes.fromhex(content), headers)) as reply: reply.read()
            parts = {"say": [[0, "HTTP/1.1 200 OK\\r\\nContent-Length: 0\\r\\n\\r\\n".encode().hex()]]}
        for wait, data in parts["say"]:
            time.sleep(wait); line.sendall(bytes.fromhex(data))
        if parts.get("end"): break
    line.close()
server = socket.create_server(("127.0.0.1", 0)); print(f"http://127.0.0.1:{server.getsockname()[1]}", flush=True)
while True: threading.Thread(target=one, args=(server.accept()[0],), daemon=True).start()
'''
PLAIN = b'{"total":6}'
ZIP = gzip.compress(PLAIN)


def answer(body=PLAIN, *headers, status="200 OK", sized=True):
    lines = [f"HTTP/1.1 {status}", "Content-Type: application/json", *([f"Content-Length: {len(body)}"] if sized else []), *headers]
    return "\r\n".join([*lines, "\r\n"]).encode() + body


def chunked(body):
    return b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)


class Answers(Outside):
    def ask(self, *parts, end=False, method="POST", take=("status", "/total"), more=(), late=None, plan=()):
        app = self.root / "raw.py"
        app.write_text(RAW)
        say = {"say": [[wait, data.hex()] for wait, data in (part if isinstance(part, tuple) else (0, part) for part in parts)], "end": end}
        plan = {"steps": [{"http": f"{method} /pay", "json": say, "take": list(take)}, *more],
                **({} if late is None else {"late": late}), **dict(plan)}
        path = self.root / "steps.json"
        path.write_text(json.dumps(plan))
        given, answered = io.TextIOWrapper(io.BytesIO(b"[[]]\n")), io.StringIO()
        with patch.object(sys, "stdin", given), patch.object(sys, "stdout", answered):
            http_steps.main(os.environ.get("PROOF_HARNESS_CLOCK_LIBRARY", ""), path, [sys.executable, str(app)])
        return json.loads(answered.getvalue())[0]

    def refused(self, words, *parts, **options):
        with self.assertRaises(ValueError) as caught:
            self.ask(*parts, **options)
        self.assertIn(words, str(caught.exception))

    def test_whole_answers_are_read(self):
        early = b"HTTP/1.1 103 Early Hints\r\nLink: </a.css>; rel=preload\r\n\r\n"
        for name, parts in {
            "plain": [answer()],
            "after early hints": [early + answer()],
            "after two that come alone": [early, (0.05, b"HTTP/1.1 100 Continue\r\n\r\n"), (0.05, answer())],
            "in pieces": [answer()[:-4], (0.05, answer()[-4:])],
            "in chunks": [answer(chunked(PLAIN), "Transfer-Encoding: chunked", sized=False)],
            "gzip": [answer(ZIP, "Content-Encoding: gzip")],
            "gzip in chunks": [answer(chunked(ZIP), "Transfer-Encoding: chunked", "Content-Encoding: GZip", sized=False)],
            "gzip in two members": [answer(gzip.compress(PLAIN[:3]) + gzip.compress(PLAIN[3:]), "Content-Encoding: x-gzip")],
            "deflate": [answer(zlib.compress(PLAIN), "Content-Encoding: deflate")],
            "both": [answer(gzip.compress(zlib.compress(PLAIN)), "Content-Encoding: deflate, gzip")],
            "named as it is": [answer(PLAIN, "Content-Encoding: identity")],
        }.items():
            for end in False, True:
                with self.subTest(name, end=end):
                    self.assertEqual(self.ask(*parts, end=end), [200, 6])
        self.assertEqual(self.ask(answer(b"", "Content-Encoding: gzip"), take=["status", "text"]), [200, ""])
        self.assertEqual(self.ask(answer(b"??", "Content-Encoding: br"), take=["raw"]), ["Pz8="])
        self.assertEqual(self.ask(answer(), more=[{"http": "GET /pay", "take": ["/total"]}] * 2), [200, 6, 6, 6])

    def test_a_body_is_what_its_header_says(self):
        for name, body, coding in (
            ("plain", PLAIN, "gzip"), ("cut off", ZIP[:-3], "gzip"), ("more behind it", ZIP + b"oops", "gzip"),
            ("changed", ZIP[:-8] + bytes(8), "gzip"), ("gzip", ZIP, "deflate"), ("once", ZIP, "gzip, gzip"),
        ):
            with self.subTest(name):
                self.refused(f"the body is not {coding.split(',')[0]}, although its Content-Encoding says so", answer(body, f"Content-Encoding: {coding}"))
                self.refused("the body is not", answer(body, f"Content-Encoding: {coding}"), take=["status"])
        self.refused("exceeds 1 MiB", answer(gzip.compress(bytes(2 << 20)), "Content-Encoding: gzip"), take=["status"])
        self.refused("Content-Encoding br, so only raw can be read", answer(PLAIN, "Content-Encoding: br"))

    def test_every_byte_belongs_to_an_answer(self):
        words = "the application wrote more than its answer to POST /pay"
        for name, parts in {
            "a length too short": [answer() + b" "],
            "a second answer": [answer() + answer(b"", status="500 Oops")],
            "after chunks": [answer(chunked(PLAIN), "Transfer-Encoding: chunked", sized=False) + b"0\r\n\r\n"],
            "a moment later": [answer(), (0.05, b"oops")],
            **({"half an hour later": [answer(), (1800, b"oops")]} if os.environ.get("PROOF_HARNESS_CLOCK_LIBRARY") else {}),
        }.items():
            for end in False, True:
                with self.subTest(name, end=end):
                    self.refused(words, *parts, end=end)
        self.refused(words, answer(PLAIN, "Connection: close") + b"oops", end=True)
        self.refused(words, answer(PLAIN, status="204 No Content", sized=False), take=["status"])
        self.refused("more than its answer to HEAD /pay", answer(), method="HEAD", take=["status"])
        # The next request finds it first.
        self.refused(words, answer() + b"oops", more=[{"http": "GET /pay", "take": ["/total"]}])

    def test_a_request_to_a_service_is_what_its_header_says(self):
        def send(headers, content, take="/0/json/total"):
            app = {"http": "POST /pay", "json": {"forward": [headers, content.hex()]}, "take": ["status"]}
            return self.ask(plan={"services": {"other": {"env": "OTHER_URL", "replies": [{"on": "POST /in"}]}},
                                  "steps": [app, {"service": "other", "take": [take]}]}.items())

        self.assertEqual(send({"Content-Encoding": "gzip"}, ZIP), [200, 6])
        self.assertEqual(send({"Content-Encoding": "aws-chunked"}, PLAIN, "/0/raw"), [200, "eyJ0b3RhbCI6Nn0="])
        with self.assertRaisesRegex(ValueError, "service other: POST /in: the body is not gzip"):
            send({"Content-Encoding": "gzip"}, PLAIN)
        with self.assertRaisesRegex(ValueError, "Content-Encoding br, so only raw"):
            send({"Content-Encoding": "br"}, PLAIN)


if __name__ == "__main__":
    unittest.main()
