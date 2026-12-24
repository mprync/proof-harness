"""Decide whether a rule may take the place of tests: plant the same bugs in the same source for both, and compare."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
from queue import SimpleQueue
import re
import time

from ..challenge import BROKEN, Copy, Plan, copy, inside, quiet
from ..manifest import parse, require
from ..project import ERRORS, scratch
from . import plan as planned
from . import suites
from .functions import broken, harmless
from .reading import test_text
from .survey import IMPORT, RULES, unseen

SHOWN = 12  # Missed bugs in one answer. The rest are counted.
# What gives another value in each run, in the languages whose tests say nothing about it.
MOMENT = re.compile(r"\b(?:time\.Now|currentTimeMillis|(?:Instant|(?:Local|Zoned|Offset)?(?:Date|Time|DateTime)|Year|YearMonth)\.now|SystemTime::now|(?:Utc|Local|OffsetDateTime)::now|"
                    r"Date\.now|new Date\b(?!\([^)\s])|Date\(\)|DateTime(?:Offset)?\.(?:Utc)?(?:Now|Today)|time\((?:NULL|nullptr|0|&\w+)?\)|gettimeofday|CLOCK_REALTIME|system_clock|microtime|uniqid|"
                    r"\w*[uU][uU][iI][dD]\w*|\w*G[uU][iI][dD]\w*|[gG]et_?[pP]id|process\.pid|ProcessHandle|processIdentifier|RandomState|hashValue|maphash|identityHashCode)\b|/dev/u?random")
RANDOM = re.compile(r"\b(?:rand|random\w*|Random\w*|SecureRandom|SystemRandom|rand[iI]nt|nextInt|shuffled?|proptest|[qQ]uick[cC]heck|arbitrary|Arbitrary|"
                    r"[fF]uzz\w*|[fF]aker|fast-check|jqwik|hypothesis|mt_rand|arc4random\w*|getrandom)\b")
MODULE = "<module>"  # The code of a file outside its functions.


class Refused(Exception):
    """A rule is not accepted, for one reason that its writer can act on."""

    def __init__(self, why, reason, **more):
        super().__init__(reason)
        self.reply = dict(status="fail", accepted=False, why=why, reason=reason, **more)


class Product:
    """The product as it was planned. A verdict holds for this version alone."""

    def __init__(self, root, store):
        self.root, self.store = root, store
        known = store.fact("survey")
        require(known and store.fact("version"), "nothing is planned here yet: run `ph adopt` first")
        self.sources, self.test_files, self.command = known["sources"], known["tests"], known["command"]
        if "programs" not in known:
            raise Refused("product changed", "an older Proof Harness planned this: run `ph adopt` again, then check again")
        self.programs = known["programs"]
        self.version = store.fact("version")
        self.unchanged()
        self.source = planned.load(root, self.sources)
        self.unseen = unseen(root, self.programs, self.sources)

    def old(self):
        """The test files that go when the tests go: those of the tests, and every other one that no source imports."""
        ran = {test["file"] for test in self.store.tests().values()}
        said = " ".join(m[0] for source in self.source.values() for m in IMPORT.finditer(source.text))

        def needed(name):
            path = Path(name)
            stem = path.parent.name if path.stem in ("__init__", "index", "mod") else path.stem
            return re.search(rf"\b{re.escape(stem)}\b", said)
        return [n for n in self.test_files if n in ran or not needed(n)]

    def unchanged(self):
        if planned.digest(self.root, [*self.sources, *self.test_files, *self.programs], self.command) != self.version:
            raise Refused("product changed", "the product or its tests changed since `ph adopt` looked at them: run it again, then check again")


class Place:
    """One private copy of the product, where one bug at a time is planted."""

    def __init__(self, product, folder):
        self.product, self.folder, self.root = product, folder, folder / "project"
        copy(product.root, self.root)
        old, new = str(product.root), str(self.root)
        self.command = [new + arg[len(old):] if arg == old or arg.startswith(old + os.sep) else arg for arg in product.command]
        self.extra = {name: value.replace(old, new) for name, value in os.environ.items() if name.endswith("PATH") and old in value}
        self.limit, self.slowest, self.rules, self.proven, self.away = None, 0, {}, set(), []
        self.stamp = time.time_ns()

    def close(self):
        for rule in self.rules.values():
            rule.close()

    def write(self, name, text):
        file = self.root / name
        require(inside(file.resolve(), self.root.resolve()), f"{name} is a link out of the product")
        file.write_text(text, encoding="utf-8", newline="")
        self.stamp = max(self.stamp + 1_100_000_000, time.time_ns())
        os.utime(file, ns=(self.stamp, self.stamp))

    def without_tests(self):
        """A rule has to prove when the old tests are gone, so it never sees them."""
        self.away = self.away or [(self.root / name, self.folder / "away" / name) for name in self.product.old()]
        for here, there in self.away:
            if here.exists():
                there.parent.mkdir(parents=True, exist_ok=True)
                os.replace(here, there)

    def with_tests(self):
        for here, there in self.away:
            if there.exists():
                os.replace(there, here)

    def tests(self, mode, select=None, calls=True, extra=None):
        self.with_tests()
        return suites.watched(self.command, self.root, self.product.sources, self.product.test_files, mode,
                              None if select == {suites.WHOLE} else select, self.limit, self.product.root, {**self.extra, **(extra or {})}, calls, self.product.unseen)

    def failing(self, select, name=None, text=None):
        """The chosen tests that do not pass, with this text in the place of a file. A test that says nothing did not pass."""
        select = set(select)
        run = self.planted(select, name, text)
        if name and (run.stopped or not select <= run.tests.keys()):
            # The bug did it, or a busy machine or a full disk. Only a second time tells, if the original passes in between.
            limit, self.limit = self.limit, None
            bad, original = self.failing(select)
            require(not bad, f"the unmodified product stopped passing its tests here: {suites.last(original.output)}")
            self.slowest = max(self.slowest, original.seconds)
            self.limit = max(limit or 0, 10 * self.slowest + 5)
            run = self.planted(select, name, text)
        return {test for test in select if not ((found := run.tests.get(test)) and found.ok)}, run

    def planted(self, select, name, text):
        if name:
            self.write(name, text)
        try:
            return self.tests("judge", select)
        finally:
            if name:
                self.write(name, self.product.source[name].text)

    def ready(self, select):
        """The unmodified product must pass here, or a failure with a bug says nothing about the bug."""
        if select := set(select) - self.proven:
            self.limit = None
            bad, run = self.failing(select)
            require(not bad, f"these tests pass with the others and fail when only a piece's own tests run in a private copy: "
                             f"{', '.join(sorted(bad)[:5])}. {suites.last(run.output)}")
            self.proven |= select
            self.slowest = max(self.slowest, run.seconds)
        self.limit = 10 * self.slowest + 5

    def rule(self, rule):
        """The rule in this copy, after it proved the unmodified product."""
        self.without_tests()
        if rule.digest not in self.rules:
            made = Copy(rule.engine, rule.plan, self.folder / f"rule{len(self.rules)}", True, self.root)
            self.rules[rule.digest] = made
            made.baseline()
        return self.rules[rule.digest]

    def needs_tests(self, rule):
        """Whether a rule that does not prove here would do so next to the old tests."""
        self.with_tests()
        made = Copy(rule.engine, rule.plan, self.folder / "again", True, self.root)
        try:
            made.baseline()
            return True
        except ERRORS:
            return False
        finally:
            made.close()

    def notices(self, rule, file, text):
        """Whether the rule notices this text in the place of the file. None if the text is no program."""
        made = self.rule(rule)
        made.stamp = self.stamp = max(made.stamp, self.stamp)  # No two versions of a file may have the same time.
        name = os.path.relpath(self.product.root / file, rule.folder)
        result = made.challenge(name, text.encode())
        if result in ("timed_out", "invalid"):  # A busy machine or a full disk can do that once.
            result = made.challenge(name, text.encode())
        self.stamp = made.stamp
        return None if result == "invalid" else result != "survived"


class Bench:
    """Several places that share the work."""

    def __init__(self, product, jobs):
        self.product, self.jobs = product, jobs

    def __enter__(self):
        self.contexts, self.places, self.idle = [scratch()], [], SimpleQueue()
        folder = Path(self.contexts[0].__enter__()).resolve()
        self.pool = ThreadPoolExecutor(max_workers=self.jobs)
        try:
            self.contexts.append(quiet(folder / "log"))
            self.contexts[1].__enter__()
            for n in range(self.jobs):
                self.places.append(place := Place(self.product, folder / str(n)))
                self.idle.put(place)
        except BaseException as exc:
            self.__exit__(type(exc), exc, exc.__traceback__)
            raise
        return self

    def __exit__(self, *raised):
        self.pool.shutdown(cancel_futures=True)
        for place in self.places:
            place.close()
        for context in reversed(self.contexts):
            try:
                context.__exit__(*raised)
            except BaseException as exc:
                if exc is not raised[1]:
                    raise

    def each(self, work, items):
        """Do the work for every item, each in a place that nobody else uses."""
        def one(item):
            place = self.idle.get()
            try:
                return work(place, item)
            finally:
                self.idle.put(place)
        return list(self.pool.map(one, items))


class Rule:
    """A rule as its writer wrote it, which can prove in any private copy."""

    def __init__(self, engine, product, target, raw, files):
        require(target.absolute().parent.resolve() == product.root / RULES, f"put the rule and its adapter in the product's {RULES} folder")
        self.engine = engine
        self.plan = Plan(engine, target, raw, [product.root / f for f in files], product.root)
        self.target, self.raw = target, raw
        self.folder = product.root / RULES
        self.contracts = sorted({f["contract"] for f in planned_flows(raw)})
        self.files = self.own_files()
        self.digest = "rule:" + hashlib.sha256(raw + repr(self.files).encode()).hexdigest()

    def own_files(self):
        """The rule's files below its folder: those it names, and those that they name in turn."""
        others = {f.relative_to(self.folder).as_posix(): f.read_bytes() for f in sorted(self.folder.rglob("*"))
                  if f.is_file() and ".proof-harness" not in f.parts and "__pycache__" not in f.parts and f.name not in (ACCEPTED, SAMPLED)}
        text, found, more = self.raw, {}, True
        while more:
            more = {n: data for n, data in others.items() if re.search(rb"\b" + re.escape(Path(n).name if n.endswith(".rf") else Path(n).stem).encode() + rb"\b", text)}
            for name, data in more.items():
                found[name] = hashlib.sha256(data).hexdigest()
                text += data
                del others[name]
        return dict(sorted(found.items()))

    def unchanged(self):
        if self.own_files() != self.files:
            raise Refused("rule changed", "the rule changed while it was checked: check it again")


