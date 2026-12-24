"""PNG pictures: compare every pixel with the approved one and draw where they differ."""
import struct
import zlib

if __package__ == "browser":
    from manifest import require
else:
    from ..manifest import require

MARK = b"\x89PNG\r\n\x1a\n"
RED = b"\xe0\x00\x5a"
TALLEST = 16_000  # Browsers draw nothing reliable beyond this.


def chunks(data):
    require(data.startswith(MARK), "not a PNG picture")
    at = len(MARK)
    while at < len(data):
        size, = struct.unpack_from(">I", data, at)
        kind, body = data[at + 4:at + 8], data[at + 8:at + 8 + size]
        require(len(body) == size and data[at + 8 + size:at + 12 + size] == struct.pack(">I", zlib.crc32(kind + body)),
                "the picture is damaged")
        yield kind, body
        at += 12 + size


def chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


class Picture:
    def __init__(self, data):
        self.data, self.about, packed, self.colours = data, {}, [], None
        for kind, body in chunks(data):
            if kind == b"IHDR":
                self.width, self.height, depth, self.colour, *rest = struct.unpack(">IIBBBBB", body)
                require(depth == 8 and self.colour in (2, 6) and rest == [0, 0, 0], "expected a PNG with 8-bit colours")
            elif kind == b"IDAT":
                packed.append(body)
            elif kind == b"tEXt":
                name, _, value = body.partition(b"\0")
                self.about[name.decode("latin-1")] = value.decode("latin-1")
        self.packed = b"".join(packed)

    def labelled(self, about):
        """The same picture, saying which browser drew it."""
        end = len(MARK) + 25  # After the header, which always has this size.
        notes = b"".join(chunk(b"tEXt", f"{name}\0{value}".encode("latin-1")) for name, value in about.items())
        return self.data[:end] + notes + self.data[end:]

    def rows(self):
        """Red, green and blue of every row. A browser's picture of a page has nothing transparent."""
        if self.colours is None:
            size = 4 if self.colour == 6 else 3
            raw, line = zlib.decompress(self.packed), self.width * size
            require(len(raw) == (line + 1) * self.height, "the picture is incomplete")
            above, self.colours = bytes(line), []
            for y in range(self.height):
                at = y * (line + 1)
                above = unfiltered(raw[at], raw[at + 1:at + 1 + line], above, size)
                if size == 4:
                    row = bytearray(3 * self.width)
                    for part in range(3):
                        row[part::3] = above[part::4]
                    require(above[3::4] == b"\xff" * self.width, "the picture is transparent")
                    self.colours.append(bytes(row))
                else:
                    self.colours.append(bytes(above))
        return self.colours


def unfiltered(kind, line, above, size):
    if kind == 0:
        return line
    out = bytearray(line)
    if kind == 1:
        for i in range(size, len(out)):
            out[i] = (out[i] + out[i - size]) & 255
    elif kind == 2:
        for i, value in enumerate(above):
            out[i] = (out[i] + value) & 255
    elif kind == 3:
        for i, value in enumerate(above):
            out[i] = (out[i] + ((out[i - size] if i >= size else 0) + value >> 1)) & 255
    elif kind == 4:
        for i, up in enumerate(above):
            left, corner = (out[i - size], above[i - size]) if i >= size else (0, 0)
            a, b, c = abs(up - corner), abs(left - corner), abs(left + up - 2 * corner)
            out[i] = (out[i] + (left if a <= b and a <= c else up if b <= c else corner)) & 255
    else:
        raise ValueError("unknown PNG filter")
    return bytes(out)


def write(rows, about):
    width = len(rows[0]) // 3
    return MARK + chunk(b"IHDR", struct.pack(">IIBBBBB", width, len(rows), 8, 2, 0, 0, 0)) + b"".join(
        chunk(b"tEXt", f"{name}\0{value}".encode("latin-1")) for name, value in about.items()) + chunk(
        b"IDAT", zlib.compress(b"".join(b"\0" + row for row in rows), 6)) + chunk(b"IEND", b"")


def stacked(pictures, gap=8):
    """The rows of several pictures below each other, with grey between and beside them."""
    width, rows = max(p.width for p in pictures), []
    for picture in pictures:
        rows += [b"\x80" * (3 * width)] * (gap if rows else 0)
        rows += [row + b"\x80" * (3 * (width - picture.width)) for row in picture.rows()]
    return rows


def differences(old, new):
    """The runs of pixels, as (row, first, last), that differ. None if the sizes do."""
    if (old.width, old.height) != (new.width, new.height):
        return None
    if old.packed == new.packed and old.colour == new.colour:
        return []
    found = []
    for y, (one, two) in enumerate(zip(old.rows(), new.rows())):
        if one == two:
            continue
        start = None
        for x in range(old.width + 1):
            here = x < old.width and one[3 * x:3 * x + 3] != two[3 * x:3 * x + 3]
            if here and start is None:
                start = x
            elif not here and start is not None:
                found.append((y, start, x - 1))
                start = None
    return found


def boxes(runs, near=12):
    """Rectangles around the differences, with close ones joined."""
    found = []
    for y, first, last in runs:
        box = [first, y, last, y]
        joined = True
        while joined:
            joined = False
            for other in found:
                if box[0] <= other[2] + near and other[0] <= box[2] + near and box[1] <= other[3] + near and other[1] <= box[3] + near:
                    found.remove(other)
                    box = [min(box[0], other[0]), min(box[1], other[1]), max(box[2], other[2]), max(box[3], other[3])]
                    joined = True
                    break
        found.append(box)
    return found


def drawn(old, new, runs):
    """The approved picture, the new one and a pale copy with every difference in red inside a red box, side by side."""
    height, gap, blank = max(old.height, new.height), b"\x80" * 24, b"\xff"
    sides = [[*side.rows(), *[blank * (3 * side.width)] * (height - side.height)] for side in (old, new)]
    pale = bytes(192 + value // 4 for value in range(256))
    last = [bytearray(row.translate(pale)) for row in sides[1]]
    for y, first, end in runs or ():
        last[y][3 * first:3 * end + 3] = RED * (end - first + 1)
    for left, top, right, bottom in boxes(runs or ()):
        left, top, right, bottom = max(left - 4, 0), max(top - 4, 0), min(right + 4, new.width - 1), min(bottom + 4, new.height - 1)
        for y in range(top, bottom + 1):
            if y in (top, bottom):
                last[y][3 * left:3 * right + 3] = RED * (right - left + 1)
            else:
                last[y][3 * left:3 * left + 3] = last[y][3 * right:3 * right + 3] = RED
    return [one + gap + two + gap + bytes(three) for one, two, three in zip(*sides, last)]
