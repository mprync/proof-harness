"""MongoDB's own protocol, OP_MSG. Commands are JSON and their values keep MongoDB's types (see db_bson)."""
from base64 import b64decode
from hashlib import md5
from itertools import count
import json
import struct
import time
import unicodedata

if __package__:
    from .db_bson import decode, encode
    from .db_scram import Scram
    from .db_store import Found, Frames, Request, Store, for_application, options
    from .db_unread import LIMIT
    from .db_wire import need
else:
    from db_bson import decode, encode
    from db_scram import Scram
    from db_store import Found, Frames, Request, Store, for_application, options
    from db_unread import LIMIT
    from db_wire import need

READS = {"find", "aggregate", "count", "distinct", "listCollections", "listIndexes", "collStats", "dbStats"}


# Commands that no other connection can notice, such as those that sign in or watch the server.
PRIVATE = {"hello", "isMaster", "ismaster", "ping", "saslStart", "saslContinue", "endSessions", "refreshSessions",
           "startSession", "killCursors", "buildInfo", "buildinfo", "getParameter", "connectionStatus", "logout"}
QUERY, COMPRESSED, MESSAGE = 2004, 2012, 2013


class MongoOrder(Frames):
    TRANSACTIONS = {}  # The connection that began each open transaction. Another one may end it.

    def request_size(self, data):
        size = struct.unpack_from("<i", data)[0] if len(data) >= 16 else 0
        return size if 16 < size <= len(data) else None

    answer_size = request_size

    @property
    def open(self):
        return self in self.TRANSACTIONS.values()

    def request(self, data):
        number, kind = struct.unpack_from("<i4xi", data, 4)
        need(kind != COMPRESSED, "together cannot read compressed requests: leave compressors out of the address")
        if kind == QUERY:
            return Request(data, number=number)  # Old clients greet the server this way.
        need(kind == MESSAGE, f"together cannot order a MongoDB message of type {kind}")
        flags, command = message(data)
        need(not flags & 2, "together cannot order a write that asks for no answer: use a write concern of 1 or more")
        name = next(iter(command))
        session = str(command.get("lsid"))
        if command.get("startTransaction"):
            self.TRANSACTIONS[session] = self
        ends = session if name in ("commitTransaction", "abortTransaction") else None
        target = command[name] if isinstance(command[name], str) else ""
        return Request(data, None if name in PRIVATE else f"{name} {target}".encode(), number=number, session=session, ends=ends,
                       several=several(name, command))

    def match(self, answer):
        number = struct.unpack_from("<i", answer, 8)[0]
        found = next((request for request in self.sent if request.number == number), None)
        if found:
            self.sent.remove(found)
        return found  # A server that is being watched repeats its answer.

    def refused(self, request, answer):
        if request.kind is None:
            return False
        reply = message(answer)[1]
        problems = [reply, *reply.get("writeErrors", ())]
        if request.ends or "TransientTransactionError" in reply.get("errorLabels", ()):
            self.TRANSACTIONS.pop(request.session, None)
        return any(problem.get("code") == 112 for problem in problems)


def several(name, command):
    """What the server does one by one in this command, unless a transaction holds it together."""
    changes = [change for part in ("documents", "updates", "deletes", "ops") for change in command.get(part, ())]
    if command.get("autocommit") is False:
        return None
    if name in ("insert", "update", "delete", "bulkWrite"):
        many = len(changes) > 1 or name != "insert" and any(change.get("multi") or change.get("limit") == 0 for change in changes)
        return f"the documents of one {name} command" if many else None
    writes = name == "aggregate" and any(stage.keys() & {"$merge", "$out"} for stage in command.get("pipeline", ()))
    return "a pipeline that writes documents" if writes or name == "mapReduce" else None


def message(data):
    """The flags and the command or reply of an OP_MSG, with the lists of documents that came beside it."""
    flags, = struct.unpack_from("<I", data, 16)
    at, end, command, lists = 20, len(data) - (4 if flags & 1 else 0), None, {}
    while at < end:
        size, = struct.unpack_from("<i", data, at + 1)
        need(size > 4, "invalid MongoDB message")
        if data[at] == 0:
            command = decode(data[at + 1:at + 1 + size])
        else:
            name, _, documents = data[at + 5:at + 1 + size].partition(b"\0")
            found = lists.setdefault(name.decode(), [])
            while documents:
                part = struct.unpack_from("<i", documents)[0]
                need(part > 4, "invalid MongoDB message")
                found.append(decode(documents[:part]))
                documents = documents[part:]
        at += 1 + size
    need(command is not None, "invalid MongoDB message")
    return flags, {**command, **lists}


