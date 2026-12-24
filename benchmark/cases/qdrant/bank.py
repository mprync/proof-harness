"""Withdraw from a balance beside a vector in Qdrant, with an update that only applies to the version that was read."""
import os
import sys
from uuid import uuid4

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import NAME, serve

AT = f"/collections/{NAME}/points"


def withdraw(db, amount):
    me = str(uuid4())
    while True:
        found = db.read(f"GET {AT}/1").value["result"]["payload"]
        if me in found["changes"]:
            return True  # Qdrant does not say whether the condition held.
        if amount > found["balance"]:
            return False
        change = {"id": 1, "vector": [1], "payload": {"balance": found["balance"] - amount, "changes": found["changes"] + me}}
        unchanged = {"must": [{"key": "changes", "match": {"value": found["changes"]}}]}
        db.run(f"PUT {AT}?wait=true", {"points": [change], "update_filter": unchanged})


serve(withdraw, "qdrant")
