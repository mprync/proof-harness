"""Memcached's text protocol. The server has no names of its own, so a run needs the whole of an empty one."""
from base64 import b64decode, b64encode
from decimal import Decimal
import json
import re
from secrets import token_hex
import socket
import sys
from time import monotonic, sleep
from urllib.parse import unquote_to_bytes

STORE = {b"set", b"add", b"replace", b"append", b"prepend", b"cas", b"ms"}  # A block of data follows these.
PRIVATE = {b"version", b"verbosity", b"mn"}  # Nobody else can notice these.
LINE = b"\r\n"
NUMBER = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
server = None


def need(condition, problem):
    if not condition:
        raise ValueError(problem)


class Server:
    def __init__(self, about):
        try:
            self.stream = socket.create_connection((about["host"], about["port"]), 15)
        except OSError as exc:
            raise ValueError(f"could not reach the server: {exc.strerror or 'timed out'}") from None
        self.about = about
        self.stream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.input = self.stream.makefile("rb")
        if about["user"]:
            # The key is not used. A server that asks for a password reads it from the first value.
            self.run("set", "auth", 0, 0, f"{about['user']} {about['password']}")

    def ask(self, *parts):
        """One request in the protocol's own words. The value of a command that stores one comes last."""
        line, block = list(map(word, parts)), b""
        if line[0] in STORE:
            block = line.pop() + LINE
            line.insert(2 if line[0] == b"ms" else 4, b"%d" % (len(block) - 2))
        need(all(part and not set(part) & set(b" \r\n\0") for part in line), "a Memcached key has no spaces")
        try:
            self.stream.sendall(b" ".join(line) + LINE + block)
        except OSError:
            raise ValueError("the server closed the connection") from None
        return self.line()

    def line(self):
        try:
            line = self.input.readline()
        except OSError:
            raise ValueError("the server did not answer in time") from None
        need(line.endswith(b"\n"), "the server closed the connection")
        need(line.split()[:1] not in ([b"ERROR"], [b"CLIENT_ERROR"], [b"SERVER_ERROR"]), line.decode(errors="replace").strip())
        return line.rstrip(LINE)

    def block(self, size):
        data = self.input.read(size + 2)
        need(len(data) == size + 2, "the server closed the connection")
        return data[:-2]

    def run(self, *command):
        done = self.ask(*command).split(b" ")[0]
        need(done in (b"STORED", b"DELETED", b"TOUCHED", b"OK", b"HD") or done.isdigit(), f"it did not {command[0]}: {done.decode()}")

    def values(self, *command):
        line, found = self.ask(*command), {}
        while line != b"END":
            _, key, _, size = line.split(b" ")
            found[key.decode()] = self.block(int(size))
            line = self.line()
        return [found.get(key) for key in command[1:]]

    def meta(self, *command):
        """The flags by their letter, such as t for the seconds that are left, and v for the value."""
        kind, *flags = self.ask(*command).split(b" ")
        if kind == b"EN":
            return None
        need(kind in (b"HD", b"VA"), "unexpected answer")
        found = {"v": shown(self.block(int(flags.pop(0))))} if kind == b"VA" else {}
        return {**found, **{flag[:1].decode(): shown(flag[1:]) for flag in flags}}


def word(value):
    if isinstance(value, bytes):
        return value
    if isinstance(value, dict):
        need(value.keys() == {"$base64"}, 'a word is text, a number or {"$base64": ...}')
        return b64decode(value["$base64"], validate=True)
    need(type(value) in (str, int, Decimal), "a word is text or a number")
    return (format(value, "f") if type(value) is Decimal else str(value)).encode()


def shown(raw):
    """Text that spells a number is that number, because Memcached stores numbers as text."""
    try:
        text = raw.decode()
    except UnicodeDecodeError:
        return {"$base64": b64encode(raw).decode()}
    if NUMBER.fullmatch(text) and text != "-0":
        return Decimal(text) if "." in text else int(text) if abs(int(text)) < 2**63 else text
    return text


def do_open(request):
    global server
    server = Server(request["server"])
    return {"engine": "memcached", "version": server.ask("version").decode().removeprefix("VERSION ")}


