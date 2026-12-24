"""Withdraw from a balance in Neo4j. The first SET locks the account before its balance is read."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import call, serve

CHANGE = """
MATCH (a:Account) SET a.changed = true
WITH a WHERE a.balance >= $amount SET a.balance = a.balance - $amount
RETURN a.balance
"""


def withdraw(db, amount):
    return bool(call(db, CHANGE, {"amount": amount}).value["data"]["values"])


serve(withdraw, "neo4j")
