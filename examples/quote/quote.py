"""Price an amount with today's rate and save the quote. A weekend quote costs 1 more."""
import json
import os
import sys
from datetime import date
from urllib.request import urlopen

currency, amount = sys.argv[1], int(sys.argv[2])
try:
    with urlopen(f"{os.environ['RATES_URL']}/rates/{currency}", timeout=5) as reply:
        rate, estimate = json.load(reply)["rate"], False
except OSError:
    rate, estimate = 4, True
today = date.today()
total = amount * rate + (today.weekday() >= 5)
with open("quote.json", "w") as file:
    json.dump({"total": total, "day": today.isoformat(), "estimate": estimate}, file)
