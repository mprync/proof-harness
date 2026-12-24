"""Print the price of an amount in euros. The rate comes from another program."""
import os
import socket
import sys

amount = int(sys.argv[1])
host, port = os.environ["RATES"].split(":")
with socket.create_connection((host, int(port)), timeout=5) as talk, talk.makefile("rw", encoding="utf-8") as lines:
    lines.write("RATE EUR\n")
    lines.flush()
    state, _, rate = lines.readline().strip().partition(" ")
print(amount * int(rate) if state == "OK" else 0)
