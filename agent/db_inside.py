"""What `together` cannot divide: a round trip that holds several statements, a statement that reads one thing to change
another, and code that runs inside the database.

Another group can come in between the parts of each, but nothing outside the server can stop there. So this only finds
them, for the result to name. Which code there is and what leads to it comes from the server's catalogue. Whatever is not
clear counts as something to name."""
from functools import lru_cache
import re
from unicodedata import combining, normalize

if __package__:
    from .db_wire import DatabaseError
    from .outside import note
else:
    from db_wire import DatabaseError
    from outside import note

# A statement that reads or changes rows, without the words that only continue one.
STARTS = re.compile(r"\b(?:(?P<after>then|for|on|key|do|union|all|distinct|except|intersect|minus)\s+)?"
                    r"(?P<word>select|insert|update|delete|merge|values|exec|execute|refresh|lock\s+tables?|(?:replace|truncate|copy|call|load)(?=\s+\w))\b")
CHANGES = {"insert", "update", "delete", "merge", "replace", "copy", "truncate", "load", "refresh"}
# The start of a block, but not of a transaction.
BLOCK = re.compile(r"\s*(?:begin|declare)\b(?!\s*(?:$|;|@|,|tran|work|isolation|read|deferrable|not\s+deferrable|distributed))")
DO = re.compile(r"(?:^|;)\s*do\b")  # Its code is a text.
CONDITION = re.compile(r"\s*(?:(?:begin|else|end)\s+)*(?:if|while)\b")
# What can stand before a statement, and the first words of one that changes no table by itself.
BEFORE = re.compile(r"\s*(?:prepare\s+\w+\s*(?:\([^)]*\))?\s*as\b|explain\b)")
READS = set("select with values table show set declare fetch move close describe desc use analyze begin start commit rollback abort savepoint "
            "release end if else while print return waitfor execute exec call deallocate discard listen unlisten lock (".split())
TOKEN = re.compile(r"[\w$#@:]+(?:\s*\.\s*[\w$#@:]+)*|\S")
CATALOG = re.compile(r"_?(?:pg_|information_schema\b|sys\s*\.)")
# These end a list of tables. These hold a FROM that names none. These can stand between FROM and a name.
ENDS = set("where group order having limit union except intersect minus set returning output for window offset fetch when values select".split())
JOINS = {"join", "inner", "left", "right", "full", "cross", "natural", "with", "option"}
PARTS, SKIPPED = {"extract", "substring", "trim", "overlay"}, {"only", "lateral", "table"}
TABLE = {"", "(", "as", "union", "all", "except", "intersect"}  # After these, TABLE is short for SELECT.
WITH = re.compile(r"([\w$#]+)(?: \( [^()]*\))? as(?:(?: not)? materialized)?$")
SHOWN = 5


@lru_cache(4096)
def statement(text, quoted, loose):
    """How many statements this text has that use rows, whether one of them reads one thing to change another, and how it
    starts. `loose` SQL needs no semicolon between two statements."""
    def plain(match):
        found = match[0]
        if run := re.fullmatch(r"/\*M?!\d*(.*)\*/", found, re.S):
            return f" {run[1]} "  # MySQL runs what is in this comment.
        if found[:2] in ("--", "/*", "//") or found[0] == "#":
            return " "
        # The rest are names. With a line before it, no name is a word of the language.
        return " '' " if found[0] in "'eEqQ$" else " _" + re.sub(r"\W", "_", found[1:-1]) + " "

    text = re.sub(quoted + r"|--[^\n]*|/\*.*?\*/", plain, text, flags=re.S)
    lower = text.lower()
    pieces = [BEFORE.sub("", piece) for piece in lower.split(";")]
    counts = [size(piece) for piece in pieces]
    count = sum(counts if loose else map(bool, counts))
    if count and BLOCK.match(lower):
        count += 1  # It may have a loop.
    count += 2 * len(DO.findall(lower))
    return count, any(mixed(piece) for piece, size in zip(pieces, counts) if size == 1), " ".join(text.split())[:80]


