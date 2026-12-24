"""Plant one small bug at a time in source text, in any language, without parsing it fully."""
from bisect import bisect_right
from collections import namedtuple
import re

# One edit replaces text[start:end] with after. A kind explains what survival means.
Edit = namedtuple("Edit", "start end after kind")
Token = namedtuple("Token", "kind text start end")

REASONS = {
    "comparison": "no case where this comparison decides reaches its boundary, or the rule does not observe the result",
    "arithmetic": "no observed value depends on this calculation",
    "boolean": "no case tells these two conditions apart",
    "constant": "no observed value depends on this exact constant",
    "return": "the rule does not observe this returned value",
    "removed": "the rule does not observe what this statement does",
    "condition": "every case gives the same observations whichever way this condition goes",
    "sql": "no case holds rows that tell these two statements apart",
    "unused": "no rule runs this file",
}

STRINGS = r'"(?:[^"\\\n]|\\.)*"' r"|'(?:[^'\\\n]|\\.)*'"
BLOCK = r"/\*.*?\*/"
SLASH = rf"//[^\n]*|{BLOCK}"
RAW = r'"""(?:[^\\]|\\.)*?"""'
TEMPLATE = r"`(?:[^`\\]|\\.)*`"
# A slash after a value divides. Anywhere else it starts a pattern.
PATTERN = r"(?<![\w)\]}\s])\s*/(?![/*\s])(?:[^/\\\n\[]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[a-z]*"

# family, comments, strings, nothing returned, what an empty statement needs
Family = namedtuple("Family", "comment string nothing blank generics lines", defaults=("", False, False))
PYTHON = Family(r"\#[^\n]*", r"(?:\b[rRbBfFuUtT]{1,2})?(?:'''(?:[^\\]|\\.)*?'''|" + RAW + "|" + STRINGS + ")",
                "None", "pass", lines=True)
RUBY = Family(r"\#[^\n]*|^=begin\b.*?^=end\b[^\n]*", rf"{TEMPLATE}|{STRINGS}|{PATTERN}|(?<![\w:]):\w+[?!]?", "nil", lines=True)
PHP = Family(rf"\#(?!\[)[^\n]*|{SLASH}|<\?(?:php\b|=)?|\?>", rf"{TEMPLATE}|{STRINGS}", "null")
JAVASCRIPT = Family(SLASH, rf"{TEMPLATE}|{STRINGS}|{PATTERN}", "null", lines=True)
TYPESCRIPT = JAVASCRIPT._replace(generics=True)
CSHARP = Family(rf"{SLASH}|^[^\S\n]*\#[^\n]*", rf'\$*"""+.*?"""+|(?:\$@|@\$?)"(?:[^"]|"")*"|\$?(?:{STRINGS})',
                "default!", generics=True)
JAVA = Family(SLASH, f"{RAW}|{STRINGS}", None, generics=True)
GO = Family(SLASH, f"`[^`]*`|{STRINGS}", None, lines=True)
RUST = Family(SLASH, r'\b[bc]?r(?P<hash>\#*)".*?"(?P=hash)|b?"(?:[^"\\]|\\.)*"|' + r"b?'(?:[^'\\\n]|\\[^\n]{1,9})'|'\w+", None, generics=True)
C = Family(rf"{SLASH}|^[^\S\n]*\#[^\n]*", STRINGS, None, generics=True)
SWIFT = Family(SLASH, f"{RAW}|{STRINGS}", None, generics=True, lines=True)
SQL = Family(rf"--[^\n]*|{BLOCK}", r"'(?:[^']|'')*'|\"[^\"\n]*\"|`[^`\n]*`|\[[A-Za-z_][^\]\n]*\]"
             r"|\$\{[^}]*\}|[#$]?\{[^}]*\}|%\(\w+\)s|%[sd]|[:$@]\w+", None)
