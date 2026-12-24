"""Move the tests of a product to rules one piece at a time. Each method answers with a value that fits on one line of JSON."""
import json
import os
from pathlib import Path
import re
import time

from ..challenge import options
from ..mutate import FAMILIES
from ..manifest import require, unbounded
from . import plan as planned
from . import suites
from .brief import brief
from .judge import ACCEPTED, MODULE, SAMPLED, Bench, Product, Refused, Rule, by_breaking, by_reading, judge, planned_flows
from .store import Store
from .survey import RULES, files, is_test, survey
from .traffic import listening, shared

SOURCE = re.compile(r"^\s*#\s*source:\s*(\w+)\s*(.*?)\s*$", re.M)
LIMITS = "these tests notice small bugs planted in the source files that they run, and so do the rules. None was planted in a data file or in a program under `unknown`"
NAMED = "its name changes too, as if its cases were made of random values"
KINDS = {"test": "test FILE::NAME", "document": "document FILE:LINE", "person": 'person "who said it, and what"', "observed": "observed"}


def cites(about, test):
    """A parametrised test is named with its case, or without one for all of its cases."""
    return about in (test, test.partition("[")[0])


def shape(name):
    """The name of a test without the values of its case, which can be random too."""
    return re.sub(r"\[.*|\d[\w.-]*", "#", name)


def renamed(one, other):
    """Why no run says all of a test: its cases have other names in each, or its file draws random values as it loads, and so maybe for them."""
    drew = {at.rpartition(":")[0]: at for (_, at) in {*map(tuple, one.outside["drew"])} ^ {*map(tuple, other.outside["drew"])}}
    lost, new = ({shape(n) for n in a.tests.keys() - b.tests.keys()} for a, b in ((one, other), (other, one)))
    moving = {s for s in new for t in one.tests if shape(t) == s != t} | {s for s in lost for t in other.tests if shape(t) == s != t}
    return {n: NAMED if shape(n) in moving else drew[test.file] for t in (one, other) for n, test in t.tests.items()
            if (s := shape(n)) in moving or s != n and test.file in drew}


def chance(one, other):
    """Where a test draws random values that differ between two runs, or None."""
    return (other.drew or one.drew)[0][1] if one.drew != other.drew else None


