"""Withdraw from a balance in DynamoDB with a condition, which it checks and changes in one step."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import NAME, call, serve

TABLE, ONE = NAME + "-account", {"id": {"N": 1}}


def withdraw(db, amount):
    balance = call(db, "GetItem", {"TableName": TABLE, "Key": ONE}).value["Item"]["balance"]["N"]
    if amount > balance:
        return False
    return call(db, "UpdateItem", {
        "TableName": TABLE, "Key": ONE, "UpdateExpression": "SET balance = balance - :amount",
        "ConditionExpression": "balance >= :amount", "ExpressionAttributeValues": {":amount": {"N": amount}},
    }).status == 200


serve(withdraw, "dynamodb")
