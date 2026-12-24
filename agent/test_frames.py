"""Check how requests of document, key and column stores are read and put in order. No database server is needed."""
from contextlib import closing
from decimal import Decimal
import socket
import struct
from threading import Thread
import time
import unittest

from . import db_plugin, plugged, plugins
from .databases import check, located
from .db_bson import decode, encode, fields
from .db_cassandra import Cassandra, CassandraOrder
from .db_mongo import MongoOrder
from .db_redis import RedisOrder, size, spoken
from .db_store import Found, Text, shown
from .db_wire import Address, DatabaseError
from .observe import Number
from .together import every_order, proxy


def setUpModule():
    """Memcached is a plugin, which reads its own messages."""
    global MemcachedOrder
    plugins.install(None)
    memcached = db_plugin.memcached
    memcached.talk, MemcachedOrder = plugged.converse(memcached.plugin, "database"), memcached.Order


def tearDownModule():
    plugged.finish()


def redis(*commands):
    return b"".join(b"*%d\r\n" % len(c) + b"".join(b"$%d\r\n%s\r\n" % (len(p), p) for p in c) for c in commands)


def mongo(command, number=1, flags=0, kind=2013):
    body = struct.pack("<IB", flags, 0) + encode({**command, "$db": "x"})
    return struct.pack("<iiii", len(body) + 16, number, 0, kind) + body


def cql(code, body=b"", version=4, flags=0, stream=1):
    return struct.pack(">BBhBi", version, flags, stream, code, len(body)) + body


def query(text):
    return cql(7, struct.pack(">i", len(text)) + text + b"\0\1\0")


class Readers(unittest.TestCase):
    def kinds(self, order, data, step=None):
        reader, step = order(), step or len(data)
        return [r.kind for at in range(0, len(data), step) for r in reader.requests(data[at:at + step])]

    def test_requests_are_told_apart_wherever_the_bytes_are_cut(self):
        for order, data, kinds in (
                (RedisOrder, redis([b"PING"], [b"GET", b"run:1"], [b"SET", b"run:22", b"\r\n*1\r\n"]) + b"get run:1\r\n",
                 [None, b"GET run", b"SET run", b"GET run"]),
                (RedisOrder, redis([b"MULTI"], [b"SET", b"a", b"1"], [b"EXEC"], [b"GET", b"a"]), [None, None, b"EXEC ", b"GET a"]),
                (MongoOrder, mongo({"hello": 1}) + mongo({"find": "a"}, 2), [None, b"find a"]),
                (CassandraOrder, cql(5) + query(b"SELECT a FROM b WHERE c = 1") + query(b"SELECT * FROM system.local"),
                 [None, b"\7SELECTaFROMbWHEREc", None]),
                (MemcachedOrder, b"get a1 b\r\nset a1 0 0 7\r\nget b\r\n\r\nmg a v\r\nversion\r\nms a 2\r\nxx\r\n",
                 [b"get a", b"set a", b"mg a", None, b"ms a"])):
            for step in None, 1, 3:
                with self.subTest(order=order.__name__, step=step):
                    self.assertEqual(self.kinds(order, data, step), kinds)

    def test_what_cannot_be_put_in_order_is_refused_by_name(self):
        for order, data, problem in (
                (RedisOrder, b"\x16\x03\x01", "encrypted"), (MongoOrder, b"\x16\x03\x01", "encrypted"),
                (CassandraOrder, b"\x16\x03\x01", "encrypted"),
                (RedisOrder, redis([b"CLIENT", b"REPLY", b"OFF"]), "CLIENT REPLY"),
                (MongoOrder, mongo({"insert": "a"}, flags=2), "write concern"),
                (MongoOrder, mongo({}, kind=2012), "compressed"),
                (CassandraOrder, cql(7, flags=1), "compressed"),
                (MemcachedOrder, b"\x80\0\0\0", "binary protocol"),
                (MemcachedOrder, b"set a 0 0 1 noreply\r\n1\r\n", "no answer"),
                (MemcachedOrder, b"mg a v q\r\n", "no answer"), (MemcachedOrder, b"watch\r\n", "watch")):
            with self.subTest(problem=problem, order=order.__name__), self.assertRaisesRegex(DatabaseError, problem):
                self.kinds(order, data)

    def test_a_client_steps_down_from_a_protocol_that_packs_requests_together(self):
        reader = CassandraOrder()
        self.assertEqual(list(reader.requests(cql(5, version=5, stream=7))), [])
        self.assertEqual((reader.reply[0], reader.reply[2:5]), (0x84, b"\0\7\0"))
        self.assertIn(b"unsupported protocol version (5)", reader.reply)

    def test_only_an_answer_that_asks_for_another_try_counts_as_refused(self):
        def refused(order, request, *answers):
            reader = order()
            list(reader.requests(request))
            return [refused for answer in answers for _, _, refused in reader.answers(answer)]
        lock = redis([b"SET", b"a", b"1", b"NX"])
        self.assertEqual(refused(RedisOrder, lock * 2, b"$-1\r\n+OK\r\n"), [True, False])
        self.assertEqual(refused(RedisOrder, redis([b"GET", b"a"]), b"$-1\r\n"), [False])
        self.assertEqual(refused(MemcachedOrder, b"add a 0 0 1\r\n1\r\n" * 2, b"NOT_STORED\r\nSTORED\r\n"), [True, False])

        def reply(document):
            body = b"\0\0\0\0\0" + encode(document)
            return struct.pack("<iiii", len(body) + 16, 9, 1, 2013) + body
        write = mongo({"update": "a"})
        self.assertEqual(refused(MongoOrder, write, reply({"ok": 0, "code": 112})), [True])
        self.assertEqual(refused(MongoOrder, write, reply({"ok": 1, "writeErrors": [{"code": 112}]})), [True])
        self.assertEqual(refused(MongoOrder, write, reply({"ok": 1, "writeErrors": [{"code": 11000}]})), [False])

    def test_messages_for_a_subscriber_are_no_answers_and_cannot_be_ordered(self):
        reader, message = RedisOrder(), b"*3\r\n$7\r\nmessage\r\n$1\r\nc\r\n$1\r\nx\r\n"
        list(reader.requests(redis([b"SUBSCRIBE", b"c"])))
        self.assertEqual([request for _, request, _ in reader.answers(b"*3\r\n$9\r\nsubscribe\r\n$1\r\nc\r\n:1\r\n" + message)],
                         [None, None])
        reader.idle = False
        with self.assertRaisesRegex(DatabaseError, "subscriber"):
            list(reader.answers(message))


