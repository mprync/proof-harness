"""Add to a meter in InfluxDB with a point for each amount, because a point at the same time replaces the one before."""
import os
import sys
from uuid import uuid4

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../apps/stores"))
from serve import serve


def add(db, amount):
    db.run("POST /api/v3/write_lp?precision=second", f"meter,change={uuid4()} amount={amount}i 200")
    return True


serve(add, "influxdb")