FAMILIES = {
    ".py": PYTHON, ".rb": RUBY, ".php": PHP, ".java": JAVA, ".kt": JAVA, ".cs": CSHARP, ".go": GO, ".rs": RUST,
    ".swift": SWIFT, ".sql": SQL, **dict.fromkeys((".js", ".mjs", ".cjs", ".jsx"), JAVASCRIPT),
    **dict.fromkeys((".ts", ".mts", ".cts", ".tsx"), TYPESCRIPT),
    **dict.fromkeys((".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh"), C),
}
HEREDOC = re.compile(r"<<(?:<\s*|[~-]?)(['\"]?)([A-Za-z_]\w*)\1[^\n]*\n(.*?)^[^\S\n]*\2\b", re.M | re.S)
NUMBER = r"0[xXbBoO][\da-fA-F_]+\w*|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?[A-Za-z]\w*|\d[\d_]*(?:\.\d[\d_]*)?"
OPERATOR = (r"<<=|>>=|>>>|\*\*=|===|!==|<=>|\.\.[.<=]?|=>|->|:=|==|!=|<>|<=|>=|&&|\|\||\?\?|\?\.|=~|!~"
            r"|\+=|-=|\*=|/=|%=|\+\+|--|<<|>>|\*\*|::|//|\S")

WORDS = set("""if elif else unless while until for foreach return raise throw throws yield await new not and or in is
    case when then do try except catch finally import from use using package namespace def fn func function class
    struct enum interface trait impl module let const var val static public private protected internal pub mut
    async lambda with del delete typeof instanceof assert print echo begin end""".split())
NEGATED = {"==": "!=", "!=": "==", "===": "!==", "!==": "===", "<>": "="}
BOUNDARY = {"<": "<=", "<=": "<", ">": ">=", ">=": ">"}
ARITHMETIC = {"+": "-", "-": "+", "*": "+", "/": "*", "%": "*", "//": "*", "**": "*"}
ASSIGNED = {"+=": "-=", "-=": "+=", "*=": "+=", "/=": "*="}
LOGIC = {"&&": "||", "||": "&&", "and": "or", "or": "and"}
LITERAL = {"true": "false", "false": "true", "True": "False", "False": "True"}
# Output for people, set-up and loop control. Removing them changes nothing a rule should see, or never ends.
QUIET = set("""print println puts p pp console log logger logging warnings echo printf fmt System Console Debug Trace
    super require require_relative include import use using package break continue""".split())
OPEN, CLOSE = "([{", ")]}"
JOINS = set("+ - * / % . , ? : && || & | ^ < > = == != === !== <= >= => ?? ?. -> += -= and or not".split())
STATEMENT = re.compile(r"\s*(?:select\b.*\bfrom\b|insert\s+into\b|update\b.*\bset\b|delete\s+from\b|merge\s+into\b"
                       r"|with\b.*\bas\s*\()", re.I | re.S)
BLOCKS = set("if elif else for while try except finally with def class match case async".split())
FRAGMENT = re.compile(r"\s*(?:where|and|or|set|from|join|left|inner|group|order|having|limit|values|on|returning)\b", re.I)
SIZED = set("char varchar nvarchar nchar character varying decimal numeric number float bit varbinary binary time "
            "timestamp datetime2 int integer bigint tinyint smallint".split())


def tokens(text, family):
    """Yield everything but space. Comments are dropped, strings are single tokens."""
    first = rf"(?P<string>{family.string})", rf"(?P<comment>{family.comment})"
    if family in (PYTHON, PHP):
        first = first[::-1]
    word = r"[^\W\d]\w*(?:[?!](?![=\w]))?" if family is RUBY else r"[^\W\d]\w*"
    pattern = re.compile("|".join((*first, rf"(?P<number>(?<![\w.]){NUMBER})", rf"(?P<word>{word})", r"(?P<line>\n)",
                                   r"(?P<space>\s+?)", rf"(?P<op>{OPERATOR})")), re.M | re.S)
    at = 0
    result = []
    while at < len(text):
        if family in (RUBY, PHP) and text.startswith("<<", at) and (here := HEREDOC.match(text, at)):
            result.append(Token("string", here.group(), at, here.end()))
            at = here.end()
            continue
        found = pattern.match(text, at)
        kind = found.lastgroup
        # A regular expression pattern may take the space before it.
        start = at + (len(found.group()) - len(found.group().lstrip()) if kind == "string" else 0)
        if kind not in ("space", "comment"):
            result.append(Token(kind, text[start:found.end()], start, found.end()))
        at = found.end()
    return result


