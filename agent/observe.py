"""Fill a scenario's templates with inputs and earlier replies, and read observations without judging them."""
from base64 import b64decode, b64encode
from decimal import Decimal
import json
from math import isfinite
import re
import time
from urllib.parse import quote, urlencode
from zlib import MAX_WBITS, decompressobj, error

if __package__:
    from .manifest import parse_value, require
else:
    from manifest import parse_value, require

LIMIT = 1 << 20


class Absent(ValueError):
    """The last part of a named value does not exist."""


USED = set()  # Every input some template took, so a rule cannot claim cases the application never saw.


class Raised(Exception):
    """An error the application named, for a rule that expects one."""


class Row(list):
    """One action's own values, with the inputs its sequence started from."""
    start, action = (), None


class Number(float):
    """A decimal input. JSON gets the shortest number and text gets the digits the rule declares."""

    def __new__(cls, text):
        value = super().__new__(cls, text)
        # An application must receive exactly the listed decimal, or the proof covers another input.
        require(Decimal(float.__repr__(value)) == Decimal(text), f"{text} has too many digits for a JSON number")
        value.text = text
        return value

    def __str__(self):
        return self.text


def header_value(message, key):
    values = message.get_all(key, [])
    if not values:
        raise Absent(f"expected one HTTP header {key}")
    require(len(values) == 1, f"expected one HTTP header {key}")
    return values[0]


def pointer(value, key):
    require(key == "" or key.startswith("/"), f"expected a JSON pointer, got {key!r}")
    parts = key.split("/")[1:]
    for i, part in enumerate(parts):
        require(not re.search(r"~(?![01])", part), "invalid JSON pointer escape")
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            require(re.fullmatch(r"0|[1-9][0-9]*", part), "invalid array index")
            found, part = int(part) < len(value), int(part)
        else:
            require(isinstance(value, dict), f"expected a JSON container at {key!r}")
            found = part in value
        if not found:
            # A missing parent is another reply, not a missing field.
            raise (Absent if i == len(parts) - 1 else ValueError)(f"no JSON value at {key!r}")
        value = value[part]
    return value


def look(source, key):
    """Read one observation. A leading ? gives null if the value is absent."""
    require(isinstance(key, str), "expected an observation name")
    if not key.startswith("?"):
        return observed(source.observe(key))
    try:
        value = source.observe(key[1:])
    except Absent:
        return None
    require(value is not None, f"{key[1:]!r} is null, not absent. Take it without the question mark")
    return observed(value)


def observed(value):
    # The engine checks each observation against the type its rule declares.
    if type(value) is int:
        require(-(2**63) <= value < 2**63, "expected a signed 64-bit observation")
    require(not isinstance(value, bytes), "expected a JSON observation")
    return genuine(value)


def genuine(value):
    """Refuse an application's object that would read as a form only a caller may write, and a number that is none. NaN
    would not even equal itself when it is read again."""
    if isinstance(value, (float, Decimal)) and not isfinite(value):
        return {"$unsupported": f"number: {value}"}
    if isinstance(value, list):
        return [genuine(item) for item in value]
    if not isinstance(value, dict):
        return value
    (key, item), = value.items() if len(value) == 1 else [(None, None)]
    if key in ("$decimal", "$text", "$unsupported") and isinstance(item, str):
        return {"$unsupported": f"object: the key {key}"}
    return {name: genuine(item) for name, item in value.items()}


def described(value):
    require(isinstance(value, Decimal), "expected a JSON observation")
    return {"$decimal": format(value, "f") if abs(value.adjusted()) < 400 else str(value)}


def unpacked(raw, coding):
    """What a body holds before its Content-Encoding, or None for one that Python cannot undo."""
    names = [name for name in reversed(coding.lower().replace(" ", "").split(",")) if name not in ("", "identity")]
    if not {*names} <= {"gzip", "x-gzip", "deflate"}:
        return None
    for name in names if raw else ():
        whole, rest = b"", raw
        while rest:
            part = decompressobj(MAX_WBITS + 16 * (name != "deflate"))
            try:
                whole += part.decompress(rest, LIMIT + 1 - len(whole))
            except error:
                part = None
            require(len(whole) <= LIMIT, "observation exceeds 1 MiB")
            require(part and part.eof, f"the body is not {name}, although its Content-Encoding says so")
            rest = part.unused_data
        raw = whole
    return raw


