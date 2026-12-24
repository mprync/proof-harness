"""Let two callers use an application at the same time, in many runs, and note what each of them got and when.

In most runs one caller waits while the other goes on: at a request to the database or a service, at the answer, or
between two steps of an application in Python or Ruby (see inside.py). In the rest nobody waits, and the application gets
the ends of two requests at almost the same moment.
"""
from collections import Counter
from contextlib import contextmanager, suppress
from functools import partial
import json
from random import Random
from select import select
from threading import Condition, Lock, Thread, local
import time

if __package__:
    from . import client, inside
else:
    import client
    import inside

STOPS = 250     # Runs with one stop, for one row at most, and as many with a stop of both callers at what they ask.
WITHIN = 50     # Runs with a stop of both callers and at least one of them between two steps of the application.
MORE = 30, 10   # Runs without a stop, with an application that stays and with one that starts for each run.
STARTS = 50     # Runs that stop, in an application of their own, at what only happens after its start.
AFRESH = 4      # Other runs in an application of their own that stop, and as many that do not.
PATIENCE = 5, 1  # Seconds that one request may take, and after the first that did not end.
STILL = 0.05    # A caller that neither ends nor asks for anything for so long waits for the other.
SOON = 0.005    # So long is enough where it waited like that before, if the system or the database says that it waits.
IDLE = 1        # Servers keep an unused connection for two seconds or more.
NAMES = "AB"
here = local()  # `here.finish` sends the end of this thread's next request.


class Stuck(Exception):
    """The callers do not end. The application cannot be used again."""

    def __init__(self, order, deadlock):
        super().__init__({"order": order, "deadlock": deadlock})
        Clients.stuck = True


class Client(client.Client):
    """Lets `here.finish` choose the moment at which the application has the whole request."""

    parts = None

    def send(self, data):
        if self.parts is None:
            super().send(data)
        else:
            self.parts.append(data)

    def request(self, *args, **options):
        finish, here.finish = getattr(here, "finish", None), None
        if not finish:
            return super().request(*args, **options)
        self.parts = []
        try:
            super().request(*args, **options)
            whole = b"".join(self.parts)
        finally:
            self.parts = None
        self.send(whole[:-1])
        finish(partial(self.send, whole[-1:]))


class Clients:
    """Connections that are used again. Thousands of runs with new ones would take every free port of the machine."""

    stuck = False  # In this process.

    def __init__(self, port):
        self.port, self.lock, self.idle, self.new = port, Lock(), [], 0
        self.patience = PATIENCE[Clients.stuck]

    def close(self):
        while self.idle:
            self.idle.pop()[1].end()

    @contextmanager
    def one(self):
        with self.lock:
            client = None
            while self.idle and not client:
                since, client = self.idle.pop()
                # The application has closed it, as when Proof Harness let an hour pass, or may be about to.
                if select([client.sock], [], [], 0)[0] or time.monotonic() - since > IDLE:
                    client.end()
                    client = None
            self.new += (fresh := client is None)
        client = client or Client(self.port)
        kept = False
        try:
            yield client
            kept = client.sock is not None
        finally:
            with self.lock:
                self.new -= fresh
                # A server that takes one connection at a time gets to a new one only when this one is closed.
                if kept and not self.new:
                    self.idle.append((time.monotonic(), client))
                else:
                    client.end()