def step(number, by):
    """Move a number by one unit in its last place, and keep its notation."""
    found = re.fullmatch(r"(\d[\d_]*)(?:\.(\d[\d_]*))?((?:[A-Za-z]\w*)?)", number)
    if not found or number[:1] == "0" and number[1:2].isdigit():
        return None
    whole, part, suffix = found[1].replace("_", ""), (found[2] or "").replace("_", ""), found[3]
    value = int(whole + part) + by
    if value < 0:
        return None
    digits = str(value).zfill(len(part) + 1)
    return (digits[:-len(part)] + "." + digits[-len(part):] if part else digits) + suffix


class Source:
    def __init__(self, text, family):
        self.text, self.family = text, family
        self.all = tokens(text, family)
        self.edits = {}
        self.sql = set()  # Strings known to hold SQL.
        self.bodies = set()  # Brackets that end a condition, so a statement follows.

    def add(self, start, end, after, kind):
        if self.text[start:end] != after:
            self.edits.setdefault((start, end, after), Edit(start, end, after, kind))

    def swap(self, token, after, kind):
        self.add(token.start, token.end, after, kind)

    def value(self, i):
        """Whether the token before an operator ends a value."""
        if i < 0:
            return False
        token = self.all[i]
        return (token.kind in ("number", "string") or token.kind == "word" and token.text not in WORDS
                or token.text in (")", "]", "}"))

    def spaced(self, token):
        return self.text[token.start-1:token.start].isspace() and self.text[token.end:token.end+1].isspace()

    def extent(self, i, stop=()):
        """The index after the last token of the expression or statement that starts at token i."""
        depth = 0
        for j in range(i, len(self.all)):
            token = self.all[j]
            if token.text in OPEN and token.kind == "op":
                depth += 1
            elif token.text in CLOSE and token.kind == "op":
                if depth == 0:
                    return j
                depth -= 1
            elif depth == 0 and token.kind != "string":
                if token.text == ";" or token.text in stop:
                    return j
                if token.kind == "line" and self.family.lines and self.ends(j):
                    return j
        return len(self.all)

    def ends(self, j):
        """Whether the newline at token j ends a statement."""
        before = self.all[j-1] if j else None
        after = next((t for t in self.all[j+1:j+9] if t.kind != "line"), None)
        if before and before.kind == "op" and before.text in JOINS:
            return False
        return self.family is PYTHON or not after or after.kind != "op" or after.text not in JOINS

    def cut(self, i, j):
        """The text range of tokens i up to j, without surrounding newlines."""
        while j > i and self.all[j-1].kind == "line":
            j -= 1
        while i < j and self.all[i].kind == "line":
            i += 1
        return (self.all[i].start, self.all[j-1].end) if i < j else None


