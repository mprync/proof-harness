"""What a product is made of: read from its files, without running anything."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib

from ..manifest import require
from ..mutate import FAMILIES
from .functions import functions

RULES = "proofs"  # The folder of a product that holds its rules.
SKIPPED = {"node_modules", "vendor", "third_party", "site-packages", "target", "dist", "build", "obj", "coverage",
           "__pycache__", RULES, "venv", "env"}
LANGUAGES = {".py": "Python", ".rb": "Ruby", ".php": "PHP", ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
             ".jsx": "JavaScript", ".ts": "TypeScript", ".mts": "TypeScript", ".cts": "TypeScript", ".tsx": "TypeScript",
             ".java": "Java", ".kt": "Kotlin", ".cs": "C#", ".go": "Go", ".rs": "Rust", ".swift": "Swift", ".sql": "SQL"}
# Programs in which no bug can be planted, next to those of mutate.py: scripts, other languages and templates that decide something.
PROGRAMS = set("""sh bash zsh ksh csh fish ps1 psm1 bat cmd awk sed tcl pl pm lua r jl ex exs erl hs ml mli scala sc groovy gradle clj cljs
cljc dart m mm vb vbs fs fsx nim zig d pas pp f f90 for cob cbl asm s sol v sv coffee elm rkt scm lisp el cr hx gd pyx pxd ipynb sql mk cmake
tf rake vue svelte astro erb haml slim ejs hbs handlebars pug jade j2 jinja jinja2 twig liquid mustache tmpl gotmpl tpl cshtml razor vbhtml
jsp jspx xsl xslt""".split())
BY_NAME = re.compile(r"(?:gnu)?makefile|(?:docker|just|rake|jenkins|proc|vagrant|guard|brew|earth)file(?:\..+)?", re.I)
PAGE = re.compile(rb"<script|<%|\{%|\{\{", re.I)  # A page without any of these only shows something.
WATCHED = {".py", ".rb", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx"}  # Of these a test run can say what ran.
TEST_FOLDER = re.compile(r"(^|/)(tests?|specs?|__tests__|testing|e2e|src/test|bench(?:es|marks?)?)/", re.I)
TEST_FILE = re.compile(r"(^|/)(test_[^/]*|[^/]*_test|[^/]*_spec|[^/]*[.-](test|spec|bench)|conftest|tests?|[^/]*Tests?)\.\w+$")
ROUTE = re.compile(r"""(?:\b(?:app|router|server|fastify|api|bp|blueprint|r|mux|Route)(?:\.|::|->)|@(?:\w+\.)?|\[Http|\bMap|^\s*)"""
                   r"""(get|post|put|patch|delete|route|HandleFunc)(?:Mapping)?\s*\(\s*["'](/[^"'\s]*)["']""", re.I | re.M)
STORES = {"PostgreSQL": r"\b(psycopg2?|asyncpg|pg|postgres(?:ql)?|npgsql|lib/pq|pgx)\b", "MySQL": r"\b(mysql2?|pymysql|mysqlclient|mariadb)\b",
          "SQLite": r"\b(sqlite3?|better-sqlite3|rusqlite)\b", "SQL Server": r"\b(mssql|pyodbc|pymssql|tedious|SqlClient)\b",
          "MongoDB": r"\b(mongodb|pymongo|mongoose|mongoid)\b", "Redis": r"\b(redis|ioredis)\b", "Oracle": r"\b(oracledb|cx_Oracle)\b"}
IMPORT = re.compile(r"^\s*(?:import|from|use|using|require|require_relative|#include|extern crate)\b.*$|\brequire\s*\(.*?\)|\bfrom\s+[\"'].*?[\"']", re.M)
HOST = re.compile(r"https?://([a-z0-9][a-z0-9.-]*\.[a-z]{2,})(?=[/\"':]|$)", re.I)


def files(root):
    """The product's own files, those in hidden folders, and the folders left out because others wrote or built what is in them.
    Git knows what is generated."""
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard", "."],
                            stdin=subprocess.DEVNULL, capture_output=True) if shutil.which("git") else None
    left = set()
    if listed and listed.returncode == 0 and listed.stdout:
        names = [os.fsdecode(n) for n in listed.stdout.split(b"\0") if n]
    else:
        names = []
        for folder, folders, here in os.walk(root):
            left.update(f for f in folders if f in SKIPPED)
            folders[:] = [f for f in folders if f not in SKIPPED and not f.startswith(".")]
            names += [os.path.relpath(os.path.join(folder, n), root) for n in here]
    kept, hidden = [], []
    for name in sorted(set(names)):
        parts = Path(name).parts
        if skipped := next((p for p in parts[:-1] if p in SKIPPED), None):
            left.add(skipped)
        elif (root / name).is_file():
            aside = any(p.startswith(".") for p in parts[:-1]) or (root / name).is_symlink()
            (hidden if aside else kept).append(Path(name).as_posix())
    return kept, [n for n in hidden if not n.startswith(".proof-harness/")], sorted(left - {RULES, "__pycache__"})


def program(root, name):
    """Whether this file is a program that Proof Harness cannot plant a bug in."""
    file = root / name
    suffix = file.suffix.lower().lstrip(".")
    if suffix in PROGRAMS or BY_NAME.fullmatch(file.name):
        return True
    with file.open("rb") as data:
        if suffix in ("html", "htm", "xhtml"):
            return bool(PAGE.search(data.read()))
        return data.read(2) == b"#!"


def hidden_from(root, names, aside, code):
    """The programs whose bugs nobody would see. A link counts unless it leads to a file that is read here anyway."""
    known = {(root / n).resolve() for n in code}
    declared = re.compile(r"\.d\.[cm]?ts$")
    found = [n for n in names if n not in code and not declared.search(n) and (Path(n).suffix in FAMILIES or program(root, n))]
    return sorted(found + [n for n in aside if (root / n).resolve() not in known and (Path(n).suffix in FAMILIES or program(root, n))])


STARTERS = {".go": ("go",), ".rs": ("cargo",), ".java": ("java", "mvn", "mvnw", "gradle", "gradlew"), ".cs": ("dotnet",), ".swift": ("swift",)}
STARTERS[".kt"] = STARTERS[".java"]


def unseen(root, programs, sources):
    """What the name of a file or command in a program's start stands for, if a watched run cannot say what happens in there."""
    found = {}
    for name in programs:
        base = Path(name).name
        found.setdefault(base, []).append(name)
        if BY_NAME.fullmatch(base):  # `make` reads the Makefile.
            tool = base.lower().partition("file")[0].removeprefix("gnu")
            for command in (tool, f"g{tool}"):
                found.setdefault(command, []).append(name)
    for name in sources:
        if (suffix := Path(name).suffix) not in WATCHED:
            for word in (Path(name).name, *STARTERS.get(suffix, ())):
                found.setdefault(word, [name])
    scripts = read_json(root / "package.json").get("scripts")
    if isinstance(scripts, dict) and any(word in found for text in scripts.values() for word in re.findall(r"[\w.-]+", str(text))):
        found.update({command: ["package.json"] for command in ("npm", "npx", "yarn", "pnpm", "bun")})
    return found


def is_test(name):
    return bool(TEST_FOLDER.search(name) or TEST_FILE.search(name))


def survey(root, command=None):
    names, aside, left = files(root)
    code = [n for n in names if Path(n).suffix in FAMILIES and Path(n).suffix != ".sql" and not re.search(r"\.d\.[cm]?ts$", n)]
    unknown, found, texts = [], {}, {}
    for name in code:
        try:
            texts[name] = (root / name).read_bytes().decode("utf-8")
            if not is_test(name):
                found[name] = len(functions(texts[name], Path(name).suffix))
        except (SyntaxError, UnicodeDecodeError, RecursionError) as exc:
            unknown.append(f"{name} cannot be read as {LANGUAGES.get(Path(name).suffix, 'source')}: {type(exc).__name__}")
            texts.pop(name, None)
    sources, tests = sorted(found), [n for n in code if is_test(n) and n in texts]
    require(sources, f"no source file that Proof Harness can plant a bug in below {root}")
    programs = hidden_from(root, names, aside, texts)
    if programs:
        unknown.append(f"no bug can be planted in {len(programs)} program files, so every test that is seen to start or read one stays: "
                       + ", ".join(programs))
    if left:
        unknown.append(f"not looked at, as others wrote or built what is in them: {', '.join(left)}")
    imports = "\n".join(m[0] for n in sources for m in IMPORT.finditer(texts[n]))
    routes = [f"{m[1].upper()} {m[2]} ({n}:{texts[n].count(chr(10), 0, m.start(1)) + 1})" for n in sources for m in ROUTE.finditer(texts[n])]
    stores = [store for store, pattern in STORES.items() if re.search(pattern, imports)]
    services = sorted({h[1].lower() for n in sources for h in HOST.finditer(texts[n])})
    given = command is not None
    if not given:
        command, why = guess(root, names, tests, texts)
        if command is None:
            unknown.append(why)
    if not tests:
        unknown.append("no test file has a usual name, so nothing says which code is a test")
    if any(not found[n] for n in sources):
        unknown.append("no function was found in: " + ", ".join(n for n in sources if not found[n]))
    return dict(languages=dict(Counter(LANGUAGES.get(Path(n).suffix, "C or C++") for n in sources).most_common()),
                sources=sources, tests=tests, programs=programs, functions=sum(found.values()), entries=entries(root, names, texts),
                routes=routes, databases=stores, hosts=services, command=command, given=given, unknown=unknown)


def read_toml(file):
    try:
        return tomllib.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def read_json(file):
    try:
        found = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def entries(root, names, texts):
    """The programs that a person can start."""
    package, project = read_json(root / "package.json"), read_toml(root / "pyproject.toml")
    found = [f"{n} (package.json {field})" for field in ("main", "module") if isinstance(n := package.get(field), str)]
    programs = package.get("bin")
    found += [f"{n} (package.json bin)" for n in ([programs] if isinstance(programs, str) else (programs or {}).values())]
    found += [f"{name} = {target} (pyproject.toml)" for name, target in project.get("project", {}).get("scripts", {}).items()]
    for name, text in texts.items():
        if not is_test(name) and (Path(name).name == "__main__.py" or re.search(r"^if __name__ == [\"']__main__[\"']", text, re.M)
                                  or re.search(r"^\s*(?:pub )?(?:async )?fn main\s*\(|^func main\s*\(|\bstatic (?:async )?(?:void|int|Task) [Mm]ain\s*\(", text, re.M)):
            found.append(name)
    return found


def direct(root, script):
    """The test runner that a package.json script starts, if that is all it does. Only a runner can run one test alone."""
    words = script.split()
    if words and words[0] in ("jest", "vitest", "mocha") and not re.search(r"[|&;<>$`'\"*\\]", script) and (root / "node_modules/.bin" / words[0]).exists():
        return [f"node_modules/.bin/{words[0]}", *words[1:]]
    return None


def guess(root, names, tests, texts):
    """The command that runs the tests, or why there is none."""
    package = read_json(root / "package.json").get("scripts")
    script = package.get("test") if isinstance(package, dict) else None
    here = set(names)
    if isinstance(script, str) and "no test specified" not in script:
        return direct(root, script) or ["npm", "test", "--silent"], ""
    if "Cargo.toml" in here:
        return ["cargo", "test"], ""
    if any(n.endswith(".py") for n in tests):
        said = any(re.search(r"^\s*(?:import|from)\s+pytest\b|^def test_|^    def test_\w+\((?!self\))", texts[n], re.M) for n in tests)
        python = next((str(root / p) for p in (".venv/bin/python", "venv/bin/python") if (root / p).exists()), Path(sys.executable).name)
        return [python, "-m", "pytest", "-q"] if said or here & {"pytest.ini", "conftest.py"} else [python, "-m", "unittest"], ""
    if any(n.endswith("_spec.rb") for n in tests):
        return ["bundle", "exec", "rspec"] if "Gemfile" in here else ["rspec"], ""
    if any(n.endswith(".rb") for n in tests) and "Rakefile" in here:
        return ["rake", "test"], ""
    if any(n.endswith((".js", ".mjs", ".cjs", ".ts", ".mts")) for n in tests):
        return ["node", "--test"], ""
    return None, "the command that runs the tests is not known: name it with --tests COMMAND..."