class Values(unittest.TestCase):
    def test_numbers_keep_every_digit_and_text_stays_text(self):
        self.assertEqual([repr(shown(v)) for v in (b"5", b"-1.10", b"007", b"-0", b"1e5", b"9223372036854775808", b"\xff")],
                         ["5", "Decimal('-1.10')", "'007'", "'-0'", "'1e5'", "'9223372036854775808'", "{'$base64': '/w=='}"])
        binary, moment = {"$binary": {"base64": "/w==", "subType": "00"}}, {"$date": {"$numberLong": "-1"}}
        for value, found in (({"$numberDecimal": "-1.10"}, Decimal("-1.10")), ({"$numberLong": "5"}, 5), (binary, binary),
                             (None, None), (2**62, 2**62), ("é", "é")):
            with self.subTest(value=value):
                self.assertEqual(repr(decode(encode({"v": value}))["v"]), repr(found))
        self.assertEqual(encode({"v": decode(encode({"v": moment}))["v"]}), encode({"v": moment}))
        # The application stored a document with this key, not a date.
        inner = fields([("$date", "1970-01-01T00:00:00Z")])
        self.assertEqual(decode(struct.pack("<i", len(inner) + 8) + b"\x03v\0" + inner + b"\0"),
                         {"v": {"$literal": {"$date": "1970-01-01T00:00:00Z"}}})

    def test_a_second_document_never_goes_unseen(self):
        two = Found([{"a": 1}, {"a": 2}], listed=True)
        with self.assertRaisesRegex(DatabaseError, "2 documents"):
            two.check(["/0/a"])
        two.check(["count", "/0/a"])
        self.assertEqual((two.observe("count"), two.observe("/1/a")), (2, 2))
        self.assertEqual(Text(b'{"a":1.10}').observe("/a"), Decimal("1.10"))

    def test_a_server_that_keeps_nothing_apart_must_be_named_as_whole(self):
        for url, whole, problem in (("memcached://127.0.0.1", False, 'add "whole":true'),
                                    ("postgres://u@127.0.0.1", True, 'leave out "whole"'),
                                    ("mongodb://127.0.0.1", True, 'leave out "whole"')):
            with self.subTest(url=url), self.assertRaisesRegex(DatabaseError, problem):
                located({"server": url, "whole": whole})
        located({"server": "redis://127.0.0.1", "whole": True})
        for bad in {"env": "A", "whole": 1}, {"env": "A", "engine": "sqlite", "whole": True}, \
                {"env": "A", "engine": "sqlite", "schema": [{"a": 1}]}, {"env": "A", "schema": [{}]}:
            with self.subTest(bad=bad), self.assertRaises(DatabaseError):
                check(bad)

    def test_a_decimal_from_a_rule_is_written_as_cql_takes_it(self):
        insert = "INSERT INTO a (b, c, d) VALUES (?, ?, ?)"
        self.assertEqual(Cassandra.bind(object.__new__(Cassandra), insert, [Number("100.10"), -2, "(it's)"]),
                         "INSERT INTO a (b, c, d) VALUES (100.1, -2, '(it''s)')")


