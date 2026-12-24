"""Draw the README's pictures, each for a light and a dark page: python3 docs/assets/draw.py

The dots of the first picture are the 1,506 inputs of examples/price/fee.rf. The charts read benchmark/compare/results.json.
"""
from html import escape
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = json.loads((HERE.parents[1] / "benchmark/compare/results.json").read_text())
TIMES = RESULTS["times"]
SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans',Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,'SF Mono',Menlo,Consolas,'Liberation Mono',monospace"
THEMES = {
    "light": dict(card="#ffffff", code="#f6f8fa", line="#d9dde2", ink="#1b1f24", soft="#5b646e", idle="#e3e6ea",
                  main="#257de0", other="#aab2bb", good="#0a8a1c", bad="#dc3c3d", wash="#eaf2fc"),
    "dark": dict(card="#151a21", code="#0d1117", line="#30363d", ink="#eceff3", soft="#9aa4af", idle="#2b323b",
                 main="#338ced", other="#5c6672", good="#0aac23", bad="#f05a5b", wash="#14263b"),
}


class Picture:
    def __init__(self, theme, width, height, says):
        self.c, self.width, self.height, self.says, self.parts, self.style = THEMES[theme], width, height, says, [], ""

    def add(self, *parts):
        self.parts += parts

    def box(self, x, y, w, h, fill="card", line="line", r=10):
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{self.c[fill]}" stroke="{self.c[line]}"/>')

    def text(self, x, y, words, size=14, ink="ink", weight=400, anchor="start", font="s"):
        self.add(f'<text x="{x}" y="{y}" class="{font}" font-size="{size}" font-weight="{weight}" fill="{self.c.get(ink, ink)}" '
                 f'text-anchor="{anchor}" xml:space="preserve">{escape(words)}</text>')

    def code(self, x, y, lines, size=13, step=20):
        """Lines of (words, ink) pieces, so that one line can hold two colours."""
        for i, line in enumerate(lines):
            pieces = [(line, "ink")] if isinstance(line, str) else line
            spans = "".join(f'<tspan fill="{self.c[ink]}">{escape(words)}</tspan>' for words, ink in pieces)
            self.add(f'<text x="{x}" y="{y + i * step}" class="m" font-size="{size}" xml:space="preserve">{spans}</text>')

    def arrow(self, x1, y1, x2, y2, ink="soft"):
        self.add(f'<path d="M{x1} {y1}L{x2} {y2}" stroke="{self.c[ink]}" stroke-width="1.5" fill="none" marker-end="url(#{ink})"/>')

    def svg(self):
        heads = "".join(f'<marker id="{ink}" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto">'
                        f'<path d="M0 0L8 4L0 8Z" fill="{self.c[ink]}"/></marker>' for ink in ("soft", "main", "good", "bad"))
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.width} {self.height}" width="{self.width}" '
                f'height="{self.height}" role="img" aria-label="{escape(self.says)}"><title>{escape(self.says)}</title>'
                f"<defs>{heads}</defs><style>.s{{font-family:{SANS}}}.m{{font-family:{MONO}}}{self.style}</style>"
                + "\n".join(self.parts) + "</svg>\n")


def spoken(ms):
    """A time as people say it, with two or three digits."""
    if ms >= 10_000:
        return f"{ms / 1000:.1f} s"
    if ms >= 1000:
        return f"{ms / 1000:.2f} s"
    return f"{ms:.0f} ms" if ms >= 10 else f"{ms:.1f} ms"