class Stops:
    """Every request and answer that passes Proof Harness on its way between the application and what it uses.

    While one caller goes on alone, they are its own and it can be stopped there. While both do, nobody can tell. With a
    folder, a caller also stops between two steps of an application that lets Proof Harness in. See inside.py."""

    active = True  # For a service, which asks whether to call.
    locked = None  # Asks the database how many requests wait for a lock there.
    # The steps at which a caller waited for STILL seconds, alone and with the way there, and those that ask something outside.
    waited, asked = set(), set()

    def __init__(self, folder=None):
        self.turn, self.within = Condition(), set()
        self.inside = inside.Inside(folder, self.hold) if folder else None
        self.begin({})

    def begin(self, plan):
        """`plan` holds the place where a caller stops, from 1, or from -1 down for a step inside the application."""
        with self.turn:
            self.plan, self.alone, self.held, self.ended = plan, None, {}, set()
            self.seen, self.steps = ([], []), [[], []]
            while self.within:
                self.inside.release(self.within.pop())
            self.moved()

    def close(self):
        self.begin({})
        if self.inside:
            self.inside.close()

    def moved(self):
        self.last = time.monotonic()
        self.turn.notify_all()

    def call(self, kind, serve):
        self.pass_by(f"the call to {kind[0]}")
        reply = serve()
        self.pass_by(f"the answer of {kind[0]}")
        return reply

    def pass_by(self, what):
        with self.turn:
            self.moved()
            caller, held = self.alone, self.held
            if caller is None:
                return
            if self.inside:
                self.asked.add(self.inside.step())
            self.seen[caller].append(what)
            if len(self.seen[caller]) == self.plan.get(caller):
                held[caller] = what
                self.turn.wait_for(lambda: self.held is not held or caller not in held)

    def hold(self, caller, turn, place):
        """The application stopped this caller at a step. False if nobody waits for that any more, or if another thread of
        the application came to the same step, because only one of them is let go."""
        with self.turn:
            if self.alone != caller or caller in self.held or not self.inside.now(turn):
                return False
            self.held[caller] = place
            self.within.add(caller)
            self.moved()
            return True

    def lead(self, caller, go, patient, stop=True):
        """Let one caller go on alone until it stops or ends, or seems to wait for the other. Say where it stopped."""
        steps = self.inside if self.inside and self.inside.loaded() else None
        if steps:
            steps.lead(caller, max(0, -self.plan.get(caller, 0)) if stop else 0)
        usual = self.locked() if steps and self.locked and not patient else 0  # Others of the application may always wait.
        with self.turn:
            self.alone = caller
            self.moved()
        go()
        with self.turn:
            made, due = 0, SOON
            while caller not in self.held and caller not in self.ended:
                self.turn.wait(SOON / 5 if steps and not patient else STILL)
                if patient:
                    continue
                if steps and made != steps.made():
                    made, self.last = steps.made(), time.monotonic()
                still = time.monotonic() - self.last
                at = steps.step() if steps and still >= SOON and steps.waits() else None
                way = at and (at, made, len(self.seen[caller]))
                if still >= STILL:
                    self.waited |= {at, way}
                    break
                if at and at in self.waited - self.asked:
                    break
                due = SOON if still < SOON else due
                if way and way in self.waited and self.locked and still >= due:
                    if self.locked() > usual:  # The other caller has that lock, and it stopped.
                        break
                    due *= 2
            self.alone = None
            if steps and stop:
                self.steps[caller] = steps.rest()
            return self.held.get(caller)

    def release(self, caller):
        with self.turn:
            self.held.pop(caller, None)
            if caller in self.within:
                self.within.remove(caller)
                self.inside.release(caller)
            self.moved()

    def end(self, caller):
        with self.turn:
            self.ended.add(caller)
            self.moved()


class Meeting:
    """Two requests whose ends are sent by one thread, the second `gap` seconds after the first."""

    def __init__(self, first, gap):
        self.first, self.gap = first, gap
        self.turn, self.ends, self.over = Condition(), {}, False

    def finish(self, caller, end):
        with self.turn:
            self.ends[caller] = end
            if len(self.ends) < 2 and not self.over:
                self.turn.wait_for(lambda: self.over, STILL)
                if not self.over:  # The application may need the whole request before it goes on with the other caller.
                    self.over = True
                    end()
                return
            if self.over:
                return end()
            self.over = True
            for who in (self.first, 1 - self.first):
                with suppress(OSError):  # Whoever waits for the answer gets the reason.
                    self.ends[who]()
                due = time.perf_counter() + self.gap * (who == self.first)
                while (left := due - time.perf_counter()) > 0:
                    if left > 0.001:
                        time.sleep(left - 0.001)
            self.turn.notify_all()

    def miss(self):
        """A caller had no request to send."""
        with self.turn:
            if not self.over:
                self.over = True
                for end in self.ends.values():
                    with suppress(OSError):
                        end()
                self.turn.notify_all()