class Keys:
    """A server that knows GET, SET and SETNX, enough to lose an update. SLOW gives its client time to ask again."""

    def __init__(self):
        self.values, self.listener = {}, socket.create_server(("127.0.0.1", 0))
        self.address = Address(f"redis://127.0.0.1:{self.listener.getsockname()[1]}")
        Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                Thread(target=self.serve, args=(self.listener.accept()[0],), daemon=True).start()
            except OSError:
                return

    def serve(self, client):
        asked = b""
        while data := client.recv(65536):
            asked += data
            while end := size(asked) if asked else None:
                name, key, *value = spoken(asked[:end])
                asked = asked[end:]
                if name == b"SLOW":
                    time.sleep(0.3)
                    client.sendall(b"+OK\r\n")
                elif name == b"SETNX":
                    client.sendall(b":%d\r\n" % (key not in self.values))
                    self.values.setdefault(key, value[0])
                elif name == b"GET":
                    client.sendall(b"$%d\r\n%s\r\n" % (len(self.values[key]), self.values[key]))
                else:
                    self.values[key] = value[0]
                    client.sendall(b"+OK\r\n")
        client.close()

    def observe(self):
        return self

    def waiting(self):
        return 0

    def close(self):
        self.listener.close()


class Client:
    def __init__(self, port):
        self.stream = socket.create_connection(("127.0.0.1", port), 10)
        self.lines = self.stream.makefile("rb")

    def send(self, *commands):
        self.stream.sendall(redis(*commands))

    def line(self):
        line = self.lines.readline()[:-2]
        return self.lines.readline()[:-2] if line[:1] == b"$" else line

    def ask(self, *command):
        self.send(command)
        return self.line()

    def close(self):
        self.lines.close()
        self.stream.close()


class Framed(unittest.TestCase):
    def setUp(self):
        self.server = self.enterContext(closing(Keys()))

    def orders(self, *works, retries=None, clients=None, bound=100):
        """What key n holds in the end, for every order of the round trips of these works."""
        def run(choose):
            self.server.values = {b"n": b"0"}
            with closing(proxy(self.server.address, self.server, retries)) as between:
                links = [Client(between.port) for _ in range(clients or len(works))]
                between.run([lambda work=work, link=links[i % len(links)]: work(link) for i, work in enumerate(works)], choose)
                for link in links:
                    link.close()
            return self.server.values[b"n"]
        return {entry["order"]: entry["result"] for entry in every_order(run, bound)}

    @staticmethod
    def add(client):
        client.ask(b"SET", b"n", b"%d" % (int(client.ask(b"GET", b"n")) + 1))

    def test_a_lost_update_is_found_in_the_orders_that_cause_it(self):
        orders = self.orders(self.add, self.add)
        self.assertEqual({order for order, left in orders.items() if left == b"1"}, {"ABAB", "ABBA", "BAAB", "BABA"})
        self.assertEqual({orders["AABB"], orders["BBAA"]}, {b"2"})

    def test_commands_sent_together_are_round_trips_of_their_own(self):
        def both(client):
            client.send([b"SET", b"n", b"half"], [b"SET", b"n", b"done"])
            self.assertEqual([client.line(), client.line()], [b"+OK", b"+OK"])
        seen = []
        self.orders(both, lambda client: seen.append(client.ask(b"GET", b"n")))
        self.assertEqual(set(seen), {b"0", b"half", b"done"})

    def test_groups_that_share_a_connection_are_refused_by_name(self):
        with self.assertRaisesRegex(ValueError, "two groups use one connection at once"):
            self.orders(self.add, self.add, clients=1)

    def test_two_requests_of_one_group_at_once_are_refused(self):
        def twice(client):
            other = Client(client.stream.getpeername()[1])
            client.send([b"SLOW", b"n"])
            other.send([b"SET", b"n", b"2"])
            client.line(), other.line(), other.close()
        with self.assertRaisesRegex(ValueError, "two round trips at once"):
            self.orders(twice, self.add)

    def test_waiting_for_a_lock_by_asking_again_needs_a_limit(self):
        def guarded(client):
            while client.ask(b"SETNX", b"lock", b"1") != b":1":
                pass
            self.add(client)
            client.ask(b"SET", b"lock", b"free")
            del self.server.values[b"lock"]
        with self.assertRaisesRegex(ValueError, "more than 60"):
            self.orders(guarded, guarded, bound=60)
        orders = self.orders(guarded, guarded, retries=1)
        self.assertEqual(set(orders.values()), {b"2"})
        self.assertGreater(len(orders), 2)

    def test_an_unreadable_connection_stops_the_next_run_and_not_the_application(self):
        with closing(proxy(self.server.address, self.server)) as between:
            client = self.enterContext(closing(Client(between.port)))
            client.send([b"CLIENT", b"REPLY", b"ON"], [b"SETNX", b"m", b"1"])
            self.assertEqual(client.line(), b"+OK")
            self.assertEqual(client.line(), b":1")
            with self.assertRaisesRegex(DatabaseError, "CLIENT REPLY"):
                between.run([], None)
