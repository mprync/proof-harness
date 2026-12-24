"""Run one part of a unittest class and report every test by name, skipped ones included.

    unit.py FOLDER MODULE CLASS PART PARTS KNOWN...

FOLDER joins the module search path of this process only, not of the applications it tests.

KNOWN are the classes of the module that the gate runs. A test outside them is an error, so no test is
left out unseen. A class imported from another test file runs as part of that file.
"""
from importlib import import_module
import json
import sys
import unittest


def flat(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flat(item)
        else:
            yield item


def elsewhere(module):
    return module.rpartition(".")[2].startswith(("test_", "check"))


def main(folder, module, name, part, parts, *known):
    sys.path[0] = folder
    tests = list(flat(unittest.defaultTestLoader.loadTestsFromModule(import_module(module))))
    lost = {type(t).__name__ for t in tests if type(t).__module__ == module or not elsewhere(type(t).__module__)} - set(known)
    if lost:
        raise SystemExit(f"no part of the gate runs {module}: {', '.join(sorted(lost))}")
    chosen = sorted((t for t in tests if type(t).__name__ == name), key=lambda t: t.id())[int(part)::int(parts)]
    if not chosen:
        raise SystemExit(f"{module}.{name} has no test for this part")
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stderr).run(unittest.TestSuite(chosen))
    skipped = {test.id(): reason for test, reason in result.skipped}
    failed = [test.id() for test, _ in result.failures + result.errors] + [t.id() for t in result.unexpectedSuccesses]
    print(json.dumps(dict(ran=[t.id() for t in chosen if t.id() not in skipped], skipped=skipped, failed=failed)))


if __name__ == "__main__":
    main(*sys.argv[1:])