class Callers:
    """The two sequences of one row. `works` holds the name and the call of each action. `after` gives what they left."""

    def __init__(self, stops, works, after):
        self.stops, self.works, self.after = stops, works, after
        self.events, self.replies, self.busy, self.problems, self.took = [], [[], []], [None, None], [], [0.0, 0.0]
        self.seen, self.steps = ([], []), [[], []]  # What each caller asked, and its steps, while it went on alone.

    def go(self, caller, meeting=None, place=None):
        started = time.monotonic()
        try:
            for i, (name, call) in enumerate(self.works[caller]):
                if i:
                    self.stops.pass_by(f"its call {i + 1}")
                self.busy[caller] = name
                begun = time.perf_counter_ns()
                if i == place:
                    here.finish = partial(meeting.finish, caller)
                reply = call()
                if i == place:
                    meeting.miss()
                self.events += (begun, 0, NAMES[caller]), (time.perf_counter_ns(), 1, NAMES[caller].lower())
                self.replies[caller].append(reply)
                self.busy[caller] = None
        except TimeoutError:
            pass  # What it was busy with says enough.
        except Exception as exc:
            self.problems.append(exc)
        if meeting:
            meeting.miss()
        self.took[caller] = (time.monotonic() - started) / max(1, len(self.works[caller]))
        self.stops.end(caller)

    def meet(self, first, plan, ends=None):
        """Run both and say how they met. With `ends`, a place in each sequence and a gap, nobody stops."""
        second = 1 - first
        self.stops.begin(plan)
        if ends is None:
            threads = [Thread(target=self.go, args=(caller,), daemon=True) for caller in (0, 1)]
            places = [(caller, self.stops.lead(caller, threads[caller].start, caller == first)) for caller in (first, second)]
            self.stops.release(first)
            if places[1][1]:
                self.stops.lead(first, bool, False, stop=False)
                self.stops.release(second)
            met = ", ".join(f"{NAMES[caller]} stops at {place}" for caller, place in places if place) \
                or f"{NAMES[first]} before {NAMES[second]}"
        else:
            *places, gap = ends
            places = [int(place * len(works)) for place, works in zip(places, self.works)]
            meeting = Meeting(first, gap)
            threads = [Thread(target=self.go, args=(caller, meeting, places[caller]), daemon=True) for caller in (0, 1)]
            for thread in threads:
                thread.start()
            met = f"call {places[second] + 1} of {NAMES[second]} comes {gap * 1e6:.0f} µs after call {places[first] + 1} of {NAMES[first]}"
        for thread in threads:
            thread.join()
        self.seen, self.steps = self.stops.seen, self.stops.steps
        return met

    def result(self, order):
        """What the engine compares."""
        if self.problems:
            raise ValueError(f"{order}: {self.problems[0]}") from self.problems[0]
        if any(self.busy):
            raise Stuck(order, ", ".join(f"{NAMES[i]} does not end {name}" for i, name in enumerate(self.busy) if name))
        try:
            after = self.after()
        except TimeoutError:
            raise Stuck(order, "the reads after both callers do not end") from None
        return {"history": "".join(letter for *_, letter in sorted(self.events)), "replies": self.replies, "after": after}


