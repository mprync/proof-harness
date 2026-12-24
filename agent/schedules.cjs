"use strict";

// Run two callers of one object's async methods in every order that a bounded number of forced switches allows, and in
// the orders that Node itself gives when one call begins at any step of the other.
//
// JavaScript only loses its turn where it awaits. So every promise reaction, timer and queued callback of a caller waits
// here until its turn comes, and everything that follows from it without waiting has happened before the next turn. No
// time passes until a timer ends.
//
// Every schedule starts from one of the states that the application's data can be in. A state is brought back by loading
// the application again and repeating what led there.
const { AsyncLocalStorage, AsyncResource, asyncWrapProviders, createHook } = require("node:async_hooks");
const { builtinModules, registerHooks, syncBuiltinESMExports } = require("node:module");
const { basename, sep } = require("node:path");
const { performance } = require("node:perf_hooks");
const { fileURLToPath, pathToFileURL } = require("node:url");
const { inspect, promisify } = require("node:util");
const { isModuleNamespaceObject, isPromise } = require("node:util/types");
const { promiseHooks, serialize } = require("node:v8");
const timers = require("node:timers");
const later = require("node:timers/promises");
const { Worker } = require("node:worker_threads");
const { FIXED, Walk, builtins, connect, elsewhere, equal, origin, ours, reset, OWN } = require("./kept.cjs");

const MOST = 200_000; // Schedules for one row, from one start.
const POINTS = 100_000; // Points in one schedule.
const STATES = 8; // Of the application's data.
const CERTAIN = 3; // Times that a state is seen to come back the same.
const STARTS = 100; // Steps of one call at which the other one begins, in Node's own order.
const LONG = 1000; // Milliseconds. A shorter timer is a sleep, and any other a time limit.
const TURN = 15; // Seconds that code may run without waiting for anything.
const QUIET = 50; // Milliseconds for work outside the application to end before a deadlock is certain.
const native = {
  then: Promise.prototype.then, resolve: Promise.resolve, tick: process.nextTick, microtask: queueMicrotask, wait: Atomics.wait,
  setTimeout, setInterval, setImmediate, clearTimeout, clearInterval, clearImmediate,
};
const owner = new AsyncLocalStorage(); // The caller that the running code belongs to.

let explorer; // While schedules run.
let own = 0; // Inside this file's own use of a promise.
let settled; // The promise that settled last.
let created; // The promise made last.
let gated = false; // Whether the promise being awaited waits for a turn.
let begun; // The timers that the application started while it was loaded first.

// Time stands still until a timer ends, but two readings differ, as in reality. Every start is a whole second.
const BEGAN = Math.ceil(Date.now() / 1000) * 1000;
const clock = { since: BEGAN, passed: 0, reads: 0, chance: 0 };
const now = () => clock.since + clock.passed + ++clock.reads / 1000;
const whole = () => (Math.floor((clock.since + clock.passed) / 1000) + 1) * 1000; // The next second.
const set = ({ since, chance }) => Object.assign(clock, { since, chance, passed: 0, reads: 0 });

// Register with a promise directly, for a reaction that needs no turn.
function react(promise, kept, broken) {
  own++;
  try {
    return native.then.call(promise, kept, broken);
  } finally {
    own--;
  }
}

// A schedule cannot be unwound, so anything that a threads rule cannot explore ends the process by name.
function fault(reason) {
  console.error(reason);
  process.exit(1);
}

const frames = (_, stack) => stack;

function stack(skip, limit) {
  const { prepareStackTrace, stackTraceLimit } = Error;
  const at = {};
  Error.stackTraceLimit = limit;
  Error.prepareStackTrace = frames;
  Error.captureStackTrace(at, skip);
  const found = at.stack;
  Error.prepareStackTrace = prepareStackTrace;
  Error.stackTraceLimit = stackTraceLimit;
  return found;
}

// The innermost line of the application on this stack. It is nearly always at the top, and a whole stack takes a while.
function line(skip) {
  for (const limit of [1, 12]) {
    for (const frame of stack(skip, limit)) {
      const file = frame.getFileName();
      if (file && ours(file)) {
        return `${basename(file.startsWith("file:") ? fileURLToPath(file) : file)}:${frame.getLineNumber()}:${frame.getColumnNumber()}`;
      }
      if (file !== __filename && file?.startsWith(__dirname)) return "a library"; // The call itself waits.
    }
  }
  return "a library";
}

const shown = place => place.replace(/(:\d+):\d+$/, "$1"); // Without the column.

// One of the two callers within one schedule.
class Caller {
  constructor(name, schedule) {
    Object.assign(this, { name, schedule, queue: [], timers: [], replies: [], ended: false, begun: false, idle: false, turned: false });
    this.waits = new Map(); // Each promise it waits for, with the line that does.
  }

  // Look at what it can do next. A timer whose time has passed is ready behind what already was.
  refresh(starts) {
    while (this.timers[0]?.due <= clock.passed) this.queue.push(this.timers.shift().ring());
    const first = this.queue.length ? undefined : this.timers[0];
    Object.assign(this, { due: first?.due, limit: first?.limit, raced: first !== undefined && first.starts !== starts });
    this.sleeps = first !== undefined && this.timers.some(({ limit }) => limit === undefined);
  }

  // Whether it can go on without a time limit that runs out.
  get ready() {
    return this.queue.length > 0 || this.sleeps;
  }

  get place() {
    for (const [promise, place] of this.waits) if (/<pending>/.test(inspect(promise, { depth: 0 }))) return shown(place);
    return "something that never happens";
  }
}

