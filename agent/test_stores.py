"""Run the claims about document, key and column stores against real servers, named by the variables in STORES."""
from contextlib import closing
from decimal import Decimal
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from . import plugged, plugins
from .databases import PREFIX, Address, DatabaseError, Keeper, find, private, session
from .http_steps import prepared

AGENT = Path(__file__).resolve().parent

# A bank with a connection for each request thread. It finds its balance through URL and NAME.
APP = '''import json, os, signal, sys, time, uuid
from base64 import b64encode
from decimal import Decimal
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, os.environ["DRIVERS"])
from databases import connect
from db_wire import DatabaseError
from urllib.parse import urlsplit
sys.path.append(os.environ["DRIVERS"] + "/../plugins/memcached")
import memcached
url, NAME = os.environ["URL"], os.environ["NAME"]
pool = []
class Web:
    def __init__(self, url):
        self.at = urlsplit(url)
        self.http = HTTPConnection(self.at.hostname, self.at.port)
        login = f"{self.at.username or ''}:{self.at.password or ''}"
        self.fields = {"Authorization": "Basic " + b64encode(login.encode()).decode()} if self.at.username else {
            "Authorization": "Token " + self.at.password, "api-key": self.at.password} if self.at.password else {}
    def ask(self, method, path, body=None, **fields):
        path += "&?"["?" not in path] + self.at.query if self.at.query else ""
        body = json.dumps(body) if isinstance(body, dict) else body
        self.http.request(method, self.at.path.rstrip("/") + path, body, {
            "Content-Type": "application/json", **self.fields, **{n.replace("_", "-"): v for n, v in fields.items()}})
        reply = self.http.getresponse()
        text = reply.read()
        self.status = reply.status
        return json.loads(text) if text[:1] in (b"{", b"[") else text.decode()
def store(url):
    at = urlsplit(url)
    return Web(url) if at.scheme == "http" else memcached.Server({"host": at.hostname, "port": at.port, "user": ""}) if at.scheme == "memcached" else connect(url)
class Bank(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_POST(self):
        amount = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["amount"]
        db = pool.pop() if pool else store(url)
        status = withdraw(db, amount)
        pool.append(db)
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()
def withdraw(db, amount):
    BODY
app = ThreadingHTTPServer(("127.0.0.1", 0), Bank)
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
print(f"http://127.0.0.1:{app.server_port}", flush=True)
app.serve_forever()
'''


class Bank:
    """How one kind of store keeps an account, and the wrong and the right way to take money from it."""

    def __init__(self, reset, read, wrong, right, schema=(), take=None, whole=False, retries=None, engine=None):
        self.reset, self.schema, self.retries = reset, list(schema), retries
        self.about = {**({"whole": True} if whole else {}), **({"engine": engine} if engine else {})}
        self.read, self.wrong, self.right = {"read": read, **({"take": take} if take else {})}, wrong, right


REDIS = Bank([["SET", "{name}:balance", "$2"]], ["GET", "{name}:balance"], '''key = NAME + ":balance"
    balance = int(db.command("GET", key))
    if amount > balance:
        return 409
    db.command("SET", key, balance - amount)
    return 200''', {"watched": '''key = NAME + ":balance"
    while True:
        db.command("WATCH", key)
        balance = int(db.command("GET", key))
        if amount > balance:
            db.command("UNWATCH")
            return 409
        db.command("MULTI")
        db.command("SET", key, balance - amount)
        if db.command("EXEC") is not None:
            return 200''', "script": '''return db.command("EVAL", """
        local balance = tonumber(redis.call("GET", KEYS[1]))
        if tonumber(ARGV[1]) > balance then return 409 end
        redis.call("DECRBY", KEYS[1], ARGV[1])
        return 200""", 1, NAME + ":balance", amount)''', "lock": '''key, lock = NAME + ":balance", NAME + ":lock"
    while db.command("SET", lock, 1, "NX", "PX", 60000) is None:
        time.sleep(0.001)
    balance = int(db.command("GET", key))
    if amount <= balance:
        db.command("SET", key, balance - amount)
    db.command("DEL", lock)
    return 200 if amount <= balance else 409'''}, retries=2)
MONGO = Bank([{"delete": "account", "deletes": [{"q": {}, "limit": 0}]},
              {"insert": "account", "documents": [{"_id": 1, "balance": "$2"}]}],
             {"find": "account", "filter": {"_id": 1}}, '''found = db.read({"find": "account", "filter": {"_id": 1}}).value[0]
    if amount > found["balance"]:
        return 409
    db.run({"update": "account", "updates": [{"q": {"_id": 1}, "u": {"$set": {"balance": found["balance"] - amount}}}]})
    return 200''', {"conditional": '''reply = db.command({"update": "account", "updates": [
        {"q": {"_id": 1, "balance": {"$gte": amount}}, "u": {"$inc": {"balance": -amount}}}]})
    return 200 if reply["n"] else 409''', "transaction": '''import uuid, base64
    db.session = getattr(db, "session", None) or {"id": {"$binary": {
        "base64": base64.b64encode(uuid.uuid4().bytes).decode(), "subType": "04"}}}
    while True:
        db.number = getattr(db, "number", 0) + 1
        inside = {"lsid": db.session, "txnNumber": {"$numberLong": str(db.number)}, "autocommit": False}
        try:
            found = db.command({"findAndModify": "account", "query": {"_id": 1}, "update": {"$inc": {"seen": 1}},
                                **inside, "startTransaction": True})["value"]
            if amount <= found["balance"]:
                db.command({"update": "account", "updates": [
                    {"q": {"_id": 1}, "u": {"$set": {"balance": found["balance"] - amount}}}], **inside})
            db.command({"commitTransaction": 1, **inside}, "admin")
            return 200 if amount <= found["balance"] else 409
        except DatabaseError as exc:
            if "WriteConflict" not in str(exc):
                raise'''}, take=["/0/balance"], schema=[{"create": "account"}], retries=2)