def code(source):
    family, every = source.family, source.all
    header = 0  # The last function header, which bounds a search for an earlier assignment.
    fresh = True  # Whether the next token starts a statement.
    block, depth = False, 0  # Whether a Python colon on this line opens a block.
    loop = False  # Inside the header of a for loop.
    skip = 0
    if family is PYTHON and (main := re.search(r"^if __name__ ==.*?(?=^[^\s#]|\Z)", source.text, re.M | re.S)):
        skip = main.end()
    for i, token in enumerate(every):
        kind, text = token.kind, token.text
        if skip and main.start() <= token.start < skip:
            continue
        last = every[i-1] if i else None
        if kind == "line":
            fresh = fresh or family.lines and source.ends(i)
            continue
        loop = text == "for" or loop and text != "{" and not (depth == 0 and text == ")")
        starts, fresh = fresh and not loop, kind == "op" and text in ";{}" or i in source.bodies
        if family is PYTHON:
            block, depth = (text in BLOCKS, 0) if starts else (block, depth)
            if kind == "op":
                depth += (text in OPEN) - (text in CLOSE)
                fresh = text == ";" or text == ":" and block and depth == 0
        else:
            if kind == "op" and text in "()":
                depth += 1 if text == "(" else -1
            fresh = fresh or text in ("then", "else", "do", "begin")
        if kind == "string":
            strings(source, i)
        elif kind == "number":
            if not (last and last.text == "." or family is RUST and last and last.text == ";"):
                for by in (1, -1):
                    if after := step(text, by):
                        source.swap(token, after, "constant")
        elif kind == "word":
            if text in ("def", "function", "func", "fn", "fun"):
                header = i
            if text in LITERAL and not (last and last.text in (".", ":") and family is RUBY):
                source.swap(token, LITERAL[text], "boolean")
            elif text in ("and", "or") and family in (PYTHON, RUBY, PHP):
                source.swap(token, LOGIC[text], "boolean")
            elif text == "not" and family in (PYTHON, RUBY) and not (last and last.text == "is"):
                if source.text[token.end:].lstrip().startswith("in "):
                    source.swap(token, "", "boolean")
                elif not (last and source.value(i-1)):
                    source.swap(token, "", "boolean")
            elif text == "return":
                returned(source, i)
            elif text in ("if", "elif", "elsif", "elseif", "unless", "while"):
                condition(source, i)
        elif text in BOUNDARY or text in NEGATED:
            line = source.text[source.text.rfind("\n", 0, token.start)+1:token.start]
            if (text in "<>" and family.generics and not source.spaced(token)
                    or family is RUBY and re.match(r"\s*class\b", line)):
                continue
            source.swap(token, BOUNDARY.get(text) or NEGATED[text], "comparison")
        elif text in LOGIC:
            source.swap(token, LOGIC[text], "boolean")
        elif text in ARITHMETIC and source.value(i-1):
            # A pointer or a keyword argument looks like a product, and does not build.
            source.swap(token, ARITHMETIC[text], "arithmetic")
        elif text in ASSIGNED:
            source.swap(token, ASSIGNED[text], "arithmetic")
        elif text == "!" and not (last and last.end == token.start and source.value(i-1)):
            source.swap(token, "", "boolean")
        if starts:
            removed(source, i, header)


def returned(source, i):
    end = source.extent(i + 1, ("if", "unless") if source.family is RUBY else ())
    span = source.cut(i + 1, end)
    if not span:
        return
    body = source.text[span[0]:span[1]]
    if source.family.nothing:
        if body not in ("None", "nil", "null", "undefined"):
            source.add(*span, source.family.nothing, "return")
        return
    first = source.cut(i + 1, source.extent(i + 1, (",",)))
    name = source.text[first[0]:first[1]]
    if name not in ("true", "false", "nil", "null") and not re.fullmatch(r"[\d.]+\w*", name):
        source.add(*first, f"({name}) + 1", "return")