// What setTimeout and its kind return.
class Timer {
  constructor(delay, repeats, run, place) {
    this.wait = delay === undefined ? 1 / 1024 : delay >= 1 && delay < 2 ** 31 ? Math.trunc(delay) : 1; // An immediate comes first, and adds up exactly.
    Object.assign(this, { repeats, run, of: owner.getStore(), place, inside: new AsyncResource("PROOF_HARNESS") });
    this.begin();
  }

  begin() {
    const me = explorer.runner(this.of);
    this.due = clock.passed + this.wait;
    this.limit = this.wait < LONG ? undefined : this.wait;
    this.starts = explorer.starts;
    this.order = ++explorer.made;
    this.me = me;
    const after = me.timers.findIndex(timer => timer.due > this.due);
    me.timers.splice(after < 0 ? me.timers.length : after, 0, this);
    return this;
  }

  refresh() {
    return this.close().begin();
  }

  // As in Node, it does not even ring when its time has passed already.
  close() {
    this.me.timers = this.me.timers.filter(timer => timer !== this);
    this.me.queue = this.me.queue.filter(({ timer }) => timer !== this);
    return this;
  }

  ring() {
    if (this.repeats && explorer.callers.some(me => !me.ended)) this.begin();
    return { timer: this, place: this.place, run: () => this.inside.runInAsyncScope(this.run) };
  }

  ref() { return this; }
  unref() { return this; }
  hasRef() { return true; }
  [Symbol.toPrimitive]() { return this.id ??= Timer.known.push(this); }
  [Symbol.dispose ?? Symbol()]() { this.close(); }
}
Timer.known = [];

function start(delay, repeats, run, skip) {
  if (typeof run !== "function") throw new TypeError("a timer needs a function to call");
  return new Timer(delay, repeats, run, line(skip));
}

function stop(timer, otherwise) {
  const found = typeof timer === "object" ? timer : Timer.known[timer - 1];
  if (found instanceof Timer) found.close();
  else otherwise(timer);
}

const timed = () => explorer && !own ? owner.getStore() : undefined; // Whose timers these are.
const active = () => explorer?.free ? undefined : timed(); // Whose turn has to come first.

function queued(otherwise) {
  return function waiting(run, ...args) {
    const me = active();
    if (!me || typeof run !== "function") return otherwise.call(this, run, ...args);
    const inside = new AsyncResource("PROOF_HARNESS");
    explorer.runner(me).queue.push({ place: line(waiting), run: () => inside.runInAsyncScope(run, undefined, ...args) });
  };
}

const addons = new Set();
const { dlopen } = process;
process.dlopen = function (module, file, ...flags) {
  addons.add(file);
  return dlopen.call(this, module, file, ...flags);
};

class Again extends Error {} // The application cannot be loaded again.
const DEEPER = new Error(); // It keeps something on Node's own objects.
const ASTRAY = new Error(); // Something that nobody read made a schedule take another way.

// A state of the application's data, and the schedules that lead there from a new application.
class State {
  constructor(path) {
    Object.assign(this, { path, data: undefined, clock: undefined, met: 0, rows: new Set() });
  }
}

class Schedules {
  constructor(switches, application, begin, note) {
    Object.assign(this, { switches, application, begin, note, strict: true, ran: 0, starts: 0, made: 0, free: false, loading: false });
    this.certain = new Set(); // Deadlocks that nothing outside ended.
    this.pending = new Map(); // Work outside that a caller may wait for.
    this.zipped = new Set();
    this.states = [new State([])]; // None when the application cannot be loaded again.
    this.usual = this.loaded = undefined; // What the application holds when it is loaded: the first time, and this time.
    this.steady = undefined; // Whether that is always the same.
    this.at = undefined; // The state that the application is in, if it is a known one.
    this.full = this.blind = this.deep = false; // Too many states, data that cannot be read, and whether to read everything.
    this.changed = new Set(); // The names of the data that calls changed.
    this.inspector = connect();
    this.inspector.follow();
    this.guard();
  }

  // End the process when code never waits. It holds the only thread, so another one has to watch.
  guard() {
    this.turn = new Int32Array(new SharedArrayBuffer(4)); // Even while no application runs.
    new Worker(`const { workerData: turn } = require("node:worker_threads");
      let seen, since;
      setInterval(() => {
        const now = Atomics.load(turn, 0);
        if (now % 2 === 0 || now !== seen) [seen, since] = [now, Date.now()];
        else if (Date.now() - since > ${TURN * 1000}) {
          require("node:fs").writeSync(2, "the application ran for ${TURN} seconds without waiting for anything, so nothing else could go on\\n");
          process.kill(process.pid, "SIGKILL");
        }
      }, 500);`, { eval: true, workerData: this.turn, stdout: true, stderr: true }).unref();
  }

  // Run a part of the application, which goes on until it waits.
  watched(run) {
    Atomics.add(this.turn, 0, 1);
    try {
      return run();
    } finally {
      native.microtask(() => native.tick.call(process, () => Atomics.add(this.turn, 0, 1)));
    }
  }

  // Work that a new object started belongs to whoever has the turn. Work of an earlier schedule goes nowhere.
  runner(me) {
    if (this.callers.includes(me)) return me;
    return me.schedule === this.ran ? this.now : me;
  }

  // Something that another caller may notice comes next.
  step(me, place) {
    const index = this.path.length;
    if (index >= POINTS) fault(`a call did not end within ${POINTS} steps`);
    const point = `${me.name} ${place}`;
    if (this.strict && index < this.shared && this.parent[index] !== point) this.stray();
    this.path.push(point);
    return index;
  }

