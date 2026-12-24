"""Withdraw from a balance in Redis with WATCH, which notices a change by someone else."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import NAME, serve

KEY = NAME + ":balance"


def withdraw(db, amount):
    while True:
        db.command("WATCH", KEY)
        balance = int(db.command("GET", KEY))
        if amount > balance:
            db.command("UNWATCH")
            return False
        db.command("MULTI")
        db.command("SET", KEY, balance - amount)
        if db.command("EXEC") is not None:
            return True


serve(withdraw)
