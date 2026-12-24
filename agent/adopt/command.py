"""The commands of `ph adopt`. Each prints one line of JSON."""
import json
import os
from pathlib import Path
import re

from ..manifest import require
from .adoption import Adoption

USAGE = """usage: ph adopt [--jobs N] [--through VARIABLE]... [--tests COMMAND...]
       ph adopt next --agent NAME [PIECE]
       ph adopt check PIECE --agent NAME [--jobs N] RULE.rf --call FILE:FUNCTION | MANIFEST.json
       ph adopt check [--jobs N]
       ph adopt question PIECE --agent NAME TEXT
       ph adopt answer PIECE TEXT
       ph adopt leave PIECE --agent NAME REASON
       ph adopt tests [--jobs N]
       ph adopt status"""
CODES = {"pass": 0, "fail": 1, "error": 2}


def run(args, engine):
    """`engine` is only asked for when a rule has to run."""
    args = list(args)
    said = {}
    verb = args.pop(0) if args and not args[0].startswith("--") else "begin"
    require(verb in ("begin", "next", "check", "question", "answer", "leave", "tests", "status"), USAGE)
    name = args.pop(0) if verb in ("check", "question", "answer", "leave") and args and not args[0].startswith("--") else None
    require(name or verb not in ("question", "answer", "leave"), USAGE)
    while args and args[0] in ("--agent", "--jobs") and len(args) > 1 and args[0] not in said:
        option = args.pop(0)
        said[option] = args.pop(0)
    jobs = said.get("--jobs", str(min(4, max(1, (os.cpu_count() or 2) // 2))))
    require(re.fullmatch(r"[1-9]\d?", jobs), "--jobs needs a number from 1 to 99")
    agent, here = said.get("--agent"), Path.cwd()
    if verb == "begin":
        while args[:1] == ["--through"] and len(args) > 1:
            said.setdefault("--through", []).append(args[1])
            del args[:2]
        require(not args or args[0] == "--tests" and len(args) > 1, USAGE)
    with Adoption(here, jobs=int(jobs)) as adoption:
        if verb == "begin":
            return adoption.begin(args[1:] or None, said.get("--through", ()))
        return obey(adoption, verb, name, agent, args, engine)


def obey(adoption, verb, name, agent, args, engine):
    if verb == "next":
        require(len(args) < 2, USAGE)
        return adoption.next(agent, *args)
    if verb == "check":
        with engine() as adoption.engine:
            require(name or not args and not agent, USAGE)
            return adoption.check(name, agent, args) if name else adoption.recheck()
    if verb == "tests":
        require(not args, USAGE)
        with engine() as adoption.engine:
            return adoption.tests()
    if verb == "status":
        require(not args and not agent, USAGE)
        return adoption.status()
    text = " ".join(args)
    return adoption.answer(name, text) if verb == "answer" else (adoption.ask if verb == "question" else adoption.leave)(name, agent, text)


def main(args, engine):
    try:
        reply = run(args, engine)
    except (Exception, SystemExit) as exc:
        reply = dict(status="error", reason=f"engine build failed ({exc})" if isinstance(exc, SystemExit) else str(exc) or type(exc).__name__)
    print(json.dumps(reply, separators=(",", ":"), ensure_ascii=False))
    return CODES[reply["status"]]
