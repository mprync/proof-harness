"""Redis' own protocol, RESP3, for Redis 6 or later, Valkey and servers like them.

Redis has no private databases. A run gets its own user, whom the server keeps to keys and channels that
start with the run's name, or the whole of an empty server.
"""
from base64 import b64decode
from fnmatch import fnmatchcase
from hashlib import sha256
import re

if __package__:
    from .db_store import Found, Frames, Request, Store, Text, for_application, shown
    from .db_unread import LIMIT
    from .db_wire import DatabaseError, need, words
    from .observe import scalar
else:
    from db_store import Found, Frames, Request, Store, Text, for_application, shown
    from db_unread import LIMIT
    from db_wire import DatabaseError, need, words
    from observe import scalar


# What would reach another user's data, the server itself or a database that nobody clears afterwards.
RIGHTS = ("+@all", "-@admin", "-@dangerous", "-function", "-script|flush", "-select", "+select|0", "+info", "+keys",
          "+sort", "+client|list")

LOGGED, SHOWN = 1000, 5  # Of what the server refused.

# Commands that change only their own connection. After MULTI every command waits for EXEC.
PRIVATE = {b"AUTH", b"HELLO", b"PING", b"ECHO", b"SELECT", b"QUIT", b"RESET", b"MULTI", b"DISCARD", b"UNWATCH", b"INFO",
           b"COMMAND", b"CLIENT", b"READONLY", b"READWRITE", b"ASKING", b"TIME", b"CLUSTER", b"ROLE"}
LISTEN = {b"SUBSCRIBE", b"PSUBSCRIBE", b"SSUBSCRIBE", b"MONITOR"}


class RedisOrder(Frames):
    listening = False

    def request_size(self, data):
        if data[:1] == b"*":
            return size(data)
        end = data.find(b"\r\n")
        return end + 2 if end >= 0 else None

    def request(self, data):
        parts = spoken(data)
        name = parts[0].upper() if parts else b""
        self.listening |= name in LISTEN
        need(name != b"CLIENT" or parts[1].upper() != b"REPLY", "together cannot order CLIENT REPLY, which hides answers")
        queued, self.open = self.open, name == b"MULTI" or self.open and name not in (b"EXEC", b"DISCARD", b"RESET")
        private = self.listening or name in PRIVATE or queued and name != b"EXEC"
        lock = name == b"SETNX" or name == b"SET" and b"NX" in [part.upper() for part in parts[3:]]
        return Request(data, None if private else name + b" " + words(b" ".join(parts[1:2])), lock=lock)

    def answer_size(self, data):
        return size(data)

    def match(self, answer):
        if not self.listening and answer[:1] != b">":
            return super().match(answer)
        need(self.idle or b"message\r\n" not in answer[:32],
             "together cannot order what a subscriber receives, because it answers no request")
        return None

    def refused(self, request, answer):
        return request.lock and answer[:3] in (b"$-1", b"*-1", b"_\r\n", b":0\r")


def size(data, at=0):
    """Where the message that starts here ends, or None if it is not all there."""
    end = data.find(b"\r\n", at)
    if end < 0:
        return None
    kind, rest = data[at:at + 1], data[at + 1:end]
    at = end + 2
    if kind in b"$=!":
        at += int(rest) + 2 if rest != b"-1" else 0
        return at if at <= len(data) else None
    need(kind in b"+-:,(#_*~>%|", "invalid Redis message")
    if kind in b"*~>%|":
        for _ in range(int(rest) * (2 if kind in b"%|" else 1)):
            at = size(data, at)
            if at is None:
                return None
        return size(data, at) if kind == b"|" else at
    return at


def spoken(data):
    """The parts of a command, whether a client or a person at a terminal wrote it."""
    if data[:1] != b"*":
        return data.split()
    parts, at = [], data.index(b"\r\n") + 2
    while at < len(data):
        end = data.index(b"\r\n", at)
        length, at = int(data[at + 1:end]), end + 2
        parts.append(data[at:at + length])
        at += length + 2
    return parts


def argument(value):
    if isinstance(value, dict):
        need(value.keys() == {"$base64"}, 'a Redis argument is text, a number or {"$base64": ...}')
        return b64decode(value["$base64"], validate=True)
    if type(value) is bool or value is None:
        need(False, "a Redis argument is text or a number")
    return scalar(value).encode()


