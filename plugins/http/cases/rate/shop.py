"""Print the price of an amount in euros. The rate comes from another service."""
from http.client import RemoteDisconnected
import json
import os
import sys
from urllib.request import urlopen

amount = int(sys.argv[1])
try:
    with urlopen(os.environ["RATES_URL"] + "/rates/EUR", json.dumps({"amount": amount}).encode(), timeout=5) as reply:
        print(amount * json.load(reply)["rate"] + int(reply.headers["X-Fee"]))
except RemoteDisconnected:
    print(0)