def spread(places, most, random):
    """All of them, or one from each of `most` equal parts, so none comes twice."""
    if len(places) <= most:
        return places
    ends = [len(places) * part // most for part in range(most + 1)]
    return [places[random.randrange(*part)] for part in zip(ends, ends[1:])]


def turned(result, seen):
    """The same run with the names of the callers exchanged."""
    history = result["history"].translate(str.maketrans("ABab", "BAba"))
    return dict(result, history=history, replies=result["replies"][::-1]), seen[::-1]


class Search:
    """The runs of all rows. `stays` says that one application serves every run."""

    def __init__(self, stays=False):
        self.stays = stays
        self.within = False  # Whether any application let Proof Harness in.
        self.known = {}  # What a row gave without a stop, and where it went. Then whether it ran itself, or only its mirror image.

    def row(self, run, inputs, new=False):
        """Every different result of one row, and how many of its places had their turn.

        `run` starts afresh and hands its callers to the function that it is given. What an application that stays starts
        once, it started long ago, so a `new` pair of actions also meets in applications that nobody has called."""
        *start, one, two = inputs
        row, mirror = (json.dumps([start, *works], default=str) for works in ((one, two), (two, one)))
        self.run, self.random = run, Random(row)  # The same runs in every proof.
        self.found, self.count, self.tried = {}, 0, {name: [0, 0] for name in ("stops", "pairs", "starts")}
        try:
            if not (one and two):  # One caller without a call meets nobody.
                self.once(0, {})
            else:
                alone = [self.once(first, {}) for first in (0, 1)]
                results = [(result, [(asked, set(steps)) for asked, steps in zip(callers.seen, callers.steps)]) for result, callers in alone]
                before, ran = self.known.get(row, (None, False))
                # The application cannot tell the callers apart, so a row also shows what its mirror image does.
                if results != before:
                    self.stop([(callers.seen[first], callers.steps[first]) for first, (_, callers) in enumerate(alone)][:1 + (one != two)],
                              all(callers.steps[caller] for _, callers in alone for caller in (0, 1)))
                if results != before or not ran:
                    self.near([min(took) for took in zip(*(callers.took for _, callers in alone))])
                if results != before and self.stays and new:
                    self.afresh((0, 1)[:1 + (one != two)])
                self.known[row] = results, True
                self.known.setdefault(mirror, ([turned(*result) for result in reversed(results)], False))
        except Stuck as exc:
            return [*self.found.values(), exc.args[0]], self.tried
        return list(self.found.values()), self.tried

    def once(self, first, plan, ends=None, afresh=False):
        self.count += 1

        def meet(callers):
            order = f"run {self.count}: {callers.meet(first, plan, ends)}{', in a new application' if afresh else ''}"
            return order, callers.result(order), callers

        order, result, callers = self.run(meet, afresh)
        self.within |= any(callers.steps)
        self.found.setdefault(repr(result), {"order": order, "times": 0, **result})["times"] += 1
        return result, callers

    def pick(self, name, places, most):
        chosen = spread(places, most, self.random)
        self.tried[name][0] += len(chosen)
        self.tried[name][1] += len(places)
        return chosen

    def stop(self, alone, both):
        """Stop one caller at each of its places, and then the other one too, wherever it came to meanwhile."""
        asks, steps, repeated, pairs, within = [], [], [], [], []

        def at(first, place):
            _, callers = self.once(first, {first: place})
            seen, made = callers.seen[1 - first], callers.steps[1 - first]
            (pairs if place > 0 else within).extend((first, place, 1 + other) for other in range(len(seen)))
            within.extend((first, place, -1 - other) for other in range(len(made)))
            return made

        left = STOPS
        for first, (seen, made) in enumerate(alone):
            asks += ((first, place) for place in range(1, len(seen) + 1))
            if both:
                ends = self.pick("stops", sorted({(first, -1), (first, -len(made))}), STOPS)
                left -= len(ends)
                if not any([at(*end) for end in ends]):
                    continue  # The application serves one caller at a time, so nothing comes between its steps.
                met = set(made[:1])
                for place, step in enumerate(made[1:-1], 2):
                    (repeated if step in met else steps).append((first, -place))
                    met.add(step)
        for places in asks, steps, repeated:
            chosen = self.pick("stops", places, left)
            left -= len(chosen)
            for place in chosen:
                at(*place)
        for first, place, other in self.pick("pairs", pairs, STOPS) + self.pick("pairs", within, WITHIN):
            self.once(first, {first: place, 1 - first: other})

    def near(self, took):
        """Two requests come together, or a moment apart that is no longer than one of them takes."""
        for _ in range(MORE[not self.stays]):
            first = self.random.randrange(2)
            gap = self.random.choice((0, self.random.uniform(0, took[first])))
            self.once(first, {}, (self.random.random(), self.random.random(), gap))

    def afresh(self, sides):
        """Meet in applications that nobody has called, first at the places that a later request does not come to."""
        # Again, because the first runs of all may have been the first requests of the application that stays.
        usual = [self.once(first, {})[1] for first in sides]
        for number in range(AFRESH):
            self.once(number % 2, {}, (self.random.random(), self.random.random(), 0), True)
        early, asks, steps = [], [], []
        for first, usual in zip(sides, usual):
            _, new = self.once(first, {}, None, True)
            for sign, rest, before, seen in (1, asks, usual.seen, new.seen), (-1, steps, usual.steps, new.steps):
                more = Counter(seen[first]) - Counter(before[first])
                for place, what in enumerate(seen[first], 1):
                    (early if what in more else rest).append((first, sign * place))
        for first, place in self.pick("starts", early, STARTS) + self.pick("starts", asks, AFRESH) + self.pick("starts", steps, AFRESH):
            self.once(first, {first: place}, None, True)
