"""List what a person could not read, reach or be told about on a page. The limits are those of WCAG 2.2, level AA."""
from .case import HERE
from .picture import Picture, differences

AUDIT = HERE.joinpath("audit.js").read_text().split("\n", 1)[1]
KINDS = ("clipped", "overlapping", "sideways", "contrast", "unnamed", "targets", "keyboard", "focus", "duplicates", "language", "title")
OUTSIDE = 80  # Presses of Tab without a control. Firefox also visits the buttons of its own window.
STILL = 3  # Presses that must all fail to leave. Firefox comes back to the last control once before it goes on.


def audit(tab, without):
    """Every problem by kind, at the page's present size."""
    try:
        found = tab.run(AUDIT, *without)
        found["contrast"] = list(dict.fromkeys(filter(None, (faint(tab, item) for item in found["contrast"]))))
        found["keyboard"], found["focus"] = walk(tab)
        return found
    finally:
        tab.run("() => rf.moving?.()")


def light(colour):
    parts = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (part / 255 for part in colour)]
    return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]


def ratio(one, two):
    low, high = sorted((light(one), light(two)))
    return (high + 0.05) / (low + 0.05)


def over(top, ground):
    """One colour on another, both with their opacity."""
    alpha = top[3] + ground[3] * (1 - top[3])
    if not alpha:
        return 0, 0, 0, 0
    return *((t * top[3] + g * ground[3] * (1 - top[3])) / alpha for t, g in zip(top[:3], ground)), alpha


def faint(tab, item):
    """What to say about a text whose contrast is too low."""
    if "area" in item:
        # A picture or gradient lies behind it, so look at every pixel there without the letters.
        tab.run("number => rf.audit.ink(number)", item["number"])
        try:
            rows = Picture(tab.picture(item["area"])).rows()
        finally:
            tab.run("() => rf.audit.dry()")
        grounds = {(*row[at:at + 3], 1) for row in rows for at in range(0, len(row), 3)}
        pairs = [(over(item["paint"], ground), ground) for ground in grounds]
    else:
        letters, ground = item["paint"], (0, 0, 0, 0)
        for layer, opacity in item["layers"]:
            letters, ground = ((*c[:3], c[3] * opacity) for c in (over(letters, layer), over(ground, layer)))
        pairs = [(letters, ground)]
    value, letters, ground = min((ratio(one[:3], two[:3]), one, two) for one, two in pairs)
    need = 3 if item["large"] else 4.5
    # Cut, not rounded, so that 4.499 never reads as 4.5.
    return f"{item['what']} has {int(value * 100) / 100:.2f} instead of {need}, {named(letters)} on {named(ground)}" if value < need else None


def named(colour):
    return "#" + "".join(f"{round(part):02x}" for part in colour[:3])


def walk(tab):
    """Press Tab until it comes round again, as a person without a mouse does."""
    stuck, unseen, outside, still, before = [], [], 0, 0, None
    tab.front()
    wanted = tab.run("() => rf.audit.start()")
    while wanted and outside < OUTSIDE:
        tab.key("Tab")
        at = tab.run("() => rf.audit.at()")
        if at is None or at["again"] and at["frame"] and at["what"] == before:
            outside, still = outside + 1, STILL  # Outside the page, or still inside that frame.
            continue
        if at["again"]:
            if at["what"] == before and still < STILL:
                still += 1
                if still < STILL:
                    continue
                stuck.append(f"{before} keeps the keyboard")
            break
        before, still = at["what"], 0
        if not (at["clear"] or at["frame"] or any(changes(tab, area) for area in at["areas"])):
            unseen.append(before)
    tab.run("() => rf.audit.end()")
    return [*stuck, *tab.run("() => rf.audit.missed()")], unseen


def changes(tab, area):
    """Whether the focus can be seen: the same place with and without it."""
    focused = tab.picture(area)
    tab.run("() => rf.audit.blur()")
    plain = tab.picture(area)
    tab.run("() => rf.audit.focus()")
    return differences(Picture(focused), Picture(plain)) != []
