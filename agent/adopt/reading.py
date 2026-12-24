"""Read the source of a test, and of what it needs."""
import re

from .functions import functions

FIRST = {"setUp", "setUpClass", "setup", "setup_method", "before", "beforeEach"}

TITLE = re.compile(r"""\s*(?:(?:it|test|specify|should)\b.*?[(\s]|\]\)\(|)\s*(["'`])((?:\\.|(?!\1).)+)\1\s*(?:,|do\b)""")


def test_text(product, name, file):
    """What the source of one test says, or of all tests if it cannot be told apart."""
    path = product.root / file if file else None
    if path and path.is_file():
        text = path.read_text(encoding="utf-8")
        wanted = re.split(r"::|#| > ", name)[-1].partition("[")[0]
        return next((excerpt(text, f) for f in functions(text, path.suffix) if f.name == wanted), None) or titled(text, name) or text
    return "\n".join((product.root / n).read_text(encoding="utf-8") for n in product.test_files)


def titled(text, name):
    """The call that names a test by its title, such as `it("adds", ...)` or `test "adds" do`, up to the line that closes it."""
    lines, best = text.split("\n"), (0, 0)
    for at, line in enumerate(lines):
        if said := TITLE.match(line):
            parts = re.split(r"%[a-z]|\$\{.*?\}|\$\w+", re.sub(r"\\(.)", r"\1", said[2]))  # The rest of a title can come from a table.
            fixed = sum(map(len, parts))
            if fixed > best[0] and re.search(".*".join(map(re.escape, parts)) + "$", name, re.S):
                best = fixed, at
    if not best[0]:
        return None
    first = best[1]
    while first and re.match(r"\s*(?:it|test|specify|should)\b", lines[first]) is None:
        first -= 1  # The title can stand on a line of its own, below a table.
    margin = len(lines[first]) - len(lines[first].lstrip())
    for last in range(first, len(lines)):
        line = lines[last].rstrip()
        if (last > best[1] or last == first == best[1] and re.search(r"\);?$", line)) and len(line) - len(line.lstrip()) == margin and re.match(r"\s*(?:[})\]]+|end\b)|.*\);?$", line):
            return "\n".join(lines[first:last + 1])
    return None


def set_up(product, file, shown):
    """The functions of a test file that the shown tests name, such as fixtures, and those that these name."""
    path = product.root / file if file else None
    if not (path and path.is_file()):
        return ""
    text = path.read_text(encoding="utf-8")
    found, seen = [], "\n".join(shown)
    rest = [(f, excerpt(text, f)) for f in functions(text, path.suffix)]
    while more := [(f, own) for f, own in rest if own not in seen and (f.name in FIRST or re.search(rf"\b{re.escape(f.name)}\b", seen))]:
        found += [own for _, own in more]
        seen += "\n".join(own for _, own in more)
    return "\n\n".join(found)


def excerpt(text, function):
    return "\n".join(line.rstrip("\r") for line in text.split("\n")[function.start - 1:function.end])
