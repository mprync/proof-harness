"""Send one request many times at once and observe how fast and how right the answers were.

The engine sends the requests and measures. This module fills the request in and compares each distinct answer with
what the step expects of it, exactly as an http step would read it.
"""
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
from http.client import HTTPConnection, HTTPMessage
import json
import os
import re
from secrets import randbits
import subprocess
from types import SimpleNamespace

if __package__:
    from . import steps
    from .manifest import require
    from .observe import Number, Reply, comparable, look, outbound, resolve, same, seconds
    from .outside import ENGINE, note
else:
    import steps
    from manifest import require
    from observe import Number, Reply, comparable, look, outbound, resolve, same, seconds
    from outside import ENGINE, note

FIELDS = {"http", "headers", "cookies", "json", "text", "form", "raw", "users", "rate", "seconds", "within", "expect"}
COUNTS = "count", "rate", "max", "errors", "wrong"
NUMBER = "$n"  # The number of a request, counted from zero.
NUMBERS = re.compile(r"\$n(?!\w)")
MOST_USERS, MOST_RATE = 1000, 100_000


def numbered(template, number):
    """Put a number wherever the template asks for that of the request."""
    if isinstance(template, dict):
        return {key: numbered(value, number) for key, value in template.items()}
    if isinstance(template, list):
        return [numbered(value, number) for value in template]
    return number if template == NUMBER else template


class Taken:
    """Stands in for the connection, so the bytes are the ones an http step sends."""

    def __init__(self):
        self.data = b""

    def sendall(self, data):
        self.data += data

    def close(self):
        pass


def prepared(step, port, inputs, replies):
    """The request line with its headers and the body, each cut where the number of the request belongs."""
    mark = 10**38 + randbits(120)
    first, *rest = step["http"] if isinstance(step["http"], list) else [step["http"]]
    # In a plain path it stands where any other value does: as a whole segment or query value.
    first = re.sub(r"(?<=[/=])\$n(?=[/?&]|$)", str(mark), first)
    marked = numbered(dict(step, http=[first, *rest] if rest else first), mark)
    client = HTTPConnection("127.0.0.1", port)
    client.sock = Taken()
    client.request(*outbound(marked, inputs, replies))
    head, _, body = client.sock.data.partition(b"\r\n\r\n")
    head, sized = re.subn(rb"(?i)\r\ncontent-length:[^\r]*", b"", head)
    digits = str(mark).encode()
    asked = len(NUMBERS.findall(json.dumps([step.get(key) for key in FIELDS - {"expect"}])))
    require(asked == (head + body).count(digits), f"{NUMBER} stands alone, as a value or as a part of a path, a list or a form")
    return head.split(digits), body.split(digits) if sized else None


def whole(value, most, name):
    require(type(value) is int and 1 <= value <= most, f"expected 1 to {most} {name}")
    return value


