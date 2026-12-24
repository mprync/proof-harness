"""Pays interest on an amount that it keeps in a JSON file."""
from decimal import Decimal
import json
import os
import sys

with open(os.environ["STORE"], encoding="utf-8") as file:
    data = json.load(file, parse_float=Decimal)
cents = int(Decimal(data["amount"]) * 100)
data["amount"] = cents + cents * int(sys.argv[1]) // 100
with open(os.environ["STORE"], "w", encoding="utf-8") as file:
    json.dump(data, file)