def condition(source, i):
    family, word = source.family, source.all[i].text
    after = source.all[i+1:i+2]
    if not after or after[0].text in ("let", "var", "constexpr"):
        return
    if family in (PYTHON, RUBY, GO, RUST, SWIFT):
        stop = {PYTHON: (":", "else"), RUBY: ("then", "do")}.get(family, ())
        j, depth = i + 1, 0
        while j < len(source.all):
            token = source.all[j]
            if token.kind == "op" and token.text in OPEN:
                if token.text == "{" and depth == 0 and family in (GO, RUST, SWIFT):
                    break
                depth += 1
            elif token.kind == "op" and token.text in CLOSE:
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and (token.text in stop or token.kind == "line" and source.ends(j)):
                break
            j += 1
        span = source.cut(i + 1, j)
        if span and ";" in source.text[span[0]:span[1]]:
            return  # Go declares names here.
    else:
        if after[0].text != "(":
            return
        close = source.extent(i + 2)
        source.bodies.add(close)
        span = source.cut(i + 2, close)
    if not span or source.text[span[0]:span[1]].lower() in ("true", "false"):
        return
    yes, no = ("True", "False") if family is PYTHON else ("true", "false")
    if word != "while":  # A loop that never ends only costs time.
        source.add(*span, yes, "condition")
    source.add(*span, no, "condition")


def removed(source, i, header):
    """Remove a call, a repeated assignment or a raised error."""
    every, family = source.all, source.family
    token = every[i]
    if token.text in QUIET or token.kind == "op" and token.text not in ("@", "$"):
        return
    end = source.extent(i)
    span = source.cut(i, end)
    if not span:
        return
    if token.text not in ("raise", "throw", "await", "delete", "del"):
        if token.kind != "word" and token.kind != "op" or token.text in WORDS:
            return
        # A target is a name, then members, subscripts or arguments.
        j, member = i, token.text in "@$"
        while j + 1 < end:
            text = every[j+1].text
            if text in (".", "->", "?.", "::", "@", "$") or every[j+1].kind == "word" and every[j].text in (
                    ".", "->", "?.", "::", "@", "$"):
                member = member or text in (".", "->")
                j += 1
            elif text in ("(", "["):
                j = source.extent(j + 2)
                member = member or text == "["
            else:
                break
        operator = every[j+1].text if j + 1 < end else ""
        if j + 1 >= end:
            if every[j].text != ")":
                return
            if family is JAVASCRIPT and token.text == "constructor":
                return
        elif operator == "=" or operator in ASSIGNED or operator in ("++", "--"):
            plain = token.text if token.text not in "@$" else token.text + every[i+1].text
            if (operator == "=" and (not member or family is PHP and every[i+2].text == "=")
                    and not re.search(rf"(?<![\w.]){re.escape(plain)}\b", source.text[every[header].start:token.start])):
                return  # The first assignment declares the name.
        elif not (family is RUBY and operator in ("if", "unless", "<<")):
            return
    if source.text[span[1]:].lstrip()[:1] == "{":
        return  # A function header, not a call.
    source.add(*span, family.blank, "removed")


def strings(source, i):
    token = source.all[i]
    text = token.text
    if here := HEREDOC.match(text) if text.startswith("<<") else None:
        start, body = here.start(3), here[3]
    else:
        quote = re.match(r"[A-Za-z@$#]*(\"\"\"|'''|[\"'`])", text)
        if not quote:
            return
        start = quote.end()
        body = text[start:len(text)-len(quote[1])]
    if re.fullmatch(r"\d+\.\d+", body):  # An exact decimal is often written as text.
        for by in (1, -1):
            if after := step(body, by):
                source.add(token.start + start, token.start + start + len(body), after, "constant")
        return
    before = next((t for t in reversed(source.all[max(0, i-3):i]) if t.kind == "string"), None)
    joined = before and FRAGMENT.match(body) and before.start in source.sql
    alone = source.family is PYTHON and (not i or source.all[i-1].kind == "line") and source.ends(i+1)
    if (STATEMENT.match(body) or joined) and not alone:
        source.sql.add(token.start)
        for edit in statement(body):
            source.add(token.start + start + edit.start, token.start + start + edit.end, edit.after, "sql")


