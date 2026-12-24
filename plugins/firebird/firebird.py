"""Firebird, through its own protocol and without a client library. A run has a database file of its own on the server."""
from decimal import Decimal
import json
from pathlib import PurePosixPath
import re
from secrets import token_hex
import sys
from urllib.parse import quote

from wire import COMMIT, DROP, Connection, Refused, need

NAME = re.compile(r"[A-Za-z0-9_]+")
READ, WRITE = (8, 2, 6), (9, 15, 17, 6, 21, 4, 10, 0, 0, 0)  # Only what is committed; and a lock that is waited for 10 seconds.
WORDS = re.compile(r"""'(?:[^']|'')*'|"[^"]*"|--[^\n]*|/\*.*?\*/|\s+|\w+|.""", re.S)
server, sessions = None, {}


def path(name):
    need(NAME.fullmatch(name), "a name has letters, digits and _")
    return str(PurePosixPath("/", server["path"] or "tmp", f"{name}.fdb"))


def session(request):
    name = request["name"]
    if name not in sessions:
        sessions[name] = Connection(server, path(name))
    return sessions[name]


def leave(name):
    if name in sessions:
        sessions.pop(name).close()


def do_open(request):
    global server
    server = request["server"]
    need(server["user"].isascii(), "a user name has only ASCII letters")
    make("proof_harness_" + token_hex(8), DROP)  # Only this proves that the address may do what a run needs.
    return {"engine": "firebird"}


def make(name, *then):
    made = Connection(server, path(name), create=True)
    try:
        for operation in then:
            made.ask(operation, made.database)
    finally:
        made.close()


def do_create(request):
    make(request["name"])
    return {}


def do_place(request):
    file = path(request["name"])
    user, password = quote(server["user"], safe=""), quote(server["password"], safe="")
    host, port = server["host"], str(server["port"])
    return {"url": f"firebird://{user}:{password}@{host}:{port}/{quote(file)}", "path": file, "host": host, "port": port,
            "user": server["user"], "password": server["password"]}


def statements(text):
    """The statements of a schema file. SET TERM changes what ends one, as in Firebird's own tools."""
    end, found = ";", ""
    for word in WORDS.findall(text):
        if word.startswith(("--", "/*")):
            continue
        found += word
        if found.endswith(end) and not word.startswith(("'", '"')):
            found = found[:-len(end)].strip()
            if change := re.fullmatch(r"SET\s+TERM\s+(\S+)", found, re.I):
                end = change[1]
            elif found:
                yield found
            found = ""
    if found.strip():
        yield found.strip()


def change(request, work):
    """All of it, or an error and nothing."""
    own = session(request)
    try:
        transaction = own.begin(*WRITE)
        for text, values in work:
            own.run(transaction, text, values)
        own.ask(COMMIT, transaction)
    except ValueError:
        leave(request["name"])  # The server undoes what was not committed.
        raise


def do_load(request):
    need(isinstance(request["entry"], str), "a schema is text in SQL")
    for text in statements(request["entry"]):
        change(request, [(text, ())])  # A table can be used once it is committed.
    return {}


def do_reset(request):
    change(request, request["statements"])
    return {}


def do_read(request):
    own = session(request)
    try:
        transaction = own.begin(*READ)
        rows = own.run(transaction, request["query"])
        own.ask(COMMIT, transaction)
    except ValueError:
        leave(request["name"])
        raise
    return {"value": rows}


def do_drop(request):
    name = request["name"]
    leave(name)
    try:
        own = Connection(server, path(name))
    except Refused as refused:
        if refused.missing:
            return {}
        raise
    try:
        transaction = own.begin(*WRITE)
        own.run(transaction, "DELETE FROM MON$ATTACHMENTS WHERE MON$ATTACHMENT_ID <> CURRENT_CONNECTION")
        own.ask(COMMIT, transaction)
        own.ask(DROP, own.database)
    finally:
        own.close()
    return {}


def line_of(message):
    """JSON with every digit of a decimal, which json alone would refuse."""
    mark = token_hex(8)
    return re.sub(f'"{mark}([^"]*)"', r"\1", json.dumps(message, default=lambda number: f"{mark}{number:f}"))


def answer(request):
    return globals()["do_" + request["do"]](request)


if __name__ == "__main__":
    for line in sys.stdin:
        request = json.loads(line, parse_float=Decimal)
        try:
            told = {"ok": answer(request)}
        except Exception as problem:
            told = {"error": str(problem) or type(problem).__name__}
        print(line_of({"id": request["id"], **told}), flush=True)
