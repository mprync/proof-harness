"""Pay an amount from an account in Firebird, and note the payment. Nothing happens if the money is not there."""
import os
from pathlib import Path
import subprocess
import sys

PAY = """
INSERT INTO entry (account, amount) SELECT id, {amount} FROM account WHERE id = 1 AND balance >= {amount};
UPDATE account SET balance = balance - {amount} WHERE id = 1 AND balance >= {amount};
COMMIT;
"""
subprocess.run(["sh", Path(__file__).with_name("isql.sh"), os.environ["BANK"]], input=PAY.format(amount=sys.argv[1]),
               text=True, check=True)
