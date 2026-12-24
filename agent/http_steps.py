"""Local application driver. Steps supply actions and observations, never verdicts."""
from contextlib import closing, contextmanager, ExitStack, nullcontext, suppress
from functools import partial
from itertools import cycle
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from threading import Lock, Thread, Timer

if __package__:
    from . import plugged, plugins
    from .client import Client
    from .folders import place
    from .manifest import parse, require
    from .observe import (LIMIT, USED, Number, Raised, Reply, Row, described, header_value, look, observed, outbound, resolve,
                          seconds, settle)
    from .outside import World, error_or_observations, flat, note, sibling
    from .steps import KINDS, kind
else:
    import plugged
    import plugins
    from client import Client
    from folders import place
    from manifest import parse, require
    from observe import (LIMIT, USED, Number, Raised, Reply, Row, described, header_value, look, observed, outbound, resolve,
                         seconds, settle)
    from outside import World, error_or_observations, flat, note, sibling
    from steps import KINDS, kind

STARTUP = 60
QUIET = 0.1
LAST = 700  # Bytes of an application's own report that an error repeats.


class Rows:
    def __init__(self, database, step):
        self.database, self.step = database, step

    def observe(self, _):
        return list(committed(self.database, self.step))


def exchange(client, step, inputs, replies):
    method, path, body, outgoing = outbound(step, inputs, replies)
    require("until" not in step or method in ("GET", "HEAD"), "until repeats a request, so it must be a GET or HEAD")
    client.timeout = seconds(step.get("within", 5))
    if client.sock:
        client.sock.settimeout(client.timeout)
    client.request(method, path, body, outgoing)
    with client.getresponse() as response:
        if "Content-Length" in response.headers:
            length = header_value(response.headers, "Content-Length")
            require(re.fullmatch(r"[0-9]+", length) and "Transfer-Encoding" not in response.headers,
                    "ambiguous HTTP body length")
        if "Transfer-Encoding" in response.headers:
            require(header_value(response.headers, "Transfer-Encoding").lower() == "chunked",
                    "unsupported HTTP transfer encoding")
        raw = response.read(LIMIT + 1)
        require(len(raw) <= LIMIT, "HTTP body exceeds 1 MiB")
        require(response.length in (0, None), "incomplete HTTP body")
        reply = Reply(response, raw, path.partition("?")[0])
    known = {"status"} & {*step.get("take", ()), *step.get("until", ())} or step.keys() & {"error"}
    require(known or 200 <= reply.status < 300, f"unexpected HTTP error {reply.status} from {method} {path}")
    return reply


def request(client, step, inputs, replies):
    require(step.keys() <= {"http", "headers", "cookies", "json", "text", "form", "raw", "id", "take", "error",
                            "until", "within"}, "unknown HTTP step field")
    take = step.get("take", [])
    require(isinstance(take, list) and (take or "id" in step), "HTTP step needs observations or an id")

    def sample():
        return exchange(client, step, inputs, replies)

    reply = settle(step, inputs, replies, sample) if "until" in step else sample()
    if "id" in step:
        name = step["id"]
        # An action can run again. Its latest reply is the one a client would use.
        require(name.isidentifier() and (isinstance(inputs, Row) or name not in replies),
                "invalid or repeated response ID")
        replies[name] = reply
    return error_or_observations(reply, step, reply.status >= 400)


def committed(database, step):
    # Never reuse the setup connection or the application's transaction.
    found = database.read(step["read"])
    if isinstance(found, (list, tuple)):
        require("take" not in step, "a row gives all its columns: name them in the statement instead of take")
        return tuple(map(observed, found))
    take = step.get("take", [""])
    require(isinstance(take, list) and take, "take must list observations")
    found.check(take)
    return tuple(look(found, key) for key in take)


def prepared(entry, inputs):
    """A statement or a command, and its values."""
    command, *args = entry if isinstance(entry, list) else [entry]
    return command if isinstance(command, str) else resolve(command, inputs, {}), resolve(args, inputs, {})


