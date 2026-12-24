"""Check the client for databases that speak HTTP, against a small server of its own. No database is needed."""
from contextlib import closing
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from . import db_http
from .databases import session
from .db_http import FIELDS, Http, HttpOrder, body, filled, packed, parts, unpacked
from .db_wire import Address, DatabaseError
from .engines import PRODUCTS, client
from .observe import Number, observed


def ask(method="GET", path="/a", content=b"", *fields):
    lines = [f"{method} {path} HTTP/1.1", *fields, f"Content-Length: {len(content)}"]
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + content


def answer(status=200, content=b"", *fields):
    return "\r\n".join([f"HTTP/1.1 {status} X", *fields, f"Content-Length: {len(content)}"]).encode() + b"\r\n\r\n" + content


CHUNKED = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n4;x=1\r\n\r\n\r\n\r\n2\r\nab\r\n0\r\nLate: 1\r\n\r\n"


class Order(unittest.TestCase):
    """Requests and answers are told apart wherever the bytes are cut."""

    def test_requests_are_named_without_the_parts_that_change(self):
        named = type("Order", (HttpOrder,), {"LABEL": "x-target"})
        sent = (ask("PUT", "/shop/7f3a/_doc?rev=1", b"GET / HTTP/1.1\r\n\r\n") + ask("POST", "/", b"{}", "X-Target: T.GetItem")
                + CHUNKED.replace(b"HTTP/1.1 200 OK", b"POST /a HTTP/1.1"))
        for step in 1, 3, len(sent):
            with self.subTest(step=step):
                reader = named()
                self.assertEqual([r.kind for at in range(0, len(sent), step) for r in reader.requests(sent[at:at + step])],
                                 [b"PUT /shop/_doc ", b"POST / T.GetItem", b"POST /a "])

    def test_an_answer_ends_where_its_request_and_status_say(self):
        head = b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n"  # The size of what GET would have got.
        told = (b"HTTP/1.1 103 Early\r\nLink: x\r\n\r\n", answer(200, b"\r\n\r\n"), head, b"HTTP/1.1 204 None\r\n\r\n",
                b"HTTP/1.1 304 Same\r\nContent-Length: 5\r\n\r\n", CHUNKED, answer(409))
        data = b"".join(told)
        for step in 1, 7, len(data):
            with self.subTest(step=step):
                reader = HttpOrder()
                asked = list(reader.requests(b"".join(map(ask, ("GET", "HEAD", "PUT", "GET", "GET", "PUT")))))
                found = [a for at in range(0, len(data), step) for a in reader.answers(data[at:at + step])]
                self.assertEqual([a for a, _, _ in found], list(told))
                self.assertEqual([r for _, r, _ in found], [None, *asked])
                self.assertEqual([lost for _, _, lost in found], [False] * 6 + [True])
        self.assertEqual(body(CHUNKED), b"\r\n\r\nab")

    def test_a_refusal_in_words_counts_only_when_the_request_failed(self):
        reader = type("Order", (HttpOrder,), {"LOST": "Conditional|Busy"})()
        list(reader.requests(ask() * 4))
        told = answer(400, b"ConditionalCheck") + answer(200, b"Busy") + answer(400, b"Wrong") + answer(429)
        self.assertEqual([lost for _, _, lost in reader.answers(told)], [True, False, False, True])

    def test_what_cannot_be_put_in_order_is_refused_by_name(self):
        for sent, told, problem in (
                (b"\x16\x03\x01", b"", "encrypted"),
                (b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n", b"", "HTTP/2"),
                (ask("PUT", "/a", b"x", "Expect: 100-continue"), b"", "100-continue"),
                (ask("PUT", "/a", b"", "Transfer-Encoding: gzip, chunked"), b"", "transfer encoding"),
                (ask(), b"HTTP/1.1 200 OK\r\n\r\nuntil it closes", "without a length"),
                (ask(), b"HTTP/1.1 101 Switching\r\n\r\n", "stops speaking HTTP"),
                (b"", answer(), "nothing asked for")):
            with self.subTest(problem=problem), self.assertRaisesRegex(DatabaseError, problem):
                reader = HttpOrder()
                list(reader.requests(sent)), list(reader.answers(told))


class Templates(unittest.TestCase):
    def test_parts_of_an_answer_are_found_through_lists_and_objects(self):
        value = {"items": [{"error": 1}, {}, {"error": 2}], "a": {"b": None}}
        for path, found in (("/items/*/error", [1, 2]), ("/items/2/error", [2]), ("/items/9/error", []), ("/a/b", [None]),
                            ("/a/b/c", []), ("/none", []), ("", [value]), ("/*/b", [None])):
            self.assertEqual(parts(value, path), found, path)

    def test_a_field_that_ends_up_as_nothing_is_left_out(self):
        values = {"password": "", "name": "run", "values": {"a": Number(1.5)}}
        self.assertEqual(filled({"Authorization": "Bearer {password}", "key": "{password}", "db": "{name}",
                                 "all": "{values}", "other": "{unknown}", "list": ["{name}-1", 7]}, values),
                         {"db": "run", "all": {"a": 1.5}, "other": "{unknown}", "list": ["run-1", 7]})

    def test_a_filled_value_is_never_filled_again(self):
        self.assertEqual(filled("{a}{b}", {"a": "{b}", "b": "2"}), "{b}2")

    def test_numbers_written_as_text_keep_every_digit(self):
        item = {"id": {"N": 2 ** 63}, "sum": {"N": Decimal("0.10")}, "yes": {"BOOL": True}, "text": {"S": "1.0"}, "l": [{"N": 1}]}
        written = packed(item, "N")
        self.assertEqual(written["id"], {"N": "9223372036854775808"})
        self.assertEqual((written["yes"], written["text"], written["l"]), ({"BOOL": True}, {"S": "1.0"}, [{"N": "1"}]))
        self.assertEqual(packed({"N": Number("0.10")}, "N"), {"N": "0.10"})
        self.assertEqual(str(unpacked({"N": "12345678901234567890.123"}, "N")["N"]), "12345678901234567890.123")


class Observations(unittest.TestCase):
    def test_a_number_that_is_none_is_named_and_equals_itself(self):
        for value, name in ((float("nan"), "nan"), (float("-inf"), "-inf"), (Decimal("NaN"), "NaN"), (Decimal("Infinity"), "Infinity")):
            seen = {"$unsupported": f"number: {name}"}
            self.assertEqual((observed(value), observed([{"a": value}, 1.5])), (seen, [{"a": seen}, 1.5]))


class Notes(BaseHTTPRequestHandler):
    """A product that keeps text by name, as a described database would."""
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.seen.append((self.command, self.path, self.headers.get("Authorization")))
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        kept, name = self.server.kept, self.path.rpartition("/")[2]
        if self.path == "/":
            value = {"product": self.server.product}
        elif self.path == "/all":
            value = {"notes": sorted(kept)[:2]}  # Only some at a time.
        elif self.command == "PUT":
            kept[name], value = json.loads(data), {"ok": name != "bad"}
        elif self.command == "DELETE":
            value = {"was": kept.pop(name, None)}
        else:
            value = kept.get(name)
        text = json.dumps(value).encode()
        self.send_response(404 if value is None else 200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text)

    do_PUT = do_DELETE = do_POST = do_GET

    def log_message(self, *_):
        pass


NOTES = {"port": 80, "whole": "may", "is": ["GET /", {"/body/product": "notes"}], "create": [["PUT /{name}", 0]],
         "drop": [{"list": "GET /all", "at": "/notes", "do": "DELETE /{item}"}], "posts": "POST /find", "wrong": {"/ok": "false"},
         "statement": ["PUT /note", {"text": "{statement}"}], "read": ["PUT /note", {"text": "{statement}"}],
         "reads": "SELECT.*", "literal": {"quote": "'", "decimal": "D'{value}'"}}


class Described(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Notes)
        self.server.product, self.server.kept, self.server.seen = "notes", {}, []
        Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        made = type("notes", (Http,), {"product": NOTES, "WHOLE": "may"})
        for changed in patch.object(db_http, "notes", made, create=True), patch.dict("agent.engines.ENGINES", notes="db_http.notes"):
            self.enterContext(changed)
        self.address = Address(f"http://me:s3cret@127.0.0.1:{self.server.server_port}", "notes")

    def open(self, **changes):
        return self.enterContext(closing(session(self.address.but(**changes))))

    def test_only_the_names_of_the_run_are_dropped_however_many_there_are(self):
        admin = self.open()
        self.server.kept.update({"mine": 1, "proof-harness": 2})
        admin.create(admin, "proof_harness_a")
        self.server.kept.update({f"proof_harness_a-{i}": i for i in range(5)})
        self.server.kept.pop("mine")
        self.server.kept.pop("proof-harness")
        self.server.kept["zz"] = 1
        admin.drop(admin, "proof_harness_a")
        self.assertEqual(self.server.kept, {"zz": 1})

    def test_a_server_that_holds_something_is_never_taken_as_a_whole(self):
        self.server.kept["theirs"] = 1
        admin = self.open(whole=True)
        with self.assertRaisesRegex(DatabaseError, "not empty"):
            admin.create(admin, "proof_harness_a")
        self.assertEqual(self.server.kept, {"theirs": 1})

    def test_another_product_is_not_taken_for_this_one(self):
        self.server.product = "other"
        with self.assertRaisesRegex(DatabaseError, "did not answer as notes does"):
            self.open().names()
        with self.assertRaisesRegex(DatabaseError, 'needs a name: add "engine"'):
            self.enterContext(closing(session(Address(f"http://127.0.0.1:{self.server.server_port}")))).names()

    def test_a_failure_is_never_taken_for_an_answer(self):
        store = self.open()
        for command, problem in (["PUT /bad", {}], "HTTP 200"), (["GET /none"], "HTTP 404"):
            with self.subTest(command=command), self.assertRaisesRegex(DatabaseError, problem):
                store.run(*command)
        found = store.read("GET /none")
        with self.assertRaisesRegex(DatabaseError, "HTTP 404"):
            found.check([""])
        found.check(["status"])
        self.assertEqual(found.observe("status"), 404)

    def test_a_read_cannot_write(self):
        store = self.open()
        for command in ["PUT /a", {}], "DELETE /a", "POST /findings", "UPDATE a", ["POST /a", {}]:
            with self.subTest(command=command), self.assertRaisesRegex(DatabaseError, "can write"):
                store.read(command)
        self.assertEqual(self.server.seen, [])

    def test_values_take_the_place_of_marks_outside_quotes_and_comments(self):
        store = self.open()
        self.assertEqual(store.bind("a ? '?' \"?\" -- ?\n /* ? */ ?", ["it's \\", Number("1.50")]),
                         "a 'it\\'s \\\\' '?' \"?\" -- ?\n /* ? */ D'1.50'")
        self.assertEqual(store.bind("? ? ? ?", [None, True, 2 ** 70, "?"]), f"NULL true {2 ** 70} '?'")
        self.assertEqual(store.bind("a ? b : c", []), "a ? b : c")
        for text, values, problem in ("? ?", [1], "more"), ("?", [1, 2], "fewer"), ("?", [[1]], "is text"):
            with self.subTest(text=text, values=values), self.assertRaisesRegex(DatabaseError, problem):
                store.bind(text, values)

    def test_a_password_goes_into_no_error(self):
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaises((DatabaseError, OSError)) as caught:
            self.open().names()
        self.assertNotIn("s3cret", str(caught.exception))


class Files(unittest.TestCase):
    def test_every_product_is_described_in_full(self):
        self.assertGreaterEqual(len(PRODUCTS), 10)
        for path in PRODUCTS:
            with self.subTest(product=path.stem):
                made = client(path.stem)
                self.assertTrue(made.PORT and made.product["is"] and made.product["drop"] and made.WHOLE in ("never", "may", "must"))
                self.assertLessEqual(made.product.keys(), FIELDS)

    def test_a_file_with_an_unknown_field_is_refused(self):
        with TemporaryDirectory() as folder, patch.object(db_http, "__file__", str(Path(folder, "db_http.py"))):
            Path(folder, "products").mkdir()
            for name, product in ("typo", {**NOTES, "refesh": "GET /"}), ("short", {"port": 1, "is": []}):
                Path(folder, "products", name + ".json").write_text(json.dumps(product))
                with self.subTest(name=name), self.assertRaisesRegex(DatabaseError, f"invalid product file {name}.json"):
                    getattr(db_http, name)
