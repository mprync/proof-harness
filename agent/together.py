"""Run groups of steps at once, in every order of their round trips to the database and to services.

A proxy stands between the application and its database, and Proof Harness plays its services. Each new request is
held until its group has the turn, so exactly one group moves at a time and every order can be repeated.
"""
from collections import deque
import socket
import struct
from threading import Condition, Thread
import time

if __package__:
    from .db_inside import Inside
    from .db_wire import DatabaseError, need
else:
    from db_inside import Inside
    from db_wire import DatabaseError, need

STALLED = 20  # Longer than any server needs to find a deadlock.
QUIET = 0.01  # Time for an application to finish with its connection after it has answered.
UNREADABLE = ValueError, LookupError, struct.error  # What a reader raises for a message it does not know.
AT_ONCE = "the application used the database or a service outside the ordered requests or sent two round trips at once"


class Link:
    """One connection from the application, with the group that last used it."""

    def __init__(self, client, server, reader):
        self.client, self.server, self.reader = client, server, reader
        self.owner, self.asking, self.used, self.ended = None, False, False, 0
        self.queue, self.blind = deque(), False
        self.named = False  # Whether it has named the database of the scenario. See db_asked.py.
        self.trip = []  # The statements of the round trip that has begun.


class Group:
    def __init__(self, work):
        self.work, self.thread, self.result, self.error = work, None, None, None
        self.trips = []         # The kinds of its round trips. Only time decides which of two groups that go on together asks first.
        self.held = None        # The connection whose request, the framed request or the stop that waits for a turn.
        self.asked = None       # The framed request that the server is answering.
        self.refused = 0        # Answers that turned it down since another group moved.
        self.free = False       # A turn that the next request may use at once.
        self.waiting = False    # The database made it wait for a lock.
        self.answered = False   # The answer to a waiting request has arrived.
        self.finished = self.done = False


class Stop:
    """Where a group waits for its turn outside the database: the next "step", a "call" to a service or its "answer"."""

    def __init__(self, what):
        self.what = what

    @staticmethod
    def at(group, what):
        return isinstance(group.held, Stop) and group.held.what == what


def proxy(address, database, retries=None):
    order = address.client.Order
    need(order, f"together cannot order the requests of {address.engine}")
    framed = hasattr(order, "requests")
    need(retries is None or framed, f"{address.engine} makes a request wait for a lock, so together needs no retries")
    return (FramedProxy if framed else Proxy)(address, database, retries)