ACCEPTED = "proof.json"
SAMPLED = "sampled.json"  # The accepted rules that no proof can cover, which `prove` would refuse with all the others.


def planned_flows(raw):
    """The flows of a manifest, each complete by itself."""
    doc = parse(raw)
    require(isinstance(doc.get("flows"), list) and doc["flows"], "expected a manifest with flows")
    return [{**flow, **doc.get("shared", {}), "dependencies": [*flow.get("dependencies", doc.get("shared", {}).get("dependencies", [])), *doc.get("global", [])]}
            for flow in doc["flows"]]


def stopping(product, file, label):
    """The file with a crash in front of the function, or None if there is no room for one."""
    source = product.source[file]
    return BROKEN.decode() if label == MODULE else broken(source.text, source.suffix, [source.functions[label]])


def judge(store, bench, product, rule, piece, scope, others=(), more=lambda: None):
    """Raise Refused, or return what was seen. `scope` holds each bug with the tests that can notice it and whether it is the piece's own.
    A bug that only the tests of other pieces notice may be left to `others`, the digests of the rules accepted for those."""
    file, label = piece["file"], piece["function"]
    first = bench.places[0]
    try:
        first.rule(rule)
    except ERRORS as exc:
        if first.needs_tests(rule):
            raise Refused("needs the tests", "the rule proves only while the old tests are there, and they are to go. "
                                             f"Put what it needs into {RULES}/ and call the product itself. {exc}") from exc
        if "private copy: error " in str(exc):
            raise Refused("broken rule", f"the rule cannot run. {str(exc).partition('private copy: error ')[2]}") from exc
        raise Refused("disagrees", f"the rule does not prove on the product as it is. {exc}") from exc
    stopped = stopping(product, file, label)
    if stopped and first.notices(rule, file, stopped) is False:
        raise Refused("not run", f"the rule passes even when {label} in {file} cannot run at all, so it does not call it")
    for name in sorted({file, *(bug.file for bug, _, _ in scope)}):
        source = product.source[name]
        ran = {source.at.get(bug.first) for bug, _, _ in scope if bug.file == name} | ({label} if name == file else set())
        if first.notices(rule, name, harmless(source.text, source.suffix, [f for n, f in source.functions.items() if n in ran])):
            raise Refused("reads the source", f"the rule fails when {name} gets a comment and an unused name, which change nothing that it does: "
                                              "compare what the code returns, not how it is written")
    known_tests = store.tests()
    # A test that draws random values says something else each time. It stays, so nothing hangs on its verdict.
    scope, chance = [(bug, [t for t in able if not known_tests[t].get("random")], own) for bug, able, own in scope], \
        {bug.id for bug, able, _ in scope if any(known_tests[t].get("random") for t in able)}
    tests = sorted({name for _, able, _ in scope for name in able})
    first.ready(tests)
    if stopped:
        own = [t for t in piece["tests"] if t in tests]
        require(not own or first.failing(own, file, stopped)[0], f"the tests pass in a private copy even when {label} in {file} cannot run: "
                                                      "they use the product from another place, such as an installed package")
    known = store.verdicts(product.version)
    total = len(scope)

    def one(place, item):
        bug, able, _ = item
        rows = []
        if (bug.id, rule.digest) not in known:
            rows.append((bug.id, rule.digest, place.notices(rule, bug.file, bug.text)))
        noticed = rows[0][2] if rows else known[bug.id, rule.digest]
        missing = [t for t in able if (bug.id, t) not in known]
        if missing and noticed is not None:
            place.ready(missing)
            bad, _ = place.failing(missing, bug.file, bug.text)
            rows += [(bug.id, t, t in bad) for t in missing]
        if rows:
            store.judged(product.version, rows)
        more()

    bench.each(one, scope)
    known = store.verdicts(product.version)
    missed = [(bug, noticing) for bug, able, _ in scope if known[bug.id, rule.digest] is False
              and (noticing := [t for t in able if known.get((bug.id, t))])]
    elsewhere = {bug.id for bug, noticing in missed if not set(noticing) & set(piece["tests"])
                 and any(known.get((bug.id, digest)) for digest in others)}
    missed = [(bug, noticing) for bug, noticing in missed if bug.id not in elsewhere]

    def again(place, item):
        """A test that fails now and then fails without a bug, too."""
        bug, noticing = item
        place.ready(noticing)
        bad, _ = place.failing(noticing, bug.file, bug.text)
        store.judged(product.version, [(bug.id, t, False) for t in noticing if t not in bad])
        return bug, sorted(bad), [t for t in noticing if t not in bad]

    seen = bench.each(again, missed)
    for name in {t for *_, tests in seen for t in tests}:
        store.test(name, dict(store.tests()[name], unsteady=True))
    missed = [(bug, noticing) for bug, noticing, _ in seen if noticing]
    unsteady = sorted({t for *_, tests in seen for t in tests})
    known = store.verdicts(product.version)
    product.unchanged()
    rule.unchanged()
    valid = [(bug, able) for bug, able, own in scope if own and known[bug.id, rule.digest] is not None]
    if valid and not any(known[bug.id, rule.digest] for bug, _ in valid):
        raise Refused("asserts nothing", f"the rule notices when {label} crashes, but none of the {len(valid)} bugs planted in it: "
                                         "its expected values do not depend on what the code returns")
    if missed:
        shown = [dict(product.source[bug.file].shown(bug), noticed_by=noticing[:2]) for bug, noticing in missed[:SHOWN]]
        raise Refused("weaker", f"the tests notice {len(missed)} planted bugs that the rule misses", missed=shown, missed_count=len(missed),
                      planted=total, unsteady=unsteady)
    noticed = [bug for bug, _, _ in scope if known[bug.id, rule.digest]]
    missing = [bug for bug, able, _ in scope if known[bug.id, rule.digest] is False and bug.id not in elsewhere]
    neither = [bug for bug in missing if bug.id not in chance]
    random = {t: known_tests[t]["random"] for t in piece["tests"] if known_tests[t].get("random")}
    return dict(coverage="sampled" if first.rule(rule).sampled else "exhaustive", planted=total, noticed=len(noticed), by_other_rules=len(elsewhere), invalid=sum(known[b.id, rule.digest] is None for b, _, _ in scope),
                by_tests=sum(any(known.get((b.id, t)) for t in able) for b, able, _ in scope),
                neither=[product.source[b.file].shown(b) for b in neither], unsteady=unsteady,
                **({"random tests": random, "missed_by_rule_on_their_lines": len(missing) - len(neither)} if random or len(missing) > len(neither) else {}))


