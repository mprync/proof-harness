"""Withdraw from a balance in ArangoDB, which refuses a change to a revision that is no longer the latest."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import serve

AT = "/_api/document/account/1"


def withdraw(db, amount):
    while True:
        account = db.read(f"GET {AT}").value
        if amount > account["balance"]:
            return False
        left, unchanged = {"balance": account["balance"] - amount}, {"If-Match": f'"{account["_rev"]}"'}
        if db.send([f"PATCH {AT}", left, unchanged], placed=True).status != 412:
            return True


serve(withdraw, "arangodb")
