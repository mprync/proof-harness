"""Choose rows for inputs that cannot be listed: from what the application's source names, and from what its branches need."""
from collections import Counter, namedtuple
from decimal import Decimal
from itertools import permutations
import json
import os
from pathlib import Path
from random import Random
import re
from threading import Timer

from .manifest import parse
from .mutate import FAMILIES, GO, NUMBER, PHP, PYTHON, RUBY, Family

RULE = Family(r"\#[^\n]*", r'"(?:[^"\\\n]|\\.)*"', None)
LONGEST = 200  # Characters. A longer literal is a message or a document, not a value that a condition compares.
TALLEST = 4200  # Characters of one text made for a length. Common limits end at 4,000.
NEAR = 4  # Literals between two that one row combines, or lines between a branch and a literal beside it.
ASSIGNED = re.compile(r"[^=]*?([^\W\d]\w*)\s*(?::[^=]*)?=(?![=~])")
ROWS = 4096  # Rows of the engine's own sample that the others are made from.
BATCH = 128
LEAST, MOST = -(2**63), 2**63 - 1
ESCAPE = re.compile(r"\\(?:u\{([\da-fA-F]+)\}|u([\da-fA-F]{4})|x([\da-fA-F]{2})|(.))", re.S)
ESCAPED = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "b": "\b", "f": "\f", "v": "\v", "e": "\x1b", "\n": ""}
# What a template or a pattern puts between the characters it means.
BETWEEN = re.compile(r"[$#]?\{[^{}]*\}|%[sdf]|\\.|[\[\]()^$*+?|]+")
QUOTES = re.compile(r"""([$@]*[a-zA-Z]{0,2})\#*('''|\"{3,}|["'`/])(.*)\2\#*[a-z]*\s*""", re.S)
PERCENT = r"%[qQwWiI](?:\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}|<[^<>]*>|\|[^|]*\||![^!]*!)"  # A text or a list of words in Ruby.

# The rows to add, how many literals they hold and how many found no place, the rows that branches asked for, and what
# the search says about branches: None if nothing reports them, and a reason if the application stopped.
Found = namedtuple("Found", "rows literals left bred branches")


# Literals

def scan(text, family):
    """Every number and text in source code, each with its place. A comment holds none."""
    kinds = [f"(?P<string>{family.string})", f"(?P<comment>{family.comment})"]
    if family in (PYTHON, PHP):
        kinds.reverse()
    if family is RUBY:
        kinds.append(rf"(?P<percent>{PERCENT})")
    pattern = re.compile("|".join((*kinds, rf"(?P<number>(?:(?<![\w.)\]])-)?(?<![\w.])(?:{NUMBER}))")), re.M | re.S)
    for found in pattern.finditer(text):
        if found.lastgroup == "number":
            yield found.start(), number(found.group())
        elif found.lastgroup == "percent":
            for text in found[0][3:-1].split() if found[0][1] in "wWiI" else [found[0][3:-1]]:
                yield found.start(), text
        elif found.lastgroup != "comment":
            yield found.start(), plain(found.group().strip(), family)


def number(text):
    text = text.replace("_", "").lower()
    sign, text = (-1, text[1:]) if text[0] == "-" else (1, text)
    if base := {"0x": 16, "0b": 2, "0o": 8}.get(text[:2]):
        return sign * Decimal(int(re.match(r"[\da-f]+" if base == 16 else r"\d+", text[2:])[0], base))
    return sign * Decimal(re.match(r"\d+(?:\.\d+)?(?:e[+-]?\d+)?", text)[0])


def plain(text, family):
    """What a string literal means."""
    if text[0] == ":":
        return text[1:]
    quoted = QUOTES.fullmatch(text)
    if not quoted:
        return text
    if family in (PHP, RUBY) and quoted[2] == "'":
        return re.sub(r"\\([\\'])", r"\1", quoted[3])
    raw = re.search("[@rR]", quoted[1]) or family is GO and quoted[2] == "`"
    return quoted[3] if raw else escaped(quoted[3])


