"""Find the tests that can go: the rules notice every bug that such a test notices, in all that the test runs."""
from itertools import zip_longest
import json
import os
import re
import tempfile

from . import plan as planned
from . import suites
from .judge import ACCEPTED, MODULE, SAMPLED, Bench, Rule
from .survey import RULES


CHANCE = ("it draws random values that differ from run to run ({}), so no run shows all that it can reach. "
          "Give it a fixed seed and plan again, or decide yourself")
MOMENT = ("it uses a value that is another in each run, such as the time, a process number, a hash of a text or a new UUID ({}), so no run shows "
          "all that it can reach. Give it a fixed one and plan again, or decide yourself")
VARIES = ("it does not give {} the same values in each run or gets others back, so no run shows all that it can reach. "
          "Make them the same and plan again, or decide yourself")
USES = "it starts or reads {}, in which no bug could be planted"


def settle(store, product, engine, jobs, stale):
    pieces, rules = store.pieces(), {n: r for n, r in store.rules().items() if n not in stale}
    tests, stay, chosen = store.tests(), {}, []
    for name, test in tests.items():
        waiting = [k for k in test["pieces"] if k not in rules]
        if test["ok"] is None:
            stay[name] = "it was skipped, so nothing is known about it"
        elif not test["ok"]:
            stay[name] = "it fails on the product as it is"
        elif test.get("unsteady"):
            stay[name] = "it does not always say the same"
        elif test.get("random"):
            stay[name] = CHANCE.format(test["random"])
        elif test.get("moment"):
            stay[name] = MOMENT.format(test["moment"])
        elif test.get("used"):
            stay[name] = USES.format(test["used"][0])
        elif not test["pieces"]:
            stay[name] = "it runs no function of the product that was seen"
        elif waiting:
            stay[name] = f"no accepted rule yet for {waiting[0]}" + (f" and {len(waiting) - 1} more" if len(waiting) > 1 else "")
        else:
            chosen.append(name)
    seconds = {}
    if chosen:
        with Bench(product, jobs) as bench:
            chosen = lone(store, product, bench, tests, chosen, stay)
            opened = compare(store, product, engine, bench, tests, chosen, rules) if chosen else {}
            seconds = timed(bench, product, engine) if chosen and not stale else {}
    else:
        opened = {}
    known = store.verdicts(product.version)
    noticing = {side for (_, side), noticed in known.items() if noticed}
    can_go = []
    for name in chosen:
        if name in opened:
            bug = opened[name][0]
            stay[name] = f"no rule notices {len(opened[name])} of the bugs that it notices, such as line {bug.first} of {bug.file}"
        elif name not in noticing:
            stay[name] = "it notices no planted bug, so its use cannot be measured: decide yourself"
        else:
            can_go.append(name)
    return {"can go": can_go, "stay": stay, "new pieces": leftovers(store, product, pieces, opened), "seconds": seconds}


def settled(calls):
    """The calls of a test to the product, without what the system chose for it: the names of temporary files and the ports of this machine."""
    def same(text):
        for folder in {tempfile.gettempdir(), os.path.realpath(tempfile.gettempdir())}:
            text = re.sub(re.escape(folder) + r"/[^\s\"\\]*", "a temporary file", text)
        return re.sub(r"\b(localhost|127\.0\.0\.1|\[::1\]):\d+", r"\1", text)
    return [("{2} in {0}".format(*call["function"]), same(json.dumps(call, sort_keys=True))) for call in calls]


def lone(store, product, bench, tests, chosen, stay):
    """Everything that each test runs when it runs alone, which includes the loading of files. Two such runs have to be the same."""
    measured, calls = (store.fact("run").get(k) for k in ("measured", "recorded"))
    runner = {program for arg in product.command for program in product.unseen.get(os.path.basename(arg), ())}  # It loads for every test.

    def one(place, name):
        if tests[name].get("alone", {}).get("version") == product.version:
            return
        place.limit = None
        lines, reason, seen = {}, None, []
        for _ in range(2):
            run = place.tests("record" if calls else "cover", {name})
            found = run.tests.get(name)
            if not (found and found.ok):
                reason = "it passes only after other tests"
                break
            ran = {(file, line) for part in (run.outside["lines"], found.lines) for file, all_ in part.items() for line in all_}
            seen.append((ran, {*run.outside["used"]} - runner | {*found.used}, settled(found.calls),
                         [(found.drew, CHANCE), (found.read, MOMENT)], [(run.outside["drew"], CHANCE), (run.outside["read"], MOMENT)]))
        for file, all_ in [*tests[name]["lines"].items(), *tests[name].get("maybe", {}).items(), *(((f, [n]) for ran, *_ in seen for f, n in ran))]:
            lines.setdefault(file, set()).update(all_)
        if not reason:
            (ran, used, given, *own), (again, _, regiven, *others) = seen
            varies = given != regiven
            # What a file draws as it loads concerns the tests that pass it on, and those of which no call is known.
            for one, other in zip(own[0] + own[1] * (varies or not given), others[0] + others[1] * (varies or not given)):
                if one != other and not reason:
                    reason = one[1].format((one[0] or other[0])[0][1])
            if reason:
                pass
            elif varies:
                reason = VARIES.format(next((a or b)[0] for a, b in zip_longest(given, regiven) if a != b))
            elif used:
                reason = USES.format(min(used))
            elif ran != again:
                reason = "it does not run the same lines each time, such as {}:{}".format(*min(ran ^ again))
        if not measured:  # Then nothing says which files a test loads, so it may be all of them.
            for file, source in product.source.items():
                lines.setdefault(file, set()).update(n for n in range(1, len(source.lines) + 1) if n not in source.at)
        tests[name]["alone"] = dict(version=product.version, reason=reason, lines={f: sorted(ran) for f, ran in lines.items()})
        with store.change():
            store.test(name, tests[name])

    bench.each(one, chosen)
    stay.update({name: tests[name]["alone"]["reason"] for name in chosen if tests[name]["alone"]["reason"]})
    return [name for name in chosen if not tests[name]["alone"]["reason"]]