class Mongo(Store):
    SCHEMES, PORT, Order = ("mongodb",), 27017, MongoOrder

    @staticmethod
    def encrypted(address):
        return "true" in (options(address).get("tls"), options(address).get("ssl"))

    @staticmethod
    def place(address, name):
        """The user belongs to another database, and a replica set would send the application round the proxy."""
        signs_in = {"authSource": source(address)} if address.user else {}
        return address.but(path=name, query=for_application(address, directConnection="true", **signs_in))

    def start(self):
        self.ids, self.name = count(1), self.address.path or "admin"
        if self.address.user:
            self.sign_in(source(self.address))

    def sign_in(self, database):
        user, password = self.address.user, self.address.password
        offered = self.command({"hello": 1, "saslSupportedMechs": f"{database}.{user}"}, database).get("saslSupportedMechs", [])
        if "SCRAM-SHA-256" in offered or not offered:
            name, scram = "SCRAM-SHA-256", Scram("sha256", user, unicodedata.normalize("NFKC", password).encode())
        else:
            need("SCRAM-SHA-1" in offered, "the server offers no supported sign-in method: use SCRAM-SHA-256")
            digest = md5(f"{user}:mongo:{password}".encode(), usedforsecurity=False).hexdigest()
            name, scram = "SCRAM-SHA-1", Scram("sha1", user, digest.encode())
        reply = self.command({"saslStart": 1, "mechanism": name, "payload": scram.first()}, database)
        reply = self.sasl(reply, scram.answer(payload(reply)), database)
        scram.verify(payload(reply))
        while not reply["done"]:
            reply = self.sasl(reply, b"", database)

    def sasl(self, reply, data, database):
        return self.command({"saslContinue": 1, "conversationId": reply["conversationId"], "payload": data}, database)

    def command(self, command, database=None):
        need(isinstance(command, dict) and command, "expected a MongoDB command, such as {\"find\": \"accounts\"}")
        need("$db" not in command, "a command cannot name another database")
        body = b"\0\0\0\0\0" + encode({**command, "$db": database or self.name})
        number = next(self.ids)
        self.wire.send(struct.pack("<iiii", len(body) + 16, number, 0, 2013) + body)
        size, _, answers, kind = struct.unpack("<iiii", self.wire.read(16))
        need(21 <= size <= 1 << 26, "invalid MongoDB message")
        body = self.wire.read(size - 16)
        need(kind == 2013 and answers == number and body[:5] == b"\0\0\0\0\0", "unexpected MongoDB message")
        reply = decode(body[5:])
        problems = [reply] if reply.get("ok") != 1 else [*reply.get("writeErrors", ()),
                                                         *filter(None, [reply.get("writeConcernError")])]
        if problems:
            need(False, f"MongoDB {problems[0].get('codeName') or problems[0].get('code')}: {problems[0].get('errmsg')}")
        return reply

    def run(self, command, *rest):
        need(not rest, "a MongoDB command is one JSON object")
        self.command(command)

    def read(self, command):
        name = next(iter(command), None) if isinstance(command, dict) else None
        need(name in READS, "a read must be one of these commands: " + ", ".join(sorted(READS)))
        need(name != "aggregate" or not any({"$out", "$merge"} & stage.keys() for stage in command.get("pipeline", ())),
             "a read cannot write: remove $out or $merge")
        if name == "aggregate":
            command = {"cursor": {}, **command}
        reply = self.command(command)
        if "cursor" not in reply:
            return Found({key: value for key, value in reply.items()
                          if key not in ("ok", "$clusterTime", "operationTime")})
        rows, cursor = reply["cursor"]["firstBatch"], reply["cursor"]
        while cursor["id"]:
            cursor = self.command({"getMore": {"$numberLong": cursor["id"]}, "collection": cursor["ns"].partition(".")[2]})["cursor"]
            rows += cursor["nextBatch"]
        return Found(rows, listed=True)

    def state(self, skip):
        """See db_unread.Unread. The same goes for views()."""
        listed = self.command({"listCollections": 1, "nameOnly": True, "filter": {"type": "collection"}})["cursor"]["firstBatch"]
        names = [each["name"] for each in listed if each["name"] not in skip and not each["name"].startswith("system.")]
        found = {name: None if self.command({"count": name})["n"] > LIMIT else 0 for name in names}
        small = [name for name in names if found[name] is not None]
        # An open transaction would keep this waiting.
        return {**found, **(self.command({"dbHash": 1, "collections": small, "maxTimeMS": 1000})["collections"] if small else {})}

    def views(self):
        listed = self.command({"listCollections": 1, "filter": {"type": "view"}})["cursor"]["firstBatch"]
        return [(each["name"], json.dumps(each["options"], default=str)) for each in listed]

    def waiting(self):
        """Requests that wait for a lock, or that MongoDB repeats inside while a transaction holds the document."""
        found = self.command({"aggregate": 1, "cursor": {}, "pipeline": [
            {"$currentOp": {"allUsers": True}},
            {"$match": {"active": True, "ns": {"$regularExpression": {"pattern": f"^{self.name}\\.", "options": ""}},
                        "$or": [{"waitingForLock": True}, {"writeConflicts": {"$gt": 0}}]}},
            {"$count": "n"}]}, "admin")["cursor"]["firstBatch"]
        return found[0]["n"] if found else 0

    def names(self):
        """A replica set that has just started takes a moment to choose the server that accepts writes."""
        for _ in range(100):
            if self.command({"hello": 1}, "admin").get("isWritablePrimary"):
                return ["mongodb"]
            time.sleep(0.1)
        need(False, "this server is not the primary of its replica set, so it accepts no writes")

    @staticmethod
    def create(admin, name):
        """MongoDB creates a database with its first document. Nothing may be there before."""
        need(not admin.command({"listCollections": 1}, name)["cursor"]["firstBatch"], "the private database already exists")

    @staticmethod
    def drop(admin, name):
        admin.command({"dropDatabase": 1}, name)


def source(address):
    return options(address).get("authSource") or address.path or "admin"


def payload(reply):
    return b64decode(reply["payload"]["$binary"]["base64"])
