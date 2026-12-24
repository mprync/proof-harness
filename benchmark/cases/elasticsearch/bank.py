"""Withdraw from a balance in Elasticsearch or OpenSearch, which refuse a change to a document that has moved on."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import NAME, serve

AT = f"/{NAME}-account/_doc/1"


def withdraw(db, amount):
    while True:
        found = db.send(f"GET {AT}", placed=True).value
        balance = found["_source"]["balance"]
        if amount > balance:
            return False
        change = f"PUT {AT}?if_seq_no={found['_seq_no']}&if_primary_term={found['_primary_term']}"
        if db.send([change, {"balance": balance - amount}], placed=True).status != 409:
            return True


serve(withdraw, "elasticsearch")