def announced_port(stdout, listen):
    # Ignore unrelated startup logs only when a literal prefix is declared.
    prefix = listen.encode()
    for _ in range(64):
        raw = stdout.readline(4097)
        require(len(raw) <= 4096 and raw.endswith(b"\n"), "missing or truncated startup line")
        line = raw.strip()
        if line.startswith(prefix):
            match = re.fullmatch(rb"(?!https:)[a-z]+://127\.0\.0\.1:([0-9]{1,5})/?", line[len(prefix):].strip())
            require(match and 0 < int(match[1]) <= 65535, "expected a loopback URL on stdout")
            return int(match[1])
    raise ValueError("missing server startup message")


@contextmanager
def server(start, listen="", announces=True):
    with subprocess.Popen(**start, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as app:
        said = bytearray()  # The end of what it reported.

        def drain(pipe, keep):
            # Not through the file object, which nobody can close while it reads.
            while raw := os.read(pipe.fileno(), 65536):
                if keep:
                    said[:] = (said + raw)[-LAST:]
                    sys.stderr.buffer.write(raw)
                    sys.stderr.flush()

        def why():
            """What the application reported before it ended, if it did."""
            with suppress(subprocess.TimeoutExpired):
                app.wait(timeout=1)
                errors.join(timeout=1)
            text = bytes(said).decode(errors="replace").strip()
            return f". It reported: {text}" if text else ""

        logs, errors = Thread(target=drain, args=(app.stdout, False), daemon=True), Thread(target=drain, args=(app.stderr, True), daemon=True)
        errors.start()
        clean = {0}
        try:
            # Killing a silent server ends its output, which is an error below.
            silent = Timer(STARTUP, app.kill)
            silent.start()
            try:
                port = announced_port(app.stdout, listen) if announces else None
            except ValueError as exc:
                raise ValueError(f"{exc}{why()}") from None
            finally:
                silent.cancel()
            logs.start()
            try:
                yield port, app.pid
            except (ConnectionError, HTTPException):
                # A failed request says less than how the application ended. That takes a moment.
                with suppress(subprocess.TimeoutExpired):
                    raise ValueError(f"the application stopped by itself with exit {app.wait(timeout=1)}{why()}") from None
                raise
            require(app.poll() is None, "server stopped before shutdown")
        finally:
            if app.poll() is None:
                app.terminate()
                # A server without its own handler ends by this signal. A JVM or shell reports 128 + 15.
                clean |= {-signal.SIGTERM, 128 + signal.SIGTERM}
                try:
                    app.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    app.kill()
                    raise
            if logs.ident is not None:
                logs.join(timeout=4)
            errors.join(timeout=4)
        require(not logs.is_alive() and not errors.is_alive(), "a program that the application started still ran after it")
        require(app.returncode in clean, f"server shutdown failed with exit {app.returncode}")


@contextmanager
def application(plan, argv, world, base=None, keeper=None, after=None, front=False):
    """Start the application and yield what runs one case. With `after`, two callers each run a sequence in every case,
    and the actions it names show what they left."""
    with TemporaryDirectory(prefix="db-", dir=place()) as folder, ExitStack() as cleanup:
        folder = Path(folder).resolve()
        database = proxy = turns = stops = None
        placed = any("{db}" in part for part in (*argv, json.dumps(plan)))
        if placed or plan.keys() & {"database", "schema", "reset"}:
            require(placed or "database" in plan, "missing {db} argument")
            require(not (placed and keeper), "a server address goes in a variable, not an argument")
            database = cleanup.enter_context(sibling("databases").private(plan, base, folder, keeper))
            if ordered(plan):
                proxy = turns = cleanup.enter_context(closing(sibling("together").proxy(
                    keeper.address, database, min((step["retries"] for step in ordered(plan) if "retries" in step), default=None))))
            if front:
                proxy = cleanup.enter_context(closing(sibling("together").proxy(keeper.address, database)))
            if keeper and not proxy and world.log and keeper.address.client.identity:
                # A pass that may be stored has to say what it depends on and a later run cannot notice.
                proxy = sibling("db_asked").listen(cleanup, keeper.address, database, plan)
            if keeper:
                world.hidden = {value[5:] for value in plan["database"].values() if isinstance(value, str) and value.startswith("$ENV:")}
            else:
                world.places["{db}"] = str(folder / "case.db")
            world.database = database.variables(proxy and proxy.port)
            if keeper and keeper.address.host:
                world.provide(*(("127.0.0.1", proxy.port) if proxy else (keeper.address.host, keeper.address.port)))
        reading = Lock()  # Two callers share the connection that observes the database.
        if ordered(plan):
            turns = turns or cleanup.enter_context(closing(sibling("together").Turns()))
        elif after is not None:
            def locked():
                """How many requests wait for a lock. A caller that reads may wait for one itself, and then nobody can ask."""
                if not reading.acquire(blocking=False):
                    return 0
                try:
                    return database.observe().waiting()
                except sibling("databases").DatabaseError:
                    stops.locked = None  # Not every user may see the locks. The time that passes shows a wait too.
                    return 0
                finally:
                    reading.release()

            stops = cleanup.enter_context(closing(sibling("callers").Stops(folder)))
            if proxy:
                proxy.stops, stops.locked = stops, locked
        for service in world.services.values():
            service.turns = turns or stops
        snapshots = []
        completed = 0

        def stable():
            for step, row in snapshots:
                require(row == committed(database, step), "committed state changed after the last observation")

        def read(step, inputs, replies):
            require(database and step.keys() <= {"read", "take", "until", "within"}, "invalid database observation")
            if "until" in step:
                settle(dict(step, until={"row": step["until"]}), inputs, replies,
                       lambda: Rows(database, step))
            with reading:
                row = committed(database, step)
            snapshots.append((step, row))
            return row

        def together(step, inputs, replies, choose):
            named = [dict(replies) for _ in step["together"]]
            works = [partial(perform, group, inputs, names, pause=turns.step if world.services else None)
                     for group, names in zip(step["together"], named)]
            for values, names in zip(turns.run(works, choose), named):
                yield from values
                replies.update(names)

        def own():
            world.clients.append(Client(port))
            return closing(world.clients[-1])

        def perform(steps, inputs, replies, choose=None, pause=None):
            result = []
            with clients.one() if clients else own() as client:
                for step in steps:
                    if pause and step is not steps[0]:
                        pause()
                    if "read" in step:
                        result.extend(read(step, inputs, replies))
                        continue
                    if step.keys() & {"http", "run", "together"} or world.changes(step):
                        snapshots.clear()
                        ask = step.get("http", "")
                        world.acts(reads=(ask if isinstance(ask, str) else ask[0]).startswith(("GET ", "HEAD ")))
                    if "together" in step:
                        result.extend(together(step, inputs, replies, choose))
                    elif "http" in step:
                        # Requests that take turns also wait for each other.
                        within = 30 if turns else clients.patience if clients else 5
                        result.extend(request(client, {"within": within, **step}, inputs, replies))
                    else:
                        result.extend(world.step(step, inputs, replies))
                    if "clock" in step:
                        client.close()  # The server may have ended a connection that was idle for so long.
            return result

        def outcome(steps, inputs, replies, choose=None):
            try:
                return perform(steps, inputs, replies, choose)
            except Raised as exc:
                return {"$raised": exc.args[0], "message": exc.args[1]}

        def act(call, start, replies):
            name, *values = call
            require(name in plan["actions"], f"no steps for action {name}")
            values = Row(values)
            values.start, values.action = start, name
            return name, partial(outcome, plan["actions"][name], values, replies)

        def observe(inputs, choose=None):
            nonlocal completed
            stable()
            snapshots.clear()
            start = inputs[:len(inputs) - sequences(plan, after)]
            if database:
                database.reset([prepared(database.own(entry), start) for entry in plan.get("reset", [])])
            replies = {}
            if "actions" in plan:
                require(not perform(plan.get("steps", []), start, replies),
                        "steps before a sequence prepare it and cannot be observed")
                if stops:
                    def left():
                        snapshots.clear()
                        return [act([name], start, replies)[1]() for name in after]

                    works = [[act(call, start, names) for call in calls]
                             for calls, names in zip(inputs[-2:], (dict(replies), dict(replies)))]
                    result = choose(sibling("callers").Callers(stops, works, left))
                else:
                    result = [act(call, start, replies)[1]() for call in inputs[-1]]
            else:
                result = outcome(plan["steps"], inputs, replies, choose)
            completed += 1
            return result

        env = stops.inside.environment(world.server()) if stops and world.serves else world.server()
        running = (server(world.start([world.expand(part) for part in argv], env), plan.get("listen", ""), world.http)
                   if world.serves else nullcontext((None, None)))
        with running as (port, pid):
            clients = cleanup.enter_context(closing(sibling("callers").Clients(port))) if stops else None
            if world.serves:
                world.serving(pid, port)
            try:
                yield observe
            except Exception as exc:
                if stops and isinstance(exc, sibling("callers").Stuck):
                    os.kill(pid, signal.SIGKILL)  # It would wait for the requests that never end.
                raise
            if database:
                database.unread.end()  # Before the application stops, which would undo what it left open.
            world.stopped()
        stable()
        if os.environ.get("PROOF_HARNESS_HTTP_TRACE") == "1":
            print("proof-harness-http", json.dumps(dict(pid=pid, rows=completed)), file=sys.stderr, flush=True)


class Coverage:
    """Every input that varies must reach the application, or the rule claims cases that never ran."""

    def __init__(self, sequences):
        self.sequences, self.first, self.varied = sequences, {}, set()

    def note(self, inputs):
        start = len(inputs) - self.sequences
        for action, values in [(None, inputs[:start]), *((name, values) for calls in inputs[start:] for name, *values in calls)]:
            for key in ((action, i) for i in range(len(values))):
                if key not in self.varied and self.first.setdefault(key, values[key[1]]) != values[key[1]]:
                    self.varied.add(key)

    def check(self):
        missed = sorted(self.varied - USED, key=str)
        require(not missed, missed and "no step gives the application " + ", ".join(
            f"${i}" + (f" of {action}" if action else "") for action, i in missed) + ", yet the rule varies it")


def sequences(plan, after):
    """How many of a row's last inputs are sequences of calls."""
    return 0 if "actions" not in plan else 1 if after is None else 2


def ordered(plan):
    return [step for step in plan.get("steps", []) if "together" in step]


def scenario(raw):
    plan = parse(raw)
    require(plan.keys() <= {"schema", "reset", "steps", "actions", "reuse", "listen", "services", "clock", "env",
                            "files", "database", "quiet", "late", *KINDS}
            and type(plan.get("reuse", False)) is bool, "invalid HTTP scenario")
    actions = plan.get("actions", {})
    require(isinstance(actions, dict) and (actions or "actions" not in plan), "expected steps for each action")
    # A sequence may need no preparation. Any other scenario observes something.
    lists = [*([plan.get("steps")] if "steps" in plan or not actions else ()), *actions.values()]
    require(all(isinstance(steps, list) and steps and all(isinstance(step, dict) for step in steps)
                for steps in lists), "expected a list of steps")
    seconds(plan.get("quiet", 0))
    if "listen" in plan:
        value = plan["listen"]
        require(isinstance(value, str) and value.strip() and value.isprintable(), "invalid startup prefix")
    for name in plan.keys() & KINDS.keys():
        kind(name).check(plan[name])
    if "database" in plan:
        require("schema" not in plan, "put schema inside database")
        sibling("databases").check(plan["database"])
    require(not actions or not any("together" in step for steps in lists for step in steps),
            "a sequence cannot use together")
    for step in ordered(plan):
        groups, bound = step["together"], step.get("bound", 100)
        retries = step.get("retries", 1)
        require(step.keys() <= {"together", "bound", "retries"} and type(bound) is int and 1 <= bound <= 10_000
                and type(retries) is int and 1 <= retries <= 1000
                and isinstance(groups, list) and 2 <= len(groups) <= 26
                and all(isinstance(group, list) and group and all(isinstance(s, dict) for s in group)
                        for group in groups),
                'expected {"together":[[step,...],[step,...]],"bound":100}')
        require("retries" not in step or "database" in plan, "retries is for a database that refuses a request")
        inside = list(flat([step]))
        require(not any("read" in s for s in inside), "read the database after the groups, not inside them")
        require(all("http" in s and not s.keys() & {"until", "error"} for s in inside),
                "a group holds only http steps, without until or error")
    return plan


def fronted(plan, keeper):
    """Refuse what two callers cannot do at once. True if they can be stopped at the database."""
    for name, steps in plan.get("actions", {}).items():
        require(len(steps) == 1 and steps[0].keys() & {"http", "read", "service"},
                f"action {name} must be one http, read or service step, because between two of them the other caller would come in")
    if not plan.keys() & {"database", "schema", "reset"}:
        return False
    if keeper and keeper.address.loopback() and keeper.address.client.Order:
        return True
    note("the callers were not stopped at the database, because Proof Harness cannot stand in front of this one")
    return False


class Stage:
    """The application of a scenario and the world around it."""

    def __init__(self, plan, argv, library, base, keeper, after, front):
        self.plan, self.sequences, self.shared = plan, sequences(plan, after), None
        with ExitStack() as stack:
            self.world = stack.enter_context(World(plan, argv, library, base))
            self.live = stack.enter_context(ExitStack())  # Holds the application that all cases use.
            self.stack = stack.pop_all()
        self.start = partial(application, plan, argv, self.world, base, keeper, after, front)
        # An application whose time cannot be moved is watched for a moment, once. "quiet" does that after every case.
        self.quiet = seconds(plan.get("quiet", 0))
        self.moment = QUIET if self.world.serves and "quiet" not in plan else 0

    def case(self, inputs, choose=None, again=False):
        self.world.begin(inputs[:len(inputs) - self.sequences])
        if self.plan.get("reuse"):
            # Start with the first case, so a declared clock is already set.
            self.shared = self.shared or self.live.enter_context(self.start())
            return self.watched(self.shared, inputs, choose, again)
        with self.start() as observe:
            return self.watched(observe, inputs, choose)

    def watched(self, observe, inputs, choose, again=False):
        result = observe(inputs, choose)
        time.sleep(self.quiet)
        if not self.world.finish(again):
            time.sleep(self.moment)
            self.moment = 0
        self.world.answered()
        return result

    def renew(self):
        """Give the next case an application that nobody has called."""
        self.live.close()
        self.shared = None

    def stuck(self, exc):
        """The application does not end what it does, so the next case needs a new one."""
        self.live.__exit__(type(exc), exc, None)
        self.shared = None
        self.world.abandon()


def main(library, path, argv, after=None):
    path = Path(path)
    plugins.install(plugins.project())
    plan = scenario(path.read_bytes())
    together = ordered(plan)
    with ExitStack() as stack:
        stack.callback(plugged.finish)
        keeper = None
        if "database" in plan and plan["database"].get("engine") != "sqlite":
            keeper = stack.enter_context(sibling("databases").Keeper(plan["database"]))
        stored = plan.keys() & {"database", "schema", "reset"}
        require(not together or (keeper and keeper.address.loopback() if stored else plan.get("services")),
                "together orders the round trips to a database server on this machine and the calls to services, "
                "so it needs one of them, and cannot order the round trips to SQLite")
        front = after is not None and fronted(plan, keeper)
        stage = Stage(plan, argv, library, path.resolve().parent, keeper, after, front)
        stack.push(stage.stack)

        met = set()  # The pairs of actions that had an application of their own.
        asks = {name for name, steps in plan.get("actions", {}).items() if "http" in steps[0]}  # The others do not reach it.
        if after is not None:
            callers = sibling("callers")
            search = callers.Search(plan.get("reuse", False))

        def crowded(inputs):
            pairs = {frozenset((a[0], b[0])) for a in inputs[-2] for b in inputs[-1] if {a[0], b[0]} <= asks}
            new = not pairs <= met
            met.update(pairs)

            def run(meet, afresh):
                if afresh:
                    stage.renew()
                try:
                    return stage.case(inputs, meet)
                except callers.Stuck as exc:
                    stage.stuck(exc)
                    raise

            schedules, tried = search.row(run, inputs, new)
            return {"$threads": {"sampled": True, "tried": tried, "schedules": schedules}}

        known = {}  # The rows of this rule that the application has had, by their number, and the orders of each.

        def reply(row, inputs):
            again = bool(plan.get("reuse")) and row in known
            stage.world.cases.begin(row, again)
            stage.world.cases.meets = after is not None
            if after is not None:
                return crowded(inputs)
            if not together:
                known[row] = None
                return stage.case(inputs, again=again)
            bound = min(step.get("bound", 100) for step in together)
            orders, run = sibling("together"), partial(stage.case, inputs, again=again)
            if not again:
                results = orders.every_order(run, bound)
                known[row] = cycle([entry["order"] for entry in results])
                return {"$orders": results}
            # All its orders have run. A row that comes back only shows what other rows left behind.
            return {"$orders": [orders.one_order(run, next(known[row]), bound)]}

        rows, numbered, coverage = 0, False, Coverage(stage.sequences)
        for line in sys.stdin.buffer:
            batch = json.loads(line, parse_float=Number)
            if isinstance(batch, dict):
                stage.world.proves(batch)
                known.clear()
                numbered = True
                continue
            # Rows that nobody has announced come alone. Each is then known by what it holds.
            numbers = [row[0] if numbered else json.dumps(row, default=str) for row in batch]
            batch = [row[1:] for row in batch] if numbered else batch
            for inputs in batch:
                coverage.note(inputs)
            stage.world.expect([inputs[:len(inputs) - stage.sequences] for inputs in batch])
            outputs = list(map(reply, numbers, batch))
            rows += len(outputs)
            print(json.dumps(outputs, default=described, separators=(",", ":")), flush=True)
        stage.world.conclude()
    coverage.check()
    if together and rows:
        trips = sibling("together").Proxy.trips if keeper else sibling("together").Turns.calls
        require(trips, f"no group reached {'the database' if keeper else 'a service'} through the address the application was given")
    if after is not None and rows and not search.within:
        note("the callers were not stopped inside the application, but only where it asked a service or the database, so a race in its "
             "memory may have been missed. Prove its class too, with a threads rule of its own")
    require(not (front and rows) or sibling("together").Proxy.trips,
            "no caller reached the database through the address the application was given")


if __name__ == "__main__":
    try:
        after, options = None, sys.argv[1:]
        if options[0].startswith("--after="):
            after = json.loads(options.pop(0).removeprefix("--after="))
        main(options[0], options[1], options[2:], after)
    except Exception as exc:
        # The engine stops this process once it has the reason, so a person must see it first.
        print(f"HTTP scenario failed: {exc}", file=sys.stderr, flush=True)
        with suppress(OSError):
            print(json.dumps({"$error": str(exc)[:1000]}, separators=(",", ":")), flush=True)
        sys.exit(1)
