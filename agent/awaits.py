"""Run two callers of async methods as tasks on one event loop, in every order that the forced switches allow.

A task can only lose its turn where it really suspends. Time follows the same rule as for threads: it only passes when a
sleep or a time limit ends, a sleep may end at any later step, and so may a time limit that `may_expire` allows. The timers
of one caller end in the order of their times, also while another of its tasks could go on.
"""
import asyncio
import bisect
import contextvars
import os
import sys
from asyncio.futures import _set_result_unless_cancelled as _WAKE
from collections import deque, namedtuple

OWNER = contextvars.ContextVar("caller")
Timer = namedtuple("Timer", "due count handle limit starts")  # `limit` is None for a sleep.


class Loop(asyncio.BaseEventLoop):
    """An event loop whose explorer decides which caller goes on."""

    def __init__(self, explorer):
        super().__init__()
        self.explorer, self.own = explorer, ()
        self.own = frozenset(vars(self)) - {"_task_factory", "_exception_handler"}  # The others are the application's.

    def time(self):
        return self.explorer.clock()

    def call_soon(self, callback, *args, context=None):
        handle = asyncio.Handle(callback, args, self, context)
        self.explorer.owner(handle).queue.append(handle)
        return handle

    call_soon_threadsafe = call_soon

    def call_at(self, when, callback, *args, context=None):
        handle = asyncio.TimerHandle(when, callback, args, self, context)
        owner, delay = self.explorer.owner(handle), max(0, when - self.time())
        self.explorer.timers += 1
        bisect.insort(owner.timers, Timer(self.explorer.later(delay), self.explorer.timers, handle,
                                          None if callback is _WAKE else delay, self.explorer.starts))
        return handle

    def call_later(self, delay, callback, *args, context=None):
        return self.call_at(self.time() + delay, callback, *args, context=context)

    def _timer_handle_cancelled(self, handle):
        pass

    def call_exception_handler(self, context):
        pass  # What the caller awaits still raises it.


def _outside(self, *_, **__):
    self.explorer.fault("the application uses a thread, the network or a process from its event loop, which a threads "
                        "rule cannot control")


for _name in dir(asyncio.AbstractEventLoop):
    if _name.startswith(("sock_", "subprocess_", "connect_", "add_", "remove_", "create_", "send", "start_", "getaddr",
                         "getname", "run_in_")) and _name not in ("create_task", "create_future"):
        setattr(Loop, _name, _outside)