def escaped(text):
    def meant(found):
        code = found[1] or found[2] or found[3]
        if code is None:
            return ESCAPED.get(found[4], found[4])
        return chr(int(code, 16)) if int(code, 16) < 0x110000 else found[0]

    if "\\" in text:
        text = ESCAPE.sub(meant, text).encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return text


class Source:
    """The literals of one file, each with its line."""

    def __init__(self, text, family):
        self.lines = text.split("\n")
        self.placed = []
        line, last = 0, 0
        for start, literal in scan(text, family):
            line += text.count("\n", last, start)
            last = start
            self.placed.append((line, literal))
        self.literals = [literal for _, literal in self.placed]

    def around(self, line):
        """The numbers of the lines around line `line`, which counts from 1."""
        return range(max(0, line - 1 - NEAR), min(len(self.lines), line + NEAR))


class Literals:
    """The source of each file, read once for each version of it."""

    def __init__(self):
        self.files = {}

    def of(self, file):
        family = FAMILIES.get(file.suffix)
        if family is None:
            return Source("", RULE)
        try:
            now = file.stat()
            stamp = now.st_mtime_ns, now.st_size, now.st_ino
            if self.files.get(file, (None,))[0] != stamp:
                self.files[file] = stamp, Source(file.read_text("utf-8"), family)
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"cannot read {file.name} for its literals: {exc}") from exc
        return self.files[file][1]


def beside(places, sources):
    """The literals around some places, and those of the constants that the lines there name."""
    around = {(name, line) for name, at in places if name in sources for line in sources[name].around(at)}
    words = {word for name, line in around for word in re.findall(r"\w+", sources[name].lines[line])}
    return [literal for name, source in sources.items() for line, literal in source.placed
            if (name, line) in around or (found := ASSIGNED.match(source.lines[line])) and found[1] in words]


# Values for one input. A number counts units of its last decimal place.

def units(value, places):
    """The units of a number, or None if the input cannot hold it."""
    if value.adjusted() > 19:
        return None
    moved = value.scaleb(places)
    whole = int(moved)
    return whole if whole == moved and LEAST <= whole <= MOST else None


def exact(kind, literal):
    """Values that a condition on this literal most likely compares."""
    if kind == "text":
        if isinstance(literal, str):
            return [literal] if len(literal) <= LONGEST else []
        return ["a" * int(literal)] if literal == literal.to_integral_value() and 0 < literal <= TALLEST else []
    if isinstance(literal, str):
        return []
    # An amount in cents can be compared with a whole number.
    return [n for n in dict.fromkeys((units(literal, kind), units(literal, 0))) if n is not None]


def near(kind, literal):
    """Values just beside it."""
    if kind == "text":
        if isinstance(literal, Decimal):
            return [text for step in (-1, 1) for text in exact(kind, literal + step)] + [f"{literal:f}"[:LONGEST]]
        if len(literal) > LONGEST:
            return []
        parts = [part for part in BETWEEN.split(literal) if part.strip() and part != literal]
        return [*dict.fromkeys(parts), literal + "a", literal[:-1], literal.swapcase()]
    if isinstance(literal, str):
        return [n for n in exact(kind, Decimal(literal))] if re.fullmatch(r"-?\d{1,19}(\.\d{1,9})?", literal) else []
    values = exact(kind, literal) or exact(kind, literal.to_integral_value()) if literal.adjusted() < 19 else []
    return [n for value in values for n in (value - 1, value + 1, -value) if LEAST <= n <= MOST]


def held(values, kind, largest):
    """The values that the application's language holds exactly."""
    return values if kind == "text" or largest == MOST else [n for n in values if abs(n) <= top(kind, largest)]


def top(kind, largest):
    # Binary fractions keep every number of 15 digits.
    return largest if kind == 0 or largest == MOST else min(largest, 10**15 - 1)


