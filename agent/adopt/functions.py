"""Find the functions of a source file in any language that mutate.py reads, and break one so that whoever runs it knows."""
import ast
from collections import namedtuple
from pathlib import Path
import re

from ..mutate import C, CSHARP, FAMILIES, GO, JAVA, JAVASCRIPT, PHP, PYTHON, RUBY, RUST, SQL, SWIFT, TYPESCRIPT, Source

# Lines count from 1 and include the last. `body` is the first line after the header, and `at` is where a statement
# can go in front of the first one, or an expression if the body is one: None if neither can. `group` is the class
# around a method.
Function = namedtuple("Function", "name group start body end at single", defaults=(False,))

BREAK = {PYTHON: 'raise RuntimeError("proof-harness")', RUBY: 'raise "proof-harness"; ', PHP: ' if (true) throw new \\Exception("proof-harness");',
         JAVASCRIPT: ' if (true) throw new Error("proof-harness");', GO: ' if true { panic("proof-harness") };',
         RUST: ' if true { panic!("proof-harness") }', SWIFT: ' if true { fatalError("proof-harness") };', C: " __builtin_trap();",
         JAVA: ' if (true) throw new RuntimeException("proof-harness");', CSHARP: ' if (true) throw new System.Exception("proof-harness");'}
BREAK[TYPESCRIPT] = BREAK[JAVASCRIPT]
SINGLE = {RUBY: ' raise("proof-harness") ||', JAVASCRIPT: ' (() => { throw new Error("proof-harness") })() ||'}
SINGLE[TYPESCRIPT] = SINGLE[JAVASCRIPT]
# What changes the source and the compiled code of a function where that is easy, and nothing that it does.
HARMLESS = {PYTHON: "proof_harness_unused = None", RUBY: "proof_harness_unused = nil; ", PHP: " $proof_harness_unused = null;"}
KOTLIN = ' if (true) throw RuntimeException("proof-harness");'
WORDS = {"fn", "func", "function", "fun"}
NOT_NAMES = set("if for while switch catch return new else do sizeof match with using lock synchronized await throw typeof "
                "super this defined assert elseif foreach isset empty array list unset exit constructor".split()) - {"constructor"}
GROUPS = {"class", "struct", "interface", "trait", "impl", "enum", "extension", "record", "object", "module", "namespace"}


def functions(text, suffix):
    family = FAMILIES[suffix]
    if family is PYTHON:
        return python(text)
    if family is SQL:
        return []
    return ruby(text) if family is RUBY else braces(text, family)


def python(text):
    found = []

    def visit(node, group):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                first = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                body = child.body[1:] if ast.get_docstring(child, clean=False) is not None and child.body[1:] else child.body
                found.append(Function(child.name, group, first, child.body[0].lineno, child.end_lineno, body[0]))
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{group}.{child.name}" if group else child.name)
            elif isinstance(child, (ast.If, ast.Try, ast.With, ast.For, ast.While, ast.ExceptHandler)):
                visit(child, group)  # A function that only some systems define.

    visit(ast.parse(text), "")
    starts = line_starts(text)

    def place(node):
        start = starts[node.lineno - 1]
        before = line_of(text, starts, node.lineno).encode()[:node.col_offset].decode()
        return start if before.isspace() else start + len(before)  # The body can be on the line of its header.
    return [f._replace(at=place(f.at)) for f in found]


def line_starts(text):
    return [0, *(m.end() for m in re.finditer("\n", text))]


def line_of(text, starts, line):
    return text[starts[line - 1]:starts[line] if line < len(starts) else len(text)]