def by_reading(product, tests):
    """What no watch says in these languages, from the words of a test, of the test files that it names and of the functions that it runs."""
    texts = {n: (product.root / n).read_text(encoding="utf-8") for n in product.test_files}
    for name, test in tests.items():
        said = [texts[test["file"]] if test["file"] in texts else test_text(product, name, test["file"])]
        words = set(re.findall(r"\w+", said[0]))
        said += [text for n, text in texts.items() if n != test["file"] and Path(n).stem in words]
        for file, label in planned.ran(product.source, test):
            function = product.source[file].functions[label]
            said.append(product.source[file].excerpt(function.start, function.end))
        said = "\n".join(said)
        if found := RANDOM.search(said):
            test["random"] = f"the word {found[0]}"
        if found := MOMENT.search(said):
            test["moment"] = f"the words {found[0]}"
        started = {word for quoted in re.findall(r"""["'`]([^"'`\n]*)["'`]""", said) for part in re.split(r"[\s;|&()<>=,]+", quoted) if (word := part.rpartition("/")[2])}
        test["used"] = sorted({n for word in started for n in product.unseen.get(word, ()) if n not in product.source})


def by_breaking(bench, product, tests):
    """Which test runs which function, for a language whose runtime does not say: those that fail when it cannot run."""
    names = sorted(name for name, test in tests.items() if test["ok"] and not test["random"])
    unknown = []
    bench.places[0].ready(names)
    for place in bench.places[1:]:
        place.limit = bench.places[0].limit

    def one(place, item):
        file, label = item
        text = stopping(product, file, label)
        if text is None:
            return file, label, None
        bad, run = place.failing(names, file, text)
        return file, label, None if re.search(r"could not compile|error\[E\d+\]|SyntaxError|build failed", run.output) else bad

    functions = [(name, label) for name, source in product.source.items() for label in source.functions]
    for file, label, bad in bench.each(one, functions):
        function = product.source[file].functions[label]
        if bad is None:
            unknown.append(f"which tests run {label} in {file}: it does not build with a crash in it, so all of them may")
            for name in names:
                tests[name].setdefault("maybe", {}).setdefault(file, []).extend(range(function.start, function.end + 1))
        for name in bad or ():
            tests[name]["lines"].setdefault(file, []).extend(range(function.start, function.end + 1))
    for name, test in tests.items():
        said = test_text(product, name, test["file"])
        words = set(re.findall(r"\w+", said))
        for file, lines in test["lines"].items():
            source = product.source[file]
            for label in {source.at[line] for line in lines}:
                if source.functions[label].name in words:
                    test["direct"].append([file, source.functions[label].start, 1])
    return unknown
