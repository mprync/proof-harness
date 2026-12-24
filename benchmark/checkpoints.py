"""Time the packaged project and reconstruct its receipts from the declared input ranges."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
import re
import struct
import subprocess
from time import perf_counter_ns as clock

from agent.manifest import parse, require

# A pass of an application that writes a file is not stored, so the calls go to standard error.
APP = """import os

def increment(x):
    os.write(2, x.to_bytes(4, "little"))
    return x + 1
"""


def contract(i, broken=False):
    return f"flow f{i}\nin x {4*i}..{4*i+3}\nout result=x+{2 if broken else 1}\n".encode()


def manifest(size):
    shared = dict(worker=["python3", "app.py"], call={"name": "increment"}, checkpoint=True,
                  dependencies=[], watch=[], count=1, seed=42)
    flows = [dict(id=f"f{i}", contract=f"f{i}.rf", group=f"g{i//4000}") for i in range(size)]
    return json.dumps({"version": 1, "shared": shared, "flows": flows, "global": []}, separators=(",", ":")).encode()


def schedule(size, rounds):
    for phase in ("initial", "warm", "restart", *(["scoped"] * rounds),
                  "changed", "retry", "repaired", "confirmed", "forced"):
        request = dict(op="prove", summary=True)
        if phase in ("scoped", "retry", "repaired"):
            request["paths"] = [f"f{size//2}.rf"]
        if phase == "forced":
            request["fresh"] = True
        yield phase, request


@contextmanager
def session(cli, root, name, errors=None):
    """Include startup in the first request. Keep setup, edits and shutdown outside later requests."""
    start = clock()
    with subprocess.Popen([cli, "project", name], cwd=root,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors) as proc:
        def trial(phase, request):
            nonlocal start
            started, start = start or clock(), None
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            proc.stdin.flush()
            reply = parse(proc.stdout.readline())
            elapsed = clock() - started
            require(reply["status"] != "error", str(reply))
            return dict(phase=phase, ns=elapsed, request=request, reply=reply)
        try:
            yield trial
            proc.stdin.close()
            require(proc.wait(timeout=10) == 0 and not proc.stdout.read(1), "unexpected project shutdown")
        finally:
            if proc.poll() is None:
                proc.kill()


def measure(cli, root, size, rounds):
    (root / "app.py").write_text(APP)
    (root / "rules.json").write_bytes(manifest(size))
    for i in range(size):
        (root / f"f{i}.rf").write_bytes(contract(i))
    subject = root / f"f{size//2}.rf"
    before = subject.stat()
    trials = []
    with (root / "calls").open("ab") as errors, (root / "calls").open("rb") as calls:
        for restart in (False, True):
            with session(cli, root, "rules.json", errors) as trial:
                for phase, request in schedule(size, rounds):
                    if (phase in ("initial", "warm")) == restart:
                        continue
                    if phase in ("changed", "repaired"):
                        subject.write_bytes(contract(size//2, phase == "changed"))
                        os.utime(subject, ns=(before.st_atime_ns, before.st_mtime_ns))
                        now = subject.stat()
                        require((before.st_size, before.st_mtime_ns) == (now.st_size, now.st_mtime_ns),
                                "edit did not retain size and timestamp")
                    trials.append(dict(trial(phase, request), calls=sha256(calls.read()).hexdigest()))
            require(not calls.read(), "unexpected application calls during shutdown")
    ledger, = (root / ".proof-harness").glob("*.sqlite3")
    return dict(trials=trials, bytes=ledger.stat().st_size)


def trace(start):
    return sha256(b"".join(struct.pack("<Qq", j, start+j) for j in range(4))).hexdigest()


# Four rows in the order in which each directly follows every other one, and itself, once.
CYCLE = [row for i in range(4) for j in range(i, 4) for row in ([i, j] if j > i else [i])]
AGAIN = [*CYCLE, 0]
TOGETHER = 10  # rules whose rows and repeats fit in one request pipe


def passed(first, last):
    """Reproduce what one process answers for these flows: their rows, their repeats, and the rest of 1,000 calls."""
    rows = [4*i + row for i in range(first, last) for row in [*range(4), *AGAIN]]
    ahead = min(last - first, TOGETHER)
    served = ahead * len([*range(4), *AGAIN])
    # The last rule sent together continues its own order.
    rows[served:served] = [4*(first + ahead - 1) + row for row in (CYCLE * 63)[1:1001 - served]]
    return struct.pack(f"<{len(rows)}I", *rows)


def references(size, engine, worker):
    prefix = b"proof-harness/exhaustive/v2\0" + sha256(manifest(size)).digest() + bytes.fromhex(engine)
    full = sha256(prefix + b"full" + bytes(8))
    partial = sha256(prefix + b"partial" + bytes(8))
    for i in range(size):
        row = f"f{i}\0" + sha256(contract(i)).hexdigest() + worker + trace(4*i) + trace(4*i+1)
        full.update(row.encode())
        if i == size//2:
            partial.update(row.encode())
    return full.hexdigest(), partial.hexdigest()


def audit(project, size, rounds, engine):
    trials = project["trials"]
    require(set(project) == {"trials", "bytes"} and type(project["bytes"]) is int and project["bytes"] > 0,
            "invalid checkpoint size")
    middle, x = f"f{size//2}", (size//2)*4
    worker = trials[rounds+3]["reply"]["reports"][middle]["worker"]
    require(re.fullmatch("[0-9a-f]{64}", worker), "invalid worker identity")
    full, partial = references(size, engine, worker)
    alone = passed(size//2, size//2 + 1)
    # A rule that fails is not repeated.
    logs = {"all": b"".join(passed(i, min(i + 4000, size)) for i in range(0, size, 4000)), "one": alone,
            "failed": alone[:16], "none": b""}
    logs = {name: sha256(calls).hexdigest() for name, calls in logs.items()}
    for (phase, request), record in zip(schedule(size, rounds), trials, strict=True):
        scoped = "paths" in request
        failed = phase in ("changed", "retry")
        n = 1 if scoped else size
        ran = size if phase in ("initial", "forced") else int(failed or phase == "repaired")
        calls = logs["failed" if failed else "none" if not ran else "one" if scoped else "all"]
        reason = {"forced": "forced", "changed": "changed"}.get(phase, "new")
        reasons = {"unchanged": n-ran} if n > ran else {}
        if ran:
            reasons[reason] = ran
        cp = dict(executed=ran, reused=n-ran, executed_rows=4*ran, executed_checks=4*ran, reasons=reasons)
        reply = dict(status="fail" if failed else "partial" if scoped else "pass", final=True, full=not scoped,
                     fallback=False, coverage="exhaustive", fresh=ran==n, checkpoint=cp,
                     flows=n, rows=4*n, checks=4*n, reports={})
        if failed:
            pid = record["reply"]["reports"][middle]["pid"]
            require(type(pid) is int and 0 < pid < 2**32, "missing application process")
            reply["reports"][middle] = dict(
                status="fail", final=True, executed=4, checks=4, failed=4, flow=middle, checkpoint=reason,
                worker=worker, pid=pid, contract=sha256(contract(size//2, True)).hexdigest(),
                inputs=trace(x), observations=trace(x+1),
                request=dict(count=4, seed=0, batch=512, offset=0, input=None, exhaustive=True),
                kept=dict(changed=[], unread=[]),
                first=dict(index=0, field="result", input=[x], expected=[x+2], actual=[x+1]))
        else:
            reply.update(proof_sha256=partial if scoped else full, pairs={"every": n}, kept={"nothing": n})
        require(type(record["ns"]) is int and record["ns"] > 0, "invalid timing")
        expected = dict(phase=phase, request=request, reply=reply, calls=calls, ns=record["ns"])
        require(json.dumps(record, sort_keys=True) == json.dumps(expected, sort_keys=True),
                f"wrong proof, scope or application calls at {phase}")