def read(kind, text):
    """One cell as the engine writes it. A cell of a listed input stays as it is."""
    if kind is None:
        return text
    return json.loads(text) if kind == "text" else int(Decimal(text).scaleb(kind))


def write(kind, value):
    if kind is None:
        return value
    if kind == "text":
        return json.dumps(value)
    digits = str(abs(value)).zfill(kind + 1)
    return "-" * (value < 0) + (f"{digits[:-kind]}.{digits[-kind:]}" if kind else digits)


# Rows

def rows_from(literals, kinds, base, most, largest=MOST):
    """Rows that hold one literal, then two that are close together in the source, then a value beside one literal.

    Also returns how many literals found a place, and how many did not."""
    columns = [i for i, kind in enumerate(kinds) if kind is not None]
    placed, rows = {}, {}

    def add(*values):
        if len(rows) == most:
            return False
        row = [*base[len(rows) % len(base)]]
        for column, value in values:
            row[column] = value
        rows.setdefault(tuple(row))
        return True

    def alone(choose):
        for literal in literals:
            for column in columns:
                for value in held(choose(kinds[column], literal), kinds[column], largest):
                    placed[literal] = add((column, value)) or placed.get(literal, False)

    def pairs():
        for apart in range(1, NEAR + 1):
            for one, other in zip(literals, literals[apart:]):
                for first, second in permutations(columns, 2):
                    for value, also in zip(held(exact(kinds[first], one)[:1], kinds[first], largest),
                                           held(exact(kinds[second], other)[:1], kinds[second], largest)):
                        if not add((first, value), (second, also)):
                            return

    alone(exact)
    pairs()
    alone(near)
    used = sum(placed.values())
    return [*rows], used, len(placed) - used