def keys():
    """What the server holds. The answer ends with END and nothing else."""
    deadline = monotonic() + 10
    # It lists for one connection at a time.
    while (said := server.ask("lru_crawler", "metadump", "all")).startswith(b"BUSY") and monotonic() < deadline:
        sleep(0.01)
    need(said == b"OK", "the server is busy")
    return list(iter(server.line, b"END"))


def do_create(request):
    need(not keys(), "the server is not empty, so it cannot be used")
    return {}


def do_place(request):
    about = server.about
    host, port = ("127.0.0.1", request["port"]) if "port" in request else (about["host"], about["port"])
    return {"url": f"memcached://{host}:{port}", "host": host, "port": str(port), "user": about["user"], "password": about["password"]}


def do_load(request):
    entry = request["entry"]
    commands = json.loads(entry, parse_float=Decimal) if isinstance(entry, str) else [entry]
    need(isinstance(commands, list) and all(isinstance(command, list) and command for command in commands),
         "a schema file holds a JSON list of commands")
    for command in commands:
        server.run(*command)
    return {}


def do_reset(request):
    for command, values in request["statements"]:
        server.run(*(command if isinstance(command, list) else [command]), *values)
    return {}


def do_read(request):
    command = request["query"]
    need(isinstance(command, list) and len(command) > 1 and command[0] in ("get", "mg"),
         'a read is a command, such as ["get", "KEY"] or ["mg", "KEY", "v", "f", "t"]')
    if command[0] == "mg":
        return {"value": server.meta(*command)}
    values = server.values(*command)
    if len(values) == 1:
        return {"base64": None if values[0] is None else b64encode(values[0]).decode()}
    return {"value": [None if value is None else shown(value) for value in values], "one": True}


def do_drop(request):
    # An item of the last moments can outlive flush_all, so each one that the server lists is deleted too.
    for entry in keys():
        server.ask("delete", unquote_to_bytes(entry.split()[0].removeprefix(b"key=")))
    server.run("flush_all")
    return {}


def do_waiting(request):
    return {"count": 0}


def do_asked(request):
    data = b64decode(request["data"])
    need(data[0] != 0x80, "together cannot read Memcached's binary protocol: use the text protocol in the client")
    end = data.find(LINE) + 2
    parts = data[:end - 2].split() if end >= 2 else []
    if parts and parts[0] in STORE:
        end += int(parts[2 if parts[0] == b"ms" else 4]) + 2
    if not 2 <= end <= len(data):
        return {"size": None, "kind": None}
    name = parts[0] if parts else b""
    meta = len(name) == 2 and name[:1] == b"m"
    need(parts[-1:] != [b"noreply"] and not (meta and any(part[:1] == b"q" for part in parts[2:])),
         "together cannot order a Memcached request that asks for no answer")
    need(name not in (b"watch", b"stats", b"lru_crawler"), f"together cannot order Memcached's {name.decode()}")
    kind = b" ".join([name, re.sub(rb"[^A-Za-z_]+", b"", b" ".join(parts[1:2]))[:24]])
    return {"size": end, "kind": None if name in PRIVATE else kind.decode(errors="replace"),
            "several": name in (b"get", b"gets", b"gat", b"gats") and len(parts) > (2 if name[:2] == b"ge" else 3)}


def do_told(request):
    data, at, size = b64decode(request["data"]), 0, None
    while (end := data.find(LINE, at) + 2) >= 2:
        parts = data[at:end].split()
        value = parts[:1] == [b"VALUE"]
        if value or parts[:1] == [b"VA"]:
            end += int(parts[3 if value else 1]) + 2
        if not value:
            size = end if end <= len(data) else None
            break
        at = end
    # Applications use add as a lock and try again until it is free.
    refused = b64decode(request["request"]).startswith(b"add ") and data[:size] == b"NOT_STORED\r\n"
    return {"size": size, "refused": refused, "open": False}


def answer(request):
    return globals()["do_" + request["do"]](request)


def line_of(message):
    """JSON with every digit of a decimal, which json alone would refuse."""
    mark = token_hex(8)
    return re.sub(f'"{mark}([^"]*)"', r"\1", json.dumps(message, default=lambda number: f"{mark}{number:f}"))


if __name__ == "__main__":
    for line in sys.stdin:
        request = json.loads(line, parse_float=Decimal)
        try:
            told = {"ok": answer(request)}
        except Exception as problem:
            told = {"error": str(problem)}
        print(line_of({"id": request["id"], **told}), flush=True)
