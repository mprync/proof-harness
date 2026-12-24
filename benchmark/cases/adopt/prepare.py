"""Plan the product from nothing, and let one agent claim its only piece."""
import json
import os
from pathlib import Path
import shutil
import subprocess


def adopt(*args):
    subprocess.run([os.environ["PROOF_HARNESS"], "adopt", *args], check=True)


if (undo := Path("undo.json")).exists():  # The run before this one changed a file.
    name, text = json.loads(undo.read_text())
    Path(name).write_text(text)
    undo.unlink()
shutil.rmtree(".proof-harness", ignore_errors=True)
Path("proofs/proof.json").unlink(missing_ok=True)
adopt("--jobs", "1", "--tests", "python3", "-m", "unittest")
adopt("next", "--agent", "one", "shop.py:postage")
if "ACCEPTED" in os.environ:
    adopt("check", "shop.py:postage", "--agent", "one", "--jobs", "1", "proofs/postage.rf", "--call", "proofs/till.py:postage")
if later := os.environ.get("LATER"):  # What somebody changes after that.
    name, find, replace = json.loads(later)
    text = Path(name).read_text()
    if text.count(find) != 1:
        raise SystemExit(f"{name} holds {text.count(find)} places to change")
    undo.write_text(json.dumps([name, text]))
    Path(name).write_text(text.replace(find, replace))
