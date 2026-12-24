"""Random list and text rules. Python computes every expected value a second way, and one wrong value must fail."""
import itertools
import json
import random
import sys
import unittest

from .test_values import Case

# Each type is int, bool, text or a list of one of them. A domain is written once for the rule and once for Python.
WORDS, INTS = "list text", "list int"
INPUTS = {
    "t": ("text", 'text(0..2, "a, \\u00c9")', "texts(2, 'a, É')"),
    "u": ("text", 'text(0..2, "aB")', "texts(2, 'aB')"),
    "n": ("int", "-1..2", "[-1, 0, 1, 2]"),
    "b": ("bool", "bool", "[False, True]"),
    "w": (WORDS, 'list(0..2, "a" "B" "" "a b")', "lists(2, ['a', 'B', '', 'a b'])"),
    "z": (WORDS, 'list(0..2, text(0..1, "ab"))', "lists(2, ['', 'a', 'b'])"),
    "x": (INTS, "list(0..3, -1..1)", "lists(3, [-1, 0, 1])"),
    "m": (INTS, "list(0..2, 9..11)", "lists(2, [9, 10, 11])"),
}
PRELUDE = """from functools import cache
from itertools import product
def lists(most, items): return [list(v) for n in range(most + 1) for v in product(items, repeat=n)]
def texts(most, letters): return ["".join(v) for v in lists(most, letters)]
def find(items, item): return items.index(item) if item in items else -1
def unique(items): return list(dict.fromkeys(items))
def other(v):
    if type(v) is bool: return not v
    return v + 1 if type(v) is int else v + "x" if type(v) is str else v + (v[:1] or [0])
"""
# The rule's spelling, Python's spelling and the types of the parts.
SAME = {
    "text": [
        ("upper({})", "({}).upper()", "text"), ("lower({})", "({}).lower()", "text"), ("trim({})", "({}).strip()", "text"),
        ('replace({}, "a", {})', "({}).replace('a', {})", "text", "text"), ("join({}, {})", "({1}).join({0})", WORDS, "text"),
        ('replace({}, " ", {})', "({}).replace(' ', {})", "text", "text"),
        ("text({})", "str({})", "int"), ("text({})", "str({}).lower()", "bool"),
    ],
    "int": [
        ("sum({})", "sum({})", INTS), ("({} + {})", "({} + {})", "int", "int"), ("({} - {})", "({} - {})", "int", "int"),
        ("len({})", "len({})", "text"), ("len({})", "len({})", WORDS), ("len({})", "len({})", INTS),
        ("find({}, {})", "({}).find({})", "text", "text"), ("find({}, {})", "find({}, {})", WORDS, "text"),
        ("find({}, {})", "find({}, {})", INTS, "int"), ("min({}, {})", "min({}, {})", "int", "int"),
        ("max({} + [{}])", "max({} + [{}])", INTS, "int"),
    ],
    "bool": [
        ("starts({}, {})", "({}).startswith({})", "text", "text"), ("ends({}, {})", "({}).endswith({})", "text", "text"),
        ("contains({}, {})", "({1} in {0})", "text", "text"), ("contains({}, {})", "({1} in {0})", WORDS, "text"),
        ("contains({}, {})", "({1} in {0})", INTS, "int"), ("({} < {})", "({} < {})", "int", "int"),
        ("({} && {})", "({} and {})", "bool", "bool"), ("({} || {})", "({} or {})", "bool", "bool"),
        ("!({})", "(not {})", "bool"),
        *((f"({{}} {sign} {{}})", f"({{}} {sign} {{}})", kind, kind)
          for sign in ("==", "!=") for kind in ("text", "int", WORDS, INTS)),
    ],
    WORDS: [(f"split({{}}, {json.dumps(by)})", f"({{}}).split({by!r})", "text") for by in (",", " ", "a")],
    INTS: [],
}
for kind in (WORDS, INTS):
    SAME[kind] += [("sort({})", "sorted({})", kind), ("unique({})", "unique({})", kind)]
for kind in ("text", WORDS, INTS):
    SAME[kind] += [("reverse({})", "({})[::-1]", kind), ("({} + {})", "({} + {})", kind, kind)]
for kind, forms in SAME.items():
    forms.append(("if({}, {}, {})", "({1} if {0} else {2})", "bool", kind, kind))


