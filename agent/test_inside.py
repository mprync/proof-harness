"""Check what is named as code or statements that `together` cannot divide. No database server is needed."""
import struct
import unittest
from unittest.mock import patch

from . import db_http, db_inside, db_plugin, plugged, plugins
from .databases import located
from .db_cassandra import CassandraOrder
from .db_inside import Inside, reached, statement
from .db_mongo import MongoOrder
from .db_mysql import MySQL, MySQLOrder
from .db_oracle import Oracle, OracleOrder
from .db_postgres import Postgres, PostgresOrder
from .db_sqlserver import SqlServer, SqlServerOrder
from .test_frames import cql, mongo, query


def count(text, client=Postgres):
    return statement(text, client.QUOTED, getattr(client, "LOOSE", False))[0]


def mixed(text, client=Postgres):
    return statement(text, client.QUOTED, getattr(client, "LOOSE", False))[1]


class Statements(unittest.TestCase):
    def test_one_statement_is_one_however_it_is_written(self):
        for text in ("SELECT balance FROM account WHERE id = 1 FOR UPDATE",
                     "UPDATE account SET balance = (SELECT max(x) FROM (SELECT 1 AS x FROM b UNION ALL SELECT 2) c)",
                     "INSERT INTO a(x) SELECT x FROM b ON CONFLICT DO UPDATE SET x = 1 RETURNING x",
                     "INSERT INTO a VALUES (1), (2)", "INSERT INTO a VALUES (1) ON DUPLICATE KEY UPDATE x = 2",
                     "WITH old AS (DELETE FROM a RETURNING x) INSERT INTO b SELECT x FROM old",
                     "BEGIN; UPDATE a SET x = 1; COMMIT", "BEGIN TRANSACTION\nUPDATE a SET x = 1\nCOMMIT",
                     "SELECT ';select 1 from a;' AS x FROM b -- ; select 2 from c", "SELECT x AS \"update; delete\" FROM a;",
                     "MERGE INTO a USING b ON a.x = b.x WHEN MATCHED THEN UPDATE SET x = 1 WHEN NOT MATCHED THEN INSERT VALUES (1)",
                     "SET NOCOUNT ON; SELECT x FROM a", "SELECT x FROM a UNION SELECT x FROM b"):
            for client in Postgres, MySQL, SqlServer, Oracle:
                with self.subTest(text=text, client=client.__name__):
                    self.assertEqual(count(text, client), 1)

    def test_several_statements_are_counted(self):
        for text in ("SELECT x FROM a; UPDATE a SET x = 1", "BEGIN; DELETE FROM a; INSERT INTO a VALUES (1); COMMIT",
                     "BEGIN UPDATE a SET x = 1; END;", "DECLARE n int; BEGIN SELECT x INTO n FROM a; UPDATE a SET x = n; END;",
                     "SELECT f(1) FROM a; -- no more\nCALL g()"):
            for client in Postgres, MySQL, SqlServer, Oracle:
                with self.subTest(text=text, client=client.__name__):
                    self.assertGreater(count(text, client), 1)
        self.assertGreater(count("DO $$ BEGIN PERFORM 1 FROM a; END $$"), 1)
        for text in ("SELECT x FROM a UPDATE a SET x = 1", "DECLARE @n int = 1\nSELECT @n = x FROM a\nUPDATE a SET x = @n",
                     "IF EXISTS (SELECT 1 FROM a) UPDATE a SET x = 1", "INSERT INTO a VALUES (1) SELECT x FROM a",
                     "WHILE (SELECT x FROM a) < 9 UPDATE a SET x = x + 1", "EXEC f EXEC g"):
            with self.subTest(text=text):
                self.assertGreater(count(text, SqlServer), 1)


    def test_a_driver_that_reads_the_catalogue_reads_no_rows(self):
        types = """SELECT version(); SELECT ns.nspname, t.oid FROM (SELECT typ.oid, CASE WHEN proc.proname='array_recv' THEN 1 END
            FROM pg_type AS typ LEFT JOIN pg_catalog.pg_class AS cls ON (cls.oid = typ.typrelid), pg_proc proc) AS t
            JOIN pg_namespace AS ns ON (ns.oid = typnamespace) WHERE EXISTS (SELECT * FROM pg_type u WHERE u.oid = t.oid);
            SELECT * FROM information_schema.columns c, pg_enum ORDER BY 1"""
        self.assertEqual(count(types), 0)
        for more in ("pg_type t, account", "(SELECT 1 FROM pg_type) t, account", "pg_type t JOIN account a ON true", "pg_type a CROSS JOIN account",
                     "(SELECT 1 FROM account) t", "generate_series(1, 2) n, account", "pg_type AS a, LATERAL (SELECT 1) b, account"):
            with self.subTest(more=more):
                self.assertEqual(count(f"SELECT 1 FROM {more}"), 1)
        self.assertEqual(count("SELECT 1 FROM pg_type; LOCK TABLE account; UPDATE account SET x = (SELECT 1 FROM pg_type)"), 2)


    def test_a_statement_that_reads_one_thing_to_change_another(self):
        for text in ("UPDATE account SET balance = (SELECT balance FROM account WHERE id = 1) - 2 WHERE id = 1",
                     "WITH b AS MATERIALIZED (SELECT x FROM account) UPDATE account SET x = b.x FROM b",
                     'WITH "account" (x) AS (SELECT x FROM "account") INSERT INTO log SELECT x FROM "account"',
                     "INSERT INTO a(x) SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM a WHERE x = 1)", "INSERT INTO a SELECT 1 FROM dual, a",
                     "DELETE FROM a USING b WHERE a.x = b.x", "UPDATE a, b SET a.x = b.x", "UPDATE a JOIN b USING (x) SET a.y = b.y",
                     "UPDATE account SET x = b.x FROM account b", "DELETE a FROM a JOIN b ON a.x = b.x", "CREATE TABLE b AS SELECT x FROM a",
                     "SELECT x INTO b FROM a", "MERGE INTO a USING (VALUES (1)) b(x) ON a.x = b.x WHEN MATCHED THEN DELETE",
                     "INSERT INTO a (TABLE b)", "PREPARE p (int) AS UPDATE a SET x = (SELECT max(x) FROM a)", "REPLACE INTO a SELECT x FROM b",
                     "UPDATE a SET x = 1 FROM unnest($1) u, b", "DELETE FROM a WHERE x IN (SELECT x FROM public.a)", "EXPLAIN ANALYZE DELETE FROM a USING b"):
            for client in Postgres, MySQL, SqlServer, Oracle:
                with self.subTest(text=text, client=client.__name__):
                    self.assertTrue(mixed(text, client))
        for text in ("UPDATE account SET balance = balance - 1 WHERE id = 1", "UPDATE public.account AS a SET x = 1, y = 2 WHERE a.id = 1",
                     "INSERT INTO a (x, y) VALUES (1, 2), (3, 4) ON CONFLICT (x) DO UPDATE SET x = 1, y = excluded.y RETURNING x",
                     "INSERT INTO a VALUES (1, 2) ON DUPLICATE KEY UPDATE x = 2, y = 3", "DELETE FROM a WHERE x = 1", "INSERT INTO a SELECT unnest($1)",
                     "INSERT INTO a SELECT x, y FROM unnest($1, $2) AS t(x, y)", "SELECT x FROM a, b JOIN c USING (x) FOR UPDATE OF a, b",
                     "WITH old AS (DELETE FROM a RETURNING x) INSERT INTO b SELECT x FROM old", "SELECT x, y FROM a WHERE x IN (SELECT x FROM b)",
                     "UPDATE a SET x = extract(year FROM y), z = y IS DISTINCT FROM z", "COPY a FROM STDIN", "COPY (SELECT x FROM a) TO STDOUT",
                     "INSERT INTO a SELECT oid FROM pg_type", "CREATE INDEX i ON a USING btree (x)", 'UPDATE "a" SET "from" = 1, "b" = 2',
                     "MERGE INTO a USING (VALUES (1)) b(x) ON 1=0 WHEN NOT MATCHED THEN INSERT VALUES (1)", "PREPARE p AS SELECT x FROM a",
                     "UPDATE [a] SET [a].[x] = 1 FROM [account] AS [a] WHERE [a].[x] = 2", "BEGIN TRANSACTION SELECT x FROM a COMMIT", "DECLARE c CURSOR FOR SELECT x FROM a",
                     "SELECT x INTO @b FROM a", "SET x = (SELECT 1 FROM a)", "LOCK TABLE a IN SHARE MODE", "TRUNCATE TABLE a", "CALL f(1)"):
            for client in (SqlServer,) if "[" in text else (Postgres, MySQL, SqlServer, Oracle):
                with self.subTest(text=text, client=client.__name__):
                    self.assertFalse(mixed(text, client))

    def test_what_mysql_runs_in_a_comment(self):
        self.assertGreater(count("SELECT 1 /*!50000 FROM a; DELETE FROM a */", MySQL), 1)


