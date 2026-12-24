"""Names what the application changed in its database and no step read. That is no error, since most applications keep a log
or a history. But a rule says nothing about it, so the result does.

It compares each table before and after a fixed choice of cases, which gets thinner: the 1st, 2nd, 3rd, 5th, 8th, 12th, 18th
and so on. A table counts as read if a `read` step names it, even if that shows only some of its rows."""
import json
import re
from sqlite3 import Error

if __package__:
    from .db_inside import sources
    from .outside import note
else:
    from db_inside import sources
    from outside import note

LIMIT, SHOWN = 1000, 20  # Rows or keys that are compared, and names in one message.


def listed(names, area):
    """Some of the names. A key often holds a number of its own, which another run would not repeat."""
    names = sorted({re.sub(r"[0-9a-f]{8,}|\d+", "*", name.replace(area, "{name}")) for name in names} if area else names)
    return ", ".join(names[:SHOWN]) + (f" and {len(names) - SHOWN} more" if len(names) > SHOWN else "")


def reads(plan):
    """Every `read` of a scenario, however deep it is."""
    if isinstance(plan, list):
        return [found for part in plan for found in reads(part)]
    if not isinstance(plan, dict):
        return []
    return ([plan["read"]] if "read" in plan else []) + reads(list(plan.values()))


def texts(value):
    """Every text in a value."""
    if isinstance(value, (list, tuple, dict)):
        return [found for part in (value.values() if isinstance(value, dict) else value) for found in texts(part)]
    return [value] if isinstance(value, str) else []


def plain(name):
    return re.sub(r"\W", "_", name)


def named(name, text, quoted):
    """True if a text reads what has this name, and does not only have a column of that name. Only a lone query, with what is
    quoted in its SQL, is clear enough for that. In anything else every mention counts."""
    if not re.search(rf"(?<![\w$#@]){re.escape(name.lower())}(?![\w$#@])", text):
        return False
    if not quoted or not re.match(r"\s*(?:create\b[^;]*?\bas\s+)?[\s(]*(?:select|with)\b", text):
        return True
    text = re.sub(quoted + r"|--[^\n]*|/\*.*?\*/", lambda m: " " if m[0][:2] in ("--", "/*") else f" {plain(m[0][1:-1])} ", text, flags=re.S)
    name, known = plain(name.lower()), [re.split(r"\s*\.\s*", source)[-1] for source in sources(text)]
    return not known or name in known or re.search(rf"\b{name}\s*\(", text) is not None


class Unread:
    def __init__(self, database, plan):
        self.database, self.reads = database, [database.own(read) for read in reads(plan)]
        self.cases, self.next, self.before, self.problem = 0, 0, None, None
        self.changed, self.large, self.open = set(), set(), set()

    def ask(self, question, default=None):
        try:
            return self.database.ask(question)
        except (ValueError, LookupError, TypeError, OSError, Error) as exc:
            self.problem = self.problem or f"it could not look, because of this: {exc}"
            return default

    def state(self, server):
        """What each table holds, as one value that changes with it, or None for one that is too large."""
        if not getattr(server, "state", None):
            self.problem = "it cannot look on this kind of database"
            return None
        found = server.state(self.large)
        self.large |= {name for name, held in found.items() if held is None}
        return found

    def begin(self):
        """The database is ready for a case."""
        if self.cases == self.next and not self.problem:
            self.before = self.ask(self.state)
            self.next += 1 + self.next // 2
        self.cases += 1

    def end(self):
        """That case is over."""
        before, self.before = self.before, None
        if before is None or (after := self.ask(self.state)) is None:
            return
        self.changed |= {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
        self.open |= set(self.ask(lambda server: server.unfinished() if hasattr(server, "unfinished") else (), ()))

    def read(self, server):
        """The names among those found that a step reads, also through a view or a function."""
        found = self.changed | self.large
        if hasattr(server, "reads"):
            return {name for name in found if server.reads(name, self.reads)}
        quoted = getattr(server, "QUOTED", None)
        read = [text.lower() for text in (texts(self.reads) if quoted else [json.dumps(self.reads)])]
        rows = [(name, source.lower()) for name, source in server.views() if source] if found else []
        while used := [row for row in rows if any(named(row[0], text, quoted) for text in read)]:
            read += [source for _, source in used]
            rows = [row for row in rows if row not in used]
        return {name for name in found if any(named(name.rpartition(".")[2], text, quoted) for text in read)}

    def tell(self):
        """Say it in the result. A stored pass says it again."""
        self.end()
        seen = self.ask(self.read, set())
        for names, said in ((self.changed - self.large - seen, "the application changed what no step reads: "),
                            (self.open, "the application left a transaction open that changed "),
                            (self.large - seen, f"no step reads these, and they hold more than {LIMIT:,} rows, so Proof Harness did not look "
                                                "for changes in them: ")):
            if names:
                note(said + listed(names, self.database.area), stored=True)
        if self.problem and self.cases:
            note(f"Proof Harness does not name what the application changes and no step reads: {self.problem}", stored=True)
