"""Databases that speak HTTP. One client serves them all, and `products/NAME.json` says what is special about one.

A request is "METHOD /path" or ["METHOD /path", body, headers]. An object is sent as JSON and text as it is.
A text in braces, such as {name}, is filled in, and a field that ends up as nothing is left out. A product states:

- port, and whole ("never", "may" or "must", see `engines`);
- is: a request, and patterns for parts of its answer that only this product gives;
- headers: sent with every request;
- place: what starts the path and query of every request of the application and the scenario;
- ask: names for values that the server gives, each with a request and the place of the value in its answer;
- create: requests that make the private database {name};
- drop: what removes everything of a run. `list` finds things, `at` is their list in the answer, `label` the name of
  one, `item` the value to use for it and `do` the request that removes it. Only labels that start with the name count.
  `none` is the status that says there are none, if the product has one;
- refresh: a request before each read, for a server whose reads run behind its writes;
- posts: requests other than GET that only read;
- wrong: parts of an answer with status 200 that say it failed, with patterns for their JSON;
- statement and read: the request for a {statement} that is not a request itself. `reads` says which ones only read,
  {values} is its object of values, and `literal` how a value is written in place of a ?;
- rows or documents: where the answer to such a read has its rows ("lines" for one JSON list on each line) or documents;
- numbers: the field in which this product writes a number as text;
- for `together`: kind, the header that tells one request from another; several, a pattern for the method, path, that header
  and body of a request whose parts the server does one by one; again, a pattern for a refusal that tells the
  application to try again, besides the statuses 409, 412 and 429; and waiting, a `list` that has one entry for each
  request that waits for a lock.
"""
from base64 import b64encode
from decimal import Decimal
import json
from pathlib import Path
import re
import time
from urllib.parse import quote

if __package__:
    from .db_store import MANY, Found, Frames, Request, Store, for_application, statements
    from .db_wire import Wire, bound, need
    from .manifest import parse_value
    from .observe import pointer
else:
    from db_store import MANY, Found, Frames, Request, Store, for_application, statements
    from db_wire import Wire, bound, need
    from manifest import parse_value
    from observe import pointer

FIELDS = {"port", "whole", "is", "headers", "place", "ask", "create", "drop", "refresh", "posts", "wrong", "statement",
          "read", "reads", "literal", "rows", "documents", "numbers", "kind", "several", "again", "waiting"}
METHOD = re.compile(r"(GET|HEAD|POST|PUT|PATCH|DELETE) (/\S*)")
QUOTED = r"""'(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.|"")*"|`[^`]*`"""
BLANK = b"\r\n\r\n"
IDLE = 1  # Seconds after which the server may have closed a quiet connection.
AGAIN = {409, 412, 429}  # Someone else was first, or the server is busy.


def head(data):
    """The first line and the fields of a message whose head is complete."""
    first, *lines = bytes(data[:data.index(BLANK)]).decode("latin-1").split("\r\n")
    fields = {}
    for line in lines:
        name, colon, value = line.partition(":")
        need(colon and name.strip() == name, "invalid HTTP message")
        name, value = name.lower(), value.strip()
        fields[name] = f"{fields[name]}, {value}" if name in fields else value
    return first, fields


def whole(data, bodiless=False):
    """The size of the message that starts the data, or None while some of it is missing."""
    end = data.find(BLANK) + 4
    if end < 4:
        need(len(data) < 1 << 20, "invalid HTTP message")
        return None
    fields = head(data)[1]
    if bodiless:
        return end
    if "transfer-encoding" in fields:
        need(fields["transfer-encoding"].lower() == "chunked", "unsupported HTTP transfer encoding")
        while (line := data.find(b"\r\n", end)) >= 0:
            size = int(bytes(data[end:line]).split(b";")[0], 16)
            end = line + 2 + (size + 2 if size else 0)
            if not size:
                while (line := data.find(b"\r\n", end)) > end:  # Fields may follow the last chunk.
                    end = line + 2
                return end + 2 if line == end else None
        return None
    end += int(fields.get("content-length", 0))
    return end if end <= len(data) else None


