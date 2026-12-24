"""Any other database, through its own client program.

A scenario names the commands, each a list of arguments: `create` and `drop` make and remove the private database
{name}, `run` executes statements and `read` answers one. {dir} is a private folder, enough by itself for a
database that is a file. A statement takes the place of {sql}, or arrives on standard input. No shell is involved.
"""
from copy import copy
from decimal import Decimal
import json
import os
from pathlib import Path
import re
from shutil import rmtree
import subprocess

if __package__:
    from .db_store import Found
    from .db_wire import DatabaseError, bound, need
    from .folders import place as parent
    from .manifest import parse_value
else:
    from db_store import Found
    from db_wire import DatabaseError, bound, need
    from folders import place as parent
    from manifest import parse_value

QUOTED = r"""'(?:[^']|'')*'|"[^"]*"|`[^`]*`"""
NUMBER = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
SECRET = re.compile("(?i)pass|secret|token|key")
FIELD = re.compile(r'(?:"((?:[^"]|"")*)"|([^",\r\n]*))(,|\r?\n|$)')
COMMANDS = "create", "run", "read", "drop"
WRONG = "ph checks that a wrong statement fails"


class Place:
    """Stands where a server has its address: the commands, and the private database {name} that they reach."""

    engine, host, password, whole, area = "command", None, "", False, ""

    def __init__(self, spec):
        self.client, self.commands, self.output = Command, spec, spec.get("output", "json")
        self.cleared = set()  # Names whose `create` failed, so there is nothing left to drop.
        self.trusted = False  # True once the client has shown that it notices a wrong statement.

    def at(self, name):
        place = copy(self)
        place.area, place.folder = name, Path(parent(), name)
        return place

    def name(self, engine):
        """The commands say what they reach. Nobody asks the database what it is."""

    def loopback(self):
        return True

    def values(self, port=None):
        return {"name": self.area, "dir": str(self.folder)}