  // This schedule took another way than the one it came from. An installed package may have kept something that nobody
  // read. Then the application is loaded again for every schedule. This one cannot be stopped, so it goes on to its end.
  stray() {
    this.application.entered(this.note);
    if (!this.states || this.blind || !this.application.told.size) {
      fault("the application did not take the same path twice, so its schedules cannot be repeated");
    }
    this.strict = false;
    this.blind = true;
  }

  other(me) {
    return this.callers[me === this.callers[0] ? 1 : 0];
  }

  // Whether the schedule leaves its usual way at this point, where it could.
  forces(me, place, index, next) {
    this.points.push(index);
    if (!this.forced.includes(index)) return false;
    if (!this.names.length && me.name !== this.last) this.names.push(this.last); // It waited or ended before this.
    this.names.push(`${me.name} to ${shown(place)} (${index})`);
    this.last = next.name;
    this.left--;
    return true;
  }

  // A plain value cannot keep its caller waiting. As in Node, what the other caller had ready goes first, a step for each.
  plain(me) {
    if (this.free || this.callers.length < 2 || !this.callers.includes(me)) return;
    const other = this.other(me);
    other.refresh(this.starts);
    if (!other.queue.length) return;
    const place = line(this.hook);
    for (let count = other.queue.length; count > 0; count--) {
      if (!this.forces(me, place, this.step(me, place), other)) return;
      this.names.push(`${other.name} for one step`);
      this.last = me.name;
      const item = other.queue.shift();
      own++;
      if (item.settles) item.run();
      else native.microtask(item.run);
      own--;
    }
  }

  // Whether the time limit of this waiting caller can run out although the other one can go on.
  may(me, other) {
    if (me.due === undefined || me.sleeps) return false;
    if (me.limit < LONG || me.due <= clock.passed || me.raced || !other.begun || other.due !== undefined && me.due <= other.due) return true;
    this.note(`the time limit of ${me.limit / 1000} s at ${shown(me.timers[0].place)} was taken to be longer than the other caller needs for its steps`);
    return false;
  }

  // Whether to hand over. When both callers can go on, the other way costs a forced switch.
  choose(me, over, both) {
    const index = this.step(me, "wait");
    return both && this.forces(me, me.place, index, over ? me : this.other(me)) ? !over : over;
  }

  // Its queue goes on, or its next timer ends.
  hand(me, idle = true) {
    this.now = me;
    me.turned = true;
    me.idle = idle && me.queue.length > 0;
  }

  // The next timer of this caller ends.
  fire(me) {
    clock.passed = Math.max(clock.passed, me.timers[0].due);
  }

  // This caller waits. False when nothing can go on.
  suspend(me, other) {
    let over = true;
    if (me.sleeps && other.ready) ; // Nobody knows how long a sleep takes, so handing over is free.
    else if (me.due === undefined) {
      if (!other.ready && other.due === undefined) return false;
    } else if (other.ready) over = this.choose(me, true, this.may(me, other));
    else if (other.due === undefined) over = false;
    else {
      over = other.due <= me.due;
      over = this.choose(me, over, over ? me.sleeps || this.may(me, other) : other.sleeps || this.may(other, me));
    }
    this.hand(over ? other : me, over && !me.sleeps);
    return true;
  }

  // What comes next, or undefined when nothing can go on.
  next() {
    for (;;) {
      const me = this.now;
      me.refresh(this.starts);
      if (this.callers.length < 2) { // There is nothing to choose.
        if (me.queue.length) return me.queue.shift();
        if (!me.timers.length || this.loading && me.ended && (me.timers[0].limit !== undefined || me.timers[0].repeats)) return undefined;
        this.fire(me);
        continue;
      }
      const other = this.other(me);
      other.refresh(this.starts);
      if (!me.queue.length) {
        if (me.turned && me.timers.length) this.fire(me);
        else if (!this.suspend(me, other)) return undefined;
        continue;
      }
      const { place } = me.queue[0];
      if (me.timers.length && me.timers[0].limit === undefined && this.forces(me, place, this.step(me, "time"), me)) {
        this.fire(me); // Its timer ends although it has more to do.
        continue;
      }
      const index = this.step(me, place);
      if (!me.idle && (other.ready || this.may(other, me)) && this.forces(me, place, index, other)) {
        this.hand(other);
        continue;
      }
      me.idle = me.turned = false;
      return me.queue.shift();
    }
  }

  // Give turns until nothing can go on.
  turns(callers) {
    Object.assign(this, { callers, now: callers[0], taken: 0 });
    return new Promise(done => {
      const next = () => {
        if (this.busy()) return native.setImmediate(next);
        const item = this.next();
        if (!item) return done();
        if (++this.taken > POINTS) fault(`a call did not end within ${POINTS} steps`);
        this.watched(item.run);
        native.microtask(() => native.tick.call(process, next)); // After everything that follows from it.
      };
      next();
    });
  }