def ruby(text):
    """A definition ends at the `end` that is as far in as its `def`, which is how Ruby is written."""
    found, groups, lines, at = [], [], text.split("\n"), 0
    starts = line_starts(text)
    for number, line in enumerate(lines, 1):
        inset = len(line) - len(line.lstrip())
        while groups and line.strip() and inset <= groups[-1][1] and re.match(r"\s*end\b", line):
            groups.pop()
        if named := re.match(r"\s*(?:class|module)\s+([A-Z][\w:]*)", line):
            if not re.search(r";\s*end\s*$", line):
                groups.append((named[1], inset))
            continue
        made = re.match(r"\s*(?:(?:private|public|protected|module_function|memoize)\s+)?def\s+(?:self\.)?([\w]+[?!=]?|[^\w\s(]+)", line)
        if not made or number <= at:
            continue
        group = "::".join(name for name, _ in groups)
        short = re.match(r"\s*(?:\([^)]*\))?\s*=(?![=~])", line[made.end():])
        if short or re.search(r";\s*end\b", line):
            place = starts[number - 1] + (made.end() + short.end() if short else line.index(";") + 1)
            found.append(Function(made[1], group, number, number, number, place, bool(short)))
            continue
        last = next((n for n in range(number + 1, len(lines) + 1)
                     if re.match(rf"\s{{{inset}}}end\b", lines[n - 1])), len(lines))
        header = number
        while lines[header - 1].rstrip().endswith((",", "(")) and header < last:
            header += 1
        found.append(Function(made[1], group, number, header + 1, last, starts[min(header, len(starts) - 1)]))
        at = last
    return found


def braces(text, family):
    """Functions with a body in braces, by the shape that they have in all of these languages."""
    source = Source(text, family)
    every = [t for t in source.all if t.kind != "line"]
    whole = {t.start: i for i, t in enumerate(source.all)}
    breaks = line_starts(text)
    found, groups, open_at, pairs = [], [], [], {}
    for i, token in enumerate(every):
        if token.kind != "op":
            continue
        if token.text in "([{":
            open_at.append(i)
        elif token.text in ")]}" and open_at:
            pairs[open_at.pop()] = i

    def line(offset):
        low, high = 0, len(breaks)
        while high - low > 1:
            middle = (low + high) // 2
            low, high = (middle, high) if breaks[middle] <= offset else (low, middle)
        return low + 1

    def add(name, first, brace):
        group = ".".join(n for n, end in groups if end > brace)
        found.append(Function(name, group, line(every[first].start), line(every[brace].end) + (text[every[brace].end:every[brace].end + 1] == "\n"),
                              line(every[pairs[brace]].start), every[brace].end))

    def short(name, first, value):
        """A function that is one expression."""
        group = ".".join(n for n, end in groups if end > value)
        end = source.all[source.extent(whole[every[value].start], (",",)) - 1]
        found.append(Function(name, group, line(every[first].start), line(every[value].start), line(end.start), every[value].start, True))

    def body(i):
        """The brace that starts the body after a list of parameters, over a result type or initialisers."""
        if i < len(every) and (every[i].text == "." or family is TYPESCRIPT and every[i].text not in ("{", ":")):
            return None  # A call.
        for j in range(i, min(i + 200, len(every))):
            if every[j].text == "{" and every[j].kind == "op":
                if family is TYPESCRIPT and every[j - 1].text in (":", "|", "&", "<", ","):
                    return body(pairs[j] + 1) if j in pairs else None  # A type written out.
                return j if j in pairs else None
            if every[j].text in (";", "}") or every[j].text == "=" and family is not RUST or every[j].text == "=>" and family is not CSHARP:
                return None
            if family in (JAVASCRIPT,) or every[j].text == "=>":
                return None
        return None

    i = 0
    while i < len(every):
        token, following = every[i], every[i + 1] if i + 1 < len(every) else None
        groups = [g for g in groups if g[1] > i]
        before = every[i - 1].text if i else ""
        if token.kind == "word" and token.text in GROUPS and following and (following.kind == "word" or token.text == "impl" and following.text == "<") and before not in (".", "::"):
            brace = i + 1
            while brace < min(i + 60, len(every)) and every[brace].text not in ("{", ";", ")"):
                brace = pairs.get(brace, brace) + 1 if every[brace].text == "(" else brace + 1
            if brace < len(every) and every[brace].text == "{" and brace in pairs:
                names = [t.text for t in every[i + 1:brace] if t.kind == "word"]
                if token.text == "impl":  # `impl<T: Copy> Shop<T>`, or `impl<T> Clone for Shop<T>`.
                    names = after_generics([t.text for t in every[i + 1:brace]])
                name = names[names.index("for") + 1] if token.text == "impl" and "for" in names[:-1] else names[0]
                groups.append((name, pairs[brace]))
                i = brace + 1
                continue
        if token.kind == "word" and following:
            params, name = None, None
            if token.text in WORDS:
                j = i + 1
                if family is GO and every[j].text == "(" and j in pairs:  # The receiver of a method.
                    j = pairs[j] + 1
                if every[j].text == "*":
                    j += 1
                if j < len(every) and every[j].kind == "word":
                    name = every[j].text
                    params = next((k for k in range(j + 1, min(j + 40, len(every))) if every[k].text == "("), None)
                elif j < len(every) and before == "default":
                    name, params = "default", j
            elif family in (JAVASCRIPT, TYPESCRIPT) and (following.text == "=" or following.text == ":" and before not in (".", "?")):
                if start := arrow(every, pairs, i + 2):
                    (add if every[start].text == "{" else short)(token.text, i, start)
                    i = start + 1
                    continue
            elif following.text == "(" and token.text not in NOT_NAMES and before not in (".", "->", "new", "=", "(", ",", "return"):
                if family not in (GO, RUST, SWIFT, PHP):
                    name, params = token.text, i + 1
            if name and params in pairs and (brace := body(pairs[params] + 1)) is not None:
                add(name, i, brace)
                i = brace + 1
                continue
        i += 1
    return found