class Writer:
    """Write one random expression twice."""

    def __init__(self, seed):
        self.random = random.Random(seed)
        self.names = itertools.count()

    def leaf(self, kind, scope):
        pick = self.random.choice
        names = [name for name, found in scope.items() if found == kind]
        if names and self.random.random() < 0.85:
            return (pick(names),) * 2
        if kind.startswith("list "):
            parts = [self.leaf(kind[5:], scope) for _ in range(pick((1, 2)))]
            return tuple("[" + ", ".join(side) + "]" for side in zip(*parts))
        value = pick({"text": ["", "a", "b", ",", " ", "É", 'q"\\'], "int": range(-2, 4), "bool": [False, True]}[kind])
        return (f"({value})", f"({value})") if kind == "int" else (json.dumps(value), repr(value))

    def write(self, kind, depth, scope):
        if depth <= 0 or self.random.random() < 0.1:
            return self.leaf(kind, scope)
        special = {"text": [self.slice, self.item], "int": [self.item], "bool": [self.loop]}.get(kind, [self.slice, self.loop])
        if self.random.random() < 0.3:
            return self.random.choice(special)(kind, depth - 1, scope)
        rule, python, *kinds = self.random.choice(SAME[kind])
        parts = [self.write(k, depth - 1, scope) for k in kinds]
        return rule.format(*(a for a, _ in parts)), python.format(*(b for _, b in parts))

    def slice(self, kind, depth, scope):
        rule, python = self.write(kind, depth, scope)
        start, more = self.random.randrange(3), self.random.randrange(3)
        return (f"slice({rule}, min({start}, len({rule})), min({start + more}, len({rule})))",
                f"({python})[{start}:{start + more}]")

    def item(self, kind, depth, scope):
        whole = self.random.choice(["text", WORDS]) if kind == "text" else INTS
        (rule, python), i = self.write(whole, depth, scope), self.random.randrange(2)
        other, twin = self.write(kind, depth, scope)
        return f"if(len({rule}) > {i}, ({rule})[{i}], {other})", f"(({python})[{i}] if len({python}) > {i} else {twin})"

    def loop(self, kind, depth, scope):
        item, source = f"i{next(self.names)}", self.random.choice([WORDS, INTS])
        rule, python = self.write(source, depth, scope)
        inner = {**scope, item: source[5:]}
        each, twin = self.write(kind.removeprefix("list "), depth, inner)
        if kind == "bool":
            word = self.random.choice(["all", "any"])
            return f"{word}({each} for {item} in {rule})", f"{word}({twin} for {item} in {python})"
        keep, kept = self.write("bool", depth - 1, inner)
        return f"[{each} for {item} in {rule} if {keep}]", f"[{twin} for {item} in {python} if {kept}]"


class Oracle(Case):
    def test_python_agrees_and_one_wrong_value_fails(self):
        writer, app, flows = Writer(20261222), [PRELUDE], []
        for i in range(60):
            names = writer.random.sample(list(INPUTS), 2)
            scope = {name: INPUTS[name][0] for name in names}
            rule, values = [f"flow r{i}", *(f"in {n} {INPUTS[n][1]}" for n in names)], []
            for k in range(6):
                kind = writer.random.choice(list(SAME))
                expected, python = writer.write(kind, 3, scope)
                rule.append(f"out o{k}{' bool' if kind == 'bool' else ''} = {expected}")
                values.append(f"'o{k}': {python}")
            (self.root / f"r{i}.rf").write_text("\n".join(rule) + "\n")
            both, wrong = ", ".join(names), f"o{writer.random.randrange(6)}"
            app.append(f"def right{i}({both}): return {{{', '.join(values)}}}\n"
                       f"@cache\ndef bad{i}():\n    rows = list(product({', '.join(INPUTS[n][2] for n in names)}))\n"
                       f"    return rows[int({writer.random.random()} * len(rows))]\n"
                       f"def wrong{i}({both}):\n    out = right{i}({both})\n"
                       f"    if ({both}) == bad{i}(): out['{wrong}'] = other(out['{wrong}'])\n    return out\n")
            flows += [dict(contract=f"r{i}.rf", worker=[sys.executable, "app.py"], watch=["app.py"], call=dict(name=f"{name}{i}"))
                      for name in ("right", "wrong")]
        (self.root / "app.py").write_text("".join(app))
        reports = self.prove(self.project(*flows), "fail")["reports"]
        for i in range(60):
            with self.subTest((self.root / f"r{i}.rf").read_text()):
                right, wrong = reports[f"F{2 * i}"], reports[f"F{2 * i + 1}"]
                self.assertEqual(right["status"], "pass", right)
                self.assertEqual((wrong["status"], wrong.get("failed")), ("fail", 1), wrong)


class Stopped(Case):
    def test_a_crash_points_to_the_applications_own_message(self):
        (self.root / "app.py").write_text("raise RuntimeError('no settings')\n")
        flow = dict(worker=[sys.executable, "app.py"], watch=["app.py"], call=dict(name="f"))
        for rule in ("in n 0..3\nout y = n\n", 'in n 0..3\nout y = text(n)\n'):
            with self.subTest(rule):
                self.rule.write_text("flow f\n" + rule)
                report = self.prove(self.project(flow), "error")["reports"]["F0"]
                self.assertIn("standard error", report["reason"])


if __name__ == "__main__":
    unittest.main()
