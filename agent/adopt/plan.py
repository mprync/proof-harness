"""Cut a product into pieces, each a function that tests call, with the bugs that a rule for it has to notice."""
from bisect import bisect_right
from collections import namedtuple
import hashlib
import re

from ..mutate import describe, edits
from .functions import functions, line_starts, qualified

ASSIGNED = re.compile(r"\s*(?:(?:export|default|const|let|var|static|pub|final|public|private|readonly|val)\s+)*([A-Za-z_$][\w$]*)\s*(?::[^=\n]+)?=(?![=>])")
RUST_TESTS = re.compile(r"#\[cfg\(test\)\]\s*(?:pub\s+)?mod\s+\w+\s*\{")

# `first` and `last` are lines.
Bug = namedtuple("Bug", "id file first last text edit")


class Source:
    """One source file of the product, with its functions and the bugs to plant in it."""

    def __init__(self, name, text):
        self.name, self.text = name, text
        self.suffix = "." + name.rpartition(".")[2]
        self.starts = line_starts(text)
        self.lines = text.split("\n")
        outer, tests = [], self.test_lines()
        for f in sorted(functions(text, self.suffix), key=lambda f: (f.start, -f.end)):
            if (not outer or f.start > outer[-1].end) and f.start not in tests:
                outer.append(f)
        self.functions = {}
        for f in outer:
            label = qualified(f)
            if label in self.functions:  # A second definition, such as a setter or an overload.
                label = f"{label}@{f.start}"
            self.functions[label] = f
        self.at = {line: label for label, f in self.functions.items() for line in range(f.start, f.end + 1)}
        self.tests = tests

    def test_lines(self):
        """Tests can stand in the source itself."""
        if self.suffix != ".rs":
            return range(0)
        found = RUST_TESTS.search(self.text)
        return range(self.line(found.start()), len(self.lines) + 1) if found else range(0)

    def line(self, offset):
        return bisect_right(self.starts, offset)

    def bugs(self):
        found = []
        for edit in edits(self.text, self.suffix):
            first, last = self.line(edit.start), self.line(max(edit.start, edit.end - 1))
            if first in self.tests:
                continue
            after = hashlib.sha256(edit.after.encode()).hexdigest()[:8]
            found.append(Bug(f"{self.name}:{edit.start}:{edit.end}:{after}", self.name, first, last,
                             self.text[:edit.start] + edit.after + self.text[edit.end:], edit))
        return found

    def shown(self, bug):
        line, before, after = describe(self.text, bug.edit)
        return dict(file=self.name, line=line, before=before, after=after)

    def names(self, line):
        """The names that the statement on this line outside functions gives a value."""
        for at in range(line, 0, -1):
            if at in self.at:
                return None
            if (found := ASSIGNED.match(self.lines[at - 1])) and (at == line or not self.lines[at - 1][:1].isspace()):
                return found[1]
        return None

    def excerpt(self, first, last):
        return "\n".join(line.rstrip("\r") for line in self.lines[first - 1:last])


def load(root, names):
    return {name: Source(name, (root / name).read_bytes().decode("utf-8")) for name in names}


def digest(root, names, command):
    """One version of the product: its source, its tests and how they run."""
    total = hashlib.sha256(repr(command).encode())
    for name in sorted(names):
        file = root / name
        total.update(name.encode() + b"\0" + (hashlib.sha256(file.read_bytes()).digest() if file.is_file() else b"-"))
    return total.hexdigest()


def called(sources, test):
    """The pieces that a test calls itself. Making an object counts only if the test does nothing else with it."""
    found = []
    for file, line, _ in test["direct"]:
        if file in sources and (label := sources[file].at.get(line)):
            found.append((file, label))
    makers = [k for k in found if k[1].rpartition(".")[2].rpartition("::")[2] in ("__init__", "__new__", "constructor", "initialize", "new")]
    others = [k for k in found if k not in makers]
    return sorted(set(others or makers))


def ran(sources, test):
    """The functions that a test reaches."""
    return sorted({(file, label) for file, lines in test["lines"].items() if file in sources
                   for line in lines if (label := sources[file].at.get(line)) and line >= sources[file].functions[label].body})


def key(file, label):
    return f"{file}:{label}"


def pieces(sources, tests):
    """Every piece with its tests. A test that calls no function itself, such as one over HTTP, counts for all that it reaches."""
    found = {}
    for name, test in tests.items():
        direct = called(sources, test)
        test["pieces"] = [key(*k) for k in direct or ran(sources, test)]
        for file, label in direct or ran(sources, test):
            found.setdefault(key(file, label), dict(file=file, function=label, kind="called" if direct else "reached", tests=[]))["tests"].append(name)
    order = sorted(found, key=lambda k: (found[k]["kind"] != "called", size(sources, found[k]), k))
    return {name: found[name] for name in order}


def size(sources, piece):
    function = sources[piece["file"]].functions[piece["function"]]
    return function.end - function.start


def by_line(tests):
    """The passing tests that run each line of each file."""
    found = {}
    for name, test in tests.items():
        for file, lines in test["lines"].items() if test["ok"] else ():
            for line in lines:
                found.setdefault((file, line), []).append(name)
    return found


def covering(lines, bug):
    return sorted({name for line in range(bug.first, bug.last + 1) for name in lines.get((bug.file, line), ())})


def scope(sources, tests, piece):
    """The bugs that belong to a piece, each with the tests that can notice it, and whether it is in the function itself.
    A function that only passes its input on has no bugs of its own: it answers for those in the functions that it calls."""
    source, label = sources[piece["file"]], piece["function"]
    function = source.functions[label]
    alone = {name: tests[name] for name in piece["tests"] if tests[name]["pieces"] == [key(piece["file"], label)]}
    pieces_of = {k for test in tests.values() for k in test["pieces"]}
    found, texts = [], [source.excerpt(function.start, function.end)]
    every, only = by_line(tests), by_line(alone)
    passes_on = not any(source.at.get(bug.first) == label for bug in source.bugs())
    for other in sources.values():
        for bug in other.bugs():
            home = other.at.get(bug.first)
            if other is source and home == label:
                able = covering(every, bug)
                if not able and bug.first < function.body:  # A default value is on no line of the body.
                    able = [n for n in piece["tests"] if tests[n]["ok"]]
                found += [(bug, able, True)] if able else []
            elif home and (passes_on or key(other.name, home) not in pieces_of):
                if able := covering(only, bug):
                    found.append((bug, able, passes_on))
                    texts.append(other.excerpt(other.functions[home].start, other.functions[home].end))
    said = set(re.findall(r"[A-Za-z_$][\w$]*", "\n".join(dict.fromkeys(texts))))
    files = {bug.file for bug, _, _ in found} | {source.name}
    for name in sorted(files):
        for bug in sources[name].bugs():
            if bug.first not in sources[name].at and sources[name].names(bug.first) in said:
                able = [n for n in piece["tests"] if tests[n]["ok"]]
                found += [(bug, able, False)] if able else []
    return found


def unrun(sources, tests, piece):
    """How many bugs of the function stand on lines that no test runs."""
    source = sources[piece["file"]]
    mine = [b for b in source.bugs() if source.at.get(b.first) == piece["function"] and b.first >= source.functions[piece["function"]].body]
    every = by_line(tests)
    return sum(not covering(every, b) for b in mine)