class Adoption:
    def __init__(self, root, engine=None, jobs=1):
        self.root, self.engine, self.jobs = Path(root).resolve(strict=True), engine, jobs
        self.store = None

    def __enter__(self):
        return self

    def __exit__(self, *raised):
        if self.store:
            self.store.close()

    def open(self, new=False):
        self.store = self.store or Store(self.root, new)
        require(new or self.store.fact("run"), "the last `ph adopt` did not finish: run it again")
        return self.store

    # Look at the product

    def begin(self, command=None, through=()):
        """Survey the product, run its tests once as they are and once watched, and cut it into pieces.

        `through` names the variables that hold the address of a service or database, to listen to while the tests run."""
        store = self.open(new=True)
        through = list(through or store.fact("through", []))
        before = store.fact("survey")
        if command is None and before and before["given"]:
            command = before["command"]
        found = survey(self.root, command)
        shown = {k: v for k, v in found.items() if k not in ("sources", "tests", "given")}
        shown.update(files=len(found["sources"]), test_files=len(found["tests"]))
        if found["command"] is None:
            return dict(status="error", reason="name the command that runs the tests with --tests COMMAND...", survey=shown)
        version = planned.digest(self.root, [*found["sources"], *found["tests"], *found["programs"]], found["command"])
        with store.change():
            store.know("survey", found)
            store.know("version", version)
            store.know("through", through)
        product = Product(self.root, store)
        with Bench(product, self.jobs) as bench:
            run, notes, trips = self.record(bench.places[0], through)
            tests = {name: dict(file=t.file, ok=t.ok, why=t.why, seconds=t.seconds, lines=t.lines, direct=t.direct, trips=trips.get(name, []),
                                random=t.random, used=t.used)
                     for name, t in run.tests.items()}
            measured = any(t["lines"] for t in tests.values())
            if not measured:
                found["unknown"] += by_breaking(bench, product, tests)
                by_reading(product, tests)
                notes.append("the runtime does not say what a test runs, so each function was broken to see which tests fail")
        product.unchanged()
        passing = [n for n, t in tests.items() if t["ok"]]
        pieces = planned.pieces(product.source, tests)
        reached = {(file, label) for t in tests.values() for file, label in planned.ran(product.source, t)}
        idle = [planned.key(n, label) for n, s in product.source.items() for label in s.functions if (n, label) not in reached]
        with store.change():
            self.remember(store, found, tests)
            old = store.pieces()
            for table in ("piece", "test", "call"):
                store.db.execute(f"delete from {table}")
            for name, test in tests.items():
                store.test(name, test)
            left_out = {}
            for test in run.tests.values():
                for why, count in test.left_out.items():
                    left_out[why] = left_out.get(why, 0) + count
            for call in self.calls(product, run):
                store.db.execute("insert into call values (?, ?)", call)
            for place, (name, piece) in enumerate(pieces.items()):
                self.place(store, product, tests, old.get(name), name, place, piece)
            for name, piece in old.items():
                if name not in pieces:
                    self.keep(store, product, tests, name, piece, len(old) + len(pieces))
            found["unknown"] += [f"no test runs {len(idle)} functions, so nothing replaces a test there: {', '.join(idle[:10])}"] if idle else []
            store.know("survey", found)
            store.know("run", dict(seconds=round(run.seconds, 2), notes=notes, left_out=left_out, idle=idle, measured=measured, recorded=any(t.calls for t in run.tests.values()), whole=suites.WHOLE in tests))
        shown["unknown"] = found["unknown"]
        return dict(status="pass", survey=shown, tests=dict(passing=len(passing), failing=sum(t["ok"] is False for t in tests.values()),
                                                           skipped=sum(t["ok"] is None for t in tests.values())),
                    pieces=len(pieces), calls=store.rows("select count(*) from call")[0][0],
                    **({"round trips": sum(map(len, trips.values()))} if through else {}), left_out=left_out, notes=notes,
                    then="ph adopt next --agent NAME")

    def record(self, place, through):
        """Watching must not change what the tests say, so they first run without it."""
        code, seconds, output = suites.plain(place.command, place.root, extra=place.extra)
        light = place.tests("judge")
        require(light.code == code, f"the tests end with {code} alone and with {light.code} when they are watched, so nothing can be recorded. {suites.last(light.output)}")
        outcomes = {n: t.ok for n, t in light.tests.items()}
        require(any(outcomes.values()), f"no test passes in a private copy of the product, which has no .git folder. {suites.last(output)}")
        notes = [] if code == 0 else ["the tests do not all pass on the product as it is"]
        for what in ["round trips"] * bool(through) + ["calls", "lines"]:
            with listening(through if what == "round trips" else ()) as listeners:
                run = place.tests("record", calls=what != "lines", extra={each.name: each.url for each in listeners})
            moving = renamed(light, run)
            different = sorted(n for n in (outcomes.keys() | run.tests.keys()) - moving.keys() if outcomes.get(n) != (run.tests[n].ok if n in run.tests else "gone"))
            if not different:
                run.tests.update({n: t._replace(random=moving.get(n) or chance(light.tests[n], t)) for n, t in run.tests.items()})
                trips, more = shared(listeners, run.tests)
                return run, notes + more, trips
            notes.append(f"recording {what} changes what {len(different)} tests say, so none were recorded: {', '.join(different[:3])}")
        return light, notes, {}

    def remember(self, store, found, tests):
        """What the tests were when they were first seen, so that a person can see what has changed since."""
        now = {n: planned.hashlib.sha256((self.root / n).read_bytes()).hexdigest() for n in files(self.root)[0] if is_test(n) or n in found["tests"]}
        first = store.fact("first", dict(files={}, tests=[]))
        store.know("first", dict(files={**now, **first["files"]}, tests=sorted({*first["tests"], *(n for n, t in tests.items() if t["random"] != NAMED)})))
        store.know("test files", now)

    @staticmethod
    def calls(product, run):
        """Each different call once, for the piece that it belongs to."""
        seen = set()
        for test in run.tests.values():
            for call in test.calls:
                file, line, _ = call["function"]
                label = product.source[file].at.get(line)
                text = json.dumps(call)
                if label and (file, label, text) not in seen:
                    seen.add((file, label, text))
                    yield planned.key(file, label), text

    def place(self, store, product, tests, old, name, place, piece):
        source = product.source[piece["file"]]
        function = source.functions[piece["function"]]
        piece["text"] = planned.hashlib.sha256(source.excerpt(function.start, function.end).encode()).hexdigest()
        state, note = "open", ""
        failing = [t for t in piece["tests"] if tests[t]["ok"] is False]
        if old:
            piece["answers"] = old.get("answers", [])
            state, note = old["state"], old["note"]
            if old["state"] == "done" and old.get("text") != piece["text"]:
                state, note = "open", "its source changed after a rule was accepted for it"
        if failing and not piece.get("answers") and state != "left":
            state, note = "asked", f"{failing[0]} fails on the product as it is ({tests[failing[0]]['why'][:160]}). Is the test right, or the product?"
        store.add(name, place, piece, state, note, *((old["holder"], old["until"]) if state == "held" else ()))

    @staticmethod
    def keep(store, product, tests, name, piece, place):
        """A piece that `adopt tests` made lives on with the bugs that are still there. Without one its rule stands for nothing."""
        there = {bug.id for bug in product.source[piece["file"]].bugs()} if piece["file"] in product.source else set()
        bugs = [b for b in piece.get("bugs", ()) if b in there]
        if bugs:
            data = dict({k: v for k, v in piece.items() if k not in ("id", "state", "holder", "until", "note")}, bugs=bugs, tests=[t for t in piece["tests"] if t in tests])
            store.add(name, place, data, piece["state"], piece["note"], piece["holder"], piece["until"])
        else:
            store.db.execute("delete from rule where piece = ?", (name,))

    # Work on pieces

    def next(self, agent, name=None):
        store = self.open()
        product = self.product(store)
        piece = store.claim(self.named(agent), name)
        if piece is None:
            counts = self.counts(store)
            if counts["held"]:
                return dict(status="pass", piece=None, reason="other agents hold the last pieces", **counts)
            return dict(status="pass", piece=None, reason="no piece is left. Run `ph adopt tests` to see which tests can go", **counts)
        return brief(product, store, piece, agent)

    def check(self, name, agent, args):
        store = self.open()
        try:
            piece = store.piece(name)
            known = store.rules().get(name)
            if not args and known and piece["state"] == "done":  # Check an accepted rule again.
                target, raw = self.listed(store, name, known)
            else:
                piece = store.held(name, self.named(agent))
                require(args, "name the rule: check PIECE --agent NAME RULE.rf --call FILE:FUNCTION, or a MANIFEST.json")
                target, raw, *rest = options(args)
                require(rest == [None] * len(rest), "a check takes no --source, --limit or --jobs after the rule")
            product = Product(self.root, store)
            scope = self.scope(product, store, piece)
            require(scope, f"no bug can be planted in {name} where a passing test runs it: use `adopt leave` and say so")
            rule = Rule(self.engine, product, target, raw, sorted({bug.file for bug, _, _ in scope} | {piece["file"]}))
            for other, accepted in store.rules().items():
                changed = [n for n in rule.contracts if other != name and accepted["files"].get(n, rule.files[n]) != rule.files[n]]
                if changed:
                    raise Refused("rule taken", f"{changed[0]} belongs to the rule accepted for {other}, which this changes: use a file of your own")
            stale = self.stale(store)
            others = [accepted["digest"] for other, accepted in store.rules().items() if other != name and other not in stale]
            sources = self.provenance(store, rule, {*piece["tests"], *(t for _, able, _ in scope for t in able)})
            last = [time.time()]

            def more():
                if piece["state"] == "held" and time.time() - last[0] > 60:
                    last[0] = time.time()
                    store.held(name, agent)

            with Bench(product, min(self.jobs, len(scope))) as bench:
                seen = judge(store, bench, product, rule, piece, scope, others, more)
            self.accept(store, product, rule, piece, agent, sources, seen)
        except Refused as exc:
            if exc.reply["why"] == "disagrees":
                store.know(f"disagreed:{name}", [*store.fact(f"disagreed:{name}", []), exc.reply["reason"][:400]][-5:])
            if piece["state"] == "done" and exc.reply["why"] not in ("product changed", "rule changed"):
                with store.change():
                    store.move(name, "open", f"its accepted rule was checked again and refused: {exc.reply['reason'][:400]}")
            return dict(exc.reply, piece=name)
        open_lines = planned.unrun(product.source, store.tests(), piece) if piece["function"] != MODULE else 0
        return dict(status="pass", accepted=True, piece=name, **{**seen, "neither": seen["neither"][:10], "neither_count": len(seen["neither"])},
                    on_lines_no_test_runs=open_lines, **({"check again": stale} if (stale := self.stale(store)) else {}),
                    then="ph adopt check" if stale else f"ph adopt next --agent {agent or 'NAME'}")

    def recheck(self):
        """Check every accepted rule again whose verdict is out of date."""
        store, refused, accepted = self.open(), {}, []
        for name in self.stale(store):
            if store.piece(name)["state"] == "done":
                reply = self.check(name, None, [])
                if reply["status"] == "pass":
                    accepted.append(name)
                else:
                    refused[name] = f"{reply['why']}: {reply['reason'][:400]}"
        return dict(status="fail" if refused else "pass", accepted_again=accepted, refused=refused)

    def scope(self, product, store, piece):
        tests = store.tests()
        if piece["kind"] != "left over":
            return planned.scope(product.source, tests, piece)
        bugs = {b.id: b for b in product.source[piece["file"]].bugs()}
        known = store.verdicts(product.version)
        return [(bugs[b], [t for t in piece["tests"] if known.get((b, t), True)], True) for b in piece["bugs"] if b in bugs]

    def provenance(self, store, rule, tests):
        """Where the rule's expected values come from. A reference has to exist."""
        found = []
        for contract in rule.contracts:
            text = (rule.folder / contract).read_text(encoding="utf-8")
            said = SOURCE.findall(text)
            if not said:
                raise Refused("no source", f"{contract} does not say where its expected values come from. Add a line such as `# source: {KINDS['test']}`, "
                                           f"`# source: {KINDS['document']}`, `# source: {KINDS['person']}` or `# source: observed`")
            for kind, about in said:
                if kind not in KINDS:
                    raise Refused("no source", f"{contract} names the source {kind!r}, which is none of {', '.join(KINDS)}")
                if kind == "test" and not any(cites(about, t) for t in store.tests()):
                    raise Refused("no source", f"{contract} names {about!r}, which is not a test that ran. The piece's tests are {', '.join(sorted(tests)[:5])}")
                if kind == "test" and not any(cites(about, t) for t in tests):
                    raise Refused("no source", f"{about} does not run this piece, so it is not where the expected values come from")
                if kind == "document":
                    file, _, line = about.partition(":")
                    path = (self.root / file).resolve()
                    if path.is_relative_to(self.root) and self.program(store, path.relative_to(self.root).as_posix()):
                        raise Refused("no source", f"{contract} names {file}, which is a part of the program or of its rules. "
                                                   "Take the value from a document that people wrote, a test or a person")
                    lines = path.read_text(encoding="utf-8", errors="replace").split("\n") if path.is_relative_to(self.root) and path.is_file() else []
                    if not (line.partition("-")[0].isdigit() and "".join(lines[int(line.partition("-")[0]) - 1:][:1]).strip()):
                        raise Refused("no source", f"{contract} names the document {about!r}: expected FILE:LINE in the product, with text on that line")
                if kind == "person" and len(about.strip('"\' ')) < 3:
                    raise Refused("no source", f"{contract} does not say which person")
                found.append([kind, about])
        return found

    @staticmethod
    def program(store, name):
        known = store.fact("survey")
        return name in {*known["sources"], *known["tests"], *known["programs"]} or name.startswith((f"{RULES}/", ".proof-harness/")) or Path(name).suffix in FAMILIES

    def manifest(self):
        """The flows of the accepted rules as the manifests in the product hold them now, each complete by itself."""
        found = {}
        for name in ACCEPTED, SAMPLED:
            file = self.root / RULES / name
            if file.exists():
                try:
                    flows = planned_flows(file.read_bytes())
                    found.update({flow["id"]: [name, flow] for flow in flows})
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    pass  # Then no rule in it is the accepted one.
        return found

    def flows(self, store, name):
        now = self.manifest()
        return [now.get(flow) for flow in store.fact("flows", {}).get(name, [])]

    def listed(self, store, name, known):
        """The rule as the product's manifest has it: that is what will run in place of the tests, so that is what is judged."""
        flows = self.flows(store, name)
        if not flows or None in flows:
            raise Refused("not listed", f"{RULES}/{ACCEPTED} no longer holds the rule that was accepted")
        if flows == known.get("flows"):
            raw = known["raw"]
        else:
            raw = json.dumps({"version": 1, "global": [], "flows": [flow for _, flow in flows]})
        return self.root / RULES / flows[0][0], raw.encode()

    def accept(self, store, product, rule, piece, agent, sources, seen):
        """Keep the rule with the others: in one manifest those that are proved, and in another those that can only be sampled."""
        folder, name = rule.folder, piece["id"]
        flow_id = re.sub(r"[^\w.-]+", "-", name).strip("-")
        flows = planned_flows(rule.raw)
        with store.change():
            if piece["state"] == "held":
                store.held(name, agent)
            product.unchanged()
            if piece["state"] == "held":
                ours = store.fact("flows", {})
                for n, flow in enumerate(flows):
                    flow["id"] = flow_id if len(flows) == 1 else f"{flow_id}.{n + 1}"
                    require(flow["id"] in ours.get(name, []) or flow["id"] not in self.manifest(), f"{RULES} already holds a flow {flow['id']} that adopt did not write")
                sampled = {flow.get("group", flow["id"]) for flow in flows if unbounded((folder / flow["contract"]).read_text(encoding="utf-8"))}
                for file in folder / ACCEPTED, folder / SAMPLED:
                    mine = [f for f in flows if (f.get("group", f["id"]) in sampled) == (file.name == SAMPLED)]
                    if not mine and not file.exists():
                        continue
                    doc = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {"version": 1, "global": [], "flows": []}
                    require(not doc.get("shared"), f"{RULES}/{file.name} has shared fields, which would change the rule: write them out in its flows")
                    doc["flows"] = [f for f in doc["flows"] if f["id"] not in ours.get(name, [])] + mine
                    if doc["flows"]:
                        waiting = file.with_suffix(".json.new")
                        waiting.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
                        os.replace(waiting, file)
                    else:
                        file.unlink()
                store.know("flows", {**ours, name: [f["id"] for f in flows]})
            elif self.listed(store, name, store.rules()[name])[1] != rule.raw:
                raise Refused("rule changed", f"{RULES}/{ACCEPTED} changed while the rule was checked: check it again")
            data = dict(raw=rule.raw.decode(), flows=self.flows(store, name), coverage=seen["coverage"], digest=rule.digest, files=rule.files, version=product.version, sources=sources,
                        noticed=seen["noticed"], elsewhere=seen["by_other_rules"], by_tests=seen["by_tests"], neither=seen["neither"], agent=agent)
            store.db.execute("insert or replace into rule values (?, ?)", (name, json.dumps(data)))
            store.move(name, "done")

    def ask(self, name, agent, text):
        require(text.strip(), "say what the question is")
        store = self.open()
        with store.change():
            store.held(name, self.named(agent))
            store.move(name, "asked", text)
        return dict(status="pass", piece=name, state="asked", then=f"a person answers with: ph adopt answer {json.dumps(name)} TEXT")

    def answer(self, name, text):
        require(text.strip(), "say what the answer is")
        store = self.open()
        with store.change():
            piece = store.piece(name)
            require(piece["state"] == "asked", f"{name} is {piece['state']}: it asks nothing")
            data = {k: v for k, v in piece.items() if k not in ("id", "state", "holder", "until", "note")}
            data["answers"] = [*data.get("answers", []), [piece["note"], text]]
            store.db.execute("update piece set data = ?, state = 'open', note = ? where id = ?", (json.dumps(data), f"Asked: {piece['note']} Answer: {text}", name))
        return dict(status="pass", piece=name, state="open")

    def leave(self, name, agent, text):
        """The piece cannot move, and its tests stay."""
        require(text.strip(), "say why the piece cannot move")
        store = self.open()
        with store.change():
            store.held(name, self.named(agent))
            store.move(name, "left", text)
        return dict(status="pass", piece=name, state="left")

    # What is known

    @staticmethod
    def named(agent):
        require(agent and re.fullmatch(r"[\w.@-]{1,60}", agent), "name yourself with --agent NAME, with a name that no other agent uses")
        return agent

    def product(self, store):
        try:
            return Product(self.root, store)
        except Refused as exc:
            raise ValueError(str(exc)) from exc

    @staticmethod
    def counts(store):
        states = [p["state"] for p in store.pieces().values()]
        return {state: states.count(state) for state in ("open", "held", "asked", "done", "left")}

    def stale(self, store):
        """Accepted rules whose verdicts no longer say anything, because the product or the rule changed."""
        version, found, now = store.fact("version"), {}, self.manifest()
        folder, flows = self.root / RULES, store.fact("flows", {})
        for name, rule in store.rules().items():
            changed = [n for n, digest in rule["files"].items()
                       if not (folder / n).is_file() or planned.hashlib.sha256((folder / n).read_bytes()).hexdigest() != digest]
            if changed:
                found[name] = f"{changed[0]} changed after it was accepted"
            elif [now.get(flow) for flow in flows.get(name, [])] != rule.get("flows"):
                found[name] = f"what {RULES}/{ACCEPTED} or {SAMPLED} says of it is not what was accepted"
            elif rule["version"] != version:
                found[name] = "the product changed after it was accepted"
        return found

    def status(self):
        store = self.open()
        known = store.fact("survey")
        try:
            Product(self.root, store)
            changed = False
        except Refused:
            changed = True
        pieces, rules, stale = store.pieces(), store.rules(), self.stale(store)
        settled = store.fact("settled")
        current = settled and not changed and settled["version"] == store.fact("version") and settled["rules"] == {n: r["digest"] for n, r in rules.items()} and not stale
        answer = dict(status="pass", pieces=self.counts(store), tests=len(store.tests()), run=store.fact("run"), unknown=known["unknown"])
        if changed:
            answer["changed"] = "the product or its tests changed: run `ph adopt` again"
        answer["held"] = {p["id"]: p["holder"] for p in pieces.values() if p["state"] == "held"}
        answer["questions"] = {p["id"]: p["note"] for p in pieces.values() if p["state"] == "asked"}
        answer["cannot move"] = {p["id"]: p["note"] for p in pieces.values() if p["state"] == "left"}
        answer["check again"] = stale  # With `adopt check`.
        good = [r for n, r in rules.items() if n not in stale and pieces[n]["state"] == "done"]
        answer["bugs"] = dict(noticed_by_rules=sum(r["noticed"] for r in good), noticed_by_tests=sum(r["by_tests"] for r in good),
                              left_to_other_rules=sum(r.get("elsewhere", 0) for r in good), noticed_by_neither=sum(len(r["neither"]) for r in good))
        answer["only sampled"] = [n for n, r in rules.items() if r.get("coverage") == "sampled"]
        answer["only observed"] = [n for n, r in rules.items() if all(kind == "observed" for kind, _ in r["sources"])]
        answer["tests changed since the first plan"] = self.moved(store)
        answer["for a person to confirm"] = {n: store.fact(f"disagreed:{n}")[-1] for n in rules if store.fact(f"disagreed:{n}")}
        answer["tests that can go"] = settled["can go"] if current else []
        answer["instead"] = self.instead() if current and settled["can go"] else []
        answer["tests that stay"] = settled["stay"] if current else "not known now: run `ph adopt tests`"
        return {k: v for k, v in answer.items() if v not in ({}, [])}

    def instead(self):
        """The commands that take the place of the tests that can go."""
        return [f"ph {verb} {RULES}/{name}" for verb, name in (("prove", ACCEPTED), ("check", SAMPLED)) if (self.root / RULES / name).exists()]

    def moved(self, store):
        """Tests that went or changed since they were first seen, apart from those that a rule had replaced by then."""
        first, now = store.fact("first", dict(files={}, tests=[])), store.fact("test files", {})
        gone = {*first["tests"]} - {*store.tests()} - {*store.fact("could go", [])}
        return {**{n: "changed" if n in now else "removed" for n, digest in sorted(first["files"].items()) if now.get(n) != digest},
                **{n: "no longer runs" for n in sorted(gone)}}

    def tests(self):
        """Judge every test whose pieces are done, over all that it runs, not only what it calls."""
        from .settle import settle
        store = self.open()
        product = self.product(store)
        stale = self.stale(store)
        result = settle(store, product, self.engine, self.jobs, stale)
        product.unchanged()
        with store.change():
            store.know("could go", sorted({*store.fact("could go", []), *result["can go"]}))
            store.know("settled", dict(result, version=product.version, rules={n: r["digest"] for n, r in store.rules().items()}))
        return dict(status="pass", coverage="sampled", limits=LIMITS, **{"can go": len(result["can go"]), "stay": len(result["stay"])}, tests_that_can_go=result["can go"][:200],
                    tests_that_stay=dict(list(result["stay"].items())[:60]),
                    **({"instead": self.instead()} if result["can go"] else {}), new_pieces=result["new pieces"], seconds=result["seconds"])

