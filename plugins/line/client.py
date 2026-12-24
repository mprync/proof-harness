"""Sends one line and prints the reply. `plugin check` uses it as the application."""
import socket
import sys

address, text = sys.argv[1:]
host, port = address.split(":")
with socket.create_connection((host, int(port)), timeout=10) as talk, talk.makefile("rwb") as lines:
    lines.write(text.encode() + b"\n")
    lines.flush()
    print(lines.readline().decode())
