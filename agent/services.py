"""Play the services an application calls. Record every request and answer only the declared ones.

A plugin speaks the protocol of each kind of service, HTTP too. It says what arrived and is told what to reply.
"""
from base64 import b64decode, b64encode
from functools import partial
from threading import Event, Lock
from urllib.parse import parse_qsl, unquote, urlsplit

if __package__:
    from .observe import Body, payload, pointer, require, resolve, seconds, target, text
    from .plugged import converse
    from .plugins import owner
else:
    from observe import Body, payload, pointer, require, resolve, seconds, target, text
    from plugged import converse
    from plugins import owner

BODY = {"json", "text", "form", "raw"}
REPLY = {"on", "status", "headers", "delay", "drop", "times", *BODY}


def grouped(pairs):
    """One value for a single name and a list for a repeated one, so no repeat is hidden."""
    found = {}
    for name, value in pairs:
        found.setdefault(name, []).append(value)
    return {name: values[0] if len(values) == 1 else values for name, values in found.items()}


class Pattern:
    """A method and path. A * segment matches any one segment. A query, if given, must match in full."""

    def __init__(self, on, inputs, replies):
        self.method, path = target(on, inputs, replies)
        path, mark, query = path.partition("?")
        self.path = [None if part == "*" else unquote(part) for part in path.split("/")]
        self.query = sorted(parse_qsl(query, keep_blank_values=True)) if mark else None

    def matches(self, request):
        return (request.method == self.method and len(request.segments) == len(self.path)
                and all(want in (None, part) for want, part in zip(self.path, request.segments))
                and self.query in (None, request.pairs))


class Request:
    def __init__(self, order, method, address, headers, raw):
        url = urlsplit(address)
        # A step selects every request it matches, but has seen only those it took something from.
        self.method, self.seen, self.selected = method, False, False
        self.segments = [unquote(part) for part in url.path.split("/")]
        self.pairs = sorted(parse_qsl(url.query, keep_blank_values=True))
        coding = headers.get("content-encoding", "") if isinstance(headers, dict) else ""
        self.body = Body(raw, coding=coding if isinstance(coding, str) else ",".join(coding))
        self.fields = {"order": order, "method": method, "path": url.path, "headers": headers,
                       "query": grouped(parse_qsl(url.query, keep_blank_values=True))}

    def observe(self, key):
        name, slash, rest = key.removeprefix("/").partition("/")
        if name in ("text", "raw"):
            require(not slash, f"{name} is not a JSON container")
            return self.body.observe(name)
        if name == "json":
            return self.body.observe(slash + rest)
        if name == "form":
            fields = parse_qsl(self.body.observe("text"), keep_blank_values=True, strict_parsing=bool(self.body.raw))
            return pointer(grouped(fields), slash + rest)
        if name == "headers":
            rest = rest.lower()
        require(name in self.fields, f"unknown request field {name!r}")
        return pointer(self.fields[name], slash + rest)


class Arrived(list):
    """The requests one step looks at, oldest first."""

    def observe(self, key):
        if key == "count":
            return len(self.watch(self))
        first, slash, rest = key.removeprefix("/").partition("/")
        require(key.startswith("/") and slash, "expected count, /INDEX/FIELD or /*/FIELD")
        if first == "*":
            return [request.observe("/" + rest) for request in self.watch(self)]
        # A negative index counts back from the latest request.
        index = int(first) if first.removeprefix("-").isdecimal() else None
        require(index is not None and -len(self) <= index < len(self), f"no request at {key!r}")
        return self.watch([self[index]])[0].observe("/" + rest)

    @staticmethod
    def watch(requests):
        for request in requests:
            request.seen = True
        return requests