CQL = Bank([["TRUNCATE account"], ["INSERT INTO account (id, balance) VALUES (1, ?)", "$2"]],
           "SELECT balance FROM account WHERE id = 1", '''balance = db.query("SELECT balance FROM account WHERE id = 1")[0][0]
    if amount > balance:
        return 409
    db.execute("UPDATE account SET balance = ? WHERE id = 1", [balance - amount])
    return 200''', {"conditional": '''while True:
        balance = db.query("SELECT balance FROM account WHERE id = 1")[0][0]
        if amount > balance:
            return 409
        if db.query("UPDATE account SET balance = ? WHERE id = 1 IF balance = ?", [balance - amount, balance])[0][0]:
            return 200'''}, schema=["account.cql"])
MEMCACHED = Bank([["set", "balance", 0, 0, "$2"]], ["get", "balance"], '''balance = int(db.values("get", "balance")[0])
    if amount > balance:
        return 409
    db.run("set", "balance", 0, 0, balance - amount)
    return 200''', {"compared": '''while True:
        _, _, _, size, unique = db.ask("gets", "balance").split()
        balance = int(db.block(int(size)))
        db.line()
        if amount > balance:
            return 409
        if db.ask("cas", "balance", 0, 0, unique, balance - amount) == b"STORED":
            return 200'''}, whole=True)


def web(engine, *args, **more):
    return Bank(*args, engine=engine, **more)


COUCHDB = web("couchdb", [["POST /_design/bank/_update/set/account", {"balance": "$2"}]], ["GET /account"],
              '''balance = db.ask("GET", "/account")["balance"]
    if amount > balance:
        return 409
    db.ask("POST", "/_design/bank/_update/set/account", {"balance": balance - amount})
    return 200''', {"revision": '''while True:
        found = db.ask("GET", "/account")
        if amount > found["balance"]:
            return 409
        db.ask("PUT", "/account", {**found, "balance": found["balance"] - amount})
        if db.status == 201:
            return 200'''}, take=["/balance"], schema=[["PUT /_design/bank", {"updates": {"set": """function(doc, req) {
                doc = doc || {_id: req.id};
                doc.balance = JSON.parse(req.body).balance;
                return [doc, "kept"];
            }"""}}]])


def search(engine):
    return web(engine, [["PUT /{name}/_doc/1", {"balance": "$2"}]], ["GET /{name}/_doc/1"],
               '''balance = db.ask("GET", f"/{NAME}/_doc/1")["_source"]["balance"]
    if amount > balance:
        return 409
    db.ask("PUT", f"/{NAME}/_doc/1", {"balance": balance - amount})
    return 200''', {"sequence": '''while True:
        found = db.ask("GET", f"/{NAME}/_doc/1")
        if amount > found["_source"]["balance"]:
            return 409
        db.ask("PUT", f"/{NAME}/_doc/1?if_seq_no={found['_seq_no']}&if_primary_term={found['_primary_term']}",
               {"balance": found["_source"]["balance"] - amount})
        if db.status == 200:
            return 200'''}, take=["/_source/balance"], schema=[
                   ["PUT /{name}", {"settings": {"number_of_shards": 1, "number_of_replicas": 0}}]])


ELASTICSEARCH, OPENSEARCH = search("elasticsearch"), search("opensearch")
DYNAMO = '''def do(name, **values):
        return db.ask("POST", "/", {"TableName": NAME, **values}, X_Amz_Target="DynamoDB_20120810." + name,
                      Content_Type="application/x-amz-json-1.0", Authorization="AWS4-HMAC-SHA256 Credential=a/20260101/local/dynamodb/aws4_request, "
                      "SignedHeaders=host, Signature=0")
    one = {"id": {"N": "1"}}
    '''
DYNAMODB = web("dynamodb", [["PutItem", {"TableName": "{name}", "Item": {"id": {"N": 1}, "balance": {"N": "$2"}}}]],
               ["GetItem", {"TableName": "{name}", "Key": {"id": {"N": 1}}, "ConsistentRead": True}],
               DYNAMO + '''balance = int(do("GetItem", Key=one, ConsistentRead=True)["Item"]["balance"]["N"])
    if amount > balance:
        return 409
    do("PutItem", Item={**one, "balance": {"N": str(balance - amount)}})
    return 200''', {"conditional": DYNAMO + '''do("UpdateItem", Key=one, UpdateExpression="SET balance = balance - :a",
       ConditionExpression="balance >= :a", ExpressionAttributeValues={":a": {"N": str(amount)}})
    return 200 if db.status == 200 else 409''', "lock": DYNAMO + '''while True:
        do("UpdateItem", Key=one, UpdateExpression="SET held = :y", ConditionExpression="attribute_not_exists(held)",
           ExpressionAttributeValues={":y": {"BOOL": True}})
        if db.status == 200:
            break
    balance = int(do("GetItem", Key=one, ConsistentRead=True)["Item"]["balance"]["N"])
    do("PutItem", Item={**one, "balance": {"N": str(balance - amount * (amount <= balance))}})
    return 200 if amount <= balance else 409'''}, take=["/Item/balance/N"], retries=2, schema=[["CreateTable", {
        "TableName": "{name}", "AttributeDefinitions": [{"AttributeName": "id", "AttributeType": "N"}],
        "KeySchema": [{"AttributeName": "id", "KeyType": "HASH"}], "BillingMode": "PAY_PER_REQUEST"}]])