  // Let Node choose. The first caller begins in a turn of its own, or from a promise. The second one begins this many steps
  // later, or after this many of its timers, or when the first one is done. False when something outside took part, because
  // its time would decide.
  natural([first, second], { steps, rings, turn }) {
    Object.assign(this, { callers: [first, second], now: first, outside: false, free: true });
    const begin = me => {
      this.last = me;
      if (me.queue.length) this.watched(me.queue.shift().run); // It may have nothing to call.
    };
    let rang = 0, step = 0, busy = 0;
    this.touched = me => { if (me === first) busy = step; };
    const count = () => {
      if (step === steps) this.reached = true, begin(second);
      else if (step - busy < 5) step++, native.microtask(count); // Its promises may follow each other with a gap.
    };
    const both = () => {
      begin(first);
      if (steps !== undefined) count();
    };
    if (turn) native.setImmediate(both); // Where process.nextTick goes before the promises. After one, it is the other way.
    else both();
    return new Promise(done => {
      const next = () => {
        if (this.busy()) {
          this.outside = true;
          return native.setImmediate(next);
        }
        if (second.queue.length && rang === rings) this.reached = true, begin(second);
        else {
          const timer = [...first.timers, ...second.timers].sort((a, b) => a.due - b.due || a.order - b.order)[0];
          if (timer && ++rang <= POINTS) {
            clock.passed = Math.max(clock.passed, timer.due);
            this.watched(timer.close().ring().run);
          } else if (second.queue.length) begin(second);
          else {
            this.free = false;
            this.touched = undefined;
            return done(!this.outside);
          }
        }
        native.setImmediate(next); // After everything that follows from it.
      };
      native.setImmediate(next);
    });
  }

  // Node's own threads compute a hash or a key. One that is made at once is there when `run` returns.
  compute(id, work) {
    const { run } = work;
    work.run = (...args) => {
      const made = run.apply(work, args);
      if (!Array.isArray(made)) this.pending.set(id, "a hash, a key or other work of Node's own threads");
      return made;
    };
  }

  // Whether something outside the application still works for it.
  busy() {
    if (this.callers.length > 1) {
      for (const name of this.pending.values()) this.note(`the application waits for ${name}, which is taken to be ready before anybody goes on`);
    }
    return this.pending.size > 0;
  }

  // Whether something that a threads rule cannot see goes on after all.
  async surely(stuck) {
    if (this.certain.has(stuck)) return stuck;
    await new Promise(done => native.setTimeout(done, QUIET));
    if (this.callers.some(me => me.queue.length)) {
      fault("the application waits for something outside it, which a threads rule cannot control");
    }
    this.certain.add(stuck);
    return stuck;
  }

  // Run work that no other caller interrupts.
  async alone(work, loading = false) {
    const me = new Caller("it", this.ran);
    let ended;
    const end = outcome => {
      ended = outcome;
      me.ended = true;
    };
    me.queue.push({ run: () => react(owner.run(me, work), value => end({ value }), error => end({ error })) });
    this.loading = loading;
    await this.turns([me]);
    this.loading = false;
    if (me.timers.length) {
      this.note(`the timer that the application starts at ${shown(me.timers[0].place)} while it loads never ends in a schedule`);
    }
    if (!ended) return { stuck: await this.surely(me.place) };
    if ("error" in ended) throw ended.error;
    return ended;
  }

  follow(me, calls, index = 0) {
    if (index === calls.length) {
      me.ended = true;
      return;
    }
    const after = reply => {
      me.replies.push(reply);
      this.follow(me, calls, index + 1);
    };
    const run = () => {
      this.history += me.name;
      me.begun = true;
      this.starts++;
      const answer = outcome => {
        this.history += me.name.toLowerCase();
        me.begun = false;
        react(owner.exit(outcome), after, error => fault(String(error?.message ?? error)));
      };
      const { call, reply, raised } = calls[index];
      let value;
      try {
        value = owner.run(me, call);
      } catch (error) {
        answer(async () => raised(error));
        return;
      }
      if (typeof value?.then !== "function") answer(async () => reply(value));
      else {
        react(value instanceof Promise ? value : new Promise(done => done(value)),
          kept => answer(async () => reply(kept)), error => answer(async () => raised(error)));
      }
    };
    if (this.free && index) run();
    else me.queue.push({ place: index ? "its next call" : "its start", run });
  }

  // One schedule of a new object: both callers' calls, and the reads after them. Undefined when it is not a certain one.
  async play({ row, first, forced = [], parent = [], natural }) {
    const { make, calls, after } = this.begin(this.Type, row);
    this.ran++;
    Object.assign(this, { path: [], points: [], names: [], history: "", forced, parent, starts: 0, left: forced.length });
    this.shared = forced.length ? forced.at(-1) + 1 : 0;
    Timer.known = [];
    const fresh = await this.alone(make);
    if (fresh.stuck) fault(`a new object waits at ${fresh.stuck}`);
    const callers = ["A", "B"].map(name => new Caller(name, this.ran));
    callers.forEach((me, index) => this.follow(me, calls(fresh.value, index)));
    const turns = first ? [callers[1], callers[0]] : callers; // The names stay in order.
    if (natural) {
      if (!await this.natural(turns, natural)) return undefined;
      const { steps, rings, turn } = natural;
      this.names.push(`${turns[0].name}${turn ? "" : " from a promise"}, then ${turns[1].name} after ` +
        (steps === undefined ? `${rings} timers` : `${steps} steps`));
    } else {
      this.last = turns[0].name;
      await this.turns(turns);
      this.names.push(this.names.length ? this.last : `${this.last} first`);
      if (this.strict && this.left) this.stray();
    }
    const name = this.names.join(", ");
    if (!callers.every(me => me.ended)) {
      const waits = callers.map(me => me.ended ? `${me.name} ended` : `${me.name} waits at ${me.place}`);
      const them = callers.some(me => me.ended) ? "it" : "them";
      return [name, await this.surely(`${waits.sort((a, b) => a.endsWith("ended") - b.endsWith("ended")).join(" and ")}, and nothing can wake ${them}`)];
    }
    const seen = await this.alone(() => after(fresh.value));
    if (seen.stuck) return [name, `the reads after both callers wait at ${seen.stuck}`];
    return [name, null, this.history, ...callers.map(me => me.replies), seen.value];
  }