class Breeder:
    """Change rows that reached something new, a little at a time."""

    def __init__(self, seed, kinds, base, largest=MOST):
        self.random = Random(seed)
        self.largest = largest
        self.kinds, self.base = kinds, base
        self.open = [i for i, kind in enumerate(kinds) if kind is not None]
        self.parents, self.pool, self.close = [], {i: [] for i in self.open}, {i: [] for i in self.open}
        self.rounds = []
        self.sizes = [*range(41)]

    def aim(self, literals):
        """Prefer the literals beside the branches that are left."""
        self.close = {i: [] for i in self.open}
        self.learn(literals, self.close)

    def learn(self, literals, pools=None):
        for column, pool in (self.pool if pools is None else pools).items():
            kind = self.kinds[column]
            values = [value for literal in literals for value in (*exact(kind, literal), *near(kind, literal))]
            pool += held(values, kind, self.largest)
        self.sizes += (int(n) for n in literals if isinstance(n, Decimal) and n == n.to_integral_value() and 0 < n <= TALLEST)

    def add(self, row):
        self.parents.append(row)
        self.rounds.append(self.each(row))

    def each(self, row):
        """The row with every known value in turn. Text also takes one in place, so its length stays."""
        turns = []
        for pools in self.close, self.pool:
            some = [(column, value) for column, pool in pools.items() for value in dict.fromkeys(pool)]
            self.random.shuffle(some)
            turns += some
            if pools is self.close:
                # Two inputs are often compared with a fixed distance between them.
                turns += [(column, self.clamped(row[other] + sign * value, column)) for column, value in some for other in self.open
                          if other != column and self.kinds[other] == self.kinds[column] != "text" for sign in (1, -1)]
        for column, value in dict.fromkeys(turns):
            old = row[column]
            changed = [value]
            if self.kinds[column] == "text" and 0 < len(value) < len(old):
                changed += value + old[len(value):], old[:-len(value)] + value
            for new in changed:
                yield (*row[:column], new, *row[column + 1:])

    def child(self):
        pick = self.random.choice
        # Half of the rows go through the known values, for the rows that reached something last.
        while self.rounds and self.random.random() < .5:
            turn = pick(self.rounds[-8:])
            if row := next(turn, None):
                return row
            self.rounds.remove(turn)
        parents = self.parents[-8:] if self.parents and self.random.random() < .5 else self.parents or self.base
        row = [*pick(parents)]
        if self.random.random() < .2:
            other = pick(self.parents or self.base)
            row = [pick(pair) for pair in zip(row, other)]
        for _ in range(pick((1, 1, 2, 3))):
            column = pick(self.open)
            kind = self.kinds[column]
            row[column] = self.text(row[column], column) if kind == "text" else self.number(row, column)
        for column, kind in enumerate(self.kinds):
            if kind is None and self.random.random() < .2:
                row[column] = pick(self.base)[column]
        return tuple(row)

    def known(self, column):
        close = self.close[column]
        return close if close and self.random.random() < .7 else self.pool[column]

    def number(self, row, column):
        value, pool, rng = row[column], self.known(column) or [0], self.random
        other = rng.choice([row[i] for i in self.open if self.kinds[i] == self.kinds[column]])
        value = rng.choice((
            lambda: rng.choice(pool), lambda: value + rng.randint(-10, 10), lambda: -value, lambda: value * 2,
            lambda: value // 2, lambda: value + rng.choice(pool), lambda: value * 10 + rng.randrange(10),
            lambda: rng.randrange(10 ** rng.randint(1, 7)),
            # Two inputs are often compared with each other, or with a fixed distance between them.
            lambda: other + rng.randint(-1, 1), lambda: other + rng.choice((-1, 1)) * rng.choice(pool),
        ))()
        return self.clamped(value, column)

    def clamped(self, value, column):
        most = top(self.kinds[column], self.largest)
        return min(max(value, LEAST if most == MOST else -most), most)

    def text(self, value, column):
        pool, rng = self.known(column) or ["a"], self.random
        letters = value or rng.choice(pool) or "a"
        start, end = sorted((rng.randint(0, len(value)), rng.randint(0, len(value))))
        size = rng.choice(self.sizes)
        value = rng.choice((
            lambda: rng.choice(pool), lambda: value[:start] + rng.choice(pool) + value[start:],
            lambda: value + rng.choice(pool), lambda: rng.choice(pool) + value, lambda: value[:start] + value[end:],
            lambda: (letters * size)[:size], lambda: value[:size], lambda: value[start:end],
            lambda: value[:start] + chr(rng.randrange(32, 127)) + value[start + 1:],
            lambda: "".join(chr(rng.randrange(32, 127)) for _ in range(size)),
            lambda: str(rng.randrange(10 ** rng.randint(1, 7))),
        ))()
        return value[:TALLEST]


# Branches

STOPPED = "the application stopped while Proof Harness looked for inputs that reach its branches"


class Stopped(Exception):
    """The application did not answer. The run that follows says why."""


class Look:
    """A process of the application that says which rows took a branch no earlier row had taken."""

    def __init__(self, process, kinds, timeout):
        self.process, self.kinds, self.timeout = process, kinds, timeout

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.process.kill()
        with self.process:
            pass

    def line(self, data=b""):
        """Send some rows, or nothing more, and wait for the answer."""
        timer = Timer(self.timeout, self.process.kill)
        timer.start()
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush() if data else self.process.stdin.close()
            answer = self.process.stdout.readline()
        except OSError:
            answer = b""
        finally:
            timer.cancel()
        if not answer:
            raise Stopped
        return parse(answer)

    def rows(self, rows):
        body = ",".join(f"[{','.join(map(write, self.kinds, row))}]" for row in rows)
        return self.line(f"[{body}]\n".encode())


