"""Withdraw inside a MongoDB transaction, as drivers do: another try after a conflict."""
from base64 import b64encode
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import serve
from databases import DatabaseError

ONE = {"_id": 1}


def change(db, amount, **transaction):
    """The first write makes a second transaction notice this one. A plain read would not."""
    found = db.command({"findAndModify": "account", "query": ONE, "update": {"$inc": {"changes": 1}},
                        **transaction})["value"]
    transaction.pop("startTransaction", None)
    if amount <= found["balance"]:
        balance = {"$numberDecimal": str(found["balance"] - amount)}
        db.command({"update": "account", "updates": [{"q": ONE, "u": {"$set": {"balance": balance}}}], **transaction})
    return amount <= found["balance"]


def withdraw(db, amount):
    session = {"id": {"$binary": {"base64": b64encode(uuid.uuid4().bytes).decode(), "subType": "04"}}}
    number = 0
    while True:
        number += 1
        transaction = {"lsid": session, "txnNumber": {"$numberLong": str(number)}, "autocommit": False}
        try:
            done = change(db, amount, **transaction, startTransaction=True)
            db.command({"commitTransaction": 1, **transaction}, "admin")
            return done
        except DatabaseError as exc:
            if "WriteConflict" not in str(exc):
                raise


serve(withdraw)
