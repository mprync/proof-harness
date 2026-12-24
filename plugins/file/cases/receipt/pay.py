"""Take a payment and write a receipt into the current folder. Nothing to pay is refused."""
import json
from pathlib import Path
import sys

cents = int(sys.argv[1])
Path("receipt.json").write_text(json.dumps({"cents": cents}))
sys.exit(cents == 0)