def body(data):
    """The body of a complete message."""
    fields, data = head(data)[1], data[data.index(BLANK) + 4:]
    if "transfer-encoding" not in fields:
        return data
    parts = []
    while size := int((line := data[:data.index(b"\r\n")]).split(b";")[0], 16):
        start = len(line) + 2
        parts.append(data[start:start + size])
        data = data[start + size + 2:]
    return b"".join(parts)


class HttpOrder(Frames):
    LABEL = LOST = SEVERAL = None  # What the product's file states as `kind`, `again` and `several`.

    def request_size(self, data):
        need(not data.startswith(b"PRI * HTTP/2"), "together cannot order HTTP/2: use HTTP/1.1 in the client")
        size = whole(data)
        if BLANK in data:
            need("expect" not in head(data)[1], "together cannot order a request that waits for permission to send its "
                                                "body: turn off Expect: 100-continue in the client")
        return size

    def request(self, data):
        first, fields = head(data)
        method, path, _ = first.split(" ", 2)
        # Numbers and generated names differ whenever a request is repeated.
        parts = [part for part in path.partition("?")[0].split("/") if not re.search(r"\d", part)]
        kind = " ".join([method, "/".join(parts), fields.get(self.LABEL, "")]).encode()
        several = self.SEVERAL and re.search(self.SEVERAL.encode(), kind + b"\n" + body(data), re.S)
        return Request(data, kind, method=method, several=MANY if several else None)

    def answer_size(self, data):
        if BLANK not in data:
            return None
        first, fields = head(data)
        status = int(first.split(" ")[1])
        need(status != 101, "together cannot order a connection that stops speaking HTTP")
        bodiless = status < 200 or status in (204, 304) or bool(self.sent) and self.sent[0].method == "HEAD"
        need(bodiless or fields.keys() & {"content-length", "transfer-encoding"},
             "together cannot tell where an HTTP answer without a length ends")
        return whole(data, bodiless)

    def match(self, answer):
        return None if answer.split(b" ", 2)[1][:1] == b"1" else super().match(answer)

    def refused(self, request, answer):
        status = int(answer.split(b" ", 2)[1])
        return status in AGAIN or bool(self.LOST and status >= 400 and re.search(self.LOST.encode(), body(answer)))


class Reply(Found):
    """One answer. Its body is JSON if the server says so and text if not."""

    def __init__(self, data, numbers=None):
        first, self.headers = head(data)
        self.status, self.listed = int(first.split(" ")[1]), False
        text = body(data)
        try:
            self.value = parse_value(text, Decimal) if text and "json" in self.headers.get("content-type", "") else text.decode()
        except ValueError:
            need(False, "the server's answer is not valid JSON or text")
        if numbers:
            self.value = unpacked(self.value, numbers)

    def observe(self, key):
        return self.status if key == "status" else super().observe(key)

    def check(self, take):
        need(self.status < 400 or "status" in take, self.problem())

    def problem(self):
        text = self.value if isinstance(self.value, str) else json.dumps(self.value, default=str, ensure_ascii=False)
        return f"HTTP {self.status}: {text[:300]}"


def unpacked(value, field):
    """Numbers that the product sends as text in this field, such as {"N": "1.10"}."""
    if isinstance(value, dict):
        return {name: parse_value(item.encode(), Decimal) if name == field and isinstance(item, str) else unpacked(item, field)
                for name, item in value.items()}
    return [unpacked(item, field) for item in value] if isinstance(value, list) else value


def packed(value, field):
    if isinstance(value, dict):
        return {name: str(item) if name == field and type(item) is not bool and isinstance(item, (int, float))
                else packed(item, field) for name, item in value.items()}
    return [packed(item, field) for item in value] if isinstance(value, list) else value