QDRANT = web("qdrant", [["PUT /collections/{name}/points?wait=true", {"points": [
    {"id": 1, "vector": [1], "payload": {"balance": "$2", "by": ""}}]}]], ["GET /collections/{name}/points/1"],
             '''at = f"/collections/{NAME}/points"
    balance = db.ask("GET", at + "/1")["result"]["payload"]["balance"]
    if amount > balance:
        return 409
    db.ask("POST", at + "/payload?wait=true", {"points": [1], "payload": {"balance": balance - amount}})
    return 200''', {"conditional": '''at, me = f"/collections/{NAME}/points", str(uuid.uuid4())
    while True:
        found = db.ask("GET", at + "/1")["result"]["payload"]
        if me in found["by"]:
            return 200
        if amount > found["balance"]:
            return 409
        db.ask("PUT", at + "?wait=true", {"points": [{"id": 1, "vector": [1], "payload": {
            "balance": found["balance"] - amount, "by": found["by"] + me}}],
            "update_filter": {"must": [{"key": "by", "match": {"value": found["by"]}}]}})'''}, take=["/result/payload/balance"],
             schema=[["PUT /collections/{name}", {"vectors": {"size": 1, "distance": "Dot"}}]])
ARANGODB = web("arangodb", [["UPSERT {_key: '1'} INSERT {_key: '1', balance: @b} UPDATE {balance: @b} IN account", {"b": "$2"}]],
               "RETURN DOCUMENT('account/1').balance", '''balance = db.ask("GET", "/_api/document/account/1")["balance"]
    if amount > balance:
        return 409
    db.ask("PATCH", "/_api/document/account/1", {"balance": balance - amount})
    return 200''', {"revision": '''while True:
        found = db.ask("GET", "/_api/document/account/1")
        if amount > found["balance"]:
            return 409
        db.ask("PATCH", "/_api/document/account/1", {"balance": found["balance"] - amount}, If_Match='"' + found["_rev"] + '"')
        if db.status != 412:
            return 200''', "query": '''return 200 if db.ask("POST", "/_api/cursor", {"query":
        "FOR a IN account FILTER a.balance >= @a UPDATE a WITH {balance: a.balance - @a} IN account RETURN 1",
        "bindVars": {"a": amount}})["result"] else 409'''}, take=["/0"], schema=[["POST /_api/collection", {"name": "account"}]])
CLICKHOUSE = web("clickhouse", ["TRUNCATE TABLE account", ["INSERT INTO account VALUES (?, [])", "$2"]],
                 "SELECT balance FROM account", '''balance = int(db.ask("POST", "/", "SELECT balance FROM account"))
    if amount > balance:
        return 409
    db.ask("POST", "/?mutations_sync=2", f"ALTER TABLE account UPDATE balance = {balance - amount} WHERE 1")
    return 200''', {"one change": '''me = str(uuid.uuid4())
    db.ask("POST", "/?mutations_sync=2", f"ALTER TABLE account UPDATE balance = balance - {amount}, "
           f"by = arrayPushBack(by, '{me}') WHERE balance >= {amount}")
    return 200 if db.ask("POST", "/", f"SELECT has(by, '{me}') FROM account").strip() == "1" else 409'''},
                 schema=["CREATE TABLE account (balance Int64, by Array(String)) ENGINE = MergeTree ORDER BY tuple()",
                         "CREATE TABLE kept (big Int64, sum Decimal(38, 4), text String, none Nullable(Int8)) ENGINE = Memory"])
NEO4J = web("neo4j", [["MERGE (a:Account {id: 1}) SET a.balance = $b", {"b": "$2"}]], "MATCH (a:Account) RETURN a.balance",
            '''def ask(text, at=""):
        return db.ask("POST", "/db/neo4j/query/v2" + at, {"statement": text, "parameters": {"a": amount}})
    balance = ask("MATCH (a:Account) RETURN a.balance")["data"]["values"][0][0]
    if amount > balance:
        return 409
    ask(f"MATCH (a:Account) SET a.balance = {balance - amount}")
    return 200''', {"one change": '''found = db.ask("POST", "/db/neo4j/query/v2", {"parameters": {"a": amount}, "statement":
        "MATCH (a:Account) SET a.seen = 1 WITH a WHERE a.balance >= $a SET a.balance = a.balance - $a RETURN 1"})
    return 200 if found["data"]["values"] else 409''', "transaction": '''at = "/db/neo4j/query/v2/tx"
    found = db.ask("POST", at, {"statement": "MATCH (a:Account) SET a.seen = 1 RETURN a.balance"})
    balance, at = found["data"]["values"][0][0], at + "/" + found["transaction"]["id"]
    if amount <= balance:
        db.ask("POST", at, {"statement": f"MATCH (a:Account) SET a.balance = {balance - amount}"})
    db.ask("POST", at + "/commit", {"statement": "RETURN 1"})
    return 200 if amount <= balance else 409'''}, whole=True)

def points(engine, write, read, find, take=None):
    return web(engine, [[f"POST {write}", "account balance=?i 100", "$2"]], "SELECT balance FROM account",
               f'''import urllib.parse
    found = db.ask("GET", "{read}&q=" + urllib.parse.quote("SELECT balance FROM account"))
    balance = int({find})
    if amount > balance:
        return 409
    db.ask("POST", "{write}", f"account balance={{balance - amount}}i 100")
    return 200''', {}, take=take)


INFLUXDB = points("influxdb", "/api/v3/write_lp?precision=second", "/api/v3/query_sql?format=json",
                  'found[0]["balance"]', ["/0/balance"])
INFLUXDB2 = points("influxdb2", "/write?precision=s", "/query?epoch=ns",
                   'found["results"][0]["series"][0]["values"][0][1]')