def after_generics(texts):
    """The words of a Rust `impl` without what stands in angle brackets, and without the path of a name."""
    deep, found = 0, []
    for i, text in enumerate(texts):
        if set(text) <= {"<", ">"}:
            deep += text.count("<") - text.count(">")
        elif not deep and re.match(r"[A-Za-z_]", text) and texts[i + 1:i + 2] != ["::"] and text not in ("dyn", "mut", "where"):
            found.append(text)
    return found or ["impl"]


def arrow(every, pairs, i):
    """Where the body of `x => ...` or `function (x) {` starts, from token i, or None if it is no function."""
    while i < len(every) and every[i].text in ("async", "function", "*") or i < len(every) and every[i - 1].text == "function" and every[i].kind == "word":
        i += 1
    if i >= len(every):
        return None
    if every[i].text == "(" and i in pairs:
        i = pairs[i] + 1
    elif every[i].kind == "word":
        i += 1
    else:
        return None
    for j in range(i, min(i + 40, len(every) - 1)):
        if every[j].text == "=>" or every[j].text == "{" and j == i:
            return j if every[j].text == "{" else j + 1
        if every[j].text in (";", ",", "="):
            return None
    return None


def broken(text, suffix, chosen):
    """The source with a statement in front of each chosen function that stops whoever calls it. None if it cannot."""
    family = FAMILIES[suffix]
    return placed(text, family, chosen, KOTLIN if suffix == ".kt" else BREAK[family], SINGLE.get(family))


def harmless(text, suffix, chosen):
    """The source with changes that nobody can see from outside: a statement or a comment in each chosen function, and a comment
    at the end. A rule that notices them looks at the source, and not at what it does."""
    family = FAMILIES[suffix]
    said = HARMLESS.get(family, " /* proof-harness */")
    if family is PYTHON:  # In front of a lone docstring a statement would take its place.
        chosen = [f for f in chosen if f.at is not None and text[f.at:].lstrip()[:1] not in ("'", '"')]
    text = placed(text, family, chosen, said, None if family is RUBY else said) or text
    if family is RUBY and re.search(r"^__END__$", text, re.M) or family is PHP and "?>" in text:
        return text  # What follows is no code.
    return f"{text}\n{'#' if family in (PYTHON, RUBY) else '//'} proof-harness\n"


def placed(text, family, chosen, said, single):
    """The source with a statement in front of each chosen function, or None if there is no place for one."""
    places = sorted({(f.at, f.single) for f in chosen if f.at is not None and (single or not f.single)}, reverse=True)
    if not places:
        return None
    for at, alone in places:
        if family is PYTHON:
            inset = re.match(r"[^\S\n]*", text[at:])[0]
            text = text[:at] + (f"{inset}{said}\n" if at == 0 or text[at - 1] == "\n" else f"{said}; ") + text[at:]
        else:
            text = text[:at] + (single if alone else said) + text[at:]
    return text


def qualified(function):
    return f"{function.group}.{function.name}" if function.group else function.name


def read(path):
    return functions(Path(path).read_bytes().decode("utf-8"), Path(path).suffix)