class Service:
    def __init__(self, name, plan, lock, log):
        require(isinstance(plan, dict) and plan.keys() <= {"env", "replies", "kind"} and isinstance(plan.get("env"), str)
                and plan["env"].strip(), f"service {name} needs an env name and replies")
        kind = plan.get("kind", "http")
        self.plugin = owner("service", kind)
        require(self.plugin, f"service {name}: unknown kind {kind!r}")
        self.name, self.env, self.replies = name, plan["env"], plan.get("replies", [])
        self.status = self.plugin.parts["service"]["status"]
        self.closing, self.lock, self.log = Event(), lock, log
        self.turns = None  # Orders the calls of groups that run together. See together.py.
        self.faults, self.requests, self.script = [], [], []
        self.talk = converse(self.plugin, "service", self.serve)
        self.url = self.talk.ask("start", kind=kind)["address"]

    def close(self):
        self.closing.set()
        self.talk.close()

    def fault(self, reason):
        with self.lock:
            self.faults.append(f"service {self.name}: {reason}")

    def serve(self, do, fields):
        """Answer the plugin, or give the function that does once the time of a slow reply has passed."""
        if do == "fault":
            self.fault(fields["reason"])
            return {}
        def slowly(reply, delay):
            self.closing.wait(delay)
            return reply

        arrive = partial(self.arrive, fields["method"], fields["path"], fields["headers"], b64decode(fields["base64"]))
        if self.turns and self.turns.active:
            return lambda: slowly(*self.turns.call((self.name, fields["method"]), arrive))
        reply, delay = arrive()
        return partial(slowly, reply, delay) if delay else reply

    def answer(self, reply, inputs, replies):
        require(isinstance(reply, dict) and "on" in reply and reply.keys() <= REPLY,
                f"service {self.name}: invalid reply")
        for ability, fields in ("headers", {"headers"}), ("text", BODY), ("drop", {"drop"}):
            require(self.plugin.can("service", ability) or not fields & reply.keys(),
                    f"service {self.name}: the plugin {self.plugin.name} cannot reply with {ability}")
        status = resolve(reply.get("status", self.status["usual"]), inputs, replies)
        require(type(status) is int and self.status["least"] <= status <= self.status["most"],
                f"service {self.name}: invalid status {status!r}")
        body, kind = payload(reply, inputs, replies)
        headers = {name: text(value, inputs, replies) for name, value in reply.get("headers", {}).items()}
        require(all(part.isprintable() for item in headers.items() for part in item), "invalid reply header")
        if kind and self.plugin.can("service", "headers") and "content-type" not in map(str.lower, headers):
            headers["Content-Type"] = kind
        times, drop = reply.get("times"), resolve(reply.get("drop", False), inputs, replies)
        require(times is None or type(times) is int and times > 0, "times must be a positive integer")
        require(drop in (0, 1), "drop must be a boolean")
        delay = seconds(resolve(reply.get("delay", 0), inputs, replies))
        return [Pattern(reply["on"], inputs, replies), times, (replied(status, headers, body, drop), delay)]

    def prepare(self, declared, inputs, replies):
        require(isinstance(declared, list), f"service {self.name}: expected a list of replies")
        script = [self.answer(reply, inputs, replies) for reply in declared]
        with self.lock:
            self.script = script

    def begin(self, inputs):
        self.prepare(self.replies, inputs, {})
        with self.lock:
            late = [request for request in self.requests if not request.seen]
            require(not late, f"service {self.name}: a request arrived after its case ended")
            self.requests = []
            self.log.clear()

    def abandon(self):
        with self.lock:
            self.requests, self.faults = [], []

    def arrive(self, method, address, headers, raw):
        with self.lock:
            try:
                request = Request(len(self.log) + 1, method, address, headers, raw)
            except ValueError as exc:
                self.faults.append(f"service {self.name}: {method} {address}: {exc}")
                return replied(self.status["unexpected"]), 0
            self.log.append(request)
            self.requests.append(request)
            for entry in self.script:
                pattern, left, answer = entry
                if left != 0 and pattern.matches(request):
                    entry[1] = left and left - 1
                    return answer
            self.faults.append(f"service {self.name}: unexpected request {method} {address}")
        return replied(self.status["unexpected"]), 0

    def arrived(self, step, inputs, replies):
        pattern = Pattern(step["on"], inputs, replies) if "on" in step else None
        with self.lock:
            return Arrived(r for r in self.requests
                           if (pattern is None or pattern.matches(r)) and not (step.get("new") and r.selected))

    def check(self):
        with self.lock:
            require(not self.faults, "; ".join(self.faults[:3]))
            missed = next((r for r in self.requests if not r.seen), None)
        require(missed is None, missed and f"service {self.name}: no step observed "
                f"{missed.method} {missed.fields['path']}")


def replied(status, headers=None, body=b"", drop=False):
    return {"status": status, "headers": headers or {}, "base64": b64encode(body or b"").decode(), "drop": bool(drop)}


def start(plans, enter):
    require(isinstance(plans, dict) and plans, "expected named services")
    # All services share one log, so a case can check the order of calls between them.
    lock, log = Lock(), []
    return {name: enter(Service(name, plan, lock, log)) for name, plan in plans.items()}
