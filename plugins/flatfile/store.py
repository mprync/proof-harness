"""A database in one JSON file, for applications that keep their data that way.

    ["set", KEY, VALUE]    ["delete", KEY]    read: KEY

This is also what `ph plugin new NAME database` copies. Change the functions that start with do_.
"""
from decimal import Decimal
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import sys
import tempfile

NAME = re.compile(r"[A-Za-z0-9_]+")
home = None


def do_open(request):
    global home
    home = Path(request["settings"].get("folder") or tempfile.gettempdir()).resolve(strict=True)
    return {"engine": "flatfile"}


def file(request):
    if not NAME.fullmatch(request["name"]):
        raise ValueError("a name has letters, digits and _")
    return home / f"{request['name']}.json"


def load(request):
    return json.loads(file(request).read_text(encoding="utf-8"), parse_float=Decimal)


def save(request, data):
    """Replace the file as a whole, so nobody ever reads half of it."""
    new = file(request).with_suffix(".new")
    new.write_text(line_of(data), encoding="utf-8")
    os.replace(new, file(request))


def do_create(request):
    file(request).write_text("{}", encoding="utf-8")
    return {}


def do_place(request):
    return {"path": str(file(request))}


def change(data, command, values=()):
    word, key, *rest = [*command, *values] if isinstance(command, list) else [command, *values]
    if word == "set" and len(rest) == 1:
        data[key] = rest[0]
    elif word == "delete" and not rest:
        del data[key]
    else:
        raise ValueError('a statement is ["set", KEY, VALUE] or ["delete", KEY]')


def do_load(request):
    data = load(request)
    change(data, request["entry"])
    save(request, data)
    return {}


def do_reset(request):
    data = load(request)
    for command, values in request["statements"]:
        change(data, command, values)
    save(request, data)
    return {}


def do_read(request):
    return {"value": load(request).get(request["query"]), "one": True}


def do_drop(request):
    file(request).unlink(missing_ok=True)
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
