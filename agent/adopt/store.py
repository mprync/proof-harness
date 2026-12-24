"""What an adoption knows, in one private file that several agents share and that a killed process cannot spoil."""
from contextlib import contextmanager
import json
import os
import sqlite3
import threading
import time

from ..manifest import require

HOLD = 3600  # Seconds after an agent's last command until another may take its piece.
SCHEMA = """
create table if not exists fact (name text primary key, value text not null);
create table if not exists piece (id text primary key, place integer not null, state text not null, holder text, until real not null default 0,
    note text not null default '', data text not null);
create table if not exists test (id text primary key, data text not null);
create table if not exists call (piece text not null, data text not null);
create table if not exists verdict (product text not null, bug text not null, side text not null, noticed integer,
    primary key (product, bug, side)) without rowid;
create table if not exists rule (piece text primary key, data text not null);
"""


class Store:
    """Pieces are `open`, `held`, `asked`, `done` or `left`."""

    def __init__(self, root, new=False):
        folder = root / ".proof-harness" / "adopt"
        if new:
            folder.mkdir(parents=True, exist_ok=True)
            os.chmod(folder, 0o700)
            (folder / ".gitignore").write_text("*\n")
        file = folder / "state.sqlite"
        require(new or file.exists(), "nothing is planned here yet: run `ph adopt` in the product's folder first")
        if new:
            os.close(os.open(file, os.O_CREAT | os.O_RDWR, 0o600))
            os.chmod(file, 0o600)
        self.lock = threading.RLock()  # Threads share the connection, and so its transaction.
        self.db = sqlite3.connect(file, timeout=60, isolation_level=None, check_same_thread=False)
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def change(self):
        """Everything in it happens, or nothing. Only one process at a time is in here."""
        with self.lock:
            self.db.execute("begin immediate")
            try:
                yield
            except BaseException:
                self.db.execute("rollback")
                raise
            self.db.execute("commit")

    def rows(self, query, values=()):
        with self.lock:
            return self.db.execute(query, values).fetchall()

    def fact(self, name, default=None):
        row = next(iter(self.rows("select value from fact where name = ?", (name,))), None)
        return json.loads(row[0]) if row else default

    def know(self, name, value):
        self.db.execute("insert or replace into fact values (?, ?)", (name, json.dumps(value)))

    # Pieces

    def pieces(self):
        """Every piece by name, in the order to do them."""
        rows = self.rows("select id, state, holder, until, note, data from piece order by place, id")
        return {row[0]: dict(json.loads(row[5]), id=row[0], state=row[1], holder=row[2], until=row[3], note=row[4]) for row in rows}

    def piece(self, name):
        found = self.pieces().get(name)
        require(found, f"no piece {name}: `adopt status` lists them")
        return found

    def add(self, name, place, data, state="open", note="", holder=None, until=0):
        self.db.execute("insert or replace into piece values (?, ?, ?, ?, ?, ?, ?)", (name, place, state, holder, until, note, json.dumps(data)))

    def claim(self, agent, name=None):
        """The piece that this agent holds, or the next that nobody does. None if none is left."""
        with self.change():
            now, pieces = time.time(), self.pieces()
            mine = next((p for p in pieces.values() if p["state"] == "held" and p["holder"] == agent), None)
            if mine and name in (None, mine["id"]):
                chosen = mine
            else:
                require(not mine, f"{agent} holds {mine and mine['id']}: finish it, ask a question about it or leave it first")
                free = [p for p in pieces.values() if p["state"] == "open" or p["state"] == "held" and p["until"] < now]
                if name is not None:
                    require(name in pieces, f"no piece {name}: `adopt status` lists them")
                    piece = pieces[name]
                    require(piece in free, f"{name} is held by {piece['holder']}" if piece["state"] == "held" else f"{name} is {piece['state']}")
                    free = [piece]
                chosen = next(iter(free), None)
            if chosen:
                self.db.execute("update piece set state = 'held', holder = ?, until = ? where id = ?", (agent, now + HOLD, chosen["id"]))
                chosen = {**chosen, "state": "held", "holder": agent}
            return chosen

    def held(self, name, agent):
        """The piece, if this agent still holds it. It then holds it for longer."""
        piece = self.piece(name)
        require(piece["state"] == "held" and piece["holder"] == agent,
                f"{name} is held by {piece['holder']}, not by {agent}: run `adopt next --agent {agent}` for a piece of your own" if piece["state"] == "held"
                else f"{name} is {piece['state']}, so {agent} does not hold it")
        self.db.execute("update piece set until = ? where id = ? and holder = ?", (time.time() + HOLD, name, agent))
        return piece

    def move(self, name, state, note=""):
        self.db.execute("update piece set state = ?, holder = null, until = 0, note = ? where id = ?", (state, note, name))

    # Evidence

    def tests(self):
        return {name: json.loads(data) for name, data in self.rows("select id, data from test order by id")}

    def test(self, name, data):
        self.db.execute("insert or replace into test values (?, ?)", (name, json.dumps(data)))

    def calls(self, piece):
        return [json.loads(row[0]) for row in self.rows("select data from call where piece = ? order by rowid", (piece,))]

    def rules(self):
        return {name: json.loads(data) for name, data in self.rows("select piece, data from rule order by piece")}

    def verdicts(self, product, side=None):
        """Whether each side noticed each bug of this version of the product. None is a bug that never ran."""
        where, values = ("", (product,)) if side is None else (" and side = ?", (product, side))
        return {(bug, who): None if noticed is None else bool(noticed) for bug, who, noticed in
                self.rows(f"select bug, side, noticed from verdict where product = ?{where}", values)}

    def judged(self, product, rows):
        with self.change():
            self.db.executemany("insert or replace into verdict values (?, ?, ?, ?)", [(product, *row) for row in rows])
