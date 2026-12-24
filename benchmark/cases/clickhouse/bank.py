"""Withdraw from a balance in ClickHouse with one change, which leaves a mark because the answer does not say if it applied."""
import os
import sys
from uuid import uuid4

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import serve


def withdraw(db, amount):
    balance, = db.read("SELECT balance FROM account")
    if amount > balance:
        return False
    me = str(uuid4())
    db.run("ALTER TABLE account UPDATE balance = balance - ?, changes = arrayPushBack(changes, ?) WHERE balance >= ?",
           amount, me, amount)
    return db.read(["SELECT has(changes, ?) FROM account", me]) == [1]


serve(withdraw, "clickhouse")
