"""What the engines share whose requests are JSON instead of SQL."""
from base64 import b64encode
from collections import deque
from decimal import Decimal
import re
from urllib.parse import parse_qsl, urlencode

if __package__:
    from .db_wire import Wire, need
    from .manifest import parse_value
    from .observe import Absent, pointer
else:
    from db_wire import Wire, need
    from manifest import parse_value
    from observe import Absent, pointer

NUMBER = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
ENCRYPTED = b"\x16\x03"  # How a client begins that wants TLS.
OWN = "sslmode", "sslrootcert"  # Options of an address that only Proof Harness reads.


def options(address):
    return dict(parse_qsl(address.query, keep_blank_values=True))


def for_application(address, **more):
    return urlencode({name: value for name, value in {**options(address), **more}.items() if name not in OWN})


def statements(text, quoted):
    """The statements of a file. A semicolon in quotes or a comment ends nothing."""
    found = [""]
    for part in re.split(rf"({quoted}|--[^\n]*|/\*.*?\*/|;)", text, flags=re.S):
        if part == ";":
            found.append("")
        elif part and not part.startswith(("--", "//", "/*")):
            found[-1] += part
    return found


class Found:
    """What a read found. `take` names its parts as it does for an HTTP reply.

    `listed` is true for a list of documents or rows. Looking at one of several is then an error unless the
    step also takes their number or all of them, because a second one would go unseen."""

    def __init__(self, value, listed=False):
        self.value, self.listed = value, listed

    def observe(self, key):
        if key == "count":
            need(isinstance(self.value, list), "only a list has a count")
            return len(self.value)
        need(key == "" or key.startswith("/"), f"unknown observation {key!r}")
        return pointer(self.value, key)

    def check(self, take):
        if self.listed and not {"", "count"} & set(take):
            need(len(self.value) == 1, f"the read found {len(self.value)} documents: "
                                       'take "count" or "" too, so that none goes unseen')


class Text(Found):
    """One stored text. Like the body of an HTTP reply, it is also JSON where a pointer asks for that."""

    def __init__(self, raw):
        self.raw, self.listed = raw, False

    def observe(self, key):
        if key == "text":
            return self.raw.decode()
        if key == "raw":
            return b64encode(self.raw).decode()
        self.value = parse_value(self.raw, Decimal) if key else shown(self.raw)
        return super().observe(key)


def shown(value):
    """Text that spells a number is that number, because Redis stores numbers as text."""
    if isinstance(value, bytes):
        try:
            text = value.decode()
        except UnicodeDecodeError:
            return {"$base64": b64encode(value).decode()}
        if NUMBER.fullmatch(text) and text != "-0":
            return Decimal(text) if "." in text else int(text) if abs(int(text)) < 2**63 else text
        return text
    if isinstance(value, list):
        return [shown(item) for item in value]
    if isinstance(value, dict):
        return {name.decode() if isinstance(name, bytes) else str(name): shown(item) for name, item in value.items()}
    return value


class Store:
    """One connection. An engine supplies start(), run(command) and the parts that `engines` lists."""

    LOGIN, Order, WHOLE, identity = False, None, "never", None

    def __init__(self, address, timeout=20):
        self.address, self.timeout = address, timeout
        self.wire = Wire(address, timeout)
        try:
            if self.encrypted(address):
                self.wire.secure()
            else:
                need(address.loopback() or address.tls == "disable",
                     "the server is not on this machine: use an encrypted address")
            self.start()
        except BaseException:
            self.wire.close()
            raise

    @classmethod
    def encrypted(cls, address):
        return address.scheme == cls.SCHEMES[-1]

    @staticmethod
    def place(address, name):
        """What the application signs in to."""
        return address.but(path=name, query=for_application(address))

    def apply(self, commands):
        for command, args in commands:
            self.run(command, *args)

    def script(self, entry):
        """A command, or the text of a file that lists commands."""
        if isinstance(entry, str):
            entry = parse_value(entry.encode())
            need(isinstance(entry, list), "a schema file holds a JSON list of commands")
            for command in entry:
                self.script(command)
        elif isinstance(entry, list):
            self.run(*entry)
        else:
            self.run(entry)

    def patient(self):
        """Nothing here waits for a lock by itself."""

    def protect(self):
        """Every read is checked by its own command."""

    def waiting(self):
        return 0

    def close(self):
        self.wire.close()


MANY = "the parts of one request that holds several"  # Of a request, for together.


class Request:
    """One whole request. `kind` is the same whenever the application repeats it, and None if no other
    connection can notice the request. `group` belongs to the proxy."""

    def __init__(self, data, kind=None, **about):
        self.data, self.kind, self.group = data, kind, None
        vars(self).update(about)


class Frames:
    """Splits a connection into whole requests and answers, for the engines whose clients may send several at once.

    requests(data) yields the requests that these bytes complete. answers(data) yields (bytes, request, refused):
    the request is None for a message that answers nothing, and `refused` is true if the server turned the
    request down for now and the application is expected to try again. A connection that cannot be put in
    order is a DatabaseError, by name."""

    SHARED = False  # True if an answer names its request, so several groups can use one connection.
    open = False    # True while a transaction may be open.
    idle = True     # False while groups run together.
    reply = None    # What the proxy answers itself, instead of passing a request on.

    def __init__(self):
        self.asked, self.told, self.sent = bytearray(), bytearray(), deque()

    def requests(self, data):
        if not self.asked:
            need(data[:2] != ENCRYPTED, "together cannot read encrypted requests: use a server without encryption")
        self.asked += data
        while self.asked and (size := self.request_size(self.asked)):
            request = self.request(bytes(self.asked[:size]))
            del self.asked[:size]
            yield request
            self.sent.append(request)

    def answers(self, data):
        self.told += data
        while self.told and (size := self.answer_size(self.told)):
            answer = bytes(self.told[:size])
            request = self.match(answer)
            refused = request is not None and self.refused(request, answer)
            del self.told[:size]
            yield answer, request, refused

    def match(self, answer):
        """The request that this answers. Most servers answer in the order of the requests."""
        need(self.sent, "the server sent an answer that nothing asked for")
        return self.sent.popleft()

    def refused(self, request, answer):
        return False