class Redis(Store):
    SCHEMES, PORT, Order = ("redis", "rediss"), 6379, RedisOrder
    WHOLE = "may"

    def start(self):
        sign_in = [self.address.user or "default", self.address.password] if self.address.password else []
        # Without version 3, Redis cannot tell a map from a list or a number from text.
        self.command("HELLO", 3, *(["AUTH", *sign_in] if sign_in else []))
        self.name = self.address.area

    def command(self, *parts):
        parts = [part if isinstance(part, bytes) else argument(part) for part in parts]
        self.wire.send(b"*%d\r\n" % len(parts) + b"".join(b"$%d\r\n%s\r\n" % (len(p), p) for p in parts))
        reply = self.reply()
        while isinstance(reply, Push):
            reply = self.reply()
        if isinstance(reply, DatabaseError):
            raise reply
        return reply

    def reply(self):
        line = self.wire.line()
        kind, rest = line[:1], line[1:]
        if kind in b"$=":
            if rest == b"-1":
                return None
            text = self.wire.read(int(rest) + 2)[:-2]
            return text[4:] if kind == b"=" else text
        if kind in b"*~>%|":
            if rest == b"-1":
                return None
            items = [self.reply() for _ in range(int(rest) * (2 if kind in b"%|" else 1))]
            for item in items:
                if isinstance(item, DatabaseError):
                    return item
            if kind == b"~":
                return sorted(items, key=repr)  # A set has no order, so the server may give any.
            if kind == b"|":
                return self.reply()  # Attributes say something about the answer that follows.
            return Push(items) if kind == b">" else dict(zip(items[::2], items[1::2])) if kind == b"%" else items
        if kind in b"-!":
            text = self.wire.read(int(rest) + 2)[:-2] if kind == b"!" else rest
            return DatabaseError("Redis " + text.decode(errors="replace"))
        need(kind in b"+:,(#_", "invalid Redis answer")
        return {b"+": lambda: rest, b":": lambda: int(rest), b"(": lambda: int(rest), b"_": lambda: None,
                b"#": lambda: rest == b"t", b",": lambda: float(rest)}[kind]()

    def run(self, *command):
        if [str(part).upper() for part in command[:2]] in (["FLUSHDB"], ["FLUSHALL"]) and self.name:
            return self.clear(self, self.name)
        return self.command(*command)

    def read(self, command):
        need(isinstance(command, list) and command and isinstance(command[0], str),
             'a Redis read is a command, such as ["GET", "{name}:balance"]')
        about = self.command("COMMAND", "INFO", command[0])[0]
        need(about and b"readonly" in about[2], f"{command[0]} can write, so it cannot be a read")
        found = self.run(*command)
        return Text(found) if isinstance(found, bytes) else Found(shown(found))

    def state(self, skip):
        """See db_unread.Unread."""
        if skip:
            return {}
        keys, cursor = set(), 0
        while cursor != b"0" and len(keys) <= LIMIT:
            cursor, more = self.command("SCAN", cursor, "MATCH", self.name + "*", "COUNT", LIMIT)
            keys |= set(more)
        if len(keys) > LIMIT:
            return {"the keys of this run": None}
        return {key.decode(errors="replace"): sha256(self.command("DUMP", key) or b"").hexdigest() for key in keys}

    @staticmethod
    def reads(name, commands):
        return any(name == part or fnmatchcase(name, part) for command in commands for part in map(str, command))

    def waiting(self):
        """Requests such as BLPOP, which wait until another client writes."""
        clients = self.command("CLIENT", "LIST").decode().splitlines()
        fields = [dict(field.partition("=")[::2] for field in client.split(" ")) for client in clients]
        return sum("b" in client["flags"] and (self.address.whole or client["user"] == self.name) for client in fields)

    def names(self):
        info = self.command("INFO", "server")
        return ["valkey", "redis"] if b"server_name:valkey" in info else ["redis"]

    @classmethod
    def place(cls, address, name):
        if address.whole:
            return address.but(area="", query=for_application(address))
        return address.but(area=name, path="0", user=name, password=password(address, name), query=for_application(address))

    @staticmethod
    def create(admin, name):
        if admin.address.whole:
            need(b"\ndb" not in admin.command("INFO", "keyspace"), 'the server is not empty, so "whole" cannot be used')
        else:
            admin.command("ACL", "SETUSER", name, "reset", "on", ">" + password(admin.address, name), f"~{name}*",
                          f"&{name}*", *RIGHTS)

    @classmethod
    def drop(cls, admin, name):
        if admin.address.whole:
            admin.command("FLUSHALL", "SYNC")
            admin.command("FUNCTION", "FLUSH", "SYNC")
        else:
            # The application may have moved or copied a key to another database.
            for number in re.findall(rb"\ndb(\d+)", admin.command("INFO", "keyspace")):
                admin.command("SELECT", number)
                cls.clear(admin, name)
            refused = sorted({f"{entry[b'reason'].decode()} {entry[b'object'].decode(errors='replace').replace(name, '{name}')}".removesuffix(" ")
                              for entry in admin.command("ACL", "LOG", LOGGED)
                              if entry[b"username"] == name.encode() and entry[b"reason"] != b"auth"})
            admin.command("ACL", "DELUSER", name)
            if refused:
                more = f" and {len(refused) - SHOWN} more" if len(refused) > SHOWN else ""
                return (f"Redis refused what the application tried outside its prefix or on the whole server: {', '.join(refused[:SHOWN])}"
                        f"{more}. Its own server may allow this")

    @staticmethod
    def clear(session, name):
        cursor = None
        while cursor != b"0":
            cursor, keys = session.command("SCAN", cursor or 0, "MATCH", name + "*", "COUNT", 1000)
            if keys:
                session.command("UNLINK", *keys)


def password(address, name):
    """The keeper and the run both know it, and nobody else on the server does."""
    return sha256(f"{address.password}:{name}".encode()).hexdigest()


class Push(list):
    """A message that answers no command."""