class Code(unittest.TestCase):
    ROWS = [("routine", "Take", "BEGIN UPDATE account SET x = 1; END"), ("routine", "twice", "RETURN x * 2"),
            ("routine", "hidden", None), ("trigger", "account", "BEGIN INSERT INTO log VALUES (1); END"),
            ("leads", "totals", "SELECT hidden(x) FROM a"), ("leads", "plain", "SELECT x FROM a"),
            ("routine", "outer_one", "RETURN twice(1)"), ("leads", "again", "SELECT x FROM totals"),
            ("routine", "Draw \"Cash\"", "DELETE FROM account"), ("routine", "with-draw", "DELETE FROM b"), ("routine", "crédit", "DELETE FROM b"),
            ("trigger", "my-orders", "INSERT INTO b VALUES (1)"), ("change", "parent", "my-orders"), ("leads", "over", "parent")]

    def test_code_that_uses_tables_is_found_through_what_leads_to_it(self):
        for texts, names in (
                (["SELECT take (1)"], ["Take", "account"]), (["SELECT x FROM again"], ["hidden"]), (["SELECT outer_one(1), mistake(2) FROM plain"], []),
                (['SELECT "Draw ""Cash"""(1)'], ['Draw "Cash"', "account"]), (["SELECT `with-draw`(1)"], ["with-draw"]), (["SELECT x FROM `my-orders`"], []),
                (["DELETE FROM `my-orders`"], ["my-orders"]), (["SELECT x FROM parent FOR UPDATE"], []), (["DELETE FROM over"], ["my-orders"]),
                (["SELECT /*!50000take*/(1)"], ["Take", "account"]), (["SELECT CREDIT(1)"], ["crédit"]), (["SELECT cr\ufffddit(1)"], ["crédit"]),
                ([], []), (["PREPARE q FROM @s"], ["Draw \"Cash\"", "Take", "account", "crédit", "hidden", "my-orders", "with-draw"]),
                (["SELECT 1"], [])):
            with self.subTest(texts):
                self.assertEqual(reached(self.ROWS, texts), names)
        for kind in "routine", "trigger":  # Such as an operator, whose name says nothing.
            self.assertEqual(reached([("leads", None, "\"Take\""), *self.ROWS], ["SELECT 1 ~~> 2"]), ["Take", "account"])

    def test_code_that_surely_uses_no_table(self):
        for source, names in (
                ("BEGIN NEW.at = now(); RETURN NEW; END", False), ("-- select the time\nBEGIN RETURN 1; END", False),
                ("IF TG_OP = 'INSERT' AND OLD.x IS DISTINCT FROM NEW.x THEN RETURN extract(year FROM now()); END IF", False),
                ("/* insert */ RETURN 1", False), ("RETURN '--'; SELECT 1 FROM a", True), ("RETURN '/*'; DELETE FROM a; RETURN '*/'", True),
                ("/*! DELETE FROM a */", True), ("n := count(*) FROM a", True), ("EXECUTE 'dr' || 'op'", True), ("", False), (None, True)):
            with self.subTest(source):
                self.assertEqual(reached([("routine", "f", source)], ["SELECT f(1)"]), ["f"] * names)

    def told(self, *trips, rows=ROWS):
        class Database:
            def code(self):
                if rows is None:
                    raise db_inside.DatabaseError("permission denied")
                return rows
        with patch.object(db_inside, "note") as note:
            inside = Inside(Postgres)
            for trip in trips:
                inside.saw(trip)
            inside.tell(Database())
        self.assertTrue(all(call.kwargs == {"sampled": True} for call in note.call_args_list))
        return [call.args[0].partition("busy with ")[2] for call in note.call_args_list]

    def test_only_what_the_groups_used_is_named(self):
        self.assertEqual(self.told(["SELECT x FROM account"], ["SELECT twice(x) FROM plain"], ["UPDATE a SET x = 1"]), [])
        self.assertEqual(self.told(["SELECT take(1)"], ["UPDATE public.\"account\" SET x = 1"]),
                         ["the functions, procedures or triggers behind Take, account"])
        self.assertEqual(self.told(["SELECT 1 FROM a", "UPDATE a SET x = 2"]),
                         ["several statements sent at once, such as those that start with SELECT 1 FROM a"])
        self.assertEqual(self.told(["DELETE FROM a USING b"]),
                         ["a statement that reads one thing to change another, such as the one that starts with DELETE FROM a USING b"])
        self.assertEqual(self.told(["SELECT x FROM a"], rows=None),
                         ["whatever functions, procedures and triggers it has, which this user may not list"])


