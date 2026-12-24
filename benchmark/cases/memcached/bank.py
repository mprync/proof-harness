"""Withdraw from a balance in Memcached with cas, which refuses a value that someone else has changed."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
sys.path.append(os.path.join(sys.path[0], "../../../plugins/memcached"))
from memcached import Server
from serve import serve
from urllib.parse import urlsplit


def connect(url):
    at = urlsplit(url)
    return Server({"host": at.hostname, "port": at.port, "user": ""})


def withdraw(db, amount):
    while True:
        _, _, _, size, unique = db.ask("gets", "balance").split()
        balance = int(db.block(int(size)))
        db.line()
        if amount > balance:
            return False
        if db.ask("cas", "balance", 0, 0, unique, balance - amount) == b"STORED":
            return True


serve(withdraw, connect=connect)