class Turns:
    """Lets one group at a time go on to its next round trip. Without a database, only calls to services are ordered."""
    links = ()
    calls = 0  # To services, in this process.

    def __init__(self):
        self.turn, self.running, self.latest, self.active, self.problem = Condition(), None, None, False, None
        self.changes, self.last = 0, 0.0
        self.groups = []

    def close(self):
        with self.turn:
            self.release()

    def moved(self):
        self.changes += 1
        self.last = time.monotonic()
        self.turn.notify_all()

    def call(self, kind, serve):
        """Serve a call when its group has the turn. What the other groups do before the answer arrives is up to `choose`."""
        with self.turn:
            Turns.calls += 1
            group = self.stop("call", kind)
        reply = serve()
        with self.turn:
            if self.active:
                self.hold(group, Stop("answer"))
        return reply

    def step(self):
        """Let other groups go on between two requests of one group."""
        with self.turn:
            self.stop("step", "step")

    def stop(self, what, kind):
        self.moved()
        group = self.running
        if group:
            group.free = False  # Other groups may use what the application did up to here.
        self.arrive(Stop(what), kind)
        return group

    def arrive(self, request, kind):
        group = self.running
        if group is None or group.held or group.asked:
            self.fail(AT_ONCE)
            return
        group.trips.append(kind)
        if group.free:
            group.free = False
            return
        self.hold(group, request)

    def hold(self, group, request):
        group.held = request
        self.moved()
        self.turn.wait_for(lambda: group.held is not request)

    def locked(self):
        """How many connections wait for a lock in the database."""
        return 0

    def fail(self, problem):
        self.problem = self.problem or problem
        self.release()

    def release(self):
        """Let everything through, so nothing is left waiting when a run ends."""
        self.active = False
        for group in self.groups:
            group.held, group.waiting = None, False
        self.turn.notify_all()

    def run(self, works, choose):
        """Do each work in its own thread. `choose` picks which group makes the next round trip."""
        self.groups = groups = [Group(work) for work in works]
        with self.turn:
            self.problem, self.running, self.latest, self.active = None, None, None, True
            for link in self.links:
                link.owner = None
        try:
            while True:
                self.converge()
                ready = self.ready()
                if not ready:
                    break
                group = groups[choose(ready, tuple(tuple(group.trips) for group in groups))]
                with self.turn:
                    self.running, group.free = group, group.held is None
                    self.latest = group
                    self.grant(group)
                    self.moved()
                if group.thread is None:
                    group.thread = Thread(target=self.work, args=(group,), daemon=True)
                    group.thread.start()
                self.settle(group)
        finally:
            with self.turn:
                self.release()
            for group in groups:
                if group.thread:
                    group.thread.join(STALLED)
        return [group.result for group in groups]

    def ready(self):
        ready = [i for i, g in enumerate(self.groups) if not g.done and not g.waiting]
        if not self.latest or not Stop.at(self.latest, "answer"):
            return ready
        # Only another service can tell when this one was served, so what other groups do in between is tried before it.
        return [i for i in ready if self.groups[i] is self.latest or Stop.at(self.groups[i], "call")]

    def grant(self, group):
        """Let the request that waits for this turn through."""
        group.held = None

    def work(self, group):
        try:
            group.result = group.work()
        except Exception as exc:
            group.error = exc
        with self.turn:
            group.finished = True
            self.moved()

    def blocked(self):
        return [g for g in self.groups if g.waiting and not g.answered]

    def paused(self, group):
        need(not self.problem, self.problem)
        quiet = time.monotonic() - self.last >= QUIET
        if group.held:
            # Code that calls two services at once sends the second on another connection, a moment later.
            return quiet or not isinstance(group.held, Stop) or Stop.at(group, "answer")
        # Work after the response, such as a late commit, still belongs to this group.
        if group.finished and not group.asked and quiet \
                and not any(link.owner is group and link.reader.open for link in self.links):
            if group.error:
                raise group.error
            group.done = True
        return group.done

    def waits(self, problem):
        need(time.monotonic() - self.last < STALLED, problem)

    def settle(self, group):
        """Wait until the running group asks for its next round trip, ends or waits for a lock."""
        while True:
            with self.turn:
                if self.paused(group):
                    break
                if self.turn.wait(QUIET):
                    continue
                if group.finished:
                    self.waits("the application left a transaction open after its response")
                    continue
                before, blocked = self.changes, len(self.blocked())
            waiting = self.locked()
            with self.turn:
                if before == self.changes and waiting > blocked:
                    group.waiting, group.answered = True, False
                    break
                self.waits("a group stopped inside the application: it waits for another group, "
                           "but not in the database")
        self.running = None

    def converge(self):
        """Finish requests whose lock has been freed before choosing the next round trip."""
        while any(g.waiting for g in self.groups):
            with self.turn:
                need(not self.problem, self.problem)
                group = next((g for g in self.groups if g.waiting and g.answered), None)
                if group:
                    self.running, group.waiting = group, False
                    self.moved()
                before, blocked = self.changes, len(self.blocked())
            if group:
                self.settle(group)
                continue
            waiting = self.locked()
            with self.turn:
                if before != self.changes:
                    continue
                if waiting == blocked and any(not g.done and not g.waiting for g in self.groups):
                    return
                self.waits("every group waits for a lock and the database did not end the wait")
                self.turn.wait(QUIET)


