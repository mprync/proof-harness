"""BSON to and from JSON, exactly.

JSON text, whole numbers, booleans, null, lists and objects are themselves and Decimal128 is an exact
decimal. Every other type keeps the form of MongoDB Extended JSON, such as {"$date": "2024-02-29T00:00:00Z"},
so a date never looks like the text of a date.
"""
from base64 import b64decode, b64encode
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
import struct

if __package__:
    from .db_wire import need
else:
    from db_wire import need

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def encode(document):
    need(isinstance(document, dict), "expected a MongoDB document")
    return fields(document.items())


def fields(items):
    body = bytearray()
    for name, value in items:
        need(isinstance(name, str) and "\0" not in name, "a field name must be text without a zero character")
        kind, data = item(value)
        body += bytes([kind]) + name.encode() + b"\0" + data
    return struct.pack("<i", len(body) + 5) + bytes(body) + b"\0"


def text(value):
    need(isinstance(value, str), "expected text")
    raw = value.encode()
    return struct.pack("<i", len(raw) + 1) + raw + b"\0"


def cstring(value):
    need(isinstance(value, str) and "\0" not in value, "expected text without a zero character")
    return value.encode() + b"\0"


def item(value):
    if value is None:
        return 10, b""
    if type(value) is bool:
        return 8, bytes([value])
    if type(value) is int:
        return (16, struct.pack("<i", value)) if -(2**31) <= value < 2**31 else (18, long(value))
    if isinstance(value, float):
        return 1, struct.pack("<d", value)
    if isinstance(value, Decimal):
        need(Decimal(repr(float(value))) == value, 'write a decimal with this many digits as {"$numberDecimal": ...}')
        return 1, struct.pack("<d", float(value))
    if isinstance(value, str):
        return 2, text(value)
    if isinstance(value, bytes):
        return 5, binary(value, 0)
    if isinstance(value, list):
        return 4, fields((str(i), v) for i, v in enumerate(value))
    need(isinstance(value, dict), "expected a JSON value")
    if value and next(iter(value)) in EXTENDED:
        (name, inner), = value.items() if len(value) == 1 else [(next(iter(value)), None)]
        need(len(value) == 1, f"{name} must stand alone")
        kind, write = EXTENDED[name]
        try:
            return kind, write(inner)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, struct.error) as exc:
            need(False, f"{name}: {exc}")
    return 3, fields(value.items())


def long(value):
    need(-(2**63) <= int(value) < 2**63, "expected a signed 64-bit whole number")
    return struct.pack("<q", int(value))


def binary(raw, kind):
    return struct.pack("<iB", len(raw), kind) + raw


def moment(value):
    """Milliseconds since 1970, from ISO 8601 text with an offset or from {"$numberLong": ...}."""
    if isinstance(value, dict):
        return long(value["$numberLong"])
    if type(value) is int:
        return long(value)
    at = datetime.fromisoformat(value)
    need(at.tzinfo, "a date needs a time and an offset, such as 2024-02-29T00:00:00Z")
    whole, rest = divmod(at - EPOCH, timedelta(milliseconds=1))
    need(not rest, "a date holds milliseconds only")
    return long(whole)


def decimal128(value):
    """The binary integer form: a sign, an exponent and up to 34 digits, trailing zeros included."""
    number = Decimal(str(value))
    sign, digits, exponent = number.as_tuple()
    high = sign << 63
    if not number.is_finite():
        return struct.pack("<QQ", 0, high | (0x7800 if number.is_infinite() else 0x7C00) << 48)
    whole = int("".join(map(str, digits)))
    while exponent > 6111 and whole and whole < 10**33:
        whole, exponent = whole * 10, exponent - 1
    need(whole < 10**34 and -6176 <= exponent <= 6111, "a decimal holds 34 digits")
    whole |= exponent + 6176 << 113
    return struct.pack("<QQ", whole & 2**64 - 1, whole >> 64 | high)


def read_decimal(raw):
    low, high = struct.unpack("<QQ", raw)
    sign, top = high >> 63, high >> 58 & 31
    if top >= 30:
        return {"$numberDecimal": "NaN" if top == 31 else "-Infinity" if sign else "Infinity"}
    # The other form of the exponent holds more than 34 digits, which the standard reads as zero.
    large = top >> 3 == 3
    exponent = high >> (47 if large else 49) & 0x3FFF
    whole = 0 if large else (high & 2**49 - 1) << 64 | low
    whole = whole if whole < 10**34 else 0
    return Decimal((sign, tuple(map(int, str(whole))), exponent - 6176))


