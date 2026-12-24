from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import struct
import sys
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from .adopt.traffic import Postgres, hidden, shared
from .test_adopt import Product

RATES = '''import json
import os
from urllib.request import Request, urlopen


def rate(currency, api_key="k-123"):
    body = json.dumps({"currency": currency, "api_key": api_key}).encode()
    request = Request(os.environ["RATES_URL"] + "/rates?day=1&token=abc123", body, {"Content-Type": "application/json", "Authorization": "Bearer hush"})
    with urlopen(request) as answer:
        return json.load(answer)["rate"]


def double(n):
    return n * 2
'''
TESTS = '''import unittest
import rates


class Rates(unittest.TestCase):
    def test_rate(self):
        self.assertEqual(rates.rate("EUR"), 7)

    def test_double(self):
        self.assertEqual(rates.double(4), 8)
'''


class Service(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        body = json.dumps({"rate": 7, "email": "someone@somewhere.io"}).encode()
        self.send_response(200)
        for name, value in (("Content-Type", "application/json"), ("Content-Length", len(body)), ("Set-Cookie", "hush")):
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class Heard(Product):
    def setUp(self):
        super().setUp()
        service = ThreadingHTTPServer(("127.0.0.1", 0), Service)
        Thread(target=service.serve_forever, daemon=True).start()
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        self.address = f"http://127.0.0.1:{service.server_port}"
        for name in ("shop.py", "test_shop.py"):
            (self.root / name).unlink()
        self.write("rates.py", RATES)
        self.write("test_rates.py", TESTS)

    def begin(self, address, **more):
        with patch.dict(os.environ, RATES_URL=address):
            return self.adoption.begin([sys.executable, "-m", "unittest", "-q"], **more)

    def test_a_request_and_its_answer_belong_to_the_test_that_made_them_and_hold_no_secret(self):
        reply = self.begin(self.address, through=["RATES_URL"])
        self.assertEqual((reply["round trips"], reply["notes"]), (1, []))
        piece = self.adoption.next("a", "rates.py:rate")
        self.assertEqual(piece["round trips"], [{
            "to": "RATES_URL", "sent": "POST /rates?day=1&token=left-out", "json": {"currency": "EUR", "api_key": {"left out": "api_key"}},
            "answer": {"status": 200, "json": {"rate": 7, "email": {"left out": "email"}}}}])
        kept = b"".join(file.read_bytes() for file in (self.root / ".proof-harness/adopt").iterdir())
        for secret in (b"hush", b"abc123", b"k-123", b"someone@", self.address.encode()):
            self.assertNotIn(secret, kept)
        self.adoption.leave("rates.py:rate", "a", "it needs the service")
        self.assertNotIn("round trips", self.adoption.next("a", "rates.py:double"))
        self.assertEqual(self.begin(self.address)["round trips"], 1)  # The next look listens too.

    def test_an_address_that_cannot_be_heard_is_an_error_or_is_said(self):
        with self.assertRaisesRegex(ValueError, "^RATES_URL must hold an http:// or postgres:// address"):
            self.begin("https://user:hush@127.0.0.1", through=["RATES_URL"])
        with patch.dict(os.environ, OTHER_URL=self.address):
            reply = self.begin(self.address, through=["OTHER_URL"])
        self.assertEqual(reply["notes"], ["no round trip went through OTHER_URL: the tests do not use the address that it holds"])


def message(kind, *parts):
    body = b"".join(p if type(p) is bytes else p.encode() + b"\0" for p in parts)
    return kind + struct.pack(">I", len(body) + 4) + body


def columns(*named, form=0):
    return message(b"T", struct.pack(">h", len(named)), *(p for name, kind in named for p in (name, struct.pack(">IhIhih", 0, 0, kind, 0, 0, form))))


def values(*given):
    return struct.pack(">h", len(given)) + b"".join(struct.pack(">i", -1) if v is None else struct.pack(">i", len(v)) + v for v in given)


READY = message(b"Z", b"I")
SIGN_IN = struct.pack(">II", 17, 196608) + b"user\0me\0\0"


class Statements(unittest.TestCase):
    def setUp(self):
        self.reader = Postgres()
        self.reader.requests(SIGN_IN + message(b"p", "hush"))
        self.assertEqual(list(self.reader.answers(message(b"R", b"\0\0\0\0") + READY)), [])

    def told(self, asked, answered):
        """The bytes may arrive in any parts."""
        for at in range(len(asked)):
            self.reader.requests(asked[at:at + 1])
        return [trip for at in range(len(answered)) for _, trip in self.reader.answers(answered[at:at + 1])]

    def test_a_plain_statement_has_its_rows(self):
        found = self.told(message(b"Q", "select id, name from item"), columns(("id", 23), ("name", 25)) + message(b"D", values(b"1", b"tea"))
                          + message(b"D", values(b"2", None)) + message(b"C", "SELECT 2") + READY)
        self.assertEqual(found, [{"sent": "select id, name from item", "rows": [{"id": 1, "name": "tea"}, {"id": 2, "name": None}], "answer": "SELECT 2"}])

    def test_a_prepared_statement_has_its_values_each_time(self):
        prepare = message(b"P", "s1", "select n from t where a = $1 and b > $2", b"\0\0") + message(b"D", b"S", "s1") + message(b"S")
        self.assertEqual(self.told(prepare, message(b"1") + message(b"t", struct.pack(">hII", 2, 25, 23)) + columns(("n", 23)) + READY), [])
        for n in (5, 6):
            run = message(b"B", "", "s1", struct.pack(">hhh", 2, 0, 1), values(b"x%d" % n, struct.pack(">i", n)), struct.pack(">hh", 1, 1)) + message(b"E", "", b"\0\0\0\0") + message(b"S")
            found = self.told(run, message(b"2") + message(b"D", values(struct.pack(">i", n))) + message(b"C", "SELECT 1") + READY)
            self.assertEqual(found, [{"sent": "select n from t where a = $1 and b > $2", "values": [f"x{n}", n], "rows": [{"n": n}], "answer": "SELECT 1"}])

    def test_a_refused_statement_ends_its_batch_and_nothing_is_mixed_up_after_it(self):
        run = message(b"P", "", "insert into t values ($1)", b"\0\0") + message(b"B", "", "", b"\0\0", values(b"1"), b"\0\0")
        found = self.told(run + run + message(b"S"), message(b"1") + message(b"2") + message(b"E", b"C23505\0Mtwice\0\0") + READY)
        self.assertEqual(found, [{"sent": "insert into t values ($1)", "values": ["1"], "error": "23505 twice"}])
        self.assertEqual(self.told(message(b"Q", "delete from t"), message(b"C", "DELETE 3") + READY), [{"sent": "delete from t", "answer": "DELETE 3"}])

    def test_a_statement_that_names_something_secret_keeps_no_value(self):
        sql = "insert into users (name, password) values ('ann', 'hunter2') returning password"
        found = self.told(message(b"Q", sql), columns(("password", 25)) + message(b"D", values(b"hunter2")) + message(b"C", "INSERT 0 1") + READY)
        self.assertEqual(found, [{"sent": "insert into users (name, password) values ('left out', 'left out') returning password",
                                  "rows": [{"password": {"left out": "password"}}], "answer": "INSERT 0 1"}])
        run = message(b"P", "", "update users set pin = $1", b"\0\0") + message(b"B", "", "", b"\0\0", values(b"1234"), b"\0\0") + message(b"S")
        self.assertEqual(self.told(run, message(b"C", "UPDATE 1") + READY),
                         [{"sent": "update users set pin = $1", "values": {"left out": "values of a statement that names pin"}, "answer": "UPDATE 1"}])


class Kept(unittest.TestCase):
    def test_text_that_gives_a_secret_name_a_value_is_left_out(self):
        self.assertEqual(hidden({"note": "password: hunter2", "card": 4111111111111111, "n": 3, "l": ["a"]}),
                         {"note": {"left out": "text that names password"}, "card": {"left out": "a card number"}, "n": 3, "l": ["a"]})
        self.assertEqual(hidden("your password", plain=True), {"left out": "text that names password"})

    def test_a_round_trip_during_two_tests_belongs_to_neither(self):
        heard = SimpleNamespace(name="DB", unread=1, trips=[(1.5, {"sent": "a"}), (2.5, {"sent": "b"}), (9, {"sent": "c"})])
        tests = {"one": SimpleNamespace(when=[1, 3]), "two": SimpleNamespace(when=[2, 4])}
        self.assertEqual(shared([heard], tests), ({"one": [{"sent": "a"}]}, [
            "2 round trips happened while no test ran or while several did, so they are not shown",
            "1 connections to DB could not be read to their end, so their round trips are not all shown"]))
