"""Test runners that name their tests, for tests that no watch can see from inside."""
import json
import os
from pathlib import Path
import re


def runner(command):
    """What reads this command, or None if only a watch can."""
    names = [Path(arg).name for arg in command[:4]]
    if names[0] == "cargo":
        return Cargo
    return next((SCRIPTS[n] for n in names if n in SCRIPTS), None)


class Cargo:
    @staticmethod
    def command(command, select, folder):
        """Every test binary has to run, and only the chosen tests in it."""
        at = command.index("--") if "--" in command else len(command)
        before, after = command[:at], command[at + 1:]
        if "--no-fail-fast" not in before:
            before = [*before, "--no-fail-fast"]
        if select:
            # Rustdoc splits a name at its spaces, so a documentation test is chosen by its line. What else has these words in its name runs too.
            lines = {re.search(r"\(line (\d+\))", name)[1] for name in select if name.startswith("doc::")}
            exact = {name.partition("::")[2] for name in select if not name.startswith("doc::")}
            after = [*after, *sorted(lines | exact)] if lines else [*after, "--exact", *sorted(exact)]
        return [*before, "--", *after] if after else before

    @staticmethod
    def tests(output, folder, root):
        """The tests that cargo printed. It names the binary before them, because two can hold the same name."""
        found, binary = [], ""
        for line in output.splitlines():
            if ran := re.match(r"\s*Running (?:unittests )?(\S+)", line):
                binary = ran[1]
            elif "Doc-tests" in line:
                binary = "doc"
            elif said := re.match(r"test (.+?)(?: - should panic)? \.\.\. (ok|FAILED|ignored)", line):
                found.append(dict(test=f"{binary}::{said[1]}", file=binary if binary.endswith(".rs") else None,
                                  ok={"ok": True, "FAILED": False, "ignored": None}[said[2]], why=""))
        return found


class Jest:
    """Jest and Vitest write the same report. A chosen test is a file and a pattern for its name."""
    report, files = ["--json"], ["--runTestsByPath"]
    space = " "

    @classmethod
    def command(cls, command, select, folder):
        more = [*cls.report, f"--outputFile={folder / 'report.json'}"]
        if select:
            titles = sorted({name.partition("::")[2] for name in select})
            if len(titles) <= 50:
                pattern = "|".join(re.sub(r"([^\w\s])", r"\\\1", t).replace(" ", cls.space) for t in titles)
                more.append(f"--testNamePattern=^({pattern})$")
            more += [*cls.files, *sorted({name.partition("::")[0] for name in select})]
        return [*command, *more]

    @staticmethod
    def tests(output, folder, root):
        try:
            report = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        found = []
        for file in report["testResults"]:
            name = Path(os.path.relpath(file["name"], os.path.realpath(root))).as_posix()
            found += [dict(test=f"{name}::{t['fullName']}", file=name, ok={"passed": True, "failed": False}.get(t["status"]),
                           seconds=round((t.get("duration") or 0) / 1000, 4), why=(t.get("failureMessages") or [""])[0])
                      for t in file["assertionResults"]]
        return found


class Vitest(Jest):
    report, files = ["--reporter=json"], []
    space = "(?: | > )"  # Newer versions match " > " between the titles, and report a space.

    @classmethod
    def command(cls, command, select, folder):
        once = command if {"run", "--run"} & set(command) else [*command, "--run"]
        return super().command(once, select, folder)


SCRIPTS = {"jest": Jest, "vitest": Vitest, "jest.js": Jest, "vitest.mjs": Vitest}
