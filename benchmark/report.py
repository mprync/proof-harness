"""One table for people and one JSON report with a digest."""
from hashlib import sha256
import json
import os

ORDER = ("fail", "error", "missing", "pass")
WORDS = {"pass": "passed", "fail": "failed", "error": "error", "missing": "missing"}


def failures(tests):
    """The methods of failed tests, each once, without what a subtest adds."""
    return ", ".join(dict.fromkeys(test.partition(" ")[0].rpartition(".")[2] for test in tests))


def table(results, reused):
    rows = []
    for name, result in sorted(results.items(), key=lambda item: (ORDER.index(item[1]["status"]), item[0])):
        word = "unchanged" if name in reused else WORDS[result["status"]]
        rows.append((name, word, f"{result['seconds']:.1f} s", result.get("reason") or result.get("counts", "")))
    widths = [max(len(row[i]) for row in rows) for i in range(3)] if rows else (0, 0, 0)
    return "\n".join(f"{name:<{widths[0]}}  {word:<{widths[1]}}  {seconds:>{widths[2]}}  {note}".rstrip()
                     for name, word, seconds, note in rows)


def status(results, whole, allow_missing):
    """pass only for the whole gate. A part of it is partial, as in a project."""
    found = {result["status"] for result in results.values()}
    if not results or "error" in found:
        return "error"
    if "fail" in found:
        return "fail"
    if "missing" in found and not allow_missing:
        return "error"
    return "pass" if whole else "partial"


def write(folder, report):
    data = (json.dumps(report, indent=1, sort_keys=True) + "\n").encode()
    digest = sha256(data).hexdigest()
    path = folder / f"gate-{digest[:12]}.json"
    path.write_bytes(data)
    return os.path.relpath(path), digest
