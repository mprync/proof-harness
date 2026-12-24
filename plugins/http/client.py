"""Sends one request and prints the reply. `plugin check` uses it as the application."""
import sys
from urllib.request import Request, urlopen

address, text = sys.argv[1:]
with urlopen(Request(address + "/note", text.encode(), {"Content-Type": "text/plain"}), timeout=10) as reply:
    print(reply.status, reply.read().decode())
