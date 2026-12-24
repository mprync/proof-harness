// Runs in the page before its own scripts. Shows it the case's clock and moves all that waits for time when that clock moves.
time => {
    const key = Symbol.for("proof-harness"), real = {Date, setTimeout, clearTimeout, now: performance.now,
        frame: globalThis.requestAnimationFrame, send: globalThis.MessagePort?.prototype.postMessage};
    if (key in globalThis) return;
    let started = 0;
    const timers = new Map(), now = performance.now.bind(performance), depth = {now: 0};
    // With a declared clock, a longer timer waits until the case moves the clock. Otherwise a slow machine would fire it.
    const SHORT = 500, held = timer => parked || time !== null && timer.wait > SHORT;
    // The case's clock in milliseconds. A declared one stands still, any other runs on. Both are ahead by what was moved.
    let read = false, moved = 0, sockets = false, parked = false;
    const clock = () => time ?? now() + moved;
    const at = () => { read = true; return time ?? Math.floor(real.Date.now() + moved); };
    // How long a timer still waits by the machine's clock.
    const left = timer => held(timer) ? 2 ** 31 - 1 : Math.max(0, time === null ? timer.shown - clock() : timer.due - now());

    // While pictures of the page are taken, its timers and frames that fall due wait here.
    let halted = null;
    const soon = run => { if (halted) halted.push(run); else run(); };
    function arm(id, timer) {
        timer.native = real.setTimeout.call(globalThis, () => soon(() => { if (timers.get(id) === timer) fire(id, timer); }), left(timer));
        return timer.native;
    }
    function fire(id, timer) {
        real.clearTimeout.call(globalThis, timer.native);
        if (timer.repeats) {
            timer.due = Math.max(timer.due + timer.wait, now());
            timer.shown = Math.max(timer.shown + timer.wait, clock());
            arm(id, timer);
        } else timers.delete(id);
        const outer = depth.now;
        depth.now = timer.depth;
        try { timer.run.apply(globalThis, timer.args); } finally { depth.now = outer; }
    }
    const starter = (name, repeats) => {
        const start = {[name](run, delay, ...args) {
            const wait = Math.min(Math.max(repeats ? 1 : 0, Number(delay) || 0), 2 ** 31 - 1);
            // Text is run as a script, as the browser would.
            const work = typeof run === "function" ? run : () => (0, eval)(String(run));
            const timer = {run: work, args, wait, repeats, due: now() + wait, shown: clock() + wait, depth: depth.now + 1};
            const id = arm(null, timer);
            // The browser's own number stays valid for clearing, also after the timer is armed again.
            real.clearTimeout.call(globalThis, id);
            timers.set(id, timer);
            started++;
            arm(id, timer);
            return id;
        }}[name];
        return start;
    };
    const stopper = name => ({[name](id) {
        const timer = timers.get(Number(id));
        timers.delete(Number(id));
        real.clearTimeout.call(globalThis, timer ? timer.native : id);
    }})[name];
    globalThis.setTimeout = starter("setTimeout", false);
    globalThis.setInterval = starter("setInterval", true);
    globalThis.clearTimeout = stopper("clearTimeout");
    globalThis.clearInterval = stopper("clearInterval");

    {
        const Temporal = globalThis.Temporal;
        globalThis.Date = new Proxy(real.Date, {
            construct: (target, args, as) => Reflect.construct(target, args.length ? args : [at()], as),
            apply: () => new real.Date(at()).toString(),
            get: (target, name) => name === "now" ? at : Reflect.get(target, name)
        });
        real.Date.prototype.constructor = globalThis.Date;
        if (Temporal) {
            const instant = () => Temporal.Instant.fromEpochMilliseconds(at());
            const zoned = zone => instant().toZonedDateTimeISO(zone ?? Temporal.Now.timeZoneId());
            Object.assign(Temporal.Now, {
                instant, zonedDateTimeISO: zoned, plainDateTimeISO: zone => zoned(zone).toPlainDateTime(),
                plainDateISO: zone => zoned(zone).toPlainDate(), plainTimeISO: zone => zoned(zone).toPlainTime()
            });
        }
        const kind = Intl.DateTimeFormat.prototype, format = Object.getOwnPropertyDescriptor(kind, "format");
        const parts = kind.formatToParts;
        Object.defineProperty(kind, "format", {...format, get() {
            const inner = format.get.call(this);
            return date => inner(date === undefined ? at() : date);
        }});
        kind.formatToParts = function formatToParts(date) { return parts.call(this, date === undefined ? at() : date); };
    }
    performance.constructor.prototype.now = function now() { return real.now.call(this) + moved; };
    // What waits for the next frame or for an idle moment. Many of these in a row count time as well as a timer does.
    const waiting = new Map();
    for (const [ask, stop, given] of [["requestAnimationFrame", "cancelAnimationFrame", shown => shown + moved],
                                      ["requestIdleCallback", "cancelIdleCallback", idle => idle]]) {
        const start = globalThis[ask], end = globalThis[stop];
        if (!start) continue;
        globalThis[ask] = new Proxy(start, {apply(target, self, [run, ...rest]) {
            if (typeof run !== "function") return Reflect.apply(target, self, [run, ...rest]);
            const id = Reflect.apply(target, self, [value => soon(() => { if (waiting.delete(ask + id)) run(given(value)); }), ...rest]);
            started++;
            waiting.set(ask + id, () => {
                end.call(globalThis, id);
                run(ask === "requestIdleCallback" ? {didTimeout: false, timeRemaining: () => 10} : now() + moved);
            });
            return id;
        }});
        globalThis[stop] = new Proxy(end, {apply(target, self, args) {
            waiting.delete(ask + args[0]);
            return Reflect.apply(target, self, args);
        }});
    }

    // The browser's other clocks become timers of the page.
    const after = (wait, run) => globalThis.setTimeout(run, wait);
    let turns = 0;
    if (globalThis.scheduler?.postTask) Scheduler.prototype.postTask = new Proxy(Scheduler.prototype.postTask, {apply(target, self, [run, options, ...rest]) {
        const {delay, ...others} = options ?? {}, signal = others.signal;
        const start = () => { turns++; return Reflect.apply(target, self, [run, others, ...rest]); };
        if (!(delay > 0) || typeof run !== "function" || signal?.aborted) return start();
        return new Promise((done, failed) => {
            const id = after(delay, () => start().then(done, failed));
            signal?.addEventListener("abort", () => { clearTimeout(id); failed(signal.reason); }, {once: true});
        });
    }});
    if (globalThis.AbortSignal?.timeout) AbortSignal.timeout = new Proxy(AbortSignal.timeout, {apply(target, self, args) {
        if (!(args[0] >= 0)) return Reflect.apply(target, self, args);
        const control = new AbortController();
        after(args[0], () => control.abort(new DOMException("The operation timed out.", "TimeoutError")));
        return control.signal;
    }});
    if (globalThis.Atomics?.waitAsync) Atomics.waitAsync = new Proxy(Atomics.waitAsync, {apply(target, self, [cells, at, value, wait]) {
        const found = Reflect.apply(target, self, wait > 0 ? [cells, at, value] : [cells, at, value, wait]);
        if (!found.async || !(wait < Infinity)) return found;
        return {async: true, value: Promise.race([found.value, new Promise(done => after(wait, () => done("timed-out")))])};
    }});
    // The browser refreshes a page by its own clock as well, but not before this one says so.
    const metas = globalThis.document?.getElementsByTagName("meta") ?? [], known = new WeakMap();
    const refresh = () => {
        for (const meta of metas) {
            if (known.get(meta) === meta.content || meta.httpEquiv.toLowerCase() !== "refresh") continue;
            known.set(meta, meta.content);
            const [found, wait, ...urls] = /^\s*(\d+|(?=\.))[\d.]*(?:\s*$|[;,\s]\s*(?:url\s*=\s*)?(?:"([^"]*)|'([^']*)|(.*)))/i.exec(meta.content) ?? [];
            const url = urls.find(Boolean)?.trim();
            if (found) after(wait * 1000, () => { if (url) location.replace(new URL(url, document.baseURI)); else location.reload(); });
        }
    };

    // Animations of the page's own time line. The next moment at which one ends or starts again can be an event for the page.
    const animations = () => (globalThis.document?.getAnimations() ?? []).filter(a => a.playState === "running"
        && a.timeline === document.timeline && a.playbackRate && a.effect);
    const finite = a => Number.isFinite(a.effect.getComputedTiming().endTime) || a.playbackRate < 0;
    const until = a => {
        const {delay, duration, endTime} = a.effect.getComputedTiming(), at = a.currentTime ?? 0;
        if (a.playbackRate < 0) return at / -a.playbackRate;
        if (finite(a)) return (endTime - at) / a.playbackRate;
        // Only one of a style tells the page that it starts again.
        if (!(a instanceof CSSAnimation)) return Infinity;
        return (at < delay ? delay - at : duration - (at - delay) % duration) / a.playbackRate;
    };
    const drawings = globalThis.document?.getElementsByTagName("svg") ?? [];

    // The browser reports a request or a move to another page a moment after the script that asked for it.
    let flying = 0, leaving = -Infinity, asked = 0, wake = null;
    const land = () => { flying--; wake?.(); };
    const follow = reply => { flying++; reply.then(land, land); return reply; };
    if (globalThis.fetch) globalThis.fetch = new Proxy(fetch, {apply(target, self, args) {
        asked++;
        return follow(Reflect.apply(target, self, args));
    }});
    // The answer's content comes after its first line.
    if (globalThis.Response) for (const name of ["arrayBuffer", "blob", "bytes", "formData", "json", "text"])
        if (name in Response.prototype) Response.prototype[name] = new Proxy(Response.prototype[name], {
            apply: (target, self, args) => follow(Reflect.apply(target, self, args))
        });
    if (globalThis.XMLHttpRequest) XMLHttpRequest.prototype.send = new Proxy(XMLHttpRequest.prototype.send, {apply(target, self, args) {
        asked++;
        flying++;
        self.addEventListener("loadend", land, {once: true});
        try { return Reflect.apply(target, self, args); } catch (error) { land(); throw error; }
    }});
    if (globalThis.WebSocket) globalThis.WebSocket = new Proxy(WebSocket, {construct(target, args, as) {
        sockets = true;
        return Reflect.construct(target, args, as);
    }});
    // What keeps real time, so the result has to name it.
    const playing = new Set(), streams = new Set();
    for (const [name, kept] of [["EventSource", streams], ["AudioContext", playing]])
        if (globalThis[name]) globalThis[name] = new Proxy(globalThis[name], {construct(target, args, as) {
            const made = Reflect.construct(target, args, as);
            kept.add(made);
            return made;
        }});
    if (globalThis.HTMLMediaElement) HTMLMediaElement.prototype.play = new Proxy(HTMLMediaElement.prototype.play, {apply(target, self, args) {
        playing.add(self);
        return Reflect.apply(target, self, args);
    }});
    if (globalThis.MessagePort) MessagePort.prototype.postMessage = new Proxy(real.send, {apply(target, self, args) {
        turns++;
        if (ported) spoke++;
        return Reflect.apply(target, self, args);
    }});
    // What this page, frame or worker says to another one or hears from one. What follows has to happen in step.
    let spoke = 0, told = 0, workers = 0, ported = false;
    const opened = [];
    const says = (target, self, args) => {
        spoke++;
        ported ||= [args[1]?.transfer ?? args[1] ?? []].flat().some(one => globalThis.MessagePort && one instanceof MessagePort);
        return Reflect.apply(target, self, args);
    };
    for (const name of ["Worker", "ServiceWorker", "Client", "BroadcastChannel"])
        if (globalThis[name]) globalThis[name].prototype.postMessage = new Proxy(globalThis[name].prototype.postMessage, {apply: says});
    for (const name of ["Worker", "SharedWorker"]) if (globalThis[name]) globalThis[name] = new Proxy(globalThis[name], {construct(target, args, as) {
        spoke++;
        workers++;
        ported ||= name === "SharedWorker";
        return Reflect.construct(target, args, as);
    }});
    if (globalThis.Storage) for (const name of ["setItem", "removeItem", "clear"]) Storage.prototype[name] = new Proxy(Storage.prototype[name], {apply: says});
    if (globalThis.postMessage) globalThis.postMessage = new Proxy(globalThis.postMessage, {apply: says});
    if (globalThis.open) globalThis.open = new Proxy(globalThis.open, {apply(target, self, args) {
        const made = Reflect.apply(target, self, args);
        if (made) opened.push(made);
        return made;
    }});
    for (const kind of ["message", "connect", "storage"]) globalThis.addEventListener?.(kind, event => {
        if (globalThis.document && kind === "message") turns++;
        if (event.ports?.length) ported = true;
        if (event.source !== globalThis) spoke++;
    });
    // Changes when this page, frame or worker may have caused something in another one. One page can call another's functions
    // directly, so timers there count as well. What a page of another site was told cannot be seen: NaN differs from itself.
    // One that is alone can only start another one.
    const signs = alone => {
        if (!globalThis.document) return spoke;
        if (alone) return globalThis.length + opened.length + workers;
        let sum = spoke;
        const visit = page => {
            if (page !== globalThis) sum += page[key].started();
            sum += page.length;
            for (let i = 0; i < page.length; i++) visit(page[i]);
        };
        try {
            for (const page of new Set([top, opener?.top, ...opened.filter(one => !one.closed)])) if (page) visit(page);
        } catch { return NaN; }
        return sum;
    };
    // Its answer comes once the worker's script has run, so what that script did is known by then.
    const shared = globalThis.ServiceWorkerContainer?.prototype;
    if (shared) shared.register = new Proxy(shared.register, {
        apply: (target, self, args) => follow(Reflect.apply(target, self, args))
    });
    globalThis.navigation?.addEventListener("navigate", event => {
        if (!event.hashChange && event.downloadRequest === null) { leaving = now(); wake?.(); }
    });

    const gone = () => now() - leaving <= 100;
    // Whether everything the page asked for has been answered, and it stays.
    const quiet = async () => {
        await turn();
        for (const since = now(); flying > 0 && !gone(); await turn()) {
            if (now() - since > 5000) return false;
            await Promise.race([new Promise(done => { wake = done; }), pause(1000)]);
        }
        return !gone();
    };
    const pause = wait => new Promise(done => real.setTimeout.call(globalThis, done, wait));
    const frame = () => real.frame && globalThis.document
        ? Promise.race([new Promise(done => real.frame.call(globalThis, done)), pause(250)]) : pause(0);
    const turn = () => new Promise(done => { const c = new MessageChannel(); c.port1.onmessage = done; real.send.call(c.port2, 0); });
    const leap = to => {
        const wait = Math.max(0, to - clock());
        moved += wait;
        if (time !== null) time = Math.max(time, Math.floor(to));
        if (wait) for (const a of animations()) a.currentTime = (a.currentTime ?? 0) + wait * a.playbackRate;
    };
    const rearm = () => { for (const [id, timer] of timers) { real.clearTimeout.call(globalThis, timer.native); arm(id, timer); } };
    const attempt = run => { try { run(); } catch (error) { reportError(error); } };  // An error of the page's is reported as one, and the rest goes on.
    // The next thing to happen until then: when, what to run, and what it costs in timers.
    const FRAMES = 1000, FRAME = 1000 / 60, DRAWN = 100;
    let frames = 0;
    const next = end => {
        let at = end, found = null;
        for (const [id, timer] of timers) if (found ? timer.shown < at : timer.shown <= at) {
            at = timer.shown;
            found = {cost: 1, run: () => fire(id, timer)};
        }
        if (waiting.size && frames < FRAMES && clock() + FRAME < at) {
            at = clock() + FRAME;
            found = {cost: 1, run() {
                frames++;
                for (const [key, run] of [...waiting]) if (waiting.delete(key)) attempt(run);
            }};
        }
        const moving = animations(), from = clock();
        // A moment after the end is safely behind it, whatever the rounding.
        const dues = moving.map(a => from + until(a) + 0.01), first = Math.min(...dues);
        if (first < at) {
            const due = moving.filter((_, i) => dues[i] <= first + 0.01), again = due.filter(a => !finite(a) && a.currentTime >= a.effect.getComputedTiming().delay);
            at = first;
            // The browser tells the page of an end when it next draws. Of all the new rounds it would tell only once.
            found = {cost: again.length < due.length ? DRAWN : 1, async run() {
                for (const a of again) a.effect.target?.dispatchEvent(new AnimationEvent("animationiteration", {bubbles: true,
                    animationName: a.animationName, elapsedTime: a.currentTime / 1000, pseudoElement: a.effect.pseudoElement ?? ""}));
                if (again.length < due.length) await frame();
            }};
        }
        return found && {at, ...found};
    };
    const tools = {
        // Nothing the page has already started can still change it, except its network requests, which the driver counts.
        async ready(soon) {
            if (document.readyState !== "complete") return false;
            await document.fonts?.ready;
            // A timer or animation that keeps starting the next one, such as a poll, never ends.
            for (let round = 0; round < 5; round++) {
                refresh();
                for (;;) {
                    const due = [...timers.values()].filter(t => !t.repeats && !held(t) && t.depth < 5 && left(t) <= soon);
                    if (!due.length) break;
                    await pause(Math.max(1, Math.min(...due.map(left))));
                }
                const ending = animations().filter(finite);
                if (!ending.length) break;
                for (const a of ending) a.finish();
                await frame();
            }
            await frame();
            await frame();
            return document.readyState === "complete" && flying === 0 && !gone();
        },
        read: () => read,
        sockets: () => sockets,
        // What the page still does that no clock of its own can move.
        async still() {
            const found = [], before = turns;
            for (let i = 0; i < 50; i++) await turn();
            if (turns - before >= 25) found.push("keeps sending messages to itself");
            if (frames >= FRAMES && waiting.size) found.push(`keeps drawing frames and got ${FRAMES.toLocaleString("en")} of them`);
            const media = [...playing, ...globalThis.document?.querySelectorAll("audio, video") ?? []];
            if (media.some(m => m.state ? m.state === "running" : !m.paused && !m.ended && !m.loop)) found.push("plays sound or video");
            if ([...streams].some(s => s.readyState === 0)) found.push("waits to open a stream again");
            return found;
        },
        halt() { halted ??= []; },
        resume() { const due = halted ?? []; halted = null; for (const run of due) attempt(run); },
        // The browser's own clock goes on without the page's timers, which have had their time.
        park() { parked = true; rearm(); },
        set(value) {
            for (const timer of timers.values()) {
                timer.due = now() + (time === null ? timer.shown - clock() : timer.due - now());
                timer.shown += value - clock();
            }
            time = value;
            rearm();
        },
        started: () => started + spoke,
        // In how many milliseconds something falls due next, if anything does, and whether a message came or went since the last call.
        async due() {
            await turn();
            await quiet();
            refresh();
            const found = next(Infinity), news = told !== spoke;
            told = spoke;
            return [found && Math.max(0, found.at - clock()), news];
        },
        // Move the clock and run what falls due on the way, in order. It stops early once that has cost `most`, or when
        // the page leaves, waits for an answer or may have caused something in another one. Returns the time that is left,
        // what it cost, whether to settle first and whether it is done.
        async advance(wait, most, request, alone) {
            const from = clock(), end = from + wait, before = asked, said = signs(alone), frames = globalThis.length;
            let count = 0;
            const cost = () => count + (asked - before) * request;
            const stop = (settle, done = false) => {
                // Moving a drawing ends the moves in it, one after the other.
                if (drawings.length && document.querySelector("animate, set, animateMotion, animateTransform"))
                    for (const d of drawings) if (!d.ownerSVGElement) d.setCurrentTime(d.getCurrentTime() + (clock() - from) / 1000);
                return [Math.max(0, end - clock()), cost(), settle, done];
            };
            refresh();
            for (let found; found = next(end); refresh()) {
                if (cost() >= most) return stop(false);
                leap(found.at);
                count += found.cost;
                try { await found.run(); } catch (error) { reportError(error); }
                if (!await quiet()) return stop(true);
                if (signs(alone) !== said) return stop(globalThis.length !== frames);
            }
            leap(end);
            rearm();
            return stop(false, true);
        },
        // Move the clock at once, as when a computer wakes up: every timer that is overdue fires a single time.
        leap(wait) {
            const end = clock() + wait, due = [...timers].filter(([, t]) => t.shown <= end).sort(([, a], [, b]) => a.shown - b.shown);
            leap(end);
            for (const [id, timer] of due) if (timers.has(id)) attempt(() => fire(id, timer));
            rearm();
        }
    };
    Object.defineProperty(globalThis, key, {value: tools});
}