# How each product keeps a large whole number, a decimal, awkward text and null: commands, a read and what it takes.
ALL = {"big": "$0", "sum": "$1", "text": "$2", "none": None}
EACH = ["/big", "/sum", "/text", "/none", "?/gone"]
EXACT = {
    COUCHDB: ([["PUT /kept", ALL]], "GET /kept", EACH),
    DYNAMODB: ([["PutItem", {"TableName": "{name}", "Item": {"id": {"N": 2}, "big": {"N": "$0"}, "sum": {"N": "$1"},
                                                              "text": {"S": "$2"}, "none": {"NULL": True}}}]],
               ["GetItem", {"TableName": "{name}", "Key": {"id": {"N": 2}}}],
               ["/Item/big/N", "/Item/sum/N", "/Item/text/S", "/Item/none/NULL", "?/Item/gone"]),
    QDRANT: ([["PUT /collections/{name}/points?wait=true", {"points": [{"id": 2, "vector": [1], "payload": ALL}]}]],
             "GET /collections/{name}/points/2", [path.replace("/", "/result/payload/") for path in EACH]),
    ARANGODB: ([["INSERT MERGE({_key: '2'}, @kept) INTO account", {"kept": ALL}]], "RETURN DOCUMENT('account/2')",
               [path.replace("/", "/0/") for path in EACH]),
    **{store: ([["PUT /{name}/_doc/2", ALL]], "GET /{name}/_doc/2", [path.replace("/", "/_source/") for path in EACH])
       for store in (ELASTICSEARCH, OPENSEARCH)},
    CLICKHOUSE: ([["INSERT INTO kept VALUES (?, ?, ?, ?)", "$0", "$1", "$2", None]], "SELECT * FROM kept", None),
    INFLUXDB: ([["POST /api/v3/write_lp", "kept big=?i,sum=?,text=?,none=1i 1", "$0", "$1", "$2"],
                ["POST /api/v3/write_lp", "kept gone=1i 2"]],
               "SELECT big, sum, text, gone FROM kept WHERE none = 1", ["/0/big", "/0/sum", "/0/text", "?/0/gone", "?/0/none"]),
    INFLUXDB2: ([["POST /write", "kept big=?i,sum=?,text=?,none=1i 1", "$0", "$1", "$2"], ["POST /write", "kept gone=1i 2"]],
                "SELECT big, sum, text, gone FROM kept LIMIT 1", None),
    NEO4J: ([["CREATE (:Kept {big: $big, sum: $sum, text: $text, none: $none})", ALL]],
            "MATCH (k:Kept) RETURN k.big, k.sum, k.text, k.none", None),
}
# What each gives for null and for a part that was never written; the others give null for both.
NOTHING = {DYNAMODB: [True, None], CLICKHOUSE: [None], NEO4J: [None], INFLUXDB2: [None]}
STORES = {"PROOF_HARNESS_COUCHDB": COUCHDB, "PROOF_HARNESS_ELASTICSEARCH": ELASTICSEARCH,
          "PROOF_HARNESS_OPENSEARCH": OPENSEARCH, "PROOF_HARNESS_DYNAMODB": DYNAMODB, "PROOF_HARNESS_QDRANT": QDRANT,
          "PROOF_HARNESS_ARANGODB": ARANGODB, "PROOF_HARNESS_CLICKHOUSE": CLICKHOUSE, "PROOF_HARNESS_NEO4J": NEO4J,
          "PROOF_HARNESS_INFLUXDB": INFLUXDB, "PROOF_HARNESS_INFLUXDB2": INFLUXDB2,
          "PROOF_HARNESS_REDIS": REDIS, "PROOF_HARNESS_VALKEY": REDIS, "PROOF_HARNESS_MONGODB": MONGO,
          "PROOF_HARNESS_MEMCACHED": MEMCACHED, "PROOF_HARNESS_CASSANDRA": CQL, "PROOF_HARNESS_SCYLLADB": CQL}
SERVERS = [name for name in STORES if os.environ.get(name)]


def setUpModule():
    plugins.install(None)


tearDownModule = plugged.finish


def each_store(test):
    def run(self):
        if not SERVERS:
            self.skipTest("set " + ", ".join(STORES) + " to test real servers")
        for name in SERVERS:
            with self.subTest(server=name):
                test(self, name, STORES[name])
    return run


def left(name):
    """What runs have left on the server."""
    with closing(session(find({"server": f"$ENV:{name}", **STORES[name].about})[1])) as admin:
        engine = admin.names()[-1]
        if admin.address.scheme == "http":
            admin.learn()
            start = "" if admin.address.whole else PREFIX
            # InfluxDB 2 is asked for one bucket by its name, and here for all of them.
            lists = [{**entry, "list": entry["list"].replace("?name={name}", "")} if isinstance(entry["list"], str) else entry
                     for entry in admin.product["drop"]]
            return {label for entry in lists for label, _ in admin.left(entry, start)}
        if engine == "redis":
            keys = admin.command("KEYS", PREFIX + "*") + admin.command("ACL", "USERS")
            return {key.decode() for key in keys if key.startswith(PREFIX.encode())}
        if engine == "mongodb":
            found = [entry["name"] for entry in admin.command({"listDatabases": 1}, "admin")["databases"]]
        elif engine == "memcached":
            return {*admin.talk.module.keys()}
        else:
            found = [row[0] for row in admin.query("SELECT keyspace_name FROM system_schema.keyspaces")]
        return {entry for entry in found if entry.startswith(PREFIX)}