def tds(kind, body, last=1):
    return struct.pack(">BBHHBB", kind, last, len(body) + 8, 0, 1, 0) + body


class Requests(unittest.TestCase):
    def texts(self, order, *data):
        """What a reader finds, whole and cut anywhere."""
        found = []
        for step in (10 ** 6, 1) if order is not OracleOrder else (10 ** 6,):
            reader, now, later = order(), [], []
            reader.ready = True
            for sent in data:
                for at in range(0, len(sent), step):
                    more = reader.texts(sent[at:at + step])
                    now += more[0]
                    later += more[1]
            found.append((now, later))
        self.assertEqual(found[0], found[-1])
        return found[0]

    def test_statements_are_read_from_each_protocol(self):
        def postgres(kind, body):
            return kind + struct.pack(">I", len(body) + 4) + body

        def mysql(body):
            return struct.pack("<I", len(body)) + body

        one = "SELECT 1 FROM a"
        self.assertEqual(self.texts(PostgresOrder, postgres(b"Q", one.encode() + b"\0")), ([one], []))
        parse, bind = postgres(b"P", b"s\0" + one.encode() + b"\0\0\0"), postgres(b"B", b"p\0s\0\0\0\0\0\0\0")
        run, sync = postgres(b"E", b"p\0\0\0\0\0"), postgres(b"S", b"")
        self.assertEqual(self.texts(PostgresOrder, parse + bind + run + bind + run + sync), ([one, one], [one]))
        self.assertEqual(self.texts(MySQLOrder, mysql(b"\3" + one.encode()), mysql(b"\3\0\1" + one.encode())), ([one, one], []))
        self.assertEqual(self.texts(MySQLOrder, mysql(b"\x16" + one.encode())), ([], [one]))
        head = struct.pack("<I", 4)
        self.assertEqual(self.texts(SqlServerOrder, tds(1, head + one[:4].encode("utf-16-le"), 0), tds(1, one[4:].encode("utf-16-le"))),
                         ([one], []))
        named = head + struct.pack("<H", 4) + "take".encode("utf-16-le") + b"\0\0"
        self.assertEqual(self.texts(SqlServerOrder, tds(3, named)), (["EXEC take"], ["EXEC take"]))
        executed = head + b"\xff\xff\x0a\0\0\0" + b"\0\0\xe7\x40\x1f" + b"\0" * 5 + one.encode("utf-16-le")
        self.assertEqual(self.texts(SqlServerOrder, tds(3, executed)), ([one], []))
        with self.assertRaisesRegex(ValueError, "encrypted"):
            SqlServerOrder().texts(b"\x17\x03\x03\0\1x")

    def several(self, order, data):
        request, = order().requests(data)
        return vars(request).get("several")

    def test_one_command_for_many_documents_is_named(self):
        one, two = {"q": {"a": 1}, "u": {"$set": {"b": 1}}}, {"q": {}, "u": {"$set": {"b": 1}}, "multi": True}
        for command, named in (
                ({"insert": "a", "documents": [{"a": 1}]}, False), ({"insert": "a", "documents": [{"a": 1}, {"a": 2}]}, True),
                ({"update": "a", "updates": [one]}, False), ({"update": "a", "updates": [one, one]}, True),
                ({"update": "a", "updates": [two]}, True), ({"update": "a", "updates": [two], "autocommit": False}, False),
                ({"delete": "a", "deletes": [{"q": {}, "limit": 1}]}, False), ({"delete": "a", "deletes": [{"q": {}, "limit": 0}]}, True),
                ({"find": "a"}, False), ({"findAndModify": "a"}, False),
                ({"aggregate": "a", "pipeline": [{"$match": {}}]}, False), ({"aggregate": "a", "pipeline": [{"$out": "b"}]}, True)):
            with self.subTest(command=command):
                self.assertEqual(bool(self.several(MongoOrder, mongo(command))), named)

    def test_a_batch_of_cassandra_is_named(self):
        self.assertIsNone(self.several(CassandraOrder, query(b"UPDATE t SET v = 1 WHERE id = 1")))
        self.assertTrue(self.several(CassandraOrder, query(b"BEGIN BATCH UPDATE t SET v = 1 WHERE id = 1; APPLY BATCH")))
        for parts, named in ((1, False), (2, True)):
            self.assertEqual(bool(self.several(CassandraOrder, cql(13, b"\0" + struct.pack(">H", parts)))), named)

    def test_a_plugin_names_a_request_that_does_several_things(self):
        plugins.install(None)
        self.addCleanup(plugged.finish)
        memcached = db_plugin.memcached
        memcached.talk = plugged.converse(memcached.plugin, "database")
        for data, named in ((b"get a\r\n", False), (b"get a b\r\n", True), (b"set a 0 0 1\r\nx\r\n", False)):
            self.assertEqual(bool(self.several(memcached.Order, data)), named)

    def test_requests_of_a_product_that_do_several_things_are_named(self):
        def ask(method, path, body=b"", *more):
            return b"\r\n".join([f"{method} {path} HTTP/1.1".encode(), b"Host: x", b"Content-Length: %d" % len(body),
                                 *(line.encode() for line in more), b"", body])
        change, doc = b'{"index":{"_id":1}}\n', b'{"a":1}\n'
        for product, data, named in (
                ("elasticsearch", ask("POST", "/a/_doc/1", doc), False), ("elasticsearch", ask("POST", "/_bulk", change + doc), False),
                ("elasticsearch", ask("POST", "/_bulk", (change + doc) * 2), True),
                ("opensearch", ask("POST", "/a/_update_by_query", b"{}"), True), ("opensearch", ask("GET", "/a/_search"), False),
                ("couchdb", ask("POST", "/a/_bulk_docs", b"{}"), True), ("couchdb", ask("PUT", "/a/1", doc), False),
                ("arangodb", ask("POST", "/_db/a/_api/batch", b"x"), True), ("arangodb", ask("PUT", "/_db/a/_api/document/b/1", doc), False),
                ("neo4j", ask("POST", "/db/a/tx/commit", b'{"statements":[{"statement":"A"}]}'), False),
                ("neo4j", ask("POST", "/db/a/tx/commit", b'{"statements":[{"statement":"A"},{"statement":"B"}]}'), True),
                ("dynamodb", ask("POST", "/", b"{}", "X-Amz-Target: DynamoDB_20120810.BatchWriteItem"), True),
                ("dynamodb", ask("POST", "/", b"{}", "X-Amz-Target: DynamoDB_20120810.TransactWriteItems"), False),
                ("qdrant", ask("POST", "/collections/a/points/batch", b"{}"), True)):
            with self.subTest(product=product, data=data[:60]):
                self.assertEqual(bool(self.several(getattr(db_http, product).Order, data)), named)


if __name__ == "__main__":
    unittest.main()
