"""Withdraw from a balance in Cassandra with a lightweight transaction, which only writes over the balance it read."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import serve


def withdraw(db, amount):
    while True:
        (balance,), = db.query("SELECT balance FROM account WHERE id = 1")
        if amount > balance:
            return False
        done = db.query("UPDATE account SET balance = ? WHERE id = 1 IF balance = ?", [balance - amount, balance])
        if done[0][0]:
            return True


serve(withdraw)