def milliseconds(nanoseconds):
    # Rounded up, so a limit that is met here was met.
    return Decimal(-(-nanoseconds // 1000)).scaleb(-3)


def percentile(times, share):
    """The time within which this share of all requests was answered. It is one of the measured times."""
    needed = int((100 / (100 - share)).to_integral_value(ROUND_CEILING))
    require(len(times) >= needed, f"p{share} needs at least {needed} requests, and there were {len(times)}. Send for longer")
    return times[int((share * len(times) / 100).to_integral_value(ROUND_CEILING)) - 1]


class Kind(steps.Kind):
    def step(self, step, inputs, replies):
        plan, take = step["load"], step.get("take")
        require(step.keys() <= {"load", "take"} and isinstance(plan, dict) and plan.keys() <= FIELDS and "http" in plan,
                "invalid load step")
        require(isinstance(take, list) and take and all(isinstance(name, str) and (
            name in COUNTS or re.fullmatch(r"p[1-9][0-9]?(\.[0-9]{1,3})?", name)) for name in take),
            f"a load step takes {', '.join(COUNTS)} or a percentile such as p95")
        users = whole(resolve(plan.get("users", 50 if "rate" in plan else None), inputs, replies), MOST_USERS, "users")
        rate = resolve(plan.get("rate"), inputs, replies)
        require(rate is None or type(rate) in (int, float, Number) and 0 < rate <= MOST_RATE,
                f"expected a rate of at most {MOST_RATE} requests a second")
        span, within = seconds(plan.get("seconds")), seconds(plan.get("within", 5))
        require(span and within, "a load needs some seconds")
        wanted = plan.get("expect", {})
        require(isinstance(wanted, dict), "expect holds the values of a right answer")
        keys = [key.removeprefix("?") for key in wanted]
        read = any(key != "status" and not key.startswith("@") for key in keys)
        each = bool(NUMBERS.search(json.dumps(wanted)))
        head, body = prepared(plan, self.world.port, inputs, replies)
        found = self.send({
            "port": self.world.port, "head": [part.hex() for part in head], "body": body and [part.hex() for part in body],
            "users": users, "seconds": span, "rate": rate and float(rate), "within": within, "bodies": read, "each": each,
            "headers": [key[1:].lower() for key in keys if key.startswith("@")] + ["content-type"] * read,
        }, span + within + 60)
        return self.judged(found, wanted, each, take, span, within, inputs, replies)

    def send(self, plan, most):
        engine = os.environ.get(ENGINE)
        require(engine, "a load step runs through proof-harness only")
        done = subprocess.run([engine, "load"], input=json.dumps(plan).encode(), stdout=subprocess.PIPE, timeout=most)
        found = json.loads(done.stdout)
        require(done.returncode == 0, found.get("reason", "the load generator failed"))
        return found

    def judged(self, found, wanted, each, take, span, within, inputs, replies):
        failed = sum(entry["count"] for entry in found["failed"])
        # A request without an answer counts as the longest wait there was, so failing fast never looks fast.
        longest = max([int(within * 10**9), *found["times"][-1:]])
        times = found["times"] + [longest] * failed
        require(found["times"], "no request got an answer: " + ", ".join(entry["reason"] for entry in found["failed"]))
        wrong, example = 0, None
        right = None if each else self.filled(wanted, inputs, replies)
        for answer in found["answers"]:
            reason = differs(answer, self.filled(numbered(wanted, answer["first"]), inputs, replies) if each else right)
            if reason:
                wrong += answer["count"]
                example = example or f"request {answer['first']} got {reason}"
        problems = {
            "errors": failed and f"{failed} of {len(times)} requests got no answer: " + ", ".join(
                f"{entry['reason']} ({entry['count']})" for entry in found["failed"]),
            "wrong": wrong and f"{wrong} of {len(times)} answers were wrong: {example}"}
        for name, problem in problems.items():
            require(name in take or not problem, problem)
            if problem:
                note(f"load: {problem}")
        elapsed = max(found["elapsed"], int(span * 10**9))
        counts = {"count": len(times), "errors": failed, "wrong": wrong, "max": milliseconds(times[-1]),
                  "rate": (Decimal(len(found["times"]) * 10**9) / elapsed).quantize(Decimal("0.001"), ROUND_DOWN)}
        return [counts[name] if name in counts else milliseconds(percentile(times, Decimal(name[1:]))) for name in take]

    @staticmethod
    def filled(wanted, inputs, replies):
        return {key: comparable(resolve(value, inputs, replies)) for key, value in wanted.items()}


def differs(answer, wanted):
    """Why an answer is not the expected one, or None."""
    headers = HTTPMessage()
    for name, value in answer["headers"]:
        headers[name] = value
    try:
        reply = Reply(SimpleNamespace(status=answer["status"], headers=headers), bytes.fromhex(answer["body"]))
    except ValueError as exc:
        return str(exc)
    if "status" not in wanted and not 200 <= reply.status < 300:
        return f"status {reply.status}"
    for key, value in wanted.items():
        try:
            seen = look(reply, key)
        except (ValueError, LookupError) as exc:
            return f"{key or 'body'}: {exc}"
        if not same(seen, value):
            return f"{key or 'body'} {str(seen)[:200]} instead of {str(value)[:200]}"
    return None