class Body:
    """Bytes from the application, read as text, base64 or JSON."""

    def __init__(self, raw, charset="utf-8", coding=""):
        require(len(raw) <= LIMIT, "observation exceeds 1 MiB")
        self.raw, self.charset, self.coding = raw, charset, coding
        self.plain, self._json = unpacked(raw, coding), None

    def observe(self, key):
        if key == "raw":
            return b64encode(self.raw).decode()
        require(key == "text" or key == "" or key.startswith("/"), f"unknown observation {key!r}")
        require(self.plain is not None, f"the body has Content-Encoding {self.coding}, so only raw can be read")
        if key == "text":
            return self.plain.decode(self.charset)
        if self._json is None:
            self._json = [parse_value(self.plain, Decimal)]
        return pointer(self._json[0], key)


class Reply:
    def __init__(self, response, raw, path="/"):
        self.status, self.headers, self.path = response.status, response.headers, path
        self.body = Body(raw, response.headers.get_content_charset("utf-8"), ",".join(response.headers.get_all("Content-Encoding", [])))

    def observe(self, key):
        if key == "status":
            return self.status
        if not key.startswith("@"):
            return self.body.observe(key)
        value = header_value(self.headers, key[1:])
        if len(value) > 1 and value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        # Only the one spelling of an integer is that integer. "007" stays text.
        return int(value) if re.fullmatch(r"0|-?[1-9][0-9]*", value) else value

    def problem(self):
        return (self.body.plain or self.body.raw)[:2000].decode(errors="replace")


def reference(name, inputs, replies):
    """The value of $0, $in.0, @reply.Header or @reply/pointer. Anything else is literal."""
    if match := re.fullmatch(r"\$(in\.)?([0-9]+)", name):
        row = getattr(inputs, "start", inputs) if match[1] else inputs
        require(int(match[2]) < len(row), f"missing input {name}")
        USED.add((None if match[1] else getattr(inputs, "action", None), int(match[2])))
        return True, row[int(match[2])]
    if name.startswith("@"):
        match = re.fullmatch(r"@([^./]+)(?:\.(.+)|(/.*)?)", name, re.S)
        require(match and match[1] in replies, f"{name!r} names no earlier reply")
        reply = replies[match[1]]
        return True, header_value(reply.headers, match[2]) if match[2] else reply.observe(match[3] or "")
    return False, name


def resolve(template, inputs, replies):
    if isinstance(template, dict):
        return {k: resolve(v, inputs, replies) for k, v in template.items()}
    if isinstance(template, list):
        return [resolve(v, inputs, replies) for v in template]
    if isinstance(template, str):
        return reference(template, inputs, replies)[1]
    return template


def encoded(template, inputs, replies):
    # A decimal taken from an earlier reply must also arrive exactly.
    return json.dumps(resolve(template, inputs, replies), allow_nan=False,
                      default=lambda value: Number(described(value)["$decimal"]))


def scalar(value):
    require(type(value) in (int, float, Number, str, Decimal), "expected a number or text")
    return format(value, "f") if type(value) is Decimal else str(value)


def text(template, inputs, replies, literal=str):
    """Text for an argument, header, file or body. A list joins its parts."""
    if isinstance(template, list):
        return "".join(text(part, inputs, replies, literal) for part in template)
    if isinstance(template, dict):
        require(template.keys() == {"json"}, "expected text, a list of text or a json object")
        return encoded(template["json"], inputs, replies)
    if isinstance(template, str):
        found, value = reference(template, inputs, replies)
        if not found:
            return literal(value)
        template = value
    if type(template) is bool:
        return "true" if template else "false"
    return scalar(template)


def route(path, inputs, replies=()):
    """Fill whole path segments and query values. In a list, every input or reply part is encoded for the URL."""
    def filled(part):
        found, value = reference(part, inputs, replies) if part.startswith("$") else (False, part)
        return quote(scalar(value), safe="") if found else value

    if isinstance(path, list):
        parts = [reference(part, inputs, replies) if isinstance(part, str) else (True, part) for part in path]
        path = "".join(quote(scalar(part), safe="") if found else part for found, part in parts)
    elif "$" in path:
        base, mark, query = path.partition("?")
        # A query value follows the first = of its field.
        path = "/".join(map(filled, base.split("/"))) + mark + "&".join(
            name + equals + filled(value) for name, equals, value in (field.partition("=") for field in query.split("&")))
    require(path.startswith("/") and not path.startswith("//"), "expected a local HTTP path")
    return path


def target(template, inputs, replies):
    """Split "METHOD /path", which may be a list of parts."""
    first, *rest = template if isinstance(template, list) else [template]
    method, _, path = first.partition(" ")
    require(re.fullmatch(r"[A-Z]+", method), "expected METHOD /path")
    return method, route([path, *rest] if isinstance(template, list) else path, inputs, replies)