def changes(piece):
    """True if a statement may change a table."""
    first = TOKEN.match(piece.lstrip())
    if not first or re.match(r"\s*copy\b.*\)\s*to\b", piece, re.S):
        return False
    return (first[0] not in READS or bool(re.search(r"\binto\s+(?!outfile|dumpfile)[\w$#]", piece))
            or any(match["word"] in CHANGES for match in STARTS.finditer(piece) if not match["after"]))


def mixed(piece):
    """True if a statement may read a row, and then change something by what was there before another group came in between.
    The rows that it changes are locked and read again, so those alone do not count."""
    if not changes(piece):
        return False
    merges = re.search(r"\bmerge\s+(?:top\b|into\b|\w)", piece) and not re.search(r"\bon\s*\(?\s*1\s*=\s*0\b", piece)
    return bool(merges or re.match(r"\s*refresh\b", piece) or sources(piece))


def sources(piece):
    """The tables that a statement reads, without the one that it changes and what the server says about itself."""
    words, found, known = TOKEN.findall(piece), [], {"dual"}
    lists, opened = [False], []  # Whether each open bracket is in a list of tables, and where it opened.
    target, depth, own = None, 0, False  # What an update or delete changes, and whether its first FROM only says so.

    def reads(at):
        while words[at:at + 1] and words[at] in SKIPPED:
            at += 1
        name, then, last = (words[at:at + 3] + [""] * 3)[:3]
        alias = last if then == "as" else then if re.match(r"\w", then) and then not in ENDS | JOINS else name
        if (re.match(r"[\w$#]", name) and then != "(" and name not in known | {"stdin", "program"} and not CATALOG.match(name)
                and not (alias == target and depth == len(opened))):
            found.append(name)

    for at, word in enumerate(words):
        last = words[at - 1] if at else ""
        if word == "(":
            opened.append(at)
            lists.append(False)
        elif word == ")" and opened:
            lists.pop()
            if name := WITH.search(" ".join(words[:opened.pop()])):
                known.add(name[1])  # From here on, this is a common table expression.
        elif word in ENDS:
            lists[-1] = False
        elif word in ("update", "delete") and last not in ("for", "key", "on", "do", "then"):
            target = next((word for word in words[at + 1:] if word not in SKIPPED), None)
            lists[-1], depth, own = word == "update", len(opened), target in ("from", "top", "low_priority", "quick", "ignore")
        elif word == "from" and own:
            lists[-1], own = True, False
        elif word in ("from", "using") and last != "distinct" and not (opened and words[opened[-1] - 1] in PARTS):
            lists[-1] = True
            reads(at + 1)
        elif word == "join" or word == "," and lists[-1] or word == "table" and last in TABLE:
            reads(at + 1)
    return found


def size(piece):
    others = {match["word"] for match in STARTS.finditer(piece)} - {"select", "values"}
    if re.match(r"[\s(]*(?:select|with)\b", piece) and not others and not changes(piece) and not sources(piece):
        return 0  # A driver asks the catalogue when it connects.
    count = bool(CONDITION.match(piece) and re.search(r"\(\s*(?:select|with)\b", piece))
    while piece != (flat := re.sub(r"\([^()]*\)", lambda m: " from " if "select" in m[0] else " ", piece)):
        piece = flat
    source, found = False, [match for match in STARTS.finditer(piece) if not match["after"]]
    for match, end in zip(found, [*(match.start() for match in found[1:]), len(piece)]):
        word = match["word"]
        if word == "values":
            source = False  # An insert has its rows, so a select after them is another statement.
        elif source and word in ("select", "exec", "execute"):
            source = False
        elif word != "select" or re.search(r"\bfrom\b", piece[match.end():end]):
            count, source = count + 1, word in ("insert", "replace")
    return count


# Code with none of these words uses no table. A select has one only after FROM.
USES = re.compile(r"\b(?:insert|update|delete|merge|replace\s+\w|execute|exec|call|truncate|lock|copy|load|table|from|join|fetch|open|notify"
                  r"|refresh|wrapped)\b|_to_xml")
# Words and comments that say nothing about that. Not one after a quote on its line, which could mean that it is none.
PLAIN = re.compile(r"\bdistinct\s+from\b|\b(?:extract|substring|trim|overlay)\s*\([^()]*?\bfrom\b|'\w*'|/\*(?!m?!)[^'\"`$/]*?\*/"
                   r"|^[^'\"`$\n]*?--\s[^\n]*", re.M)