  // Every outcome from one state, once, under its first schedule and with the number of schedules that gave it.
  async every(row, state, switches = this.switches) {
    for (const file of addons) this.note(`the native addon ${basename(file)} may wait in a way that Proof Harness does not see`);
    const found = new Map();
    const keep = ([name, ...outcome]) => {
      const key = JSON.stringify(outcome);
      if (!found.has(key)) found.set(key, [name, 0, ...outcome]);
      found.get(key)[1]++;
    };
    let ran = 0;
    let waiting = [0, 1].map(first => ({ row, first, forced: [], parent: [] }));
    while (waiting.length) {
      const following = [];
      for (const how of waiting) {
        if (++ran > MOST) {
          fault(`one row needs more than ${MOST} schedules: use fewer steps, or fewer forced switches as in ` +
            "threads 2 switches 1");
        }
        const { first, forced } = how;
        keep(await this.run(state, how));
        if (forced.length === switches) continue;
        for (const at of this.points) {
          if (!forced.length || at > forced.at(-1)) following.push({ row, first, forced: [...forced, at], parent: this.path });
        }
      }
      waiting = following;
    }
    this.ticks = false;
    for (const turn of [true, false]) for (const first of [0, 1]) {
      for (const kind of turn || this.ticks ? ["steps", "rings"] : []) {
        this.reached = true; // Until the first caller has nothing more to do before the second one begins.
        for (let at = 0; this.reached && at < STARTS; at++) {
          this.reached = false;
          const outcome = await this.run(state, { row, first, natural: { [kind]: at, turn } });
          if (!outcome) break; // The time of something outside decides.
          keep(outcome);
        }
      }
    }
    return found;
  }

  // One schedule from a state. It finds the application as every other one from there. The first import of a module takes
  // more steps than any later one, so it runs once more after that.
  async run(state, how) {
    let outcome;
    do {
      if (state) await this.enter(state);
      else set({ since: whole(), chance: clock.chance });
      this.application.found = false;
      outcome = await this.play(how);
      if (state && !this.strict) throw ASTRAY;
      if (this.application.found) this.at = undefined;
    } while (this.application.found);
    if (!state) return outcome;
    if (!outcome) this.at = undefined;
    else await this.look(state, how);
    return outcome;
  }

  // Bring the application back to a state, unless it still is in it.
  async enter(state) {
    if (this.at !== state || this.blind) {
      this.at = this.loaded = undefined;
      set({ since: BEGAN, chance: 0 });
      this.ran++;
      this.inspector.release();
      this.Type = await this.application.again(this);
      if (!this.steady) { // Until the second time shows that the application is always loaded with the same data.
        const { found } = await this.data();
        const same = () => found.size === this.usual.size && [...found].every(([name, held]) => equal(held, this.usual.get(name)));
        if (this.usual) this.steady = this.steady === undefined && same();
        else this.usual = found;
        this.loaded = found;
      }
      for (const how of state.path) {
        set({ since: whole(), chance: clock.chance });
        await this.play(how);
        if (!this.strict) throw ASTRAY;
      }
      if (state.met < CERTAIN) { // After that it is known to be the same each time, and to look takes a while.
        const data = await this.data();
        const other = state.data ? data.changes(state.data) : [];
        if (other.length && this.steady) { // Something is not the same each time after all.
          this.steady = false;
          return this.enter(state);
        }
        if (other.length) throw new Again(`${other.slice(0, 3).join(", ")} differs each time`);
        Object.assign(state, { data, met: state.met + 1, clock: { since: whole(), chance: clock.chance } });
      }
      this.at = state;
    }
    set(state.clock);
  }

  // The application's data. What is as it was when the application was loaded counts as the same, even where each load
  // gives another value.
  async data() {
    const data = new Walk(this.inspector, { modules: await this.application.modules(), full: this.deep, keep: true });
    for (const [name, reason] of data.unread) {
      this.blind = true;
      this.note(`Proof Harness cannot read ${name} (${reason}), so it does not see when earlier calls change it`);
    }
    if (this.loaded) {
      for (const [name, held] of data.found) if (equal(held, this.loaded.get(name))) data.found.set(name, this.usual.get(name));
    }
    return data;
  }

  // Read all that Node's own objects hold only when the application keeps something there, because it takes a while.
  deepen() {
    if (!this.deep && elsewhere()) throw DEEPER;
  }

  // Keep the state that a schedule left, if it is new.
  async look(state, how) {
    if (how.forced?.length === 0) this.deepen();
    const data = await this.data();
    if (!data.changes(state.data).length) return;
    const names = data.altered(state.data);
    this.at = undefined;
    names.forEach(name => this.changed.add(name));
    if (this.full || this.states.some(known => known.data && !data.changes(known.data).length)) return;
    if (this.states.length < STATES) this.states.push(Object.assign(new State([...state.path, how]), { data }));
    else {
      this.full = true;
      this.note(`earlier calls leave more than ${STATES} different states of the application's data, such as in ` +
        `${names.slice(0, 3).join(", ")}, and only the first ${STATES} were explored`);
    }
  }

  // Every outcome of a row.
  async explore(row) {
    const found = await this.seen(async () => {
      while (this.states) try {
        return await this.fromEach(row);
      } catch (error) {
        if (error === DEEPER || error === ASTRAY) {
          this.deep ||= error === DEEPER;
          this.strict = true;
          this.states = [new State([])];
          this.at = this.usual = this.steady = undefined;
          continue;
        }
        if (!(error instanceof Again)) throw error;
        this.states = undefined;
        this.Type = this.application.back();
        this.note(`the application cannot be loaded again (${error.message}), so a schedule started from what earlier ones ` +
          "had left there, and what starts once was met by one schedule only");
      }
      // The first of them make what earlier schedules leave, so those need not take the same path.
      this.strict = false;
      const first = await this.every(row, undefined, Math.min(this.switches, 1));
      this.strict = true;
      return combined(await this.every(row), first, "for the first time in this process");
    });
    this.application.entered(this.note);
    return found;
  }

