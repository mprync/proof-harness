"""The payment rule as pytest integration tests: 27 edits over HTTP, each with its thirteen observations.

One server and one connection serve every test and only the rows are reset, which is the fast way to write them.
"""
from http.client import HTTPConnection
from itertools import product
import json
from pathlib import Path
import sqlite3
import subprocess

import pytest

SERVER = Path(__file__).resolve().parents[2] / "examples/payments/server.mjs"


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    path = tmp_path_factory.mktemp("payments") / "payments.db"
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("CREATE TABLE payments(id INTEGER PRIMARY KEY, amount INTEGER, version INTEGER)")
    yield path, db
    db.close()


@pytest.fixture(scope="module")
def server(database):
    program = subprocess.Popen(["node", SERVER, database[0]], stdout=subprocess.PIPE, text=True)
    connection = HTTPConnection(program.stdout.readline().strip().removeprefix("http://"))
    yield connection
    connection.close()
    program.terminate()
    program.wait()
    program.stdout.close()


def ask(server, method, body=None, headers={}):
    server.request(method, "/payments/1", body and json.dumps(body), headers)
    reply = server.getresponse()
    return reply, reply.read()


@pytest.mark.parametrize(("start", "first", "late"), list(product(range(3), repeat=3)))
def test_late_edit_is_refused(server, database, start, first, late):
    db = database[1]
    db.execute("DELETE FROM payments")
    db.execute("INSERT INTO payments VALUES(1, ?, 1), (2, 97, 7)", (start,))
    row = "SELECT amount, version FROM payments WHERE id=?"

    tags = []
    for _ in range(2):
        reply, body = ask(server, "GET")
        assert (json.loads(body)["amount"], reply.headers["ETag"]) == (start, '"1"')
        tags.append(reply.headers["ETag"])
    assert ask(server, "PUT", {"amount": first}, {"If-Match": tags[0]})[0].status == 200
    assert db.execute(row, (1,)).fetchone() == (first, 2)
    assert ask(server, "PUT", {"amount": late}, {"If-Match": tags[1]})[0].status == 412
    assert db.execute(row, (1,)).fetchone() == (first, 2)
    assert db.execute(row, (2,)).fetchone() == (97, 7)
    assert db.execute("SELECT count(*) FROM payments").fetchone() == (2,)