def compare(store, product, engine, bench, tests, chosen, rules):
    """For each chosen test the bugs that it notices and no rule does."""
    lines = planned.by_line({name: dict(ok=True, lines=tests[name]["alone"]["lines"]) for name in chosen})
    bugs = [(bug, able) for source in product.source.values() for bug in source.bugs() if (able := planned.covering(lines, bug))]
    files = sorted({bug.file for bug, _ in bugs})
    made = {name: Rule(engine, product, product.root / RULES / data["flows"][0][0], data["raw"].encode(), files) for name, data in rules.items()}
    known = store.verdicts(product.version)
    digests = {name: rule.digest for name, rule in made.items()}

    def one(place, item):
        bug, able = item
        related = dict.fromkeys(k for t in able for k in tests[t]["pieces"] if k in made)
        home = product.source[bug.file].at.get(bug.first)
        order = sorted(made, key=lambda n: (n != planned.key(bug.file, home or ""), n not in related, not n.startswith(bug.file + ":")))
        if any(known.get((bug.id, digests[n])) for n in order):
            return
        missing = [t for t in able if (bug.id, t) not in known]
        if missing and not any((bug.id, digests[n]) in known and known[bug.id, digests[n]] is None for n in order):
            place.ready(missing)
            bad, _ = place.failing(missing, bug.file, bug.text)
            store.judged(product.version, [(bug.id, t, t in bad) for t in missing])
            known.update({(bug.id, t): t in bad for t in missing})
        if not any(known.get((bug.id, t)) for t in able):
            return
        for name in order:
            if (bug.id, digests[name]) not in known:
                noticed = place.notices(made[name], bug.file, bug.text)
                store.judged(product.version, [(bug.id, digests[name], noticed)])
                known[bug.id, digests[name]] = noticed
                if noticed or noticed is None:
                    return

    bench.each(one, bugs)
    opened = {}
    for bug, able in bugs:
        verdicts = [known.get((bug.id, d)) for d in digests.values() if (bug.id, d) in known]
        if any(verdicts) or None in verdicts:
            continue  # A rule notices it, or it never runs.
        for test in able:
            if known.get((bug.id, test)):
                opened.setdefault(test, []).append(bug)
    return opened


def timed(bench, product, engine):
    """How long both suites take, one after the other in the same copy."""
    place = bench.places[0]
    place.with_tests()
    tests, rules = suites.plain(place.command, place.root, extra=place.extra)[1], 0
    for file in product.root / RULES / ACCEPTED, product.root / RULES / SAMPLED:
        if file.exists():
            rules += sum(place.rule(Rule(engine, product, file, file.read_bytes(), product.sources[:1])).times.values())
    return dict(tests=round(tests, 2), rules=round(rules, 2))


def leftovers(store, product, pieces, opened):
    """Bugs in code that no piece answers for become pieces of their own."""
    homes = {}
    for test, bugs in opened.items():
        for bug in bugs:
            label = product.source[bug.file].at.get(bug.first, MODULE)
            homes.setdefault((bug.file, label), {}).setdefault(bug.id, (bug, []))[1].append(test)
    made = []
    with store.change():
        for (file, label), bugs in sorted(homes.items()):
            name = planned.key(file, label)
            source, before = product.source[file], pieces.get(name, {})
            if before.get("state", "done") != "done":
                continue  # Somebody has it, or it cannot move.
            data = dict(file=file, function=label, kind="left over", tests=sorted({t for _, tests in bugs.values() for t in tests} | set(before.get("tests", ()))),
                        bugs=sorted({*bugs, *before.get("bugs", ())}),
                        shown=[source.shown(bug) for bug, _ in bugs.values()][:12])
            store.add(name, 10_000, data, "open", "no accepted rule notices these bugs, and the tests do")
            made.append(name)
    return made