  // All schedules from each state, also from those that they lead to. A row that comes back starts from the states that
  // are new to it.
  async fromEach(row) {
    const key = serialize(row).toString("latin1");
    let found;
    for (const state of this.states) {
      if (state.rows.has(key) && (found || state !== this.states.at(-1))) continue;
      const more = await this.every(row, state);
      found = found ? combined(found, more, "after earlier calls") : more;
      state.rows.add(key);
    }
    this.deepen();
    return found;
  }

  // See every promise and all other work while schedules run.
  async seen(work) {
    this.hook = (promise, parent) => {
      this.touched?.(owner.getStore());
      // An await makes a promise for its value and then one for what follows. Only a promise's own then method waits
      // for a turn, so any other value has to be noticed here.
      const awaits = parent && parent === created && !own && (parent === settled || !gated);
      if (!parent || parent === created) gated = false;
      created = own ? undefined : promise;
      const me = awaits && owner.getStore();
      if (me) this.plain(me);
    };
    const ends = [promiseHooks.onInit(this.hook), promiseHooks.onSettled(promise => { settled = promise; })];
    // Files and hashes take no time: nobody has a turn until they are ready. The rest cannot be put in an order.
    const outside = createHook({
      init: (id, kind, _, work) => {
        const way = waits(kind);
        if (kind === "TickObject" && timed()) this.ticks = true;
        if (kind === "ZLIB") this.zipped.add(id);
        if (way === "outside") {
          if (/REQUEST$/.test(kind)) this.compute(id, work);
          else this.pending.set(id, "a file");
        } else if (way) fault(`the application uses ${way}, which a threads rule cannot control`);
        else if ((kind === "Timeout" || kind === "Immediate") && !own && timed()) {
          fault(`a library waits at ${shown(line(outside.init))} with a timer of Node's own, which a threads rule cannot control`);
        }
      },
      before: id => {
        if (this.zipped.has(id)) fault("the application waits for compressed data, which a threads rule cannot control");
        this.pending.delete(id);
      },
    }).enable();
    explorer = this;
    try {
      return await work();
    } finally {
      explorer = undefined;
      ends.forEach(end => end());
      outside.disable();
    }
  }
}

// How something that Node itself does keeps a caller waiting: undefined when it does not, and "outside" when it ends by
// itself soon.
const PASSIVE = new Set(["NONE", "PROMISE", "DIRHANDLE", "FILEHANDLE", "ELDHISTOGRAM", "ZLIB"]);
function waits(kind) {
  if (!Object.hasOwn(asyncWrapProviders, kind) || PASSIVE.has(kind)) return undefined;
  if (/^FS|^FILEHANDLECLOSEREQ$|REQUEST$/.test(kind) && !/^FSEVENT|^HTTP/.test(kind)) return "outside";
  return /WRAP$|^HTTP|^WORKER|^MESSAGEPORT$|^QUIC|^DNS|^JSSTREAM$/.test(kind) ? "the network, a process or a worker" : `Node's ${kind}`;
}

// Add the outcomes of other schedules. A new one says when it came.
function combined(found, more, when) {
  const names = new Set([...found.values()].map(([name]) => name));
  for (const [key, [name, times, ...outcome]] of more) {
    if (found.has(key)) found.get(key)[1] += times;
    else found.set(key, [names.has(name) ? `${name}, ${when}` : name, times, ...outcome]);
  }
  return found;
}

// The names that the application gave to the global object. Node adds some for its own use, such as with FormData.
const nodes = new Set(Reflect.ownKeys(globalThis));
const added = () => Reflect.ownKeys(globalThis).filter(name => !nodes.has(name) && !String(name).startsWith("Symbol(undici."));

const PART = /[?&]proof-harness=(\d+)/; // Of the address of an ES module: which time it was loaded.

// Loads the application more than once, each time as a new process would.
class Application {
  constructor(parent, file, choose) {
    Object.assign(this, { parent, file, choose, times: 0, now: 0, before: undefined, urls: [], spaces: [], known: new Set(),
      counted: new Set(), told: new Set() });
    registerHooks({
      // An ES module stays loaded for good, under its address. Only an import can give it another one. What a module
      // imports later belongs to the same application as the module itself.
      resolve: (name, context, next) => {
        const found = next(name, context);
        const url = found.url.replace(PART, "");
        if (!this.known.has(url)) this.found = Boolean(this.known.add(url));
        const now = PART.exec(context.parentURL)?.[1] ?? this.now;
        if (!+now || !found.url.startsWith("file:") || PART.test(found.url) || !context.conditions.includes("import")) return found;
        return { ...found, url: `${found.url}${found.url.includes("?") ? "&" : "?"}proof-harness=${now}` };
      },
      load: (url, context, next) => {
        this.count(origin(url));
        const found = next(url, context);
        if (found.format?.startsWith("module") && url.startsWith("file:") && ours(fileURLToPath(url))) this.urls.push(url);
        return found;
      },
    });
  }

  // Count the calls of an installed package from before it first runs. Only V8 sees every one of them.
  count(name) {
    if (name === undefined || OWN.has(name) || this.told.has(name)) return;
    this.counted.add(name);
    if (this.counter) return;
    this.counter = connect().post;
    this.counter("Profiler.enable");
    this.counter("Profiler.startPreciseCoverage", { callCount: true, detailed: false });
  }