def search(look, breeder, first, most, load, sources):
    """Send rows, then rows bred from those that reached something new, until nothing new shows for a while.

    Returns the rows that reached something new, and the branches that no row reached or None if the application stopped."""
    fresh, idle, batch, left = {}, 0, [], None
    try:
        while True:
            answer = look.rows(batch)
            # The application can load a file late, and its literals count too.
            for name in answer["files"]:
                breeder.learn(load(name))
            if answer["left"] != left:
                left = answer["left"]
                breeder.aim(beside(left, sources))
            for at in answer["new"]:
                fresh.setdefault(batch[at])
                breeder.add(batch[at])
            if first:
                batch, first = first[:BATCH], first[BATCH:]
                continue
            idle = 0 if answer["new"] else idle + len(batch)
            if not left or idle >= 2 * most:
                return fresh, look.line()
            batch = [breeder.child() for _ in range(BATCH)]
    except Stopped:
        return {**fresh, **dict.fromkeys(batch)}, None


def choose(drawn, seed, count, files, rule, literals, start, timeout, largest):
    """Choose the rows that a run adds to its own sample. `start` starts the application, or is None if it reports no branch."""
    kinds = drawn["any"]
    base = [tuple(map(read, kinds, row)) for row in drawn["rows"]]
    sources = {}

    def load(name):
        file = Path(os.path.realpath(name))
        if str(file) in sources:
            return []
        sources[str(file)] = literals.of(file)
        return sources[str(file)].literals

    named = [literal for _, literal in scan(rule, RULE)]
    for name in files:
        named += load(name)
    if start is None:
        rows, used, left = rows_from(named, kinds, base, count, largest)
        return Found([[*map(write, kinds, row)] for row in rows], used, left, 0, None)
    breeder = Breeder(seed, kinds, base, largest)
    breeder.learn(named)
    with Look(start(), kinds, timeout) as look:
        try:
            for name in look.rows([])["files"]:
                more = load(name)
                named += more
                breeder.learn(more)
        except Stopped:
            pass  # The search meets the same end.
        rows, used, left = rows_from(named, kinds, base, count, largest)
        fresh, reached = search(look, breeder, base + rows, len(base), load, sources)
    taken = {*rows}
    bred = [row for row in fresh if row not in taken]
    return Found([[*map(write, kinds, row)] for row in rows + bred], used, left, len(bred), reached or STOPPED)


def missed(found, root):
    """The branches that no flow reached, each with the flows that ran its function, those that the language cannot tell,
    what a report never names, and the flows that cannot say anything."""
    entered, count, sayings, untold, limits, unknown = {}, Counter(), {}, {}, set(), []
    root = os.path.realpath(root)

    def show(file, line, said):
        return f"{os.path.relpath(os.path.realpath(file), root)}:{line}: {said}"

    for key, one in found.items():
        if not isinstance(one.branches, dict) or one.branches.get("unread"):
            unknown.append(key)
            continue
        for name in one.branches["entered"]:
            entered.setdefault(name, []).append(key)
        limits.update(one.branches["limits"])
        # Another flow may have reached it in the same function.
        count.update({(name, file, at) for name, file, _, _, at in one.branches["unreached"]})
        for name, file, line, said, at in one.branches["unreached"]:
            sayings.setdefault((name, file, at), []).append((line, said))
        for file, line, said in one.branches.get("untold", ()):
            untold.setdefault((file, line, said), []).append(key)
    left, behind = {}, {}
    for item in (item for item, flows in count.items() if flows == len(entered[item[0]])):
        said = min(((len(said), line, said) for line, said in sayings[item] if said), default=None)
        if said:
            left[item[1], *said[1:]] = item[0]
        else:
            behind.setdefault(item[0], (item[1], sayings[item][0][0]))
    # Code behind one thing in one flow and behind another in the next still never ran.
    for name, (file, line) in behind.items():
        if name not in left.values():
            left[file, line, "code from here never ran"] = name
    return ({show(*item): entered[left[item]] for item in sorted(left)}, {show(*item): untold[item] for item in sorted(untold)}, sorted(limits), unknown)
