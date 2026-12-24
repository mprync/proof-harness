"""Firebird's own protocol, version 13, which every server since 3.0 speaks. Standard library only.

Numbers have four bytes, big end first. Bytes come with their length and fill up to four. Everything after the sign-in is encrypted.
"""
from decimal import Decimal
from hashlib import sha1, sha256
from itertools import count
from secrets import randbits
import socket
import struct

PROTOCOL = 0x800D
CONNECT, REJECT, ACCEPT, RESPONSE, ATTACH, CREATE, DETACH = 1, 4, 3, 9, 19, 20, 21
TRANSACTION, COMMIT, ROLLBACK, OPEN_BLOB, GET_SEGMENT, CLOSE_BLOB = 29, 30, 31, 35, 36, 39
ALLOCATE, EXECUTE, FETCH, FETCHED, FREE, PREPARE, DUMMY, DROP, CONTINUE, CRYPT, MORE = 62, 63, 65, 66, 67, 68, 71, 81, 92, 96, 98
# What a server that has no message text says most often. It only sends numbers and names.
KNOWN = {335544344: "the file cannot be used", 335544345: "somebody else holds a lock", 335544336: "deadlock", 335544472: "wrong user name or password",
         335544665: "not unique", 335544466: "foreign key", 335544347: "not valid", 335544558: "check constraint", 335544321: "number out of range",
         335544334: "conversion", 335544580: "there is no table", 335544578: "there is no column", 335544634: "not understood",
         335544569: "SQL error", 335544453: "in use", 335544734: "while opening it", 335544361: "a read changes nothing"}
AROUND = {335544436, 335544382, 336397208}  # They only say that the next one is an SQL error, and where.


class Refused(ValueError):
    """The server said no."""

    def __init__(self, numbers, texts):
        super().__init__("; ".join(dict.fromkeys(KNOWN.get(number, f"Firebird error {number}") for number in numbers if number not in AROUND))
                         + (": " + ", ".join(texts) if texts else ""))
        # The server has no number for this, only the words of its operating system.
        self.missing = 335544734 in numbers and bool({"No such file or directory", "The system cannot find the file specified."} & {*map(str.strip, texts)})


def need(condition, problem):
    if not condition:
        raise ValueError(problem)


# The sign-in proves the password and never sends it (SRP, with the group that Firebird uses).

PRIME = int("E67D2E994B2F900C3F41F08F5BB2627ED0D49EE1FE767A52EFCD565CD6E768812C3E1E9CE8F0A8BEA6CB13CD29DDEBF7A96D4A93B55D488DF099A15C89DCB064"
            "0738EB2CBDD9A8F7BAB561AB1B0DC1C6CDABF303264A08D1BCA932D1F1EE428B619D970F342ABA9A65793B8B2F041AE5364350C16F735F56ECBCA87BD57B29E7", 16)


