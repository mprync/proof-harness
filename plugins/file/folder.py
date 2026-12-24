"""Reads a file that the application wrote in the private folder of its case, and never follows a link out of it."""
from base64 import b64encode
import json
import os
from pathlib import Path
import stat
import sys

LIMIT = 1 << 20
folder = None


def need(condition, problem):
    if not condition:
        raise ValueError(problem)


def content(name):
    parts = Path(name).parts
    need(parts and not os.path.isabs(name) and ".." not in parts, f"expected a file in the private folder: {name}")
    file = folder.joinpath(*parts)
    need(file.parent.resolve().is_relative_to(folder), f"{name} leaves the private folder")
    try:
        info = file.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    need(stat.S_ISREG(info.st_mode) and info.st_size <= LIMIT, f"{name} is not a regular file of up to 1 MiB")
    return b64encode(file.read_bytes()).decode()


def answer(request):
    global folder
    if request["do"] == "begin":
        folder = Path(request["dir"]).resolve()
    if request["do"] in ("begin", "end"):
        return {}
    name = request["step"]["file"]
    return {"base64": content("".join(map(str, name)) if isinstance(name, list) else name)}


if __name__ == "__main__":
    for line in sys.stdin:
        request = json.loads(line)
        try:
            told = {"ok": answer(request)}
        except Exception as problem:
            told = {"error": str(problem)}
        print(json.dumps({"id": request["id"], **told}), flush=True)
