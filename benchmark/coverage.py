"""Every capability that docs/coverage.md calls ready names the cases that show it."""
import re

PAGE = "docs/coverage.md"


def rows(text):
    """The rows of every table with a State column: what it claims, its state and the cases it names."""
    header = None
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split(" | ")] if line.startswith("| ") else None
        if cells is None:
            header = None
        elif header is None:
            header = cells
        elif "State" in header and not set(line) <= set("|-: "):
            row = dict(zip(header, cells))
            named = [f"plugin {name}" if home == "plugins" else name for home, name in
                     re.findall(r"\]\(\.\./(benchmark/cases|plugins)/([\w-]+)/?\)", row.get("Cases", ""))]
            yield cells[0], row["State"], named


def check(snapshot, results):
    wrong, named = [], set()
    known = {re.sub(r" \d+/\d+$", "", name) for name in results}  # A case may run in parts.
    for claim, state, cases in rows(snapshot.read(PAGE)):
        if not state.startswith("Ready"):
            continue
        named.update(cases)
        if not cases:
            wrong.append(f"“{claim}” names no case")
        wrong += [f"“{claim}” names {case}, which does not exist" for case in cases if case not in known]
    if not named:
        wrong.append("no row names a case")
    result = dict(status="fail", reason="; ".join(wrong)) if wrong else dict(status="pass", counts=f"{len(named)} cases")
    return {"coverage": dict(result, seconds=0)}