EXTENDED = {
    "$oid": (7, lambda v: exactly(bytes.fromhex(v), 12)),
    "$date": (9, moment),
    "$numberInt": (16, lambda v: struct.pack("<i", int(v))),
    "$numberLong": (18, long),
    "$numberDouble": (1, lambda v: struct.pack("<d", float(v))),
    "$numberDecimal": (19, decimal128),
    "$binary": (5, lambda v: binary(b64decode(v["base64"], validate=True), int(v.get("subType", "0"), 16))),
    "$uuid": (5, lambda v: binary(exactly(bytes.fromhex(v.replace("-", "")), 16), 4)),
    "$regularExpression": (11, lambda v: cstring(v["pattern"]) + cstring("".join(sorted(v["options"])))),
    "$timestamp": (17, lambda v: struct.pack("<II", v["i"], v["t"])),
    "$code": (13, text), "$symbol": (14, text),
    "$minKey": (255, lambda _: b""), "$maxKey": (127, lambda _: b""), "$undefined": (6, lambda _: b""),
}


def exactly(raw, size):
    need(len(raw) == size, f"expected {size} bytes")
    return raw


def decode(raw):
    value, at = document(memoryview(raw), 0)
    need(at == len(raw), "invalid MongoDB document")
    return value


def document(raw, at, listed=False):
    size = struct.unpack_from("<i", raw, at)[0]
    end = at + size - 1
    need(size >= 5 and end < len(raw) and raw[end] == 0, "invalid MongoDB document")
    at += 4
    result = {}
    while at < end:
        kind = raw[at]
        name, at = read_cstring(raw, at + 1)
        need(name not in result, f"a document holds the field {name!r} twice")
        result[name], at = value(raw, at, kind)
    need(at == end, "invalid MongoDB document")
    return list(result.values()) if listed else result, end + 1


def read_cstring(raw, at):
    end = at
    while raw[end]:
        end += 1
    return str(raw[at:end], "utf-8"), end + 1


def read_text(raw, at):
    end = at + 4 + struct.unpack_from("<i", raw, at)[0]
    return str(raw[at + 4:end - 1], "utf-8"), end


def value(raw, at, kind):
    if kind in SIZES:
        end = at + SIZES[kind]
        return READ[kind](bytes(raw[at:end])), end
    if kind in (3, 4):
        found, at = document(raw, at, kind == 4)
        key = next(iter(found), None) if kind == 3 and len(found) == 1 else None
        # What the application stored as a document with this key is not a value of that type.
        return {"$literal": found} if key in EXTENDED else found, at
    if kind in (2, 13, 14):
        found, at = read_text(raw, at)
        return found if kind == 2 else {"$code" if kind == 13 else "$symbol": found}, at
    if kind == 5:
        size, sub = struct.unpack_from("<iB", raw, at)
        data = bytes(raw[at + 5:at + 5 + size])
        return {"$binary": {"base64": b64encode(data).decode(), "subType": f"{sub:02x}"}}, at + 5 + size
    need(kind == 11, f"a MongoDB value of type {kind} cannot be read")
    pattern, at = read_cstring(raw, at)
    options, at = read_cstring(raw, at)
    return {"$regularExpression": {"pattern": pattern, "options": options}}, at


def read_double(raw):
    found, = struct.unpack("<d", raw)
    if math.isfinite(found):
        return found
    return {"$numberDouble": "NaN" if math.isnan(found) else "Infinity" if found > 0 else "-Infinity"}


def read_moment(raw):
    found, = struct.unpack("<q", raw)
    try:
        shown = (EPOCH + timedelta(milliseconds=found)).isoformat(timespec="milliseconds" if found % 1000 else "seconds")
    except OverflowError:
        return {"$date": {"$numberLong": str(found)}}
    return {"$date": shown.replace("+00:00", "Z")}


def read_stamp(raw):
    i, t = struct.unpack("<II", raw)
    return {"$timestamp": {"t": t, "i": i}}


SIZES = {1: 8, 6: 0, 7: 12, 8: 1, 9: 8, 10: 0, 16: 4, 17: 8, 18: 8, 19: 16, 127: 0, 255: 0}
READ = {1: read_double, 6: lambda _: {"$undefined": True}, 7: lambda raw: {"$oid": raw.hex()},
        8: lambda raw: raw != b"\0", 9: read_moment, 10: lambda _: None, 17: read_stamp, 19: read_decimal,
        16: lambda raw: struct.unpack("<i", raw)[0], 18: lambda raw: struct.unpack("<q", raw)[0],
        127: lambda _: {"$maxKey": 1}, 255: lambda _: {"$minKey": 1}}