def plain(number):
    return number.to_bytes((number.bit_length() + 7) // 8, "big")


def whole(*parts):
    return int.from_bytes(sha1(b"".join(parts)).digest(), "big")


def signed_in(user, password, secret, public, salt, server):
    """The proof for the server and the key that only both sides know."""
    need(0 < server % PRIME, "the server's sign-in is not valid")
    name, factor = user.encode(), whole(plain(PRIME), bytes(127) + b"\2")
    owner = whole(salt, sha1(name + b":" + password.encode()).digest())
    mixed = whole(plain(public), plain(server))
    shared = pow(server - factor * pow(2, owner, PRIME), secret + mixed * owner, PRIME)
    key = sha1(plain(shared)).digest()
    group = pow(whole(plain(PRIME)), whole(b"\2"), PRIME)
    proof = sha256(plain(group) + sha1(name).digest() + salt + plain(public) + plain(server) + key).hexdigest()
    return proof.encode(), key


def arc4(key):
    """The stream that hides the bytes of one direction."""
    box, j = list(range(256)), 0
    for i in range(256):
        j = (j + box[i] + key[i % len(key)]) % 256
        box[i], box[j] = box[j], box[i]

    def stream():
        j = 0
        for i in count(1):
            i %= 256
            j = (j + box[i]) % 256
            box[i], box[j] = box[j], box[i]
            yield box[(box[i] + box[j]) % 256]

    hidden = stream()
    return lambda data: bytes(byte ^ next(hidden) for byte in data)


def packed(*parts):
    """A request: whole numbers and bytes."""
    return b"".join(struct.pack(">i", part) if isinstance(part, int) else struct.pack(">i", len(part)) + part + bytes(-len(part) % 4)
                    for part in parts)


def tagged(*parts):
    """A list of settings: each a tag, a length and bytes."""
    return b"".join(bytes([tag, len(value)]) + value for tag, value in parts)


class Connection:
    """One session with one database, which has to exist already or is made by this."""

    def __init__(self, about, path, create=False):
        try:
            self.socket = socket.create_connection((about["host"], about["port"]), 15)
        except OSError as exc:
            raise ValueError(f"could not reach the server: {exc.strerror or 'timed out'}") from None
        self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.hide = self.show = bytes
        try:
            self.sign_in(about["user"].upper(), about["password"], path.encode())
            settings = tagged((48, b"UTF8"), (28, about["user"].encode()), (77, b""), (63, b"\3"), *([(68, b"UTF8"), (24, b"\0")] if create else []))
            self.database = self.ask(CREATE if create else ATTACH, 0, path.encode(), b"\1" + settings)[0]
        except BaseException:
            self.close()
            raise

    def close(self):
        self.socket.close()

    def send(self, *parts):
        self.push(packed(*parts))

    def push(self, data):
        try:
            self.socket.sendall(self.hide(data))
        except OSError:
            raise ValueError("the server closed the connection") from None

    def take(self, size):
        """Exactly these bytes, without what fills them up to four."""
        data = bytearray()
        while len(data) < size + -size % 4:
            try:
                more = self.socket.recv(size + -size % 4 - len(data))
            except OSError:
                raise ValueError("the server did not answer in time") from None
            need(more, "the server closed the connection")
            data += more
        return self.show(bytes(data))[:size]

    def number(self):
        return struct.unpack(">i", self.take(4))[0]

    def bytes(self):
        return self.take(self.number())

    def operation(self, *expected):
        while (found := self.number()) == DUMMY:
            pass
        if found == RESPONSE and RESPONSE not in expected:
            self.response()
        need(found in expected, "the server refused the sign-in" if found == REJECT else f"the server answered {found} instead of {expected}")
        return found

    def response(self):
        handle, place, data = self.number(), self.take(8), self.bytes()
        numbers, texts = [], []
        while kind := self.number():
            if kind in (2, 5, 19):
                text = self.bytes().decode(errors="replace")
                texts += [text] if kind != 19 else []
            else:
                number = self.number()
                if kind == 1 and number:
                    numbers.append(number)
                elif kind == 4:
                    texts.append(str(number))
        if numbers:
            raise Refused(numbers, texts)
        return handle, place, data

    def ask(self, *parts):
        self.send(*parts)
        self.operation(RESPONSE)
        return self.response()

    def sign_in(self, user, password, path):
        secret = randbits(256)
        public = pow(2, secret, PRIME)
        shown = b"%X" % public
        steps = [(7, bytes([i // 254]) + shown[i:i + 254]) for i in range(0, len(shown), 254)]
        who = tagged((9, user.encode()), (8, b"Srp256"), (10, b"Srp256"), *steps, (11, b"\1\0\0\0"), (6, b""))
        self.send(CONNECT, ATTACH, 3, 1, path, 1, who, PROTOCOL - (1 << 16), 1, 2, 3, 1)
        need(self.operation(ACCEPT, REJECT, MORE) == MORE, "the server is older than Firebird 3 or has no Srp256 sign-in")
        self.take(12)
        data, plugin = self.bytes(), self.bytes()
        self.number(), self.bytes()
        need(plugin == b"Srp256" and data, "the server has no Srp256 sign-in for this user")
        size = int.from_bytes(data[:2], "little")
        proof, key = signed_in(user, password, secret, public, data[2:2 + size], int(data[4 + size:], 16))
        self.ask(CONTINUE, proof, plugin, plugin, b"")
        self.send(CRYPT, b"Arc4", b"Symmetric")
        self.hide, self.show = arc4(key), arc4(key)
        self.operation(RESPONSE)
        self.response()

    def begin(self, *settings):
        return self.ask(TRANSACTION, self.database, bytes([3, *settings]))[0]

    def run(self, transaction, text, values=()):
        """Run one statement. The rows it gives, each a dictionary."""
        statement = self.ask(ALLOCATE, self.database)[0]
        try:
            asked = b"\x15\x04\x07\x09\x0b\x0c\x0d\x0e\x13\x08\x05\x07\x09\x0b\x08"
            about = self.ask(PREPARE, transaction, statement, 3, text.encode(), asked, 60_000)[2]
            kind, columns, takes = described(about)
            need(not columns or kind == 1, "a statement that changes something cannot give rows")
            need(takes == len(values), f"the statement takes {takes} values and got {len(values)}")
            given = [None if value is None else written(value).encode() for value in values]
            shape = message([(37, len(value or b"")) for value in given]) if given else b""
            nulls = sum((value is None) << i for i, value in enumerate(given)).to_bytes((len(given) + 7) // 8, "little")
            row = nulls + bytes(-len(nulls) % 4) + packed(*(value for value in given if value is not None))
            self.send_execute(statement, transaction, shape, row)
            if not columns:
                return []
            names, kinds, *_ = zip(*columns)
            need(len({*names}) == len(names), "two columns have the same name")
            found = list(self.rows(statement, columns))
            return [{name: self.value(transaction, kind, value) for name, kind, value in zip(names, kinds, row)} for row in found]
        finally:
            self.ask(FREE, statement, 2)

    def send_execute(self, statement, transaction, shape, row):
        head = packed(EXECUTE, statement, transaction, shape, 0, 1 if shape else 0)
        self.push(head + row)
        self.operation(RESPONSE)
        self.response()

    def rows(self, statement, columns):
        """Whole numbers, floats, truths and blobs come as they are. The server writes everything else as text, with all its digits."""
        shape = message([(37, size if kind in TEXTS else 64) if form is None else form[0] for _, kind, size, form in columns])
        while True:
            self.send(FETCH, statement, shape, 0, 100)
            while True:
                self.operation(FETCHED)
                done, some = self.number(), self.number()
                if done or not some:
                    break
                nulls = int.from_bytes(self.take((len(columns) + 7) // 8), "little")
                yield [None if nulls >> i & 1 else self.bytes().decode() if form is None else form[2](self.take(form[1]))
                       for i, (*_, form) in enumerate(columns)]
            if done:
                return

    def value(self, transaction, kind, value):
        if kind in NUMBERS and isinstance(value, str):
            return number(value)
        if value is None or kind != BLOB:
            return value
        blob, data = self.ask(OPEN_BLOB, transaction, *struct.unpack(">ii", value))[0], b""
        state = 0
        while state != 2:
            state, _, some = self.ask(GET_SEGMENT, blob, 60_000, 0)
            while some:
                size = int.from_bytes(some[:2], "little")
                data, some = data + some[2:2 + size], some[2 + size:]
        self.ask(CLOSE_BLOB, blob)
        return data.decode()


def written(value):
    """A value as text. The server turns it into the type it needs, digit for digit."""
    need(isinstance(value, (bool, int, Decimal, str)), "a value is text, a number, true, false or null")
    text = str(value).lower() if isinstance(value, bool) else f"{value:f}" if isinstance(value, Decimal) else str(value)
    need(len(text.encode()) <= 32_765, "a value is longer than 32,765 bytes")
    return text


def number(text):
    value = Decimal(text)
    need(value.is_finite(), "a number is not finite")
    return value


def message(columns):
    """How the values of a row are laid out, in the server's own small language."""
    def one(kind, size):
        return bytes([kind]) + (size.to_bytes(2, "little") if kind == 37 else b"" if kind in (23, 27) else b"\0")

    return b"\5\2\4\0" + (2 * len(columns)).to_bytes(2, "little") + b"".join(one(*column) + b"\7\0" for column in columns) + b"\xff\x4c"


def described(about):
    """What kind of statement this is, its columns (name, type, size, form) and how many values it takes."""
    kind, sections, section, at = None, {4: [], 5: []}, None, 0
    while (tag := about[at]) != 1:
        at += 1
        need(tag != 2, "the statement has too many columns")
        if tag in sections:
            section = sections[tag]
        elif tag != 8:
            size = int.from_bytes(about[at:at + 2], "little")
            data = about[at + 2:at + 2 + size]
            at += 2 + size
            if tag == 21:
                kind = int.from_bytes(data, "little")
            elif tag == 9:
                section.append({})
            elif tag != 7:
                section[-1][tag] = data.decode() if tag == 19 else int.from_bytes(data, "little", signed=True)
    columns = []
    for each in sections[4]:
        own = each[11] & ~1  # An odd number says that it can be null.
        need(own != BLOB or each[12] == 1, f"{each[19]} holds bytes. Read it as text, as in HEX_ENCODE({each[19]})")
        columns.append((each[19], own, each[14], None if own in NUMBERS and each[13] else FORMS.get(own)))
    return kind, columns, len(sections[5])


BLOB, TEXTS, NUMBERS = 520, {448, 452}, {496, 500, 580, 32752, 32760, 32762}
FORMS = {496: ((8, None), 4, lambda data: int.from_bytes(data, "big", signed=True)),
         500: ((8, None), 4, lambda data: int.from_bytes(data, "big", signed=True)),
         580: ((16, None), 8, lambda data: int.from_bytes(data, "big", signed=True)),
         480: ((27, None), 8, lambda data: struct.unpack(">d", data)[0]),
         482: ((27, None), 8, lambda data: struct.unpack(">d", data)[0]),
         BLOB: ((9, None), 8, bytes),
         32764: ((23, None), 1, lambda data: data[0] == 1)}
