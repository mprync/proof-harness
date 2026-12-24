"""Withdraw from a balance in CouchDB, which refuses a change to a revision that is no longer the latest."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import serve


def withdraw(db, amount):
    while True:
        account = db.read("GET /account").value
        if amount > account["balance"]:
            return False
        account["balance"] -= amount
        if db.send(["PUT /account", account], placed=True).status != 409:
            return True


serve(withdraw, "couchdb")