class Proxy(Turns):
    trips = 0  # In this process, to prove that the application used the address it was given.

    def __init__(self, address, database, retries=None):
        super().__init__()
        self.address, self.database, self.retries, self.links = address, database, retries, set()
        self.inside, self.explored = Inside(address.client), False
        self.stops = None  # Told of everything that passes when nobody takes turns. See callers.py.
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        Thread(target=self.accept, daemon=True).start()

    def close(self):
        if self.explored:
            self.inside.tell(self.database.observe())
        self.listener.close()
        with self.turn:
            self.release()
            links = list(self.links)
        for link in links:
            for end in (link.client, link.server):
                try:
                    end.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def accept(self):
        while True:
            try:
                client = self.listener.accept()[0]
            except OSError:
                return
            try:
                server = socket.create_connection((self.address.host, self.address.port), 20)
            except OSError:
                client.close()
                continue
            for end in (client, server):
                end.settimeout(None)
                end.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            link = Link(client, server, self.address.client.Order())
            with self.turn:
                self.links.add(link)
            for pump in (self.requests, self.answers):
                Thread(target=self.carry, args=(pump, link), daemon=True).start()

    def carry(self, pump, link):
        source, target = (link.client, link.server) if pump == self.requests else (link.server, link.client)
        try:
            while data := source.recv(65536):
                if self.stops:
                    Proxy.trips += 1
                    self.stops.pass_by("a request to the database" if source is link.client else "an answer of the database")
                pump(link, data)
            target.shutdown(socket.SHUT_WR)
        except OSError:
            for end in (source, target):
                try:
                    end.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        finally:
            with self.turn:
                self.moved()
                link.ended += 1
                if link.ended == 2:
                    self.links.discard(link)
                    link.client.close()
                    link.server.close()

    def requests(self, link, data):
        reply = link.reader.intercept(data)
        if reply:
            link.client.sendall(reply)
            return
        with self.turn:
            self.moved()
            # More bytes before any answer belong to the same round trip.
            begins = not link.asking and not link.reader.harmless(data)
            if link.reader.ready:
                self.look(link, data, begins)
            if link.reader.ready and begins:
                link.asking = True
                if self.active:
                    link.owner = self.running
                    Proxy.trips += 1
                    self.arrive(link, link.reader.kind(data) or link.used)
                link.used = True
        link.server.sendall(data)

    def look(self, link, data, begins):
        try:
            now, later = link.reader.texts(data)
        except UNREADABLE as exc:
            self.inside.add(str(exc) if type(exc) is ValueError else "requests that it cannot read")
            return
        link.trip = [*(() if begins else link.trip), *now]
        if self.active:
            self.inside.saw(link.trip)
        for text in later:
            self.inside.saw([text])

    def run(self, works, choose):
        self.explored = True
        return super().run(works, choose)

    def answers(self, link, data):
        data = link.reader.answer(data)
        with self.turn:
            link.asking = False
            self.moved()
            group = link.owner
            if group and group.waiting:
                group.answered = True
                self.turn.wait_for(lambda: not group.waiting)
        if data:
            link.client.sendall(data)

    def locked(self):
        return self.database.observe().waiting()


class FramedProxy(Proxy):
    """Orders whole requests, for engines whose clients send several at once (see db_store.Frames).

    Commands that a client sends together over one connection still take effect one after another, so each is
    a round trip of its own."""

    unreadable = None

    def requests(self, link, data):
        with self.turn:
            self.moved()
            link.reader.idle = not self.active
            if link.blind:
                link.server.sendall(data)
                return
            try:
                for request in link.reader.requests(data):
                    self.arrive(link, request)
            except UNREADABLE as exc:
                self.lose(link, exc)
                link.server.sendall(link.reader.asked)
                return
            reply, link.reader.reply = link.reader.reply, None
        if reply:
            link.client.sendall(reply)

    def lose(self, link, problem):
        """From now on pass everything on. The next run together says why it cannot be ordered."""
        self.unreadable = str(problem) if isinstance(problem, DatabaseError) else "together could not read a message"
        link.blind = True
        self.fail(self.unreadable)

    def arrive(self, link, request):
        if (self.active or request.kind is None) and (several := vars(request).get("several")):
            self.inside.add(several)
        if self.active and request.kind is not None:
            pending = [other for other in (*link.reader.sent, *link.queue) if other.group and other is not request]
            # The rest of one long message can arrive after its first request was held.
            request.group = self.running or (pending[-1].group if pending and not link.reader.SHARED else None)
            if request.group is None or link.reader.SHARED and (request.group.held or request.group.asked):
                self.fail(AT_ONCE)
            elif any(other.group is not request.group for other in pending) and not link.reader.SHARED:
                self.fail("two groups use one connection at once, and its answers must keep the order of its requests: "
                          "make the application use a connection for each request")
        link.queue.append(request)
        self.advance(link)

    def advance(self, link):
        """Send what may go now, and hold the first request of each group until it has a turn."""
        for request in list(link.queue):
            group = request.group if self.active else None
            if group and not self.turns(link, request, group):
                if link.reader.SHARED and self.active:
                    continue
                return
            link.queue.remove(request)
            link.server.sendall(request.data)

    def turns(self, link, request, group):
        """True if this request may go now."""
        if group.held is request or group.asked and group.asked.link is link:
            return False
        if group.held or group.asked:
            self.fail(AT_ONCE)
            return False
        link.owner, request.link = group, link
        group.trips.append(request.kind)
        Proxy.trips += 1
        if group.free:
            group.free, group.asked = False, request
            return True
        group.held = request
        self.moved()
        return False

    def grant(self, group):
        for other in self.groups:
            if other is not group:
                other.refused = 0
        request, group.held = group.held, None
        if request and not isinstance(request, Stop):
            group.asked = request
            request.link.queue.remove(request)
            request.link.server.sendall(request.data)

    def ready(self):
        """Leave out a group that would only be refused again, as long as another one can move."""
        ready = super().ready()
        moving = [i for i in ready if self.retries is None or self.groups[i].refused < self.retries]
        return moving or ready

    def answers(self, link, data):
        with self.turn:
            self.moved()
            found = []
            try:
                found += [(data, None, False)] if link.blind else link.reader.answers(data)
            except UNREADABLE as exc:
                self.lose(link, exc)
                found.append((link.reader.told, None, False))
        for answer, request, refused in found:
            with self.turn:
                group = request and request.group
                if group and group.asked is request:
                    group.asked = None
                    group.refused += refused
                    if group.waiting:
                        group.answered = True
                        self.moved()
                        self.turn.wait_for(lambda: not group.waiting)
            link.client.sendall(answer)
            with self.turn:
                self.advance(link)

    def release(self):
        super().release()
        for group in self.groups:
            group.asked = None
        for link in self.links:
            try:
                self.advance(link)
            except OSError:
                pass

    def run(self, works, choose):
        need(not self.unreadable, self.unreadable)
        return super().run(works, choose)