CHANGED = re.compile(r"\b(?:insert|update|delete|merge|replace|truncate|copy|load)\b")
LOCKS = re.compile(r"\bfor\s+(?:no\s+key\s+)?update\b")
# With one of these a statement can run code whose name it does not show.
HIDES = re.compile(r"""\bu&"|\bprepare\s[^;]*?\sfrom\b|\bexecute\s+immediate\b|\bexec(?:ute)?\s*[(@]|\bsp_executesql\s+@|_to_xml|\bcrosstab"""
                   r"""|\bconnectby|\bdblink|\bts_stat|\bts_rewrite|\btruncate\b[^;]*\bcascade\b""")
UNREADABLE = "\ufffd"


def fold(text):
    """Text as a server compares names: without capitals, accents and the second of two quotes."""
    text = text.casefold()
    if not text.isascii():
        text = "".join(char for char in normalize("NFKD", text) if not combining(char))
    return text.replace('""', '"').replace("``", "`").replace("]]", "]")


def shows(name, text):
    """True if the name can be in this text. It need not stand alone: a name can hold any character."""
    at = text.find(name)
    while at >= 0:
        end = at + len(name)
        if not (text[at - 1:at].isalpha() or text[at - 1:at] == "_" or text[end:end + 1].isalnum() or text[end:end + 1] == "_"):
            return True
        at = text.find(name, at + 1)
    return False


def reached(rows, texts):
    """The names behind which these statements may run code that uses tables.

    The rows come from the server's catalogue: a kind, a name, and the source or what the name leads to, or None if nobody
    may read that. A `routine` runs when a statement or other code names it, and a `trigger` when the table of that name changes.
    `leads` and, for a change alone, `change` say what else is used with a name. No name stands for every statement."""
    found, left, new = set(), [(kind, name and fold(name), name, text) for kind, name, text in rows], []
    for text in map(fold, texts):
        new.append((text, bool(CHANGED.search(LOCKS.sub("", text)))))
        if HIDES.search(text):
            new += [(name, True) for _, name, _, _ in left if name]
    if not new:
        return []
    while new:
        text, more = "\n".join(text for text, _ in new), []
        changed = "\n".join(text for text, change in new if change)
        new = []
        for row in left:
            kind, name, shown, source = row
            within = changed if kind in ("trigger", "change") else text
            if name and not shows(name, within) and (shown.isascii() or UNREADABLE not in within):
                more.append(row)
                continue
            source = source and fold(source)
            if kind in ("routine", "trigger") and (source is None or USES.search(PLAIN.sub(" ", source))):
                found.add(shown)
            if source:
                new.append((source, kind == "change" or name is not None and shows(name, changed) or bool(CHANGED.search(source))))
        left = more
    return sorted(found)


class Inside:
    """Collects what the groups of `together` ask of one database."""

    def __init__(self, client):
        self.quoted, self.loose = getattr(client, "QUOTED", None), getattr(client, "LOOSE", False)
        self.texts, self.found = set(), {}

    def saw(self, texts):
        """The statements of one round trip."""
        self.texts.update(texts)
        read = [statement(text, self.quoted, self.loose) for text in texts]
        if sum(count for count, _, _ in read) > 1:
            shown = next(shown for count, _, shown in read if count)
            self.found.setdefault("several", f"several statements sent at once, such as those that start with {shown}")
        for _, mixed, shown in read:
            if mixed:
                self.found.setdefault("mixed", f"a statement that reads one thing to change another, such as the one that starts with {shown}")

    def add(self, what):
        self.found.setdefault(what, what)

    def tell(self, database):
        """Say it in the result, whose coverage is then `sampled`."""
        said = list(self.found.values())
        if self.texts and hasattr(database, "code"):
            try:
                names = reached(database.code(), self.texts)
            except (DatabaseError, LookupError, TypeError):
                said.append("whatever functions, procedures and triggers it has, which this user may not list")
            else:
                if names:
                    more = f" and {len(names) - SHOWN} more" if len(names) > SHOWN else ""
                    said.append(f"the functions, procedures or triggers behind {', '.join(names[:SHOWN])}{more}")
        if said:
            note("together did not try what another group can do while the database is busy with " + ", or with ".join(said),
                 sampled=True)
