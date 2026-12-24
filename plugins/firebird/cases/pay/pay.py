"""Pay an amount from an account in Firebird, and note the payment. Nothing happens if the money is not there.

It uses Firebird's own client, which is inside the server's container. That client reads ISC_USER and ISC_PASSWORD.
"""
import os
import subprocess
import sys

PAY = """
INSERT INTO entry (amount, note) SELECT {amount}, '{note}' FROM account WHERE id = 1 AND balance >= {amount};
UPDATE account SET balance = balance - {amount} WHERE id = 1 AND balance >= {amount};
COMMIT;
"""
running = subprocess.run(["docker", "ps", "--format", "{{.ID}} {{.Ports}}"], capture_output=True, text=True, check=True).stdout
server = next(line.split()[0] for line in running.splitlines() if f":{os.environ['BANK_PORT']}->" in line)
subprocess.run(["docker", "exec", "-i", "-e", "ISC_USER", "-e", "ISC_PASSWORD", server,
                "isql", "-quiet", "-bail", "-charset", "UTF8", os.environ["BANK"]],
               input=PAY.format(amount=sys.argv[1], note=sys.argv[2].replace("'", "''")), text=True, check=True)