  // Say which of them ran since this was last asked, each one once, and count on for the others.
  entered(note) {
    if (!this.counter) return;
    for (const { url, functions } of this.counter("Profiler.takePreciseCoverage").result) {
      const name = origin(url);
      if (!note || !this.counted.has(name) || !functions.some(({ ranges: [{ count }] }) => count)) continue;
      note(`what the installed package ${name} keeps between calls was not read, so a race in its first use can be missed`);
      this.counted.delete(name);
      this.told.add(name);
    }
    if (this.counted.size) return;
    this.counter("Profiler.disable"); // Counting makes all code slower.
    this.counter = undefined;
  }

  async first() {
    this.before = this.capture();
    const watch = createHook({
      init: (_, kind) => {
        const way = waits(kind);
        if (way && way !== "outside" && !/^(TTY|PIPE)WRAP$/.test(kind)) this.why = `it uses ${way} while it loads`;
      },
    }).enable();
    begun = [];
    try {
      const api = this.parent.require(this.file);
      this.imports = isModuleNamespaceObject(api);
      this.Type = this.choose(api);
      this.after = this.capture();
      await this.modules();
      this.entered();
      return this.Type;
    } finally {
      watch.disable();
      begun.forEach(timer => native.clearTimeout(timer)); // One would end at any time in a schedule.
      begun = undefined;
    }
  }

  // The application as it was loaded first.
  back() {
    this.now = 0;
    this.restore(this.after);
    return this.Type;
  }

  capture() {
    return {
      modules: { ...require.cache }, children: [...this.parent.children], env: { ...process.env },
      globals: new Map(added().map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])),
      listeners: new Map(process.eventNames().map(name => [name, process.rawListeners(name)])),
    };
  }

  restore({ modules, children, env, globals, listeners }, deep = true) {
    for (const name of Object.keys(require.cache)) {
      if (!(name in modules) && !name.endsWith(".node")) delete require.cache[name]; // Node loads compiled code once.
    }
    Object.assign(require.cache, modules);
    this.parent.children.splice(0, Infinity, ...children);
    for (const name of Object.keys(process.env)) if (!(name in env)) delete process.env[name];
    for (const name of Object.keys(env)) if (process.env[name] !== env[name]) process.env[name] = env[name];
    for (const name of added()) {
      if (!globals.has(name) && !Reflect.deleteProperty(globalThis, name)) throw new Error(`its global ${String(name)} is there for good`);
    }
    for (const [name, value] of globals) Object.defineProperty(globalThis, name, value);
    for (const name of process.eventNames()) {
      if (process.listenerCount(name) !== (listeners.get(name)?.length ?? 0)) {
        process.removeAllListeners(name);
        listeners.get(name)?.forEach(run => process.on(name, run));
      }
    }
    reset(deep);
  }

  async again(schedules) {
    this.entered(schedules.note);
    const required = Object.values(require.cache).find(kept => kept.id !== this.file && isModuleNamespaceObject(kept.exports));
    if (required) this.why ??= `it requires the ES module ${basename(required.id)}`;
    if (this.why) throw new Again(this.why);
    this.now = ++this.times;
    this.urls = [];
    this.spaces = [];
    let loaded;
    try {
      this.restore(this.before, schedules.deep);
      loaded = await schedules.alone(async () =>
        this.choose(this.imports ? await import(pathToFileURL(this.file)) : this.parent.require(this.file)), true);
    } catch (error) {
      throw new Again(this.why = String(error?.message ?? error).split("\n")[0]);
    }
    this.entered();
    if (loaded.stuck) throw new Again(this.why = `it waits at ${loaded.stuck} while it loads`);
    return loaded.value;
  }

  // The application's ES modules, which nothing else lists.
  async modules() {
    for (const url of this.urls.splice(0)) {
      try {
        this.spaces.push([fileURLToPath(url), await import(url)]);
      } catch {
        // It cannot be loaded, so it holds nothing.
      }
    }
    return this.spaces;
  }
}

// What the application uses to wait. Outside a schedule each does what it always did.

// An await looks at the promise's constructor, and calls its then method unless that is Promise itself.
const Twin = new Proxy(Promise, {});
Object.defineProperty(Promise.prototype, "constructor", {
  configurable: true,
  get: function constructor() {
    const me = timed();
    gated = true;
    if (!me) return Promise;
    if (!me.waits.has(this)) me.waits.set(this, line(constructor));
    return explorer.free ? Promise : Twin;
  },
  set(value) {
    Object.defineProperty(this, "constructor", { value, configurable: true, enumerable: true, writable: true });
  },
});

Promise.resolve = function resolve(value) {
  return this === Promise && isPromise(value) && value.constructor === Twin ? value : native.resolve.call(this, value);
};

Promise.prototype.then = function then(kept, broken) {
  const me = active();
  if (!me) return react(this, kept, broken);
  const at = me.waits.get(this) ?? line(then);
  me.waits.set(this, at);
  const arrive = (settles, value) => {
    me.waits.delete(this);
    explorer?.runner(me).queue.push({ place: at, settles: true, run: () => settles(value) });
  };
  // When no code called this, it is an await, which needs no promise back.
  const [by] = stack(then, 1);
  if (!by || by.isAsync() || by.getFileName() === "node:internal/process/task_queues") {
    return react(this, value => arrive(kept, value), error => arrive(broken, error));
  }
  const Kind = this.constructor === Twin ? Promise : this.constructor;
  const turn = new Kind((keep, fail) => react(this, value => arrive(keep, value), error => arrive(fail, error)));
  return react(turn, kept, broken);
};