def parts(value, path):
    """Every part of an answer that a path such as /items/*/error names."""
    if not path:
        return [value]
    name, _, rest = path[1:].partition("/")
    rest = rest and "/" + rest
    if name == "*":
        items = value if isinstance(value, list) else value.values() if isinstance(value, dict) else ()
        return [found for item in items for found in parts(item, rest)]
    if isinstance(value, list) and name.isdecimal():
        value = dict(enumerate(value))
        name = int(name)
    return parts(value[name], rest) if isinstance(value, dict) and name in value else []


def filled(template, values, write=str):
    """The template with every {name} replaced, or None if it held some and all of them were empty."""
    if isinstance(template, dict):
        items = {name: filled(item, values) for name, item in template.items()}
        return {name: item for name, item in items.items() if item is not None}
    if isinstance(template, list):
        return [filled(item, values) for item in template]
    if not isinstance(template, str):
        return template
    if template[1:-1] in values and template == "{" + template[1:-1] + "}":
        return values[template[1:-1]] or None
    names = [name for name in re.findall(r"\{([a-z]+)\}", template) if name in values]
    if names and not any(values[name] for name in names) and " " in template and not METHOD.match(template):
        return None
    return re.sub(r"\{([a-z]+)\}", lambda m: write(str(values[m[1]])) if m[1] in values else m[0], template)