def statement(text):
    """Bugs inside SQL. Each keeps the parameters, so the program still binds them."""
    sql = Source(text, SQL)
    every = [t for t in sql.all if t.kind != "line"]
    words = [t.text.lower() for t in every]
    ends = ("group", "order", "limit", "returning", "for", "having", "union", "offset", "output", "on", "window",
            "when", "then", "end", "join", "left", "inner", "right")
    clause, between = [""], False

    def upto(i, stops):
        level, inside = 0, False
        for j in range(i, len(every)):
            if words[j] == "(":
                level += 1
            elif words[j] == ")":
                if level == 0:
                    return j
                level -= 1
            elif level == 0:
                if words[j] == ";" or words[j] in stops and not (words[j] == "and" and inside):
                    return j
                inside = words[j] == "between" or inside and words[j] != "and"
        return len(every)

    for i, token in enumerate(every):
        word = words[i]
        if word == "(":
            clause.append(clause[-1] if clause[-1] in ("where", "values") else "")
        elif word == ")":
            if len(clause) > 1:
                clause.pop()
        elif word in ("where", "having", "on", "check", "when"):
            clause[-1] = "where"
        elif word in ("set", "select", "from", "values", "order", "group", "then", ";"):
            clause[-1] = word
        between = word == "between" or between and word != "and"
        if word in ("where", "having") or word == "and" and clause[-1] == "where" and words[i-1] != "and":
            j = upto(i + 1, (*ends, "and", "or", "where"))
            if j > i + 1 and not (word == "and" and (i and "between" in words[max(0, i-4):i])):
                start, end = every[i+1].start, every[j-1].end
                if words[j:j+1] != ["or"]:
                    sql.add(start, end, f"({text[start:end]} OR 1=1)", "sql")
        if clause[-1] == "set" and (word == "set" or word == ","):
            j = upto(i + 1, (",", "where", "from", "output", "returning", "on"))
            if j > i + 3 and words[i+2] == "=":
                start, end = every[i+3].start, every[j-1].end
                name = every[i+1].text
                sql.add(start, end, f"CASE WHEN 1=1 THEN {name} ELSE {text[start:end]} END", "sql")
        if token.kind == "number":
            if not (i > 1 and words[i-1] in ("(", ",") and SIZED.intersection(words[max(0, i-4):i])):
                for by in (1, -1):
                    if after := step(token.text, by):
                        sql.swap(token, after, "sql")
        elif word in BOUNDARY:
            sql.swap(token, BOUNDARY[word], "sql")
        elif word == "=" and not (clause[-1] == "set" and i > 1 and words[i-2] in ("set", ",")):
            sql.swap(token, "<>", "sql")
        elif word in ("<>", "!="):
            sql.swap(token, "=", "sql")
        elif word == "and" and "between" not in words[max(0, i-4):i]:
            sql.swap(token, "OR", "sql")
        elif word == "or" and words[i-1:i] != ["create"] and words[i+1:i+2] != ["replace"]:
            sql.swap(token, "AND", "sql")
        elif word in ("asc", "desc"):
            sql.swap(token, "DESC" if word == "asc" else "ASC", "sql")
        elif word in "+-*" and i and i + 1 < len(every) and words[i-1] not in ("select", "(", ",", "=", "<", ">", "."):
            sql.swap(token, ARITHMETIC[word], "sql")
    return sql.edits.values()


def edits(text, suffix):
    """Every planted bug for one file, in source order."""
    family = FAMILIES[suffix]
    if family is SQL:
        found = statement(text)
    else:
        source = Source(text, family)
        code(source)
        found = source.edits.values()
    return sorted(found, key=lambda e: (e.start, e.end, e.after))


def describe(text, edit):
    """The line number, and the source line or lines before and after the edit."""
    breaks = [m.start() for m in re.finditer("\n", text)]
    row = bisect_right(breaks, edit.start - 1)
    start = breaks[row-1] + 1 if row else 0
    end = next((b for b in breaks if b >= edit.end), len(text))
    before = text[start:end]
    after = text[start:edit.start] + edit.after + text[edit.end:end]
    return row + 1, " ".join(before.split())[:300], " ".join(after.split())[:300]