class Scenario(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "account.cql").write_text("-- One table; only one.\nCREATE TABLE account(id int PRIMARY KEY, balance int);\n")

    def scenario(self, name, body, **changes):
        bank = STORES[name]
        (self.root / "app.py").write_text(APP.replace("BODY", body))
        plan = {"reuse": True, "reset": bank.reset,
                "database": {"server": f"$ENV:{name}", "schema": bank.schema, **bank.about,
                             "env": {"URL": "{url}", "NAME": "{name}"}},
                "steps": [{"http": "POST /withdraw", "json": {"amount": value}, "take": ["status"]} for value in ("$0", "$1")]
                + [bank.read], **changes}
        (self.root / "steps.json").write_text(json.dumps(plan))
        return dict(args=[sys.executable, "-B", str(AGENT / "http_steps.py"), "", str(self.root / "steps.json"),
                          sys.executable, str(self.root / "app.py")],
                    env=dict(os.environ, DRIVERS=str(AGENT)), text=True)

    def drive(self, rows, *args, **changes):
        run = self.scenario(*args, **changes)
        done = subprocess.run(run.pop("args"), input=json.dumps(rows) + "\n", capture_output=True, timeout=300, **run)
        self.assertNotRegex(done.stdout + done.stderr, "s3cret")
        return json.loads(done.stdout) if done.returncode == 0 else done.stderr

    def told(self, rows, *args, **changes):
        """The rows of a run, and what it says beside them, apart from which plugin's server it met."""
        notes = self.root / "notes"
        notes.write_text("")
        with patch.dict(os.environ, PROOF_HARNESS_NOTES=str(notes)):
            found = self.drive(rows, *args, **changes)
        return found, [json.loads(said) for said in dict.fromkeys(notes.read_text().splitlines()) if "clock library" not in said
                       and "the database is " not in said]

    def race(self, name, body, rows, **limits):
        bank = STORES[name]
        found = self.drive(rows, name, body, steps=[{"together": [
            [{"http": "POST /withdraw", "json": {"amount": value}, "take": ["status"]}] for value in ("$0", "$1")],
            **limits}, bank.read])
        if isinstance(found, str):
            return found
        return [{o["order"]: tuple(o["result"]) for o in reply["$orders"]} for reply in found]


class Lifecycle(Scenario):
    @each_store
    def test_committed_state_is_read_from_a_private_place_that_is_always_cleared(self, name, bank):
        before = left(name)
        for reuse in True, False:
            found = self.drive([[3, 4, 10], [6, 7, 10], [11, 1, 10]], name, bank.wrong, reuse=reuse)
            self.assertIsInstance(found, list, found)
            # InfluxDB 2 gives every row a time before its values.
            self.assertEqual([[*row[:2], row[-1]] for row in found], [[200, 200, 3], [200, 409, 4], [409, 200, 9]])
        self.assertEqual(left(name), before)

    @each_store
    def test_a_killed_run_leaves_nothing(self, name, bank):
        before = left(name)
        for stop in signal.SIGKILL, signal.SIGTERM:
            run = self.scenario(name, bank.wrong)
            with subprocess.Popen(run.pop("args"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, start_new_session=True, **run) as process:
                process.stdin.write("[[3,4,10]]\n")
                process.stdin.flush()
                self.assertTrue(process.stdout.readline())
                self.assertNotEqual(left(name), before)
                os.killpg(process.pid, stop)
                process.wait(30)
            deadline = time.monotonic() + 30
            while left(name) != before and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(left(name), before)

    @each_store
    def test_keys_are_listed_beside_another_run_that_lists_its_own(self, name, bank):
        if bank is not MEMCACHED:
            return
        at, looked = urlsplit(os.environ[name]), []

        def look():
            with socket.create_connection((at.hostname, at.port), 15) as other, other.makefile("rb") as lines:
                while not looked:
                    other.sendall(b"lru_crawler metadump all\r\n")
                    while not lines.readline().startswith((b"END", b"BUSY")):
                        pass

        thread = Thread(target=look)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(looked.append, True)
        for _ in range(50):
            self.assertEqual(left(name), set())

    @each_store
    def test_what_the_server_refused_is_told(self, name, bank):
        if bank is not REDIS:
            return
        hidden = """for command in (["SET", "elsewhere", 1], ["FLUSHALL"], ["GET", "x" + NAME]):
        try:
            db.command(*command)
        except ValueError:
            pass
    """
        for body, told in (bank.wrong, []), (hidden + bank.wrong, [["Redis refused what the application tried outside its prefix or on "
                "the whole server: command flushall, key elsewhere, key x{name}. Its own server may allow this", True]]):
            self.assertEqual(self.told([[3, 4, 10], [3, 5, 10]], name, body), ([[200, 200, 3], [200, 200, 2]], told))

    @each_store
    def test_what_no_step_reads_is_named(self, name, bank):
        rows, right = [[3, 4, 10], [3, 5, 10]], [[200, 200, 3], [200, 200, 2]]
        if bank not in (REDIS, MONGO):
            found, told = self.told(rows, name, bank.wrong)
            return self.assertEqual(([[*row[:2], row[-1]] for row in found], told), (right, [[
                "Proof Harness does not name what the application changes and no step reads: it cannot look on this kind of database", True]]))
        one, many, log, order = {
            REDIS: ('db.command("INCR", NAME + ":log")', 'for n in range(1001): db.command("SET", NAME + f":{n}", n)',
                    "{name}:log", 'db.command("SET", NAME + f":order:{amount}", 1)'),
            MONGO: ('db.command({"insert": "log", "documents": [{"a": 1}]})',
                    'db.command({"insert": "log", "documents": [{"a": 1}] * 1001})', "log",
                    'db.command({"insert": "orders", "documents": [{"a": 1}]})')}[bank]
        said = "the application changed what no step reads: "
        self.assertEqual(self.told(rows, name, bank.wrong), (right, []))
        self.assertEqual(self.told(rows, name, f"{one}; {order}\n    {bank.wrong}"),
                         (right, [[said + log + (", {name}:order:*" if bank is REDIS else ", orders"), True]]))
        self.assertEqual(self.told(rows, name, f"{many}\n    {bank.wrong}"), (right, [[
            "no step reads these, and they hold more than 1,000 rows, so Proof Harness did not look for changes in them: "
            + ("the keys of this run" if bank is REDIS else log), True]]))

    @each_store
    def test_values_are_exact(self, name, bank):
        if bank not in EXACT:
            return
        reset, read, take = EXACT[bank]
        read = {"read": read, "take": take} if take else {"read": read}
        big, text = 2 ** 53 + 1, "Zoë's \"\\"
        found = self.drive([[big, 1234.5, text]], name, bank.wrong, reuse=False, reset=reset, steps=[read])
        self.assertIsInstance(found, list, found)
        # InfluxDB 2 gives every row a time before its values.
        number, total, words, *empty = found[0][bank is INFLUXDB2:]
        self.assertEqual((type(number), number, Decimal(total["$decimal"]), words), (int, big, Decimal("1234.5"), text))
        self.assertEqual(empty, NOTHING.get(bank, [None, None]))

    @each_store
    def test_a_server_is_known_by_what_it_is(self, name, bank):
        spec = {"server": f"$ENV:{name}", "env": "URL", **bank.about}
        with Keeper(spec) as keeper:
            known = keeper.address.engine
        with Keeper({**spec, "engine": known}) as keeper:
            self.assertEqual(keeper.address.engine, known)
        for other in {"redis": ["valkey"], "cassandra": ["scylladb"], "scylladb": ["cassandra"]}.get(known, []):
            with self.assertRaisesRegex(DatabaseError, f"expects {other} but the server is {known}"):
                Keeper({**spec, "engine": other})
        if "engine" in bank.about:
            other = "influxdb" if known != "influxdb" else "influxdb2"
            with self.assertRaisesRegex(DatabaseError, f"did not answer as {other} does"):
                Keeper({"server": spec["server"], "env": "URL", "engine": other})
        with self.assertRaisesRegex(DatabaseError, "needs an address such as"):
            Keeper({**spec, "engine": "postgres"})


class Tunnel:
    """Encrypts the way to a server, as a server with this certificate would."""

    def __init__(self, port, certificate):
        self.port_of_server, self.context = port, ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(certificate)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                near = self.listener.accept()[0]
            except OSError:
                return
            Thread(target=self.serve, args=(near,), daemon=True).start()

    def serve(self, near):
        near.settimeout(10)
        try:
            near = self.context.wrap_socket(near, server_side=True)
        except OSError:
            return near.close()
        near.settimeout(None)
        with near, socket.create_connection(("127.0.0.1", self.port_of_server)) as far:
            back = Thread(target=self.pump, args=(far, near), daemon=True)
            back.start()
            self.pump(near, far)
            back.join()

    @staticmethod
    def pump(source, target):
        try:
            while data := source.recv(65536):
                target.sendall(data)
            target.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self):
        self.listener.close()


