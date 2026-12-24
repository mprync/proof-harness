"""AES in cipher block chaining mode, for the one database whose sign-in needs it. Not for bulk data."""


def double(b):
    return b << 1 ^ (0x11B if b & 0x80 else 0)


def times(a, b):
    """The product of two bytes in AES's field."""
    total = 0
    while b:
        total ^= a if b & 1 else 0
        a, b = double(a), b >> 1
    return total


def substitutes():
    box, power, inverse = [0x63] * 256, 1, 1
    while True:
        power ^= double(power)  # Times 3, which reaches every byte except 0.
        for shift in (1, 2, 4):  # Divided by 3.
            inverse ^= inverse << shift & 0xFF
        inverse ^= 9 if inverse & 0x80 else 0
        turned = inverse * 0x101
        box[power] = (turned ^ turned >> 7 ^ turned >> 6 ^ turned >> 5 ^ turned >> 4) & 0xFF ^ 0x63
        if power == 1:
            return bytes(box)


BOX = substitutes()
BACK = bytes(BOX.index(b) for b in range(256))
MIX, UNMIX = (2, 3, 1, 1), (14, 11, 13, 9)
PRODUCT = {by: bytes(times(b, by) for b in range(256)) for by in {*MIX, *UNMIX}}
ROWS = bytes(i * 5 % 16 for i in range(16))
UNROWS = bytes(i * 13 % 16 for i in range(16))


def xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def expand(key):
    words, size, constant = [key[i:i + 4] for i in range(0, len(key), 4)], len(key) // 4, 1
    while len(words) < 4 * (size + 7):
        last = words[-1]
        if len(words) % size == 0:
            last = xor((last[1:] + last[:1]).translate(BOX), (constant, 0, 0, 0))
            constant = double(constant)
        elif size > 6 and len(words) % size == 4:
            last = last.translate(BOX)
        words.append(xor(words[-size], last))
    return [b"".join(words[i:i + 4]) for i in range(0, len(words), 4)]


def mixed(state, by):
    return bytes(PRODUCT[by[-row % 4]][state[at]] ^ PRODUCT[by[(1 - row) % 4]][state[at + 1]]
                 ^ PRODUCT[by[(2 - row) % 4]][state[at + 2]] ^ PRODUCT[by[(3 - row) % 4]][state[at + 3]]
                 for at in range(0, 16, 4) for row in range(4))


def encrypt(key, data):
    """Pads as PKCS #7 does and starts from zeros."""
    first, *middle, last = expand(key)
    spare = 16 - len(data) % 16
    data += bytes([spare]) * spare
    block, out = bytes(16), []
    for at in range(0, len(data), 16):
        block = xor(xor(block, data[at:at + 16]), first)
        for part in middle:
            block = xor(mixed(bytes(block[i] for i in ROWS).translate(BOX), MIX), part)
        block = xor(bytes(block[i] for i in ROWS).translate(BOX), last)
        out.append(block)
    return b"".join(out)


def decrypt(key, data):
    """The padding is left in place."""
    first, *middle, last = expand(key)
    before, out = bytes(16), []
    for at in range(0, len(data), 16):
        block = xor(data[at:at + 16], last)
        for part in reversed(middle):
            block = mixed(xor(bytes(block[i] for i in UNROWS).translate(BACK), part), UNMIX)
        out.append(xor(xor(bytes(block[i] for i in UNROWS).translate(BACK), first), before))
        before = data[at:at + 16]
    return b"".join(out)