def hero(theme):
    """What five examples look at, and what one rule looks at. The planted bug refuses free shipping at exactly 2.00."""
    p = Picture(theme, 960, 452, "Five example tests touch 5 of 1,506 inputs and all pass, so the bug at 2.00 is missed. "
                                 "One rule checks all 1,506 inputs and names the first that fails.")
    columns, pitch, amounts = 58, 7, 251
    cells = [(tier, cents, gift) for tier in range(3) for cents in range(amounts) for gift in range(2)]
    wrong = {i for i, (tier, cents, _) in enumerate(cells) if tier == 0 and cents == 200}
    examples = {cells.index(cell) for cell in ((0, 100, 0), (0, 250, 0), (1, 250, 1), (1, 75, 0), (2, 100, 0))}
    at = lambda i: (i % columns * pitch, i // columns * pitch)
    p.style = ("@media (prefers-reduced-motion:no-preference){.w{animation:w .5s both;animation-delay:calc(var(--d)*18ms)}"
               "@keyframes w{from{opacity:0}to{opacity:1}}.n{animation:w .4s 1.7s both}}")
    for left, title, note in ((0, "Five example tests", "5 inputs that somebody thought of"),
                              (490, "One rule", "all 1,506 inputs it declares")):
        p.box(left + .5, .5, 469, 451)
        p.text(left + 32, 42, title, 20, weight=650)
        p.text(left + 32, 65, note, 14, "soft")
        x, y = left + 32, 86
        idle, lit = [], {}
        for i in range(len(cells)):
            dx, dy = at(i)
            mark = f"M{x + dx} {y + dy}h5v5h-5z"
            if left == 0:
                if i in examples:
                    lit.setdefault(0, []).append(f"M{x + dx - 1} {y + dy - 1}h7v7h-7z")
                elif i not in wrong:
                    idle.append(mark)
            elif i not in wrong:
                lit.setdefault(dx // pitch + dy // pitch, []).append(mark)
        if idle:
            p.add(f'<path d="{"".join(idle)}" fill="{p.c["idle"]}"/>')
        for delay, marks in lit.items():
            motion = f' class="w" style="--d:{delay}"' if left else ""
            p.add(f'<path d="{"".join(marks)}" fill="{p.c["main"]}"{motion}/>')
        dx, dy = at(min(wrong))
        bx, by = x + dx, y + dy
        below = y + 26 * pitch + 22
        if left:
            p.add(f'<g class="n"><rect x="{bx - 2}" y="{by - 2}" width="16" height="9" fill="{p.c["bad"]}"/>'
                  f'<path d="M{bx + 6} {by + 9}V{below}" stroke="{p.c["bad"]}" stroke-width="1.5"/></g>')
        else:
            p.add(f'<rect x="{bx - 2}" y="{by - 2}" width="16" height="9" fill="{p.c["card"]}" stroke="{p.c["bad"]}" stroke-width="1.5"/>'
                  f'<path d="M{bx + 6} {by + 9}V{below}" stroke="{p.c["bad"]}" stroke-width="1.5"/>')
        p.box(left + 32.5, below + .5, 404, 118, "code", "line", 8)
        if left:
            p.code(left + 48, below + 28, [[("fail", "bad"), ("  2 of 1,506", "soft")],
                                           [("input     ", "soft"), ("standard, 2.00, no gift", "ink")],
                                           [("expected  ", "soft"), ("Free 0.00", "ink")],
                                           [("actual    ", "soft"), ("Paid 0.25", "ink")]], step=24)
        else:
            p.code(left + 48, below + 28, [[("5 passed", "good")],
                                           [("the bug  ", "soft"), ("amount > 2", "ink")],
                                           [("meant    ", "soft"), ("amount >= 2", "ink")],
                                           [("at 2.00  ", "soft"), ("nobody looked", "ink")]], step=24)
        p.text(left + 32, 436, "The bug ships." if not left else
               f"The bug is named. All of it in {spoken(TIMES['fee']['ph']['median_ms'])}.", 14, weight=600)
    return p


def how(theme):
    """From a rule and an unchanged application to one of three answers."""
    p = Picture(theme, 960, 372, "A rule gives every input and its expected result. Proof Harness calls the real application with each input, "
                                 "compares, and answers pass with a proof, fail with the first wrong input, or error when something could not be checked.")
    p.box(.5, .5, 300, 176)
    p.text(20, 30, "1  Your rule", 15, weight=650)
    p.code(20, 60, [[("flow", "main"), (" fee", "ink")], [("in", "main"), ("  amount 0.00..2.50", "ink")],
                    [("let", "main"), (" free = amount >= 2.00", "ink")],
                    [("out", "main"), (" label = if(free,", "ink")], '            "Free", "Paid")'], 13, 23)
    p.box(.5, 194.5, 300, 176)
    p.text(20, 224, "2  Your application", 15, weight=650)
    p.text(20, 248, "As it is. No package, no test code.", 13, "soft")
    for i, name in enumerate(("function", "class", "command", "HTTP service", "database", "web page")):
        x, y = 20 + i % 3 * 90, 266 + i // 3 * 40
        p.box(x + .5, y + .5, 84, 30, "code", "line", 6)
        p.text(x + 42, y + 20, name, 12, anchor="middle")
    p.box(362.5, 58.5, 236, 254, "wash", "main", 12)
    p.text(480, 94, "Proof Harness", 17, weight=650, anchor="middle")
    for i, words in enumerate(("lists every input", "works out each result", "calls the real application", "compares every value",
                               "looks for late work")):
        p.add(f'<circle cx="390" cy="{127 + i * 34}" r="4" fill="{p.c["main"]}"/>')
        p.text(404, 132 + i * 34, words, 14)
    p.arrow(301, 100, 358, 130)
    p.arrow(301, 272, 358, 242)
    for i, (word, ink, first, second) in enumerate((("pass", "good", "Every input ran and matched.", "A receipt says exactly what."),
                                                    ("fail", "bad", "The first wrong input, with the", "expected and the actual result."),
                                                    ("error", "soft", "Something could not be checked.", "It is never called a pass."))):
        y = 10 + i * 122
        p.box(660.5, y + .5, 299, 106)
        p.add(f'<circle cx="683" cy="{y + 27}" r="6" fill="{p.c[ink]}"/>')
        p.text(698, y + 32, word, 16, weight=650, font="m")
        p.text(677, y + 60, first, 13.5, "soft")
        p.text(677, y + 81, second, 13.5, "soft")
        p.arrow(599, 130 + i * 55, 656, y + 53, ink)
    return p


def bars(theme, title, note, groups, says):
    """Horizontal bars on one linear axis per group. The longest bar of a group fills it."""
    height = 74 + sum(38 + 34 * len(rows) + 18 for _, rows in groups)
    p = Picture(theme, 960, height, says)
    p.box(.5, .5, 959, height - 1)
    p.text(28, 38, title, 18, weight=650)
    p.text(28, 60, note, 13, "soft")
    y = 92
    for name, rows in groups:
        p.text(28, y + 6, name, 14, weight=600)
        y += 22
        longest = max(ms for _, ms, _ in rows)
        p.add(f'<path d="M240.5 {y}v{34 * len(rows)}" stroke="{p.c["line"]}"/>')
        for label, ms, ours in rows:
            w = max(3, ms / longest * 590)
            r = min(4, w / 2)
            p.text(228, y + 22, label, 13.5, "ink" if ours else "soft", 600 if ours else 400, "end")
            p.add(f'<path d="M241 {y + 7}h{w - r:.1f}q{r} 0 {r} {r}v{20 - 2 * r}q0 {r} -{r} {r}h-{w - r:.1f}z" fill="{p.c["main" if ours else "other"]}"/>')
            p.text(241 + w + 10, y + 22, spoken(ms), 13.5, weight=600 if ours else 400)
            y += 34
        y += 34
    return p


def speed(theme):
    ms = lambda check, runner: TIMES[check][runner]["median_ms"]
    fresh = [("31,209 inputs of a Python class, 12 checks each",
              [("Proof Harness", ms("stock", "ph"), True), ("pytest, a test per input", ms("stock", "pytest"), False)]),
             ("The same 31,209 inputs of a JavaScript class",
              [("Proof Harness", ms("stock-node", "ph"), True), ("node --test, a test per input", ms("stock-node", "node --test"), False)]),
             ("1,506 inputs of a Python function",
              [("Proof Harness", ms("fee", "ph"), True), ("pytest, a test per input", ms("fee", "pytest"), False)])]
    host = RESULTS["host"]
    return bars(theme, "The same inputs and the same checks, from a cold start",
                f"Median of {RESULTS['rounds']} runs, whole process. {host['processor']}, Python {host['python']}, Node {host['node'][1:]}. "
                "Each group has its own scale.", fresh, "Whole runs from a cold start. " + ". ".join(
                    f"{name}: " + ", ".join(f"{label} {spoken(took)}" for label, took, _ in rows) for name, rows in fresh))


def again(theme):
    ms = lambda check, runner: TIMES[check][runner]["median_ms"]
    rows = [("pytest and node --test, always", ms("suite", "pytest and node --test"), False),
            ("Proof Harness, first run", ms("suite", "ph"), True),
            ("Proof Harness, after one edit", ms("one file changed", "ph"), True),
            ("Proof Harness, no change", ms("unchanged", "ph"), True)]
    inputs = f"{sum(RESULTS['inputs'].values()):,}"
    return bars(theme, "The whole suite again after an edit",
                "A kept pass has a digest of everything it depended on, so only what the edit could change runs again.",
                [(f"{inputs} inputs: a Python function, a class in Python and in JavaScript, an HTTP service with SQLite", rows)],
                f"The whole suite of {inputs} inputs. " + ", ".join(f"{label} {spoken(took)}" for label, took, _ in rows))


def main():
    for draw in (hero, how, speed, again):
        for theme in THEMES:
            (HERE / f"{draw.__name__}.{theme}.svg").write_text(draw(theme).svg())


if __name__ == "__main__":
    main()