class Command:
    """One database. Each call starts the client program and waits for it to end."""

    WHOLE, Order, identity = "never", None, None
    FIELDS = {*COMMANDS, "output"}
    locate = Place

    def __init__(self, address, timeout=20):
        self.address, self.timeout = address, timeout

    @staticmethod
    def accepts(spec):
        used = {name: spec[name] for name in COMMANDS if name in spec}
        for name, command in used.items():
            need(isinstance(command, list) and command and all(isinstance(part, str) and part for part in command),
                 f"{name} must be a command, as a list of its arguments")
        need({"run", "read"} <= used.keys(), "a database behind a client program needs the commands run and read")
        need(("create" in used) == ("drop" in used), "create and drop belong together")
        marks = ("{name}", "{dir}") if "create" in used else ("{dir}",)
        for name, command in used.items():
            need(any(mark in part for part in command for mark in marks),
                 f"{name} must use {' or '.join(marks)}, or it could reach a database that is not private to the run")
        need(spec.get("output", "json") in OUTPUTS, "output must be " + " or ".join(OUTPUTS))

    @staticmethod
    def place(address, name):
        return address.at(name)

    def names(self):
        return [self.address.engine]

    @staticmethod
    def create(admin, name):
        made = Command(admin.address.at(name), admin.timeout)
        made.address.folder.mkdir(mode=0o700)
        try:
            made.call("create")
        except DatabaseError as problem:
            admin.address.cleared.add(name)
            try:
                made.call("drop")  # It may have made half of the database.
            except DatabaseError as exc:
                raise DatabaseError(f"{problem}, and then {exc}. Look for {name}") from None
            finally:
                rmtree(made.address.folder)
            raise
        if not admin.address.trusted:
            made.notices(WRONG)
            admin.address.trusted = True

    def notices(self, wrong):
        """Refuse a client that hides a failure, because a `reset` that did nothing would go unseen."""
        for name, act in ("run", self.script), ("read", self.read):
            try:
                act(wrong)
            except DatabaseError:
                continue
            need(False, f"{name} reports success for a statement that is wrong: use the option of the client that ends "
                        "it with an error, or write its complaint to standard error")

    @staticmethod
    def drop(admin, name):
        if name not in admin.address.cleared:
            made = Command(admin.address.at(name), admin.timeout)
            made.call("drop")
            rmtree(made.address.folder, ignore_errors=True)
            need(not made.address.folder.exists(), "the private folder of a run could not be removed")

    def call(self, name, sql=None):
        """What one command printed. A scenario may leave out create and drop."""
        command = self.address.commands.get(name)
        if command is None:
            return b""
        values = {**self.address.values(), "sql": sql}
        # One pass, so nothing inside the statement is filled in. {sql} means nothing where there is no statement.
        fields = r"\{(name|dir)\}" if sql is None else r"\{(name|dir|sql)\}"
        argv = [re.sub(fields, lambda field: values[field[1]], part) for part in command]
        given = b"" if sql is None or self.argument(name) else sql.encode()
        try:
            client = subprocess.run(argv, input=given, capture_output=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise DatabaseError(f"{name} did not finish within {self.timeout} seconds") from None
        except (OSError, ValueError) as exc:
            raise DatabaseError(f"{name} could not start {command[0]}: {getattr(exc, 'strerror', exc)}") from None
        # Several clients report a refused statement and still end well, so any complaint counts.
        problem = shown(client.stderr) or (f"exit {client.returncode}" if client.returncode else "")
        need(not problem, f"{name} failed: {problem}")
        return client.stdout

    def argument(self, name):
        """True if the command takes its statement as an argument."""
        return any("{sql}" in part for part in self.address.commands[name])

    def statement(self, name, sql, args):
        """The text for one command. On standard input every statement ends with a semicolon."""
        text = bound(sql, args, QUOTED, literal).rstrip()
        # On a line of its own, because the statement may end with a comment.
        return text if self.argument(name) else text + ("\n" if text.endswith(";") else "\n;\n")

    def script(self, entry):
        """The text of a file, a statement, or a list of a statement and its values."""
        need(isinstance(entry, (str, list)), "a statement is text, or a list of the text and its values")
        sql, *args = entry if isinstance(entry, list) else [entry]
        self.apply([(sql, args)])

    def apply(self, statements):
        """All in one call, unless each statement has to be an argument."""
        texts = [self.statement("run", sql, args) for sql, args in statements]
        for text in texts if self.argument("run") else ["".join(texts)] if texts else []:
            self.call("run", text)

    def read(self, query):
        sql, *args = query if isinstance(query, list) else [query]
        told = self.call("read", self.statement("read", sql, args))
        need(told.strip(), "read printed nothing")
        try:
            return OUTPUTS[self.address.output](told.decode())
        except DatabaseError:
            raise
        except ValueError:
            raise DatabaseError(f"read did not print valid {self.address.output.upper()}") from None

    def patient(self):
        """How long the client waits for a lock is its own business. The time limit ends it."""

    def protect(self):
        """Only the client itself can promise that `read` changes nothing."""

    def waiting(self):
        return 0

    def close(self):
        """Every command has ended."""


def literal(value):
    """A value as standard SQL writes it."""
    if value is None or type(value) is bool:
        return {None: "NULL", True: "TRUE", False: "FALSE"}[value]
    if isinstance(value, (int, float)):
        # Without the brackets, a minus sign before a negative number starts a comment.
        return f"({value})" if value < 0 else str(value)
    if isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False)
    need("\\" not in value and "\0" not in value,
         "databases disagree about a backslash in text, so a value cannot hold one: write it into the statement")
    return "'" + value.replace("'", "''") + "'"


def shown(told):
    """What a client complained about, without the values of variables that sound secret."""
    text = told.decode(errors="replace").strip()
    for value in {value for name, value in os.environ.items() if value and SECRET.search(name)}:
        text = text.replace(value, "***")
    return text[:500]


def json_values(text):
    """One JSON value, or a list of them if there is one on each of several lines."""
    try:
        value = parse_value(text.encode(), Decimal)
    except ValueError:
        value = [parse_value(line.encode(), Decimal) for line in text.splitlines() if line.strip()]
    return Found(value, isinstance(value, list))


def csv_rows(text):
    """The rows under a heading line. Text in quotes stays text, and an empty field without quotes is null."""
    rows, at = [[]], 0
    while at < len(text):
        field = FIELD.match(text, at)
        need(field, "read did not print valid CSV")
        quoted, plain, end = field.groups()
        rows[-1].append((plain, quoted.replace('""', '"') if plain is None else plain_value(plain)))
        at = field.end()
        if end != "," and at < len(text):
            rows.append([])
    heading, *rows = rows
    names = [value if plain is None else plain for plain, value in heading]
    need(len(set(names)) == len(names), "two columns of the read have the same name")
    need(all(len(row) == len(names) for row in rows), "a row of the read has more or fewer fields than the heading")
    return Found([dict(zip(names, (value for _, value in row))) for row in rows], True)


def plain_value(text):
    if not NUMBER.fullmatch(text):
        return text or None
    return Decimal(text) if "." in text else int(text)


OUTPUTS = {"json": json_values, "csv": csv_rows}
