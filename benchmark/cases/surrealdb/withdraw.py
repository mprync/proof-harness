"""Withdraw money from an account in SurrealDB, and name the last customer who was refused."""
import os
from pathlib import Path
import subprocess
import sys

WITHDRAW = """
LET $taken = UPDATE account:1 SET balance -= {amount} WHERE balance >= {amount};
IF array::is_empty($taken) {{ UPDATE account:1 SET refused = {amount} }};
"""
subprocess.run(["sh", Path(__file__).with_name("import.sh"), os.environ["BANK"]],
               input=WITHDRAW.format(amount=sys.argv[1]), text=True, check=True)