class Http(Store):
    """`product` is what the product's file states."""

    SCHEMES, PORT, Order = ("http", "https"), 80, HttpOrder
    product = {}

    def start(self):
        self.used, self.found = time.monotonic(), {}
        self.values = {"user": self.address.user, "password": self.address.password, "name": self.address.area}
        self.headers = filled(self.product.get("headers", {}), self.values)
        if self.address.user and "Authorization" not in self.headers:
            login = f"{self.address.user}:{self.address.password}".encode()
            self.headers["Authorization"] = "Basic " + b64encode(login).decode()
        host = f"[{self.address.host}]" if ":" in self.address.host else self.address.host
        self.headers["Host"] = f"{host}:{self.address.port}"

    def exchange(self, method, path, content, headers):
        if time.monotonic() - self.used > IDLE:
            self.wire.close()
            self.wire = Wire(self.address, self.timeout)
            if self.encrypted(self.address):
                self.wire.secure()
        lines = {**self.headers, **headers, "Content-Length": len(content)}
        need(all("\r" not in str(value) and "\n" not in str(value) for value in lines.values()), "invalid HTTP header")
        text = "".join(f"{name}: {value}\r\n" for name, value in lines.items())
        self.wire.send(f"{method} {path} HTTP/1.1\r\n{text}\r\n".encode() + content)
        while True:
            while BLANK not in self.wire.buffer:
                self.wire.fill()
            first, fields = head(self.wire.buffer)
            status = int(first.split(" ")[1])
            bodiless = method == "HEAD" or status < 200 or status in (204, 304)
            need(bodiless or fields.keys() & {"content-length", "transfer-encoding"}, "an HTTP answer without a length")
            while (size := whole(self.wire.buffer, bodiless)) is None:
                self.wire.fill()
            answer = self.wire.read(size)
            if status >= 200:
                self.used = 0 if fields.get("connection", "").lower() == "close" else time.monotonic()
                return Reply(answer, self.product.get("numbers"))

    def send(self, request, placed=False, **values):
        """One request from the scenario or, with values for its {names}, from the product's file."""
        target, content, headers = [*(request if isinstance(request, list) else [request]), None, None][:3]
        if not placed:
            values = {**self.values, **self.found, **values}
            target, content, headers = filled(target, values, lambda text: quote(text, safe="")), filled(content, values), \
                filled(headers, values)
        method, path = METHOD.fullmatch(target).groups()
        path, _, query = path.partition("?")
        own = for_application(self.address)
        base = "/" + self.address.path.strip("/") if self.address.path.strip("/") else ""
        query = "&".join(part for part in (own, query) if part)
        headers = headers or {}
        if content is None:
            content = b""
        elif isinstance(content, str):
            content = content.encode()
        else:
            if self.product.get("numbers"):
                content = packed(content, self.product["numbers"])
            content = json.dumps(content, ensure_ascii=False).encode()
            headers = {"Content-Type": "application/json", **headers}
        return self.exchange(method, base + path + ("?" + query if query else ""), content, headers)

    def ask(self, request, **more):
        """A request that has to succeed."""
        return self.passed(self.send(request, **more))

    def passed(self, reply):
        need(reply.status < 400, reply.problem())
        for path, pattern in self.product.get("wrong", {}).items():
            for part in parts(reply.value, path):
                need(not re.fullmatch(pattern, json.dumps(part, default=str), re.S), reply.problem())
        return reply

    def prepare(self, command, args, how):
        """The request for a command of the scenario, and what `ask` needs to know about it."""
        if METHOD.fullmatch(command):
            need(len(args) < 2 or isinstance(args[0], str), "a request takes one body")
            if args and isinstance(args[0], str) and len(args) > 1:
                args = [self.bind(args[0], args[1:])]
            return [command, *args], dict(placed=True)
        need(how in self.product, f'expected a request such as "GET /path", got {command[:80]!r}')
        if "literal" in self.product:
            command, args = self.bind(command, args), []
        need(not args or len(args) == 1 and isinstance(args[0], dict), "the values of a statement are one object")
        return self.product[how], dict(statement=command, values=args[0] if args else {})

    def bind(self, text, args):
        """Replace each ? outside quotes and comments with one value."""
        need("literal" in self.product, "this database takes its values as an object")
        return bound(text, args, QUOTED, self.literal)

    def literal(self, value):
        style = self.product["literal"]
        if value is None or type(value) is bool:
            return {None: "NULL", True: "true", False: "false"}[value]
        if type(value) is int:
            return str(value)
        if isinstance(value, float):
            digits = str(value)
            return style.get("decimal", "{value}").format(value=digits, scale=len(digits.partition(".")[2]))
        need(isinstance(value, str), "a value in a statement is text, a number, true, false or null")
        mark = style["quote"]
        return mark + value.replace("\\", "\\\\").replace(mark, "\\" + mark) + mark

    def run(self, command, *args):
        need(isinstance(command, str), 'a command starts with text, such as "PUT /path"')
        request, how = self.prepare(command, args, "statement")
        self.ask(request, **how)

    def script(self, entry):
        if not isinstance(entry, str) or METHOD.fullmatch(entry) or entry.lstrip()[:1] in "[{":
            return super().script([entry] if isinstance(entry, str) and METHOD.fullmatch(entry) else entry)
        for statement in statements(entry, QUOTED):
            if statement.strip():
                self.run(statement.strip())

    def read(self, command):
        command, *args = command if isinstance(command, list) else [command]
        need(isinstance(command, str), 'a read starts with text, such as "GET /path"')
        asked = METHOD.fullmatch(command)
        only = self.product.get("posts" if asked else "reads", "")
        if not (asked and asked[1] in ("GET", "HEAD")):
            need(re.fullmatch(only, command.partition("?")[0] if asked else command, re.S),
                 f"{command[:80]!r} can write, so it cannot be a read")
        if "refresh" in self.product:
            self.ask(self.product["refresh"])
        request, how = self.prepare(command, args, "read")
        if asked:
            return self.send(request, **how)
        reply = self.ask(request, **how)
        if "documents" in self.product:
            return Found(self.listed(reply, self.product["documents"]), True)
        if "rows" in self.product:
            rows = self.listed(reply, self.product["rows"])
            need(len(rows) == 1, "expected exactly one row")
            return rows[0]
        return reply

    @staticmethod
    def listed(reply, at):
        if at == "lines":
            return [parse_value(line.encode(), Decimal) for line in reply.value.splitlines() if line]
        found = next(iter(parts(reply.value, at)), [])
        return list(found) if isinstance(found, dict) else found

    def names(self):
        need(self.product, 'a database behind HTTP needs a name: add "engine"')
        request, marks = self.product["is"]
        reply = self.send(request)
        about = {"status": reply.status, "headers": reply.headers, "body": reply.value}
        for path, pattern in marks.items():
            need(any(re.fullmatch(pattern, str(part), re.S) for part in parts(about, path)),
                 f"the server did not answer as {self.address.engine} does")
        return [self.address.engine]

    def learn(self):
        for name, (request, at) in self.product.get("ask", {}).items():
            self.found[name] = pointer(self.ask(request).value, at)

    @classmethod
    def place(cls, address, name):
        path, _, query = cls.product.get("place", "").replace("{name}", name).partition("?")
        path = "/".join(part for part in (address.path.strip("/"), path.strip("/")) if part)
        query = "&".join(part for part in (for_application(address), query) if part)
        return address.but(area="" if address.whole else name, path=path, query=query)

    def waiting(self):
        return len(self.listing(self.product["waiting"], "")) if "waiting" in self.product else 0

    def listing(self, entry, name):
        listing = entry["list"]
        if METHOD.match(listing if isinstance(listing, str) else listing[0]):
            reply, at = self.send(listing, name=name), entry.get("at", "")
            if reply.status == entry.get("none"):
                return []
            self.passed(reply)
        else:
            command, *values = listing if isinstance(listing, list) else [listing]
            reply = self.ask(self.product["read"], statement=command, values=filled(values[0], {"name": name}) if values else {})
            at = entry.get("at", self.product.get("rows", ""))
        return self.listed(reply, at)

    def left(self, entry, name):
        """What a run has on the server, as (label, value) pairs."""
        found = [(pointer(item, entry.get("label", "")), pointer(item, entry.get("item", entry.get("label", ""))))
                 for item in self.listing(entry, name)]
        # On a server of its own a run may use any name except the server's.
        return [(label, item) for label, item in found if (label.startswith(name) if name else label[:1] not in "._")]

    @staticmethod
    def create(admin, name):
        admin.learn()
        if admin.address.whole:
            need(not any(admin.left(entry, "") for entry in admin.product["drop"]),
                 'the server is not empty, so "whole" cannot be used')
        for request in admin.product.get("create", ()):
            admin.obey(request, name=name)

    @staticmethod
    def drop(admin, name):
        admin.learn()
        name = "" if admin.address.whole else name
        for entry in admin.product["drop"]:
            for _ in range(1000):  # A server may list only some at a time.
                found = admin.left(entry, name)
                if not found:
                    break
                for _, item in found:
                    admin.obey(entry["do"], name=name, item=item)
            else:
                need(False, "the server still lists what was dropped")

    def obey(self, request, **values):
        """A request of the product's file, which may be a statement."""
        first = request if isinstance(request, str) else request[0]
        if METHOD.match(first):
            return self.ask(request, **values)
        rest = {} if isinstance(request, str) else filled(request[1], values)
        return self.ask(self.product["statement"], statement=filled(first, values), values=rest)


def __getattr__(name):
    """The class of a product is made from its file when a scenario first uses it."""
    path = Path(__file__).parent / "products" / f"{name}.json"
    if not name.isalnum() or not path.is_file():
        raise AttributeError(name)
    product = parse_value(path.read_bytes())
    need(product.keys() <= FIELDS and {"port", "is", "drop"} <= product.keys(), f"invalid product file {path.name}")
    order = type("Order", (HttpOrder,), {"LABEL": product.get("kind"), "LOST": product.get("again"),
                                                "SEVERAL": product.get("several")})
    globals()[name] = made = type(name, (Http,), {"product": product, "PORT": product["port"], "Order": order,
                                                  "WHOLE": product.get("whole", "never")})
    return made