ENCRYPTED = {"redis": "rediss", "cassandra": "cassandras", "scylladb": "cassandras", "http": "https", "mongodb": "mongodb"}


@unittest.skipUnless(shutil.which("openssl"), "requires openssl")
class Encrypted(Scenario):
    def setUp(self):
        super().setUp()
        for name in "ours", "theirs":
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={name}",
                            "-addext", "subjectAltName=DNS:localhost", "-keyout", self.root / "key.pem", "-out", self.root / f"{name}.crt"],
                           check=True, capture_output=True)
            (self.root / f"{name}.pem").write_text((self.root / "key.pem").read_text() + (self.root / f"{name}.crt").read_text())

    def address(self, name, tunnel, host="localhost", root="ours", mode="verify-full"):
        plain = urlsplit(os.environ[name])
        login = plain.netloc.rpartition("@")[0]
        query = "&".join(filter(None, [plain.query, "tls=true" if plain.scheme == "mongodb" else "", f"sslmode={mode}",
                                       f"sslrootcert={self.root / root}.crt"]))
        return f"{ENCRYPTED[plain.scheme]}://{login + '@' if login else ''}{host}:{tunnel.port}{plain.path or '/'}?{query}"

    @each_store
    def test_only_the_right_certificate_is_trusted(self, name, bank):
        if urlsplit(os.environ[name]).scheme not in ENCRYPTED:
            return
        with closing(Tunnel(urlsplit(os.environ[name]).port, self.root / "ours.pem")) as tunnel:
            plan = {"database": {"server": "$ENV:SAFE", "env": {"URL": "{url}"}, "schema": bank.schema, **bank.about}}
            with patch.dict(os.environ, SAFE=self.address(name, tunnel)), patch.dict(STORES, SAFE=bank):
                with Keeper(plan["database"]) as keeper, private(plan, self.root, None, keeper) as store:
                    store.setup.apply([prepared(store.own(entry), [3, 4, 10]) for entry in bank.reset])
                    found = store.read(bank.read["read"])  # Rows, or something to look into.
                    self.assertIn("10", str(found.observe("") if hasattr(found, "observe") else found))
                refused = self.race("SAFE", bank.wrong, [[3, 4, 10]])
                self.assertIn("together cannot read encrypted requests", refused)
            for wrong, reason in ({"root": "theirs"}, "CERTIFICATE_VERIFY_FAILED"), ({"host": "127.0.0.1"}, "CERTIFICATE_VERIFY_FAILED"):
                with self.subTest(**wrong), patch.dict(os.environ, SAFE=self.address(name, tunnel, **wrong)):
                    with self.assertRaisesRegex(DatabaseError, "encryption failed: " + reason) as caught:
                        Keeper(plan["database"])
                    self.assertNotIn("s3cret", str(caught.exception))
            # Without the check of the name, the same address is accepted. So only the name was wrong above.
            with patch.dict(os.environ, SAFE=self.address(name, tunnel, host="127.0.0.1", mode="verify-ca")):
                with Keeper(plan["database"]):
                    pass


