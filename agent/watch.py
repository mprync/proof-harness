"""Which cases of a proof get their late period: every one while that is cheap, and otherwise a fixed choice of them.

The choice depends on the rule and on the work that the application's own timers make, never on time or on what the
application did before. That work can differ by a few timers between two runs. Only its power of two counts, so another
run watches the same cases unless the work is that close to one."""
from hashlib import blake2b
import math

if __package__:
    from .observe import require, seconds
else:
    from observe import require, seconds

DAY = 86400
# The late work that one proof may take, counted in timers. The rows that a reused application gets again have a part of it.
WORK, AGAIN = 1 << 19, 8
# A question to a database or another service takes as long as so many timers.
TRIP = 128
# The runs of one row that are watched when two callers meet in it. A watch takes longer than such a run.
MEETINGS = 0, 8, 64


def period(value):
    """The seconds that `late` names, and whether every case gets them, or None if it does not say."""
    every = None
    if isinstance(value, dict):
        require(value.keys() <= {"seconds", "every"} and type(value.get("every", False)) is bool,
                'expected "late" as seconds, or as {"seconds": 3600, "every": true}')
        value, every = value.get("seconds", 3600), value.get("every")
    return seconds(value, DAY), every


def pick(size, *what):
    """A number below `size` that looks random and is always the same."""
    return int.from_bytes(blake2b(repr(what).encode(), digest_size=8).digest(), "little") % size


def ends(count, widths):
    """The first row, the last one, and for each input one with its lowest and one with its highest value.

    The rows of a proof list every combination, and the last input changes fastest."""
    yield 0
    yield count - 1
    if math.prod(widths) != count:
        return
    for place in range(len(widths)):
        for high in False, True:
            row = 0
            for i, width in enumerate(widths):
                row = row * width + (high * (width - 1) if i == place else pick(width, place, high, i))
            yield row


class Choice:
    """The cases to watch among `count`. How many fit follows from the most work that one of them has made."""

    def __init__(self, count, widths, work, every):
        self.count, self.work, self.every = count, work, every
        self.most, self.ends = work, list(dict.fromkeys(ends(count, widths))) if count else []
        self.runs = self.watched = 0

    def takes(self, row, run=0):
        """Whether this case is watched. One that runs in many orders is watched in the first ones, and in ever fewer."""
        if run and not self.every:
            return self.takes(row) and (run < self.most // max(self.count, 1) or run & run - 1 == 0)
        if self.every or self.most >= self.count:
            return True
        ends = self.ends[:max(2, self.most // 2)]
        if row in ends:
            return True
        rest = self.most - len(ends)
        if rest <= 0:
            return False
        # One row at a fixed place in each of so many equal parts.
        part = row * rest // self.count
        start, end = (-(-at * self.count // rest) for at in (part, part + 1))
        return row == start + pick(end - start, part)

    def spent(self, steps, trips):
        """A watched case made so much work. Rounded up, because the same case can take a few timers more or fewer."""
        work = steps + trips * TRIP
        self.most = min(self.most, max(2, self.work >> max(work - 1, 0).bit_length()))


class Late:
    """The late period of the cases of one rule."""

    def __init__(self, count=1, widths=(), repeats=0, every=False, reuse=False):
        self.first, self.again = Choice(count, widths, WORK, every), Choice(repeats, (), WORK // AGAIN, every)
        self.reuse, self.now, self.row, self.run, self.long = reuse, self.first, 0, 0, False
        self.meets = False  # Whether two callers meet in each case. Then a row runs hundreds of times.

    def begin(self, row, again):
        """The next case is this row, which the application may have had before."""
        self.now, self.run = self.again if again else self.first, 0
        self.row = self.again.runs if again else row

    def takes(self):
        """Whether the case that just ran is watched. One row can run several times, in another order each time."""
        found = not self.long and self.now.takes(self.row, self.run) and (not self.meets or self.now.every or self.run in MEETINGS)
        self.now.runs += 1
        self.run += 1
        return found

    def spent(self, whole, steps, trips):
        self.now.watched += whole
        self.now.spent(steps, trips)
        self.long |= not whole

    def notes(self, timers):
        """What the result has to say, and whether a stored pass may say it again."""
        first, again = self.first, self.again
        if self.long:
            yield (f"late work is not proved: the application sets more timers than the {timers:,} that are run after one case, "
                   f"so only {first.watched:,} of {first.runs:,} cases were watched for the whole time. "
                   'A shorter "late" sets fewer', "sampled")
        elif self.meets and first.watched < first.runs:
            yield (f"late work was watched after {first.watched:,} of {first.runs:,} runs of two callers: at most three of each row. "
                   "What only another run causes is not seen, unless it still shows at the end of the next watched one. "
                   '"late": {"every": true} watches all', "chosen")
        elif first.watched < first.runs:
            yield (f"late work was watched after {first.watched:,} of {first.runs:,} cases: the first, the last, some with the lowest "
                   "and highest value of each input, and an even spread. What only another case causes is not seen" +
                   (", unless it still shows at the end of the next watched one" if self.reuse else "") +
                   '. Another run can choose others if the application sets a few timers more or fewer. "late": {"every": true} watches all',
                   "chosen")
        elif again.watched < again.runs:
            yield (f"late work was watched after every case, and after {again.watched:,} of the {again.runs:,} calls that repeat one",
                   True)