def every_order(run, bound):
    """Repeat run(choose) until every order of round trips has been seen."""
    early = []
    for _ in range(6):
        results, repeated = explore(run, bound)
        if repeated:
            # Each earlier run really happened, so a result that no order gave again still counts.
            seen, kept = {repr(entry["result"]) for entry in results}, []
            for entry in early:
                if (shown := repr(entry["result"])) not in seen:
                    seen.add(shown)
                    kept.append(entry)
            return kept + results
        # A new connection or an empty cache causes extra work once. Start again now that both are warm.
        early += results
    need(False, "the application did not repeat the same database round trips for the same order")


def one_order(run, order, bound):
    """Run one order again. Groups that are ready at other moments than before take the first turn that fits."""
    turns = []

    def choose(ready, history):
        need(len(turns) < bound, f"a case needs more than {bound} round trips")
        wanted = ord(order[len(turns)]) - 65 if len(turns) < len(order) else None
        turns.append(wanted if wanted in ready else ready[0])
        return turns[-1]

    result = run(choose)
    return {"order": "".join(chr(65 + turn) for turn in turns), "result": result}


def explore(run, bound):
    """Every result, and whether the application repeated the round trips of each earlier run."""
    plan, results = [], []

    def within(count):
        need(count <= bound, f"a case needs more than {bound} orders or round trips: raise "
                             '"bound" or do less in each group')

    while True:
        trace, repeated = [], True

        def choose(ready, history):
            nonlocal repeated
            at = len(trace)
            # Skipping an order because an earlier run did extra work would be a false pass.
            repeated = repeated and (at >= len(plan) or plan[at][1:] == (ready, history))
            # Every round trip adds at least one order, so an application that polls also ends here.
            within(at + 1)
            pick = plan[at][0] if repeated and at < len(plan) else 0
            trace.append((pick, ready, history))
            return ready[pick]

        def order():
            return "".join(chr(65 + ready[pick]) for pick, ready, _ in trace)

        within(len(results) + 1)
        try:
            result = run(choose)
        except Exception as exc:
            raise ValueError(f"order {order()}: {exc}") from exc
        results.append({"order": order(), "result": result})
        if not repeated or len(trace) < len(plan):
            return results, False
        while trace and trace[-1][0] == len(trace[-1][1]) - 1:
            trace.pop()
        if not trace:
            return results, True
        plan = [*trace[:-1], (trace[-1][0] + 1, *trace[-1][1:])]