class Together(Scenario):
    @staticmethod
    def right(result, a, b, start):
        taken = a * (result[0] == 200) + b * (result[1] == 200)
        return result[-1] == start - taken >= 0 and (taken > 0 or min(a, b) > start)

    @each_store
    def test_a_lost_update_fails_and_names_its_order(self, name, bank):
        orders, = self.race(name, bank.wrong, [[3, 4, 10]])
        self.assertEqual(set(orders), {"AABB", "ABAB", "ABBA", "BAAB", "BABA", "BBAA"}, orders)
        self.assertEqual({order for order, result in orders.items() if not self.right(result, 3, 4, 10)},
                         {"ABAB", "ABBA", "BAAB", "BABA"}, orders)

    @each_store
    def test_the_right_versions_pass_in_every_order(self, name, bank):
        for way, body in bank.right.items():
            with self.subTest(way=way):
                cases = [[3, 4, 10], [6, 7, 10]]
                found = self.race(name, body, cases, **({"retries": bank.retries} if bank.retries else {}))
                self.assertIsInstance(found, list, found)
                for case, orders in zip(cases, found):
                    self.assertEqual({"A", "B"}, {order[0] for order in orders})
                    for order, result in orders.items():
                        self.assertTrue(self.right(result, *case), (order, result, case))
                self.assertEqual({result[:2] for result in found[1].values()}, {(200, 409), (409, 200)})

    @each_store
    def test_an_endless_retry_needs_a_limit(self, name, bank):
        if body := bank.right.get("lock"):
            self.assertIn("more than 100", self.race(name, body, [[3, 4, 10]]))