def explorer(schedules):
    class Tasks(schedules.Explorer):
        awaits = True
        unseen = "what the installed package {} keeps between calls was not read, so a race in its first use can be missed"
        loop = None  # One for the application, as in reality. Its locks belong to the first loop that they meet.
        reader = None
        starts = timers = 0  # Calls that began, and timers.

        def points(self, code, frame):
            """Only a suspension can hand over, so no instruction needs a report."""
            if id(code) not in self.known:
                self.known[id(code)] = code
                file = self.maker(code.co_filename, frame)
                if not self.inside(file):
                    self.outside(file)
            return {}

        def learn(self):
            """Nothing."""

        def owner(self, handle):
            return self.reader or handle._context.get(OWNER, self.now)

        # What the application calls.

        def wait(self, lock, limit):
            if self.stopping:
                raise schedules.Stopped
            if limit is not None:
                self.pass_until(self.later(limit))
                return False
            if self.now in (None, self.reader):
                raise schedules.Stopped("a lock that is never released")
            self.stuck = f"{self.now.name} blocks the event loop at {self.line(sys._getframe(1))} for a lock that is held"
            self.stop()

        def sleep(self, seconds):
            """The whole event loop waits."""
            if seconds < 0:
                raise ValueError("sleep length must be non-negative")
            self.pass_until(self.later(seconds))

        # Turns.

        def line(self, frame):
            """The innermost line of the application on this stack."""
            while frame is not None and not self.inside(frame.f_code.co_filename):
                frame = frame.f_back
            return f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}" if frame else "its start"

        def place(self, me):
            """The line of the application where this caller is suspended."""
            work, place = me.task.get_coro(), "its next call"
            while work is not None:
                frame = getattr(work, "cr_frame", None) or getattr(work, "gi_frame", None)
                if frame is not None and self.inside(frame.f_code.co_filename):
                    place = f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}"
                work = getattr(work, "cr_await", None) or getattr(work, "gi_yieldfrom", None)
            return place

        async def follow(self, me, calls):
            for index, call in enumerate(calls):
                if index:
                    await asyncio.sleep(0)  # The other caller may go between two calls.
                self.history.append(me.name)
                me.begun = True
                self.starts += 1
                me.replies.append(await call(me))
                self.history.append(me.name.lower())
                me.begun = False
            me.ended = True

        def fresh(self, me):
            me.queue, me.timers, me.turned = deque(), [], False

        def refresh(self, me):
            """What this caller can do next. A timer whose time has passed is ready behind what already was."""
            while me.queue and me.queue[0]._cancelled:
                me.queue.popleft()
            me.timers = [timer for timer in me.timers if not timer.handle._cancelled]
            while me.timers and me.timers[0].due <= self.passed:
                me.queue.append(me.timers.pop(0).handle)
            first = None if me.queue or not me.timers else me.timers[0]
            me.due = first and first.due
            me.limit = first and first.limit
            me.raced = bool(first) and first.starts != self.starts
            me.sleeps = not me.queue and any(timer.limit is None for timer in me.timers)

        def ready(self, me):
            """Whether it can go on without a time limit that runs out."""
            return bool(me.queue or me.sleeps)

        def may(self, me, other):
            """Whether the time limit of this waiting caller can run out although the other one can go on."""
            if me.limit and me.limit >= schedules.LONG:
                me.place = self.place(me)
            return not me.sleeps and self.may_expire(me, other)

        def fire(self, me):
            """Its next timer ends."""
            self.pass_until(me.timers[0].due)

        def race(self, works):
            self.reader = None
            self.loop = self.loop or Loop(self)
            for me in self.callers:
                self.fresh(me)
            for me, calls in zip(self.callers, works):
                context = contextvars.copy_context()
                context.run(OWNER.set, me)
                me.task = context.run(self.loop.create_task, self.follow(me, calls))
            self.turns()
            for me in self.callers:
                if me.task.done() and not me.task.cancelled() and (failed := me.task.exception()) and not self.stopping:
                    self.broken = self.broken or f"{type(failed).__name__}: {failed}"
            if not self.stopping and not all(me.ended for me in self.callers):
                waits = [f"{me.name} waits at {self.place(me)}" for me in self.callers if not me.ended]
                ended = [f"{me.name} ended" for me in self.callers if me.ended]
                self.stuck = " and ".join(waits + ended) + ", and nothing can wake " + ("it" if ended else "them")
            if self.stopping or self.stuck:
                self.discard()

        def turns(self):
            """Run what is ready until nothing is."""
            asyncio._set_running_loop(self.loop)
            if not schedules.MONITORING:
                sys.settrace(self.trace_call)
            try:
                while not self.stopping:
                    me = self.now
                    self.refresh(me)
                    if me is self.reader:  # There is nothing to choose.
                        if not me.queue:
                            if not me.timers:
                                return
                            self.fire(me)
                            continue
                    else:
                        other = self.other(me)
                        self.refresh(other)
                        if not me.queue:
                            if me.turned and me.timers:
                                self.fire(me)
                            elif not self.suspend(me, other):
                                return
                            continue
                        me.place = self.place(me)
                        if me.timers and (me.timers[0].limit is None or me.timers[0].limit < schedules.LONG):
                            index = self.step(me, "time")
                            self.free.append(index)
                            if index in self.forced:
                                self.force(me, me, index)
                                self.fire(me)
                                continue
                        index = self.step(me, me.place)
                        if not me.idle and (self.ready(other) or self.may(other, me)):
                            self.free.append(index)
                            if index in self.forced:
                                self.force(me, other, index)
                                self.turn(other)
                                continue
                        me.idle = me.turned = False
                    me.queue.popleft()._run()
            except schedules.Stopped:
                pass
            finally:
                sys.settrace(None)
                asyncio._set_running_loop(None)

        def suspend(self, me, other):
            """This caller waits. False when nothing can go on."""
            if me.sleeps and self.ready(other):
                over = True
            elif me.due is None:
                if not self.ready(other) and other.due is None:
                    return False
                over = True
            elif self.ready(other):
                over = self.choose(me, True, self.may(me, other))
            elif other.due is None:
                over = False
            else:
                over = other.due <= me.due
                over = self.choose(me, over, me.sleeps or self.may(me, other) if over else self.may(other, me))
            self.turn(other if over else me, over and not me.sleeps)
            return True

        def turn(self, me, idle=True):
            """Its queue goes on, or its next timer ends."""
            self.now, me.turned, me.idle = me, True, idle and bool(me.queue)

        def finish(self, work):
            """Run the reads after both callers on the same loop."""
            self.now = self.reader = schedules.Caller("after")
            self.fresh(self.reader)
            context = contextvars.copy_context()
            task = context.run(self.loop.create_task, work)
            self.turns()
            self.now = self.reader = None
            self.check()
            if not task.done():
                self.discard()
                raise schedules.Stopped("something that never happens")
            self.discard()
            return task.result()

        def discard(self):
            """Close what is still suspended without letting it run on."""
            self.stopping = True
            for task in asyncio.all_tasks(self.loop):
                task._log_destroy_pending = False
                try:
                    task.get_coro().close()
                except BaseException:
                    pass  # It awaited while it was closed.
            for me in self.callers:  # What a caller kept alive must not look like the application's.
                me.task = None
                self.fresh(me)
    return Tasks()