def payload(step, inputs, replies):
    """The declared body and its content type."""
    kinds = step.keys() & {"json", "text", "form", "raw"}
    require(len(kinds) <= 1, "choose one of json, text, form and raw")
    if not kinds:
        return None, None
    kind = kinds.pop()
    body = step[kind]
    if kind == "json":
        return encoded(body, inputs, replies).encode(), "application/json"
    if kind == "text":
        return text(body, inputs, replies).encode(), "text/plain; charset=utf-8"
    if kind == "raw":
        return b64decode(text(body, inputs, replies), validate=True), "application/octet-stream"
    require(isinstance(body, dict), "expected form fields")
    fields = [(name, text(item, inputs, replies)) for name, value in body.items()
              for item in (value if isinstance(value, list) else [value])]
    return urlencode(fields).encode(), "application/x-www-form-urlencoded"


def cookies(names, replies, path="/"):
    """The cookies a client would now send to this path after these replies, oldest first."""
    from email.utils import parsedate_to_datetime

    held = {}
    for name in [names] if isinstance(names, str) else names:
        require(name in replies, f"{name!r} names no earlier reply")
        lines = (replies[name].headers or {}) and replies[name].headers.get_all("Set-Cookie", [])
        require(lines, f"reply {name} set no cookie")
        for line in lines:
            pair, *rest = line.split(";")
            key, mark, value = pair.strip().partition("=")
            require(mark and key, "invalid Set-Cookie header")
            fields = {k.strip().lower(): v.strip() for k, _, v in (part.partition("=") for part in rest)}
            if "max-age" in fields:
                gone = int(fields["max-age"]) <= 0
            else:
                # A cookie is deleted with a date long past, whatever clock the application has.
                gone = "expires" in fields and parsedate_to_datetime(fields["expires"]).year <= 1971
            # Without a path, a cookie belongs to the folder of the request that set it.
            scope = fields.get("path", "")
            scope = scope if scope.startswith("/") else replies[name].path.rpartition("/")[0] or "/"
            held.pop((key, scope), None) if gone else held.update({(key, scope): value})
    sent = {key: value for (key, scope), value in held.items()
            if path == scope or path.startswith(scope if scope.endswith("/") else scope + "/")}
    return "; ".join(f"{key}={value}" for key, value in sent.items())


def outbound(step, inputs, replies):
    """The method, path, body and headers of a step's request."""
    method, path = target(step["http"], inputs, replies)
    outgoing = {name: text(value, inputs, replies) for name, value in step.get("headers", {}).items()}
    if "cookies" in step:
        if sent := cookies(step["cookies"], replies, path.partition("?")[0]):
            outgoing["Cookie"] = sent
    body, kind = payload(step, inputs, replies)
    if kind and "content-type" not in map(str.lower, outgoing):
        outgoing["Content-Type"] = kind
    return method, path, body, outgoing


def seconds(value, most=600):
    require(type(value) in (int, float, Number) and 0 <= value <= most, f"expected 0 to {most} seconds")
    return float(value)


def settle(step, inputs, replies, sample):
    """Repeat an observation until it shows the declared values. Never reaching them is an error."""
    wanted = {key: comparable(resolve(value, inputs, replies)) for key, value in step["until"].items()}
    require(wanted, "until needs at least one observation")
    within = seconds(step.get("within", 5))
    end, delay = time.monotonic() + within, 0.005
    while True:
        source = sample()
        seen = {}
        for key in wanted:
            try:
                seen[key] = look(source, key)
            except (ValueError, LookupError) as exc:
                seen[key] = exc
        if all(same(seen[key], value) for key, value in wanted.items()):
            return source
        if time.monotonic() >= end:
            shown = ", ".join(f"{key or 'body'} was {str(value)[:200]!r}" for key, value in seen.items())
            raise ValueError(f"not reached within {within:g} seconds: {shown}")
        time.sleep(delay)
        delay = min(delay * 2, 0.1)


def comparable(value):
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: comparable(v) for k, v in value.items()}
    return [comparable(v) for v in value] if isinstance(value, list) else value


def same(seen, wanted):
    """Equal at every depth, where true is not 1."""
    if isinstance(seen, dict) and isinstance(wanted, dict):
        return seen.keys() == wanted.keys() and all(same(seen[key], value) for key, value in wanted.items())
    if isinstance(seen, list) and isinstance(wanted, list):
        return len(seen) == len(wanted) and all(map(same, seen, wanted))
    return (type(seen) is bool) == (type(wanted) is bool) and seen == wanted


def named(source, key):
    """Turn an unsuccessful reply into the error a rule can name with fails."""
    value = source.observe(key)
    require(type(value) in (int, str) and value != "", "expected the name of an error")
    raise Raised(str(value).strip(), source.problem())