// The clock and chance are the same in every schedule.
const Moment = new Proxy(Date, {
  construct: (target, given, Kind) => Reflect.construct(target, given.length ? given : [Moment.now()], Kind === Moment ? target : Kind),
  apply: () => new Moment().toString(),
});
Date.now = () => Math.floor(now());
Object.defineProperty(Date.prototype, "constructor", { value: Moment });
globalThis.Date = Moment;
performance.now = () => now() - BEGAN;
process.uptime = () => performance.now() / 1000;
const { DateTimeFormat } = Intl;
const formats = new WeakMap(); // It gives the same function each time.
const { get } = Object.getOwnPropertyDescriptor(DateTimeFormat.prototype, "format");
Object.defineProperty(DateTimeFormat.prototype, "format", { get() {
  const format = get.call(this);
  if (!formats.has(format)) formats.set(format, date => format(date === undefined ? Date.now() : date));
  return formats.get(format);
} });
const { formatToParts } = DateTimeFormat.prototype;
DateTimeFormat.prototype.formatToParts = function (date) {
  return formatToParts.call(this, date === undefined ? Date.now() : date);
};
const ticks = () => BigInt(Math.round((now() - BEGAN) * 1000)) * 1000n;
process.hrtime = Object.assign(before => {
  const passed = ticks() - (before ? BigInt(before[0]) * 1_000_000_000n + BigInt(before[1]) : 0n);
  return [Number(passed / 1_000_000_000n), Number(passed % 1_000_000_000n)];
}, { bigint: ticks });
Math.random = () => { // Mulberry32.
  let value = clock.chance = clock.chance + 0x6D2B79F5 | 0;
  value = Math.imul(value ^ value >>> 15, value | 1);
  value ^= value + Math.imul(value ^ value >>> 7, value | 61);
  return ((value ^ value >>> 14) >>> 0) / 2 ** 32;
};
Atomics.wait = (values, index, value, limit = Infinity) => {
  if (!timed() || !(limit < Infinity)) return native.wait.call(Atomics, values, index, value, limit);
  const reply = native.wait.call(Atomics, values, index, value, 0);
  if (reply === "timed-out") clock.passed += Math.max(limit, 0);
  return reply;
};
// Node wakes these callers by itself.
for (const [name, on, key] of [["Atomics.waitAsync", Atomics, "waitAsync"],
  ["navigator.locks", globalThis.navigator?.locks && Object.getPrototypeOf(navigator.locks), "request"]]) {
  const before = on?.[key];
  if (before) Object.defineProperty(on, key, { value(...args) {
    return timed() ? fault(`the application uses ${name}, which a threads rule cannot control`) : before.apply(this, args);
  } });
}

for (const [name, repeats] of [["setTimeout", false], ["setInterval", true]]) {
  const replaced = function (run, delay, ...args) {
    if (timed()) return start(delay ?? 1, repeats, typeof run === "function" ? () => run(...args) : run, replaced);
    const timer = native[name](run, delay, ...args);
    begun?.push(timer);
    return timer;
  };
  timers[name] = globalThis[name] = Object.defineProperty(replaced, "name", { value: name });
}
for (const name of ["clearTimeout", "clearInterval", "clearImmediate"]) {
  timers[name] = globalThis[name] = timer => stop(timer, native[name]);
}
timers.setImmediate = globalThis.setImmediate = function setImmediate(run, ...args) {
  return timed() ? start(undefined, false, typeof run === "function" ? () => run(...args) : run, setImmediate) : native.setImmediate(run, ...args);
};
process.nextTick = queued(native.tick);
globalThis.queueMicrotask = queued(native.microtask);

const original = { ...later };
const instant = (value, options) => sleep(0, value, options, setImmediate);
function sleep(delay, value, { signal } = {}, begin = setTimeout) {
  return new Promise((done, fail) => {
    const aborted = () => {
      clearTimeout(timer);
      fail(Object.assign(new Error("The operation was aborted", { cause: signal.reason }), { name: "AbortError", code: "ABORT_ERR" }));
    };
    const timer = signal?.aborted ? undefined : begin(() => {
      signal?.removeEventListener("abort", aborted);
      done(value);
    }, delay);
    if (signal?.aborted) aborted();
    else signal?.addEventListener("abort", aborted, { once: true });
  });
}
later.setTimeout = (...args) => timed() ? sleep(...args) : original.setTimeout(...args);
later.setImmediate = (value, options) => timed() ? instant(value, options) : original.setImmediate(value, options);
later.setInterval = (delay, value, options) => timed() ? (async function* () {
  for (;;) yield await sleep(delay, value, options);
})() : original.setInterval(delay, value, options);
later.scheduler.wait = (delay, options) => later.setTimeout(delay, undefined, options);
later.scheduler.yield = () => later.setImmediate();
Object.defineProperty(globalThis.setTimeout, promisify.custom, { value: later.setTimeout });
Object.defineProperty(globalThis.setImmediate, promisify.custom, { value: later.setImmediate });
const { timeout } = AbortSignal;
AbortSignal.timeout = delay => {
  if (!timed()) return timeout.call(AbortSignal, delay);
  const control = new AbortController();
  setTimeout(() => control.abort(new DOMException("The operation was aborted due to timeout", "TimeoutError")), delay);
  return control.signal;
};
FIXED.add(Moment);
process.stdout; // It opens a pipe or a terminal when it is first used.
for (const name of builtinModules) if (!/^_|[/]|^(punycode|sys|trace_events|wasi)$|:/.test(name)) require(name); // What a call loads for itself counts as a change.
builtins(true); // Node's own objects are now as the application finds them.
syncBuiltinESMExports();

module.exports = { Application, Schedules, fault };