class Drivers(Scenario):
    """The drivers that applications really use, with their own pools and background work."""
    PROGRAM = """
string Setting(string name) => Environment.GetEnvironmentVariable(name)!;
var safe = Setting("SAFE") == "1";
var withdraw = Open();
var builder = WebApplication.CreateSlimBuilder(args);
builder.WebHost.UseUrls("http://127.0.0.1:0");
builder.Logging.ClearProviders();
var app = builder.Build();
app.MapPost("/withdraw", async (Withdrawal request) => Results.StatusCode(await withdraw(request.Amount) ? 200 : 409));
await app.StartAsync();
Console.WriteLine(app.Urls.Single());
await app.WaitForShutdownAsync();

Func<int, Task<bool>> Open() {
CODE
}
record Withdrawal(int Amount);
"""
    # For each kind of store: its package, the address it takes, and the code that opens it.
    PACKAGES = {REDIS: ("StackExchange.Redis", "3.4.35", "{host}:{port},user={user},password={password}", """using System.Collections.Concurrent;
using StackExchange.Redis;
""", """
    var options = ConfigurationOptions.Parse(Setting("ADDRESS"));
    RedisKey key = Setting("NAME") + ":balance";
    if (Setting("SHARED") == "1") {
        var shared = ConnectionMultiplexer.Connect(options).GetDatabase();
        return amount => Take(shared, amount);
    }
    var pool = new ConcurrentBag<IDatabase>();
    return async amount => {
        if (!pool.TryTake(out var db)) db = (await ConnectionMultiplexer.ConnectAsync(options)).GetDatabase();
        try { return await Take(db, amount); } finally { pool.Add(db); }
    };
    async Task<bool> Take(IDatabase db, int amount) {
        while (true) {
            var balance = await db.StringGetAsync(key);
            if (amount > (int)balance) return false;
            if (!safe) return await db.StringSetAsync(key, (int)balance - amount);
            var change = db.CreateTransaction();
            change.AddCondition(Condition.StringEqual(key, balance));
            _ = change.StringSetAsync(key, (int)balance - amount);
            if (await change.ExecuteAsync()) return true;
        }
    }"""), MONGO: ("MongoDB.Driver", "3.14.1", "{url}", """using MongoDB.Bson;
using MongoDB.Driver;
""", """
    var client = new MongoClient(Setting("ADDRESS"));
    var accounts = client.GetDatabase(Setting("NAME")).GetCollection<BsonDocument>("account");
    var one = Builders<BsonDocument>.Filter.Eq("_id", 1);
    async Task<bool> Take(IClientSessionHandle session, int amount) {
        // The write makes the transaction notice another one. A plain read would not.
        var found = await accounts.FindOneAndUpdateAsync(session, one, Builders<BsonDocument>.Update.Inc("seen", 1));
        if (amount > found["balance"].ToInt32()) return false;
        await accounts.UpdateOneAsync(session, one, Builders<BsonDocument>.Update.Set("balance", found["balance"].ToInt32() - amount));
        return true;
    }
    return async amount => {
        if (safe) {
            using var session = await client.StartSessionAsync();
            return await session.WithTransactionAsync((session, _) => Take(session, amount));
        }
        var left = (await accounts.Find(one).SingleAsync())["balance"].ToInt32() - amount;
        if (left < 0) return false;
        await accounts.UpdateOneAsync(one, Builders<BsonDocument>.Update.Set("balance", left));
        return true;
    };"""), CQL: ("CassandraCSharpDriver", "3.23.0", "{host}:{port}", "", """
    var at = Setting("ADDRESS").Split(":");
    var session = global::Cassandra.Cluster.Builder().AddContactPoint(at[0]).WithPort(int.Parse(at[1])).Build().Connect(Setting("NAME"));
    var read = session.Prepare("SELECT balance FROM account WHERE id = 1");
    var write = session.Prepare("UPDATE account SET balance = ? WHERE id = 1" + (safe ? " IF balance = ?" : ""));
    return async amount => {
        while (true) {
            var balance = (await session.ExecuteAsync(read.Bind())).Single().GetValue<int>(0);
            if (amount > balance) return false;
            var done = await session.ExecuteAsync(safe ? write.Bind(balance - amount, balance) : write.Bind(balance - amount));
            if (!safe || done.Single().GetValue<bool>(0)) return true;
        }
    };"""), DYNAMODB: ("AWSSDK.DynamoDBv2", "4.1.0.3", "{url}", """using Amazon.DynamoDBv2;
using Amazon.DynamoDBv2.Model;
""", """
    var client = new AmazonDynamoDBClient("any", "any", new AmazonDynamoDBConfig { ServiceURL = Setting("ADDRESS"), AuthenticationRegion = "any" });
    var one = new Dictionary<string, AttributeValue> { ["id"] = new() { N = "1" } };
    return async amount => {
        while (true) {
            var found = await client.GetItemAsync(new GetItemRequest { TableName = Setting("NAME"), Key = one, ConsistentRead = true });
            var balance = int.Parse(found.Item["balance"].N);
            if (amount > balance) return false;
            var change = new PutItemRequest { TableName = Setting("NAME"), Item = new(one) { ["balance"] = new() { N = $"{balance - amount}" } } };
            if (safe) {
                change.ConditionExpression = "balance = :read";
                change.ExpressionAttributeValues = new() { [":read"] = new() { N = $"{balance}" } };
            }
            try { await client.PutItemAsync(change); return true; } catch (ConditionalCheckFailedException) { }
        }
    };"""), ELASTICSEARCH: ("Elastic.Clients.Elasticsearch", "8.19.27", "{url}", """using Elastic.Clients.Elasticsearch;
""", """
    var client = new ElasticsearchClient(new ElasticsearchClientSettings(new Uri(Setting("ADDRESS"))).DefaultIndex(Setting("NAME")));
    return async amount => {
        while (true) {
            var found = await client.GetAsync<Dictionary<string, int>>(1);
            var left = found.Source!["balance"] - amount;
            if (left < 0) return false;
            var change = new IndexRequest<Dictionary<string, int>>(new Dictionary<string, int> { ["balance"] = left }, Setting("NAME"), 1);
            if (safe) (change.IfSeqNo, change.IfPrimaryTerm) = (found.SeqNo, found.PrimaryTerm);
            var reply = await client.IndexAsync(change);
            if (reply.IsValidResponse) return true;
            if (reply.ApiCallDetails.HttpStatusCode != 409) throw new InvalidOperationException(reply.DebugInformation);
        }
    };""")}

    @each_store
    def test_dotnet_drivers_find_the_race_and_pass_the_fix(self, name, bank):
        if bank not in self.PACKAGES:
            return
        package, version, address, using, code = self.PACKAGES[bank]
        cache = Path(os.environ.get("NUGET_PACKAGES", Path.home() / ".nuget/packages"))
        if not shutil.which("dotnet") or not (cache / package.lower() / version).is_dir():
            self.skipTest(f"needs dotnet and {package} {version} in its package cache")
        (self.root / "Bank.csproj").write_text(
            '<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net10.0</TargetFramework>'
            "<ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable><NuGetAudit>false</NuGetAudit>"
            f'</PropertyGroup><ItemGroup><PackageReference Include="{package}" Version="{version}"/></ItemGroup></Project>')
        (self.root / "Program.cs").write_text(using + self.PROGRAM.replace("CODE", code))
        built = subprocess.run(["dotnet", "build", "--nologo", "-v", "quiet", "-o", "out", "-nodeReuse:false",
                                "-p:UseSharedCompilation=false"], cwd=self.root, text=True, capture_output=True)
        self.assertEqual(built.returncode, 0, built.stdout)
        for safe, shared in ("0", "0"), ("1", "0"), *([("0", "1")] if bank is REDIS else []):
            with self.subTest(safe=safe, shared=shared), patch.dict(os.environ, SAFE=safe, SHARED=shared):
                self.judge(name, address, safe, shared)

    def judge(self, name, address, safe, shared):
        bank = STORES[name]
        run = self.scenario(name, "pass", steps=[
            {"together": [[{"http": "POST /withdraw", "json": {"amount": value}, "take": ["status"]}]
                          for value in ("$0", "$1")], **({"retries": 2} if safe == "1" and bank.retries else {})}, bank.read],
            database={"server": f"$ENV:{name}", "schema": bank.schema, **bank.about,
                      "env": {"ADDRESS": address, "NAME": "{name}"}})
        done = subprocess.run([*run.pop("args")[:5], "dotnet", str(self.root / "out/Bank.dll")],
                              input="[[3, 4, 10]]\n", capture_output=True, timeout=120, **run)
        if shared == "1":
            self.assertIn("two groups use one connection at once", done.stderr)
            return
        self.assertEqual(done.returncode, 0, done.stderr)
        orders = {o["order"]: o["result"] for o in json.loads(done.stdout)[0]["$orders"]}
        lefts = {left for _, _, left in orders.values()}
        self.assertEqual(lefts, {3} if safe == "1" else {3, 6, 7}, orders)
        self.assertEqual({orders[min(orders)][2], orders[max(orders)][2]}, {3}, orders)
