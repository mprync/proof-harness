"""The browser steps of a scenario. Each acts or observes, and whatever the page did unexpectedly is an error."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial
import re
import shutil
import time
from urllib.parse import urlsplit

from .audit import KINDS, audit
from .case import SIZE, Busy, Gone, Moved, local, require, short
from .gallery import Gallery
from .picture import TALLEST

if __package__ == "browser":
    from observe import Absent, look, named, resolve, route, same, seconds, settle, target, text
    from steps import Kind
else:
    from ..observe import Absent, look, named, resolve, route, same, seconds, settle, target, text
    from ..steps import Kind

FINDERS = {"role", "label", "text", "test", "css"}
PLACE = {*FINDERS, "name", "in", "frame"}
OBSERVED = {"take", "id"}
CAUSED = {"answers", "throws", "dialog", "opens", "download", *OBSERVED}
ACTS = {"open": {"path", "site", "host"}, "click": {*PLACE, "times"}, "hover": PLACE, "fill": {*PLACE, "value"},
        "press": {*PLACE, "key"}, "select": {*PLACE, "value"}, "upload": {*PLACE, "files"},
        "back": set(), "forward": set(), "reload": set()}
LOOKS = {"see": {*PLACE, *OBSERVED, "until", "error", "passing"}, "look": {*PLACE, "take", "as", "without", "allow", "passing"},
         "audit": {"take", "widths", "without"}}
WITHIN = 5
SOON = 500  # A timer due within this many milliseconds still belongs to the action before it.
HELD = {"Alt", "Control", "Meta", "Shift"}
READY = 'soon => globalThis[Symbol.for("proof-harness")].ready(soon)'
ADVANCE = '(...of) => globalThis[Symbol.for("proof-harness")].advance(...of)'
DUE = '() => globalThis[Symbol.for("proof-harness")].due()'
READ, SOCKETS = ('() => globalThis[Symbol.for("proof-harness")].%s()' % name for name in ("read", "sockets"))
STILL, PARK, HALT, RESUME = ('() => globalThis[Symbol.for("proof-harness")]?.%s()' % name for name in ("still", "park", "halt", "resume"))
LEAP = 'wait => globalThis[Symbol.for("proof-harness")].leap(wait)'
SET = 'time => globalThis[Symbol.for("proof-harness")].set(time)'
# Moving a page's clock fires this many timers at most, or 300 for a case that comes back. A request costs as much as some
# timers do, and another page as many. The browser is asked for a part at a time.
TIMERS, FEW, PART, REQUEST, PAGE = 100_000, 300, 1000, 20, 1000
TURNS = 2000  # How often pages, frames and workers that work side by side are moved in turn.
PARTS = 100  # Pictures of one look.
SEEN = {"visible", "text", "texts"}  # What a person sees, which takes pictures to find out.
SAID = 3  # Different errors that a page logged. The rest are left out of the result.
SAFE = {"GET", "HEAD", "OPTIONS"}  # What asks for something and changes nothing.


class Missing(ValueError):
    """No single usable element matches yet."""


def engine(name):
    from .chrome import Chrome
    from .firefox import Firefox

    return Firefox(name) if name == "firefox" else Chrome(name)


def finder(spec, fill):
    """The kind and value that find an element, after inputs and earlier replies are filled in."""
    require(isinstance(spec, dict) and len(kinds := spec.keys() & FINDERS) == 1,
            f"find an element by one of {', '.join(sorted(FINDERS))}")
    kind, = kinds
    require("name" not in spec or kind == "role", "name belongs to role")
    return kind, fill(spec[kind]), fill(spec["name"]) if "name" in spec else None


class Values:
    """What one reading of a page or element showed."""
    headers = None

    def __init__(self, read):
        self.read = read

    def observe(self, key):
        reading = self.read(key)
        if "value" in reading:
            return reading["value"]
        raise (Absent if reading.get("absent") else ValueError)(reading.get("why") or reading["never"])

    def problem(self):
        return ""


class Saved:
    """Readings that a later step names, such as @receipt/text."""
    headers = None

    def __init__(self, values):
        self.values = values

    def observe(self, key):
        key = key.removeprefix("/")
        require(key in self.values, f"the step did not take {key!r}")
        return self.values[key]


class Pages(Kind):
    def __init__(self, settings, world):
        super().__init__(settings, world)
        self.starting, self.browsers, self.browser, self.case = ThreadPoolExecutor(), {}, None, None
        self.tabs, self.seen, self.drew, self.stirred, self.said, self.logged = {}, [], {}, False, set(), []
        self.gallery = Gallery(world.home)

    @staticmethod
    def check(settings):
        require(isinstance(settings, dict) and settings.keys() <= {"name", "size", "host", "sites", "later"}, "invalid browser settings")
        later = settings.get("later", [])
        require(isinstance(later, list) and all(isinstance(name, str) and re.fullmatch(r"[A-Z]+ \S+", name) for name in later),
                'later lists requests such as "POST /alive"')

    def close(self):
        self.starting.shutdown()
        for browser in self.browsers.values():
            if not browser.exception():
                browser.result().close()

    def conclude(self):
        self.gallery.conclude()

    def expect(self, rows):
        for inputs in rows:
            with suppress(ValueError):  # The case itself says what is wrong with its settings.
                self.start(resolve(self.settings, inputs, {}).get("name", "chrome"))

    def start(self, name):
        """A browser that is starting or runs already. It takes longer to start than most cases take."""
        if name not in self.browsers:
            self.browsers[name] = self.starting.submit(engine, name)
        return self.browsers[name]

    def begin(self, inputs):
        """A private window that has seen no other case."""
        settings = resolve(self.settings, inputs, {})
        name, size = settings.get("name", "chrome"), settings.get("size", SIZE)
        require(len(size) == 2 and all(type(n) is int and 100 <= n <= 8000 for n in size), "expected a size such as [1280, 720]")
        self.browser = self.start(name).result()
        self.host, self.allowed = settings.get("host", "127.0.0.1"), {*settings.get("later", ())}
        services = self.world.services
        sites = settings.get("sites", {})
        require(all(name in services for name in sites.values()), "sites name a service of the scenario")
        require(all(urlsplit(site).scheme in ("http", "https") and site == site.rstrip("/") for site in sites),
                "expected sites such as https://fonts.example")
        self.ports = {urlsplit(service.url).port: name for name, service in services.items()}
        self.case = self.browser.begin(size=tuple(size), time=self.world.time(), ports={self.world.port, *self.ports},
                                       sites={site: services[name].url for site, name in sites.items()})
        self.tabs, self.current = {"main": self.case.tabs[0]}, "main"

    def finish(self, again=False):
        """Do what the pages would do by themselves later, which may give the application more to do."""
        if self.case is None or not self.world.late:
            return
        self.later(again)
        # An hour of the application passes too fast for a page to answer, and a server that asks its clients over a
        # WebSocket whether they still live would give up at one moment or another.
        if any(self.told(SOCKETS)):
            self.limit("a page holds a WebSocket, so it was closed before the application's own late work")
            self.end()

    def last(self, again=False):
        """End the case once its pages have nothing left to do and still show what was observed.

        The application has done its own late work by now, which the pages may have asked about or been told of."""
        if self.case is None:
            return
        if self.world.late:
            self.later(again)
            self.elapse()
        else:
            self.settle(time.monotonic() + WITHIN)
        self.end()

    def end(self):
        self.explain({}, None)
        for sample, values in self.seen:
            source = sample()
            for key, value in values.items():
                try:
                    now = look(source, key)
                except ValueError as exc:
                    now = str(exc)
                require(same(now, value), f"the page changed after the last observation: {key} was {value!r}, now {str(now)[:200]!r}. "
                                          'If it may, say "passing": true in that step')
        self.leave()

    def leave(self):
        if self.world.timed and not self.clocked:
            self.clocked = any(self.told(READ))
        case, self.case = self.case, None
        self.seen.clear()
        self.browser.end(case)

    def moved(self, ahead):
        """The case's clock has moved: by some seconds, which lets timers fall due, or to another time."""
        if self.case is None:
            return
        self.stirred = True
        now, before = self.world.time(), self.case.time
        self.shows(now)
        if ahead:
            self.onward(now - before, TIMERS, "a clock step")
        else:
            for run in self.places().values():
                run(SET, now)
        self.settle(time.monotonic() + WITHIN)

    def later(self, again):
        """The late period of the pages. Nothing that starts now was asked for by a step."""
        self.settle(time.monotonic() + WITHIN)
        self.explain({}, None)
        span = int(self.world.late * 1000)
        if self.case.time is not None:
            self.shows(self.case.time + span)
        if self.onward(span, FEW if again else TIMERS, None if again else 'the late period. A shorter "late" sets fewer'):
            self.settle(time.monotonic() + WITHIN, 0)
        soon = time.time() + self.world.late
        if any(event["kind"] == "answer" for event in self.case.events):
            for cookie in self.browser.cookies(self.case):
                if cookie.get("expires", soon) < soon:
                    self.limit(f"the cookie {cookie['name']} expires in that time, and a page still used it")
        for found in self.told(STILL):
            for reason in found:
                self.limit(f"a page {reason}")
        if self.case.refreshed:
            self.limit(f"{self.browser.version} cannot move the Refresh header that a page was sent with")
        if self.case.still:
            self.limit(f"{self.browser.version} cannot move the timers of a worker")

    def elapse(self):
        """Let the browser's own clock find what no script of ours moved."""
        for run in self.places().values():
            with suppress(Gone, Moved):
                run(PARK)
        if reason := self.browser.pass_time(self.case, int(self.world.late * 1000)):
            self.limit(reason)

    def limit(self, reason):
        self.say(f"late work is not proved: {reason}", sampled=True)

    def say(self, message, **kind):
        if message not in self.said:
            self.said.add(message)
            self.world.note(message, **kind)

    def shows(self, now):
        with self.browser.connection.changed:
            self.case.time = now
        self.browser.tell(self.case, now)

    def places(self):
        """What runs a function in every frame of every page, and in the workers, each by a name that stays."""
        return {**{(id(tab), frame): partial(tab.run, frame=frame, main=True) for tab in self.open() for frame in tab.pages()},
                **self.browser.beside(self.case)}

    def onward(self, span, most, what):
        """Fire every timer that falls due in the next milliseconds, one after the other, and let its requests be answered.

        Pages, frames and workers go on together, as each can start something in another. True if anything did."""
        at, spent, now, turns = {}, {}, 0, 0
        while places := self.places():
            for place in places:
                at.setdefault(place, now)  # What was started later has only the rest of the time.
                spent.setdefault(place, 0)
            due = self.due(places, at) if len(places) > 1 and turns < TURNS else {}
            soon = sorted(((when, place) for place, when in due.items() if when <= span), key=lambda one: one[0])
            goals = dict.fromkeys(places, span)
            if soon:
                turns += 1
                if turns == TURNS and what:
                    self.limit(f"pages, frames and workers take more than {TURNS:,} turns in {what}")
                # The first goes on until the next has something to do. The others only come up to it.
                (now, first), *rest = soon
                goals = {**{place: now for place in places if place != first and at[place] < now}, first: rest[0][0] if rest else span}
            done = [self.move(places[place], place, goal, span, at, spent, most, what, len(places) == 1) for place, goal in goals.items()]
            if not soon and all(done) and self.places().keys() <= at.keys():
                break
        return sum(spent.values()) > 0

    def due(self, places, at):
        """When each has something to do next. Asked again as long as one had a message, which may give another something to do."""
        for _ in range(TURNS):
            found, news = {}, False
            for place, run in places.items():
                with suppress(Gone, Moved):
                    wait, said = run(DUE)
                    news |= said
                    if wait is not None:
                        found[place] = at[place] + wait
            if not news:
                break
        return found

    def move(self, run, place, goal, span, at, spent, most, what, alone):
        """Move one place on to a time, or to where it may have started something in another. Whether it got there."""
        while True:
            try:
                if spent[place] >= most:
                    if what:
                        self.limit(f"a page sets more than {most:,} timers in {what}")
                    run(LEAP, span - at[place])
                    at[place] = span
                    return True
                left, cost, settle, done = run(ADVANCE, goal - at[place], min(PART, most - spent[place]), REQUEST, alone)
                spent[place] += cost
                at[place] = goal - left
            except Gone:
                return True  # The page or frame is not there any more, and its timers with it.
            except Moved:
                # Another page took its place and has the rest of the time before it.
                settle, done, cost = True, False, 0
                spent[place] += PAGE
            if settle:
                self.settle(time.monotonic() + WITHIN, 0)
                if not self.there(run):
                    return True
            if done or cost < PART:
                return done

    def told(self, question):
        for run in self.places().values():
            with suppress(ValueError):  # A page that is not there has nothing to say.
                yield run(question)

    @staticmethod
    def there(run):
        try:
            return run("() => true")
        except (Gone, Moved):
            return False

    # Waiting until the page has done everything an action started.
    def open(self):
        return [tab for tab in self.case.tabs if not tab.closed]

    def busy(self):
        found = [f"{method} {self.address(url)}" for method, url, _ in self.case.pending.values()]
        found += ["a page is loading" for tab in self.open() if tab.loading]
        return found + [f"the download {e['name']}" for e in self.case.events if e["kind"] == "download" and e["file"] is None]

    def pulse(self):
        return len(self.case.tabs), self.case.requests, len(self.case.events)

    def settle(self, end, soon=SOON):
        case, wait = self.case, self.browser.connection.wait
        before, case.until = case.until, end
        try:
            self.rest(wait, end, soon)
        except Busy:
            require(not self.busy(), self.unsettled())
            raise
        finally:
            case.until = before

    def unsettled(self):
        return f"the page did not settle: {', '.join(self.busy()[:3])}"

    def rest(self, wait, end, soon):
        while True:
            wait(lambda: not self.busy(), max(0.0, end - time.monotonic()), self.unsettled)
            before = self.pulse()
            try:
                calm = all([tab.run(READY, soon, frame=frame, main=True) for tab in self.open() for frame in tab.pages()])
            except (Gone, Moved):
                calm = False
            if calm and before == self.pulse() and not self.busy():
                return
            require(time.monotonic() < end, "the page did not settle: it keeps starting requests or loading")
            if not calm:
                time.sleep(0.002)

    # Finding and using one element.
    def find(self, tab, spec, frame, fill):
        """Every match, as a list that stays in the page."""
        kind, value, name = finder(spec, fill)
        if kind in ("role", "label"):
            named = tab.named(value if kind == "role" else None, name if kind == "role" else value, frame)
            found = tab.run("(label, ...found) => rf.kept(label, ...found)", value if kind == "label" else None, *named, frame=frame, kept=True)
        else:
            found = tab.run("(kind, value) => rf.find(kind, value)", kind, value, frame=frame, kept=True)
        if "in" in spec:
            require("frame" not in spec["in"], "put frame beside in, not inside it")
            outer = self.one(tab, spec["in"], frame, fill)
            found = tab.run("(outer, found) => rf.inside(outer, found)", outer, found, frame=frame, kept=True)
        return found

    def one(self, tab, spec, frame, fill):
        found = self.find(tab, spec, frame, fill)
        if why := tab.run("found => rf.why(found)", found, frame=frame):
            raise Missing(f"{self.name(spec, fill)}: {why}")
        return found

    def name(self, spec, fill):
        kind, value, name = finder(spec, fill)
        return f"{kind} {value!r}" + (f" named {name!r}" if name is not None else "")

    def inside(self, tab, spec, fill):
        """The frame a finder names, and the frame elements that lead to it, outermost first."""
        if "frame" not in spec:
            return None, []
        outer, chain = self.inside(tab, spec["frame"], fill)
        found = self.one(tab, spec["frame"], outer, fill)
        element = tab.run("found => found[0]", found, frame=outer, kept=True)
        return tab.frame(element, outer), [*chain, (outer, found)]

    def aim(self, tab, spec, act, end, fill):
        """Wait until one element can be used, as a person would, and bring it into view. Its place in the window comes last."""
        delay, reason = 0.005, None
        while True:
            try:
                frame, chain = self.inside(tab, spec, fill)
                for outer, element in chain:
                    tab.run("found => rf.show(found)", element, frame=outer)
                found = self.find(tab, spec, frame, fill)
                ready = tab.run("(act, found) => rf.aim(found, act)", act, found, frame=frame)
                require("never" not in ready, ready.get("never"))
                reason = ready.get("why")
                x, y = ready.get("x", 0), ready.get("y", 0)
                for outer, element in reversed(chain) if "x" in ready else ():
                    left, top, across, down = tab.run("found => rf.corner(found)", element, frame=outer)
                    x, y = left + x * across, top + y * down
                    if not tab.run("(found, x, y) => rf.top(x, y) === found[0]", element, x, y, frame=outer):
                        reason = "its frame is covered or outside the page"
                if not reason:
                    return frame, found, ready, (x, y)
            except Moved:
                reason = "the page is changing"
            except Missing as exc:
                reason = str(exc)
            except Busy:
                require(not reason, f"cannot {act} {self.name(spec, fill)}: {reason}, and then the page did not answer in time")
                raise
            require(time.monotonic() < end, f"cannot {act} {self.name(spec, fill)}: {reason}")
            time.sleep(delay)
            delay = min(2 * delay, 0.1)

    # The steps.
    def changes(self, step):
        return step["browser"] in ACTS

    def forget(self, reads=False):
        if self.case is not None:
            self.explain({}, None)
        # What was seen must also hold after a request that only reads.
        if not reads:
            self.seen.clear()
        self.stirred = True

    def step(self, step, inputs, replies):
        verb = step["browser"]
        require(verb in ACTS or verb in LOOKS, f"unknown browser step {verb!r}")
        fields = ACTS[verb] | CAUSED if verb in ACTS else LOOKS[verb]
        require(step.keys() <= {"browser", "tab", "within", *fields},
                f"unknown field in browser step {verb}: {', '.join(sorted(step.keys() - fields - {'browser', 'tab', 'within'}))}")
        if self.case is None:
            self.begin(inputs)
        name = step.get("tab", "main")
        if verb == "open" and name not in self.tabs:
            self.another(name)
        require(name in self.tabs, f"no page is called {name!r}")
        tab = self.tabs[name]
        require(not tab.closed, f"the page {name!r} is closed")
        if name != self.current:
            tab.front()
            self.current = name
        fill = partial(text, inputs=inputs, replies=replies)
        end = time.monotonic() + seconds(step.get("within", WITHIN))
        # Pictures and an audit take the time that their number needs, once the page is at rest.
        case = self.case
        case.until = None if verb in ("look", "audit") else end
        try:
            if verb in ACTS:
                return self.act(step, tab, end, fill, inputs, replies)
            return getattr(self, "do_" + verb)(step, tab, end, fill, inputs, replies)
        except ValueError as exc:
            # What the page did before explains why the step could not work.
            notes = self.problems(step if verb in ACTS else {}, fill) if self.case else []
            raise ValueError("; ".join([f"browser step {verb}: {exc}", *notes])) from None
        finally:
            case.until = None

    def another(self, name):
        """A second page of the same person, which shares the cookies of the first."""
        count = len(self.case.tabs)
        self.explain({}, None)
        self.browser.another(self.case)
        self.browser.connection.wait(lambda: len(self.case.tabs) > count, WITHIN, lambda: "no page opened")
        # A page that is sent on before it has started crashes in Chrome.
        self.settle(time.monotonic() + WITHIN)
        self.explain({"opens": name}, None)

    def keep(self, step, replies, values):
        if "id" in step:
            require(str(step["id"]).isidentifier(), "invalid response ID")
            replies[step["id"]] = Saved(values)

    def act(self, step, tab, end, fill, inputs, replies):
        self.stirred = True
        dialog = step.get("dialog")
        if isinstance(dialog, dict):
            require(dialog.keys() == {"answer"}, 'expected "accept", "dismiss" or {"answer": TEXT}')
            dialog = {"answer": fill(dialog["answer"])}
        else:
            require(dialog in (None, "accept", "dismiss"), 'expected "accept", "dismiss" or {"answer": TEXT}')
        with self.browser.connection.changed:
            self.case.dialog = dialog
        try:
            try:
                getattr(self, "do_" + step["browser"])(step, tab, end, fill, inputs, replies)
            except Gone:
                pass  # The page may close itself. Whatever the step says it caused is still checked.
            self.settle(end)
        finally:
            with self.browser.connection.changed:
                self.case.dialog = None
        caused = self.explain(step, fill)
        source = Values(self.page(tab, step.get("take", []), caused))
        taken = [look(source, key) for key in step.get("take", [])]
        if "id" in step:
            self.keep(step, replies, {**({} if tab.closed else self.shown(tab)), **caused, **dict(zip(step.get("take", []), taken))})
        return taken

    def do_open(self, step, tab, _, __, inputs, replies):
        site = step.get("site")
        require(site is None or site in self.world.services, f"unknown service {site!r}")
        host = step.get("host", self.host if site is None else "127.0.0.1")
        require(local(host), f"{host!r} is not a name of this machine. Use a name that ends with .localhost")
        port = self.world.port if site is None else urlsplit(self.world.services[site].url).port
        try:
            failed = tab.go(f"http://{host}:{port}{route(step['path'], inputs, replies)}")
        except Busy:
            failed = None  # The page that was asked for does not come, which settling reports.
        # A download or an answer without content leaves the page as it was.
        require(not failed or "ABORTED" in failed, f"cannot open the page: {failed}")

    def do_click(self, step, tab, end, fill, *_):
        times = step.get("times", 1)
        require(times in (1, 2, 3), "times is 1, 2 or 3")
        *_, at = self.aim(tab, step, "click", end, fill)
        tab.point(*at, times)

    def do_hover(self, step, tab, end, fill, *_):
        *_, at = self.aim(tab, step, "hover", end, fill)
        tab.point(*at, 0)

    def do_fill(self, step, tab, end, fill, *_):
        value = fill(step["value"])
        frame, found, at, _ = self.aim(tab, step, "fill", end, fill)
        if at["picked"]:
            self.done(tab.run("(found, value) => rf.pick(found, value)", found, value, frame=frame))
            return
        require(at["lines"] or "\n" not in value, "one line cannot hold a line break")
        self.done(tab.run("found => rf.mark(found)", found, frame=frame))
        if value:
            tab.type(value)
        else:
            tab.key("Backspace")

    def do_press(self, step, tab, end, fill, *_):
        *held, key = step["key"].split("+") if len(step["key"]) > 1 else [step["key"]]
        require(HELD.issuperset(held) and key, f"unknown key {step['key']!r}")
        if step.keys() & FINDERS:
            frame, found, *_ = self.aim(tab, step, "press", end, fill)
            self.done(tab.run("found => rf.focus(found)", found, frame=frame))
        tab.key(key, held)

    def do_select(self, step, tab, end, fill, *_):
        value = step["value"]
        values = [fill(item) for item in value] if isinstance(value, list) else [fill(value)]
        frame, found, *_ = self.aim(tab, step, "select", end, fill)
        self.done(tab.run("(found, values) => rf.choose(found, values)", found, values, frame=frame))

    def do_upload(self, step, tab, end, fill, *_):
        files = [self.world.folder.locate(fill(name)) for name in step["files"]]
        missing = [file.name for file in files if not file.is_file()]
        require(not missing, f"the private folder holds no {', '.join(missing)}")
        frame, found, *_ = self.aim(tab, step, "upload", end, fill)
        tab.attach(tab.run("found => found[0]", found, frame=frame, kept=True), [str(file) for file in files])

    def do_back(self, _, tab, *__):
        tab.travel(-1)

    def do_forward(self, _, tab, *__):
        tab.travel(1)

    def do_reload(self, _, tab, *__):
        tab.reload()

    @staticmethod
    def done(problem):
        require(not problem, problem)

    def do_see(self, step, tab, end, fill, inputs, replies):
        found = step.keys() & FINDERS
        require(not step.keys() & (PLACE - FINDERS) or found, "say which element: role, label, text, test or css")
        take = step.get("take", ["text"] if found else [])
        require(isinstance(take, list) and (take or step.keys() & {"id", "until"}), "see needs observations")
        keys = list(dict.fromkeys(key.removeprefix("?") for key in (*take, *step.get("until", ()), *([step["error"]] if "error" in step else []))))

        def sample():
            return Values(self.element(tab, step, keys, fill) if found else self.page(tab, keys))

        if "until" in step:
            source = settle(step, inputs, replies, sample)
        else:
            source = self.calm(sample, end)
        self.explain({}, fill)
        if "error" in step:
            require(found, "error needs an element")
            if "value" in source.read(step["error"]):
                named(source, step["error"])
        values = {key: look(source, key) for key in dict.fromkeys(take)}
        self.remember(step, sample, values)
        self.keep(step, replies, values)
        return [values[key] for key in take]

    def remember(self, step, sample, values):
        """What was seen must still be so at the end, unless the step says that it passes."""
        require(step.get("passing", True) is True, '"passing" is true or left out')
        if "passing" not in step:
            self.seen.append((sample, values))

    def do_look(self, step, tab, end, fill, *_):
        take = step.get("take", ["same"])
        require(isinstance(take, list) and take and {"same", "pixels"}.issuperset(take), "look observes same and pixels")
        require("frame" not in step, "look at the frame element itself")
        title, allow, without = fill(step.get("as", "")), step.get("allow", 0), step.get("without", [])
        require(type(allow) is int and allow >= 0, "allow is a number of pixels")
        found = step.keys() & FINDERS
        require(found or not step.keys() & PLACE, "say which element: role, label, text, test or css")

        def draw(end, before=None):
            """One picture, once two in a row are the same."""
            while True:
                now = self.calm(lambda: self.drawn(tab, step if found else None, without, fill), end)
                if now == before:
                    return now
                require(before is None or time.monotonic() < end, "the page never holds still")
                before = now

        size = "x".join(map(str, tab.size))
        drawn = draw(end)
        pixels = self.gallery.compare(title, drawn, self.browser, size, allow)
        self.explain({}, fill)
        seen = {"same": pixels is not None and pixels <= allow, "pixels": pixels}
        require(pixels is not None or "pixels" not in take, "the two pictures have different sizes")

        def again():
            if tab is not self.tabs[self.current]:
                tab.front()
            as_before = draw(time.monotonic() + WITHIN, drawn) == drawn
            return Values(lambda _: {"value": "as it was drawn" if as_before else "drawn differently"})

        self.remember(step, again, {title: "as it was drawn"})
        return [seen[key] for key in take]

    def do_audit(self, step, tab, end, fill, *_):
        """What a person could not read, reach or be told about, at each width."""
        take, (width, height) = step.get("take", ["problems"]), tab.size
        widths, without = step.get("widths", [width]), step.get("without", [])
        require(isinstance(take, list) and take and {"problems", "unmeasured", *KINDS}.issuperset(take),
                f"audit observes problems, unmeasured, {', '.join(KINDS)}")
        require(isinstance(widths, list) and widths and all(type(w) is int and 100 <= w <= 8000 for w in widths), "expected widths such as [360, 1280]")
        seen = {kind: {} for kind in (*KINDS, "unmeasured")}
        try:
            for wide in dict.fromkeys(widths):
                tab.resize(wide, height)
                found = self.calm(lambda: audit(tab, self.left(tab, without, fill)), end)
                for kind, texts in found.items():
                    for said in texts:
                        seen[kind].setdefault(said, []).append(str(wide))
        finally:
            if not tab.closed:
                tab.resize(width, height)
        self.explain({}, fill)
        said = {kind: [f"{what}, at {' and '.join(at)} pixels" for what, at in texts.items()] for kind, texts in seen.items()}
        require("unmeasured" in take or not said["unmeasured"],
                f"cannot measure {'; '.join(said['unmeasured'][:3])}. Leave it out with without, or take unmeasured")
        said["problems"] = [f"{kind}: {text}" for kind in KINDS for text in said[kind]]
        return [said[key] for key in take]

    def left(self, tab, without, fill):
        hidden = [self.find(tab, item, None, fill) for item in without]
        for item, found in zip(without, hidden):
            require(tab.run("found => found.length", found), f"nothing to leave out is {self.name(item, fill)}")
        return hidden

    def drawn(self, tab, spec, without, fill):
        """A picture of the page or one element, then one of each part that a person must scroll to inside a box."""
        one = self.one(tab, spec, None, fill) if spec else None
        hidden = self.left(tab, without, fill)
        tab.run("(...hidden) => rf.still(hidden.flat())", *hidden)
        try:
            area, parts = tab.run("found => rf.parts(found)", one)
            x, y, width, height = area or (0, 0, 0, 0)
            tops = range(y, y + height, TALLEST)
            require(len(tops) + parts, "there is nothing to draw, because the element has no height")
            require(len(tops) + parts <= PARTS, f"what can be scrolled to takes more than {PARTS} pictures. "
                    "Look at an element, or leave a long list out with without")
            pictures = [tab.picture((x, top, width, min(TALLEST, y + height - top))) for top in tops]
            if self.beyond(tab, None, one):
                self.say(f"{self.name(spec, fill) if spec else 'the page'} has a frame with more than one can see at once. Its picture does not show the rest")
            return pictures + [tab.picture(tab.run("i => rf.part(i)", i)) for i in range(parts)]
        finally:
            tab.run("() => rf.moving()")

    def beyond(self, tab, frame, found=None):
        """Whether a frame in a picture holds more than one sees without scrolling."""
        for i in range(tab.run("found => rf.framed(found)", found, frame=frame)):
            inner = tab.frame(tab.run("i => rf.frames[i]", i, frame=frame, kept=True), frame)
            if tab.run("() => rf.more()", frame=inner) or self.beyond(tab, inner):
                return True
        return False

    def calm(self, sample, end):
        while True:
            self.settle(end)
            try:
                return sample()
            except Moved:
                require(time.monotonic() < end, "the page keeps changing")

    def element(self, tab, step, keys, fill):
        frame, chain = self.inside(tab, step, fill)
        found = self.find(tab, step, frame, fill)
        read = self.read(tab, found, keys, frame, chain)
        label = self.name(step, fill)

        def reading(key):
            shown = read[key]
            return shown if "value" in shown else {**shown, "why": f"{label}: {shown.get('why') or shown['never']}"}

        return reading

    def read(self, tab, found, keys, frame=None, chain=()):
        """Observations of elements, after drawing what a person may see of them with it and without it."""
        frames = tab.pages() if not SEEN.isdisjoint(keys) else []
        flat, veiled = self.browser.flat and self.browser.version, False
        try:
            for each in frames:
                tab.run(HALT, frame=each, main=True)
            if frames:
                whole = [tab.run("found => rf.reach(found)", element, frame=outer) for outer, element in chain]
                # Nobody can see what is in a frame that nobody can see.
                drawn = tab.run("(found, ...rest) => rf.look(found, ...rest)", found, keys, not all(w and w["whole"] for w in whole), not all(whole), flat, frame=frame)
                while drawn:
                    at, asked = drawn
                    (x, y), across, down = at[:2], 1, 1
                    for outer, element in reversed(chain):
                        if at := at and tab.run("(found, place) => rf.reach(found, place)", element, at, frame=outer):
                            veiled |= at["veiled"]
                            x, y = x + at["cut"][0] / across, y + at["cut"][1] / down
                            across, down, at = across * at["scale"][0], down * at["scale"][1], at["place"]
                    drawn = tab.run("(...of) => rf.judge(...of)", self.compared(tab, at, asked, frame) if at else [], x, y, across, down, frame=frame)
            values, notes = tab.run("(found, keys) => rf.read(found, keys)", found, keys, frame=frame)
        finally:
            changed = dict.fromkeys((frame, *(outer for outer, _ in chain))) if frames else ()
            for source, each, main in [*(("() => rf.rest()", each, False) for each in changed), *((RESUME, each, True) for each in frames)]:
                with suppress(Gone, Moved):
                    tab.run(source, frame=each, main=main)
        if veiled and flat:
            notes.append(f"whether what is in a frame can be seen was not proved: {flat} leaves out of its pictures what a style with backdrop-filter does to it")
        for note in notes:
            self.say(note, sampled=True)
        return dict(zip(keys, values))

    def compared(self, tab, place, asked, frame):
        """A place with something, without it and with it again. As long as the first picture stays the same, so does what a person sees."""
        now, key = tab.glance(place), (tab, frame, *place, asked)
        if key in self.drew and self.drew[key][0] == now:
            return self.drew[key]
        tab.run("() => rf.hide()", frame=frame)
        without = tab.glance(place)
        tab.run("() => rf.reveal()", frame=frame)
        found = now, without, tab.glance(place)
        if now == found[2]:
            self.drew[key] = found
        return found

    def shown(self, tab, text=True):
        page = tab.run("() => rf.page()")
        if text:
            page |= {key: one["value"] for key, one in self.read(tab, tab.run("() => rf.body()", kept=True), ["texts"]).items()}
            page["text"] = " ".join(page.pop("texts"))
        # A later step can hand on the site, whose port differs in every run. Nobody can observe it.
        return dict(page, address=self.address(page["site"] + page["address"], whole=True))

    def page(self, tab, keys, caused=()):
        """Observations of the whole page and of what the step caused."""
        read = {} if tab.closed else self.shown(tab, not {"text", "?text"}.isdisjoint(keys))

        def reading(key):
            if key.startswith("cookie:"):
                name, slash, field = key.removeprefix("cookie:").partition("/")
                found = [c for c in self.browser.cookies(self.case) if c["name"] == name]
                if not found:
                    return {"why": f"no cookie {name}", "absent": True}
                if len(found) > 1:
                    return {"never": f"{len(found)} cookies are called {name}: " + ", ".join(c["domain"] + c["path"] for c in found)}
                field = field if slash else "value"
                return {"value": found[0][field]} if field in found[0] else {"why": f"the cookie {name} has no {field}", "absent": True}
            if key in ("dialog", "download"):
                return {"value": caused[key]} if key in caused else {"why": f"the step caused no {key}", "absent": True}
            if key in ("address", "title", "text") and read:
                return {"value": read[key]}
            return {"never": f"unknown observation {key!r}" if read else "the page is closed"}

        return reading

    # What the page did without being asked.
    def address(self, url, whole=False):
        """How a scenario writes an address: /path in the application, SERVICE:/path, or the whole of another one."""
        parts = urlsplit(url)
        rest = parts.path + ("?" + parts.query if whole and parts.query else "") + ("#" + parts.fragment if whole and parts.fragment else "")
        if local(parts.hostname) and parts.port == self.world.port:
            return rest
        if local(parts.hostname) and parts.port in self.ports:
            return f"{self.ports[parts.port]}:{rest}"
        return short(url) if not whole else url

    def explain(self, step, fill):
        """Account for every event since the last step, or fail."""
        caused = {}
        problems = self.problems(step, fill, caused)
        require(not problems, "; ".join([*dict.fromkeys(problems)][:4]))
        return caused

    def problems(self, step, fill, caused=None):
        with self.browser.connection.changed:
            events = self.case.events[:]
            self.case.events.clear()
        alone, self.stirred = not self.stirred, False
        caused = {} if caused is None else caused
        found, wanted = [], {}
        for request, status in step.get("answers", {}).items():
            if request.partition(" ")[2].startswith("/"):
                request = " ".join(target(request, *fill.keywords.values()))
            wanted[request] = resolve(status, *fill.keywords.values())
        arrived = {request: [] for request in wanted}
        kinds = {kind: [e for e in events if e["kind"] == kind] for kind in ("script", "logged", "dialog", "opened", "download")}
        for event in events:
            kind = event["kind"]
            if kind == "answer":
                names = [f"{event['method']} {self.address(event['url'], whole)}" for whole in (True, False)]
                name = next((name for name in names if name in arrived), None)
                if name:
                    arrived[name].append(event["status"])
                elif event["status"] is None:
                    found.append(f"{names[1]} got no answer ({event['reason']})")
                elif event["status"] >= 400:
                    found.append(f"{names[1]} was answered with {event['status']}")
                elif alone and event["method"] not in SAFE and self.allowed.isdisjoint(names):
                    found.append(f"the page sent {names[1]} by itself, which no step asked for. If it may, name it in later")
            elif kind == "refused":
                found.append(f"the page asked for {short(event['url'])}, which is neither the application nor a declared service")
            elif kind == "other":
                found.append(f"the page started a {event['type'].replace('_', ' ').replace('-', ' ')}, which cannot be watched here")
            elif kind == "worker":
                found.append(f"{self.browser.version} cannot show the clock to a worker. A current Chrome can")
        for request, status in wanted.items():
            expected = status if isinstance(status, list) else [status]
            if arrived[request] != expected:
                found.append(f"expected {request} to be answered with {status}, but the answers were {arrived[request]}")
        if "throws" in step:
            words = fill(step["throws"])
            if not kinds["script"] and all(words not in e["message"] for e in kinds["logged"]):
                found.append(f"no script error said {words!r}")
            for kind in "script", "logged":
                kinds[kind] = [e for e in kinds[kind] if words not in e["message"]]
        self.logged += [m for m in dict.fromkeys(e["message"][:300] for e in kinds["logged"]) if m not in self.logged]
        for message in self.logged[:SAID]:
            self.say(f"the page logged an error, which fails nothing by itself: {message}")
        found += [f"a script failed: {e['message'][:300]}" for e in kinds["script"]]
        found += [f"an undeclared dialog opened: {e['message'][:200]!r}" for e in kinds["dialog"] if not e["expected"]]
        if answered := [e for e in kinds["dialog"] if e["expected"]]:
            caused["dialog"] = answered[0]["message"]
        elif step.get("dialog"):
            found.append("no dialog opened")
        self.one_of(kinds["opened"], step.get("opens"), "page opened", found, partial(self.opened, step.get("opens")))
        self.one_of(kinds["download"], step.get("download"), "file was downloaded", found,
                    partial(self.saved, step.get("download"), caused, found))
        return found

    @staticmethod
    def one_of(events, name, what, found, then):
        if len(events) == 1 and name is not None:
            then(events[0])
        elif events:
            found.append(f"{'an undeclared' if name is None else len(events)} {what}")
        elif name is not None:
            found.append(f"no {what}")

    def opened(self, name, event):
        require(name.isidentifier() and (name not in self.tabs or self.tabs[name].closed), f"invalid or repeated page name {name!r}")
        self.tabs[name] = event["tab"]

    def saved(self, name, caused, found, event):
        if not event["file"]:
            found.append(f"the download {event['name']} failed")
            return
        place = self.world.folder.locate(name)
        place.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(event["file"], place)
        caused["download"] = event["name"]
