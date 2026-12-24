// Watch one Node process of a test run: which test ran what, and the calls that a test made to the product.
// The process of `node --test` runs no test itself: it starts one for each file.
if (process.env.PROOF_HARNESS_ADOPT && require("node:module").registerHooks && !process.execArgv.includes("--test")) {
const { AsyncLocalStorage } = require("node:async_hooks");
const crypto = require("node:crypto");
const fs = require("node:fs");
const inspector = require("node:inspector");
const Module = require("node:module");
const path = require("node:path");
const { fileURLToPath, pathToFileURL } = require("node:url");
const { types } = require("node:util");
const { isMainThread } = require("node:worker_threads");

const { createHash, randomUUID } = crypto;
const settings = JSON.parse(fs.readFileSync(process.env.PROOF_HARNESS_ADOPT, "utf8"));
const sources = new Map(settings.sources.map(name => [path.join(settings.root, name), name]));
const tests = new Map(settings.tests.map(name => [path.join(settings.root, name), name]));
const chosen = settings.select && new Set(settings.select);
const out = path.join(settings.out, `${process.pid}-${randomUUID()}.jsonl`);
const CALLS = 60; // Of one function in one test. More say nothing new.
const main = process.argv[1] && tests.get(realpath(process.argv[1]));
const ofRunner = isMainThread && process.env.NODE_TEST_CONTEXT && main;
if (ofRunner && chosen && ![...chosen].some(name => name === main || name.startsWith(`${main}::`))) process.exit(0);

function realpath(file) {
  try { return fs.realpathSync(file); } catch { return file; }
}

// Values

const hidden = JSON.parse(fs.readFileSync(path.join(__dirname, "private.json"), "utf8"));
const names = new RegExp(hidden.names, "i");
const values = Object.entries(hidden.values).map(([why, pattern]) => [why, new RegExp(pattern)]);
const inherited = new Set(Object.values(process.env).filter(v => v.length >= 8));
const secrets = Object.entries(process.env).filter(([k, v]) => v.length >= 6 && names.test(k)).map(([, v]) => v);
let leftOut = {};

function leave(why) {
  leftOut[why] = (leftOut[why] ?? 0) + 1;
  return { "left out": why };
}

function named(name, value, seen, depth) {
  return value != null && typeof value !== "boolean" && names.test(name) ? leave(name.slice(0, 40)) : plain(value, seen, depth);
}

function words(text) {
  if (inherited.has(text) || secrets.some(s => text.includes(s))) return leave("a value of the environment");
  for (const [why, pattern] of values) if (pattern.test(text)) return leave(why);
  return text.length <= 300 ? text : { text: text.slice(0, 300), length: text.length };
}

// It never runs code of the product to get a value: no getter, no proxy and no toString.
function plain(value, seen = new Map(), depth = 0) {
  switch (typeof value) {
    case "string": return words(value);
    case "number": return Number.isFinite(value) && !Object.is(value, -0) ? value : { number: Object.is(value, -0) ? "-0" : String(value) };
    case "boolean": return value;
    case "undefined": return { undefined: true };
    case "bigint": return { bigint: words(String(value)) };
    case "symbol": return { symbol: String(value.description) };
    case "function": return { function: own(value, "name") || "" };
  }
  if (value === null) return null;
  if (types.isProxy(value)) return { proxy: true };
  if (seen.has(value)) return { "same as": seen.get(value) };
  const above = Object.getPrototypeOf(value);
  const kind = above === null ? "Object" : String(own(own(above, "constructor") ?? {}, "name") ?? "object");
  if (depth >= 5) return { [kind]: "deeper" };
  if (value !== above && names.test(kind) || kind === "Headers") return leave(kind);
  seen.set(value, `${kind}#${seen.size + 1}`);
  const some = (items, count, each) => {
    const shown = items.map(each);
    if (count > items.length) shown.push({ more: count - items.length });
    return shown;
  };
  if (types.isDate(value)) return { Date: Number.isNaN(Date.prototype.getTime.call(value)) ? "invalid" : Date.prototype.toISOString.call(value) };
  if (types.isRegExp(value)) return { RegExp: words(RegExp.prototype.toString.call(value)) };
  if (types.isPromise(value)) return { Promise: true };
  if (types.isMap(value)) return { Map: some([...Map.prototype.entries.call(value)].slice(0, 30), value.size, ([k, v]) =>
    [plain(k, seen, depth + 1), named(typeof k === "string" ? k : "", v, seen, depth + 1)]) };
  if (types.isSet(value)) return { Set: some([...Set.prototype.values.call(value)].slice(0, 30), value.size, v => plain(v, seen, depth + 1)) };
  if (types.isAnyArrayBuffer(value)) return { ArrayBuffer: value.byteLength };
  if (ArrayBuffer.isView(value)) {
    if (Buffer.isBuffer(value)) return { Buffer: words(value.toString("latin1", 0, 300)) };
    return { [kind]: types.isDataView(value) ? value.byteLength : some(Array.from(value.slice(0, 30)), value.length, v => plain(v)) };
  }
  if (Array.isArray(value)) return some(Array.from({ length: Math.min(30, value.length) }, (_, i) => own(value, i)), value.length, v => plain(v, seen, depth + 1));
  const fields = {};
  const keys = Object.keys(value);
  if (types.isNativeError(value)) keys.unshift("message");
  for (const key of keys.slice(0, 40)) {
    const about = Object.getOwnPropertyDescriptor(value, key);
    fields[key] = !about || "value" in about ? named(key, about?.value, seen, depth + 1) : { getter: true };
  }
  if (keys.length > 40) fields.more = keys.length - 40;
  return kind === "Object" ? fields : { [seen.get(value)]: fields };
}

function own(value, key) {
  return types.isProxy(value) ? undefined : Object.getOwnPropertyDescriptor(value, key)?.value;
}

// Lines

const cover = settings.mode !== "judge" && new inspector.Session();
const texts = new Map();
if (cover) {
  cover.connect();
  cover.post("Profiler.enable");
  cover.post("Profiler.startPreciseCoverage", { callCount: true, detailed: true });
}

function text(file) {
  if (!texts.has(file)) texts.set(file, fs.readFileSync(file, "utf8"));
  return texts.get(file);
}

function lines() {
  const ran = {};
  if (!cover) return ran;
  cover.post("Profiler.takePreciseCoverage", (error, report) => {
    if (error) throw error;
    for (const script of report.result) {
      const file = script.url.startsWith("file:") ? fileURLToPath(script.url.replace(/[?#].*/, "")) : script.url;
      if (!sources.has(file) || !script.functions.some(f => f.ranges[0].count)) continue;
      const source = text(file), on = new Uint8Array(source.length);
      if (script.functions.some(f => f.ranges[0].endOffset > source.length)) continue; // Compiled: these are no lines of the source.
      for (const f of script.functions) for (const r of f.ranges) on.fill(r.count ? 1 : 0, r.startOffset, r.endOffset);
      const found = new Set(ran[sources.get(file)]);
      for (let at = 0, line = 1, blank = true, covered = false; at <= source.length; at++) {
        if (at === source.length || source[at] === "\n") {
          if (covered) found.add(line);
          line++; blank = true; covered = false;
        } else if (source[at] > " ") { blank = false; covered ||= on[at] === 1; }
      }
      ran[sources.get(file)] = [...found].sort((a, b) => a - b);
    }
  });
  return ran;
}

// Random values, and programs that no watch can see into

const unseen = settings.unseen, others = new Set(settings.others);
let drew = null, used = new Set(), read = null;

const ours = ([file]) => sources.has(file) || tests.has(file);

function above() {
  return (new Error().stack ?? "").split("\n").map(line => /\(?((?:file:\/\/|node:|\/|[A-Za-z]:\\)[^()]*?):(\d+):\d+\)?$/.exec(line)).filter(Boolean)
    .map(([, file, line]) => [file.startsWith("file:") ? fileURLToPath(file.replace(/[?#].*/, "")) : file, line])
    .filter(([file]) => file !== __filename);
}

// The product or a test asked itself for a value of the moment, such as the time. It is another in each run, unless a test sets the clock.
function reads(value) {
  const [first] = above();
  if (!first || !ours(first)) return;
  read ??= { hash: createHash("sha256"), at: `${sources.get(first[0]) ?? tests.get(first[0])}:${first[1]}` };
  read.hash.update(String(value));
}

function draw(value) {
  const stack = above();
  if (stack[0]?.[0].startsWith("node:")) return; // Node does so for names of its own.
  if (!test && !process.env.PROOF_HARNESS_ADOPT_TEST && !(stack[0] && ours(stack[0]))) return; // A library that is being loaded.
  if (!drew) {
    const [file, line] = stack.find(ours) ?? [];
    drew = { hash: createHash("sha256"), at: file ? `${sources.get(file) ?? tests.get(file)}:${line}` : path.basename(stack[0]?.[0] ?? "a library") };
  }
  drew.hash.update(String(value));
}

function around(object, name, before, after) {
  const real = object?.[name];
  if (typeof real !== "function") return;
  const made = function (...args) {
    before?.(args);
    const found = real.apply(this, args);
    after?.(found, args);
    return found;
  };
  Object.defineProperties(made, Object.getOwnPropertyDescriptors(real));
  object[name] = made;
}

function use(file) {
  if (file instanceof URL) file = file.protocol === "file:" ? fileURLToPath(file) : "";
  if (Buffer.isBuffer(file)) file = String(file);
  if (typeof file !== "string") return;
  for (const name of Object.hasOwn(unseen, path.basename(file)) ? unseen[path.basename(file)] : [])
    if (realpath(path.resolve(file)) === realpath(path.join(settings.root, name))) used.add(name);
}

function started(program, args, folder) {
  for (const word of [program, ...args].flatMap(a => String(a).split(/[\s'"`;|&()<>=,]+/)))
    for (const name of Object.hasOwn(unseen, path.basename(word)) ? unseen[path.basename(word)] : []) used.add(name);
  const first = String(program).trim().split(/\s+/)[0];
  if (!first.includes(path.sep)) return;
  const file = realpath(path.resolve(folder instanceof URL ? fileURLToPath(folder) : folder || ".", first)), inner = path.relative(settings.root, file);
  const parts = inner.split(path.sep);
  if (parts[0] !== ".." && !path.isAbsolute(inner) && !sources.has(file) && !tests.has(file) && !parts.some(p => others.has(p) || p.startsWith("."))) used.add(inner);
}

{
  const drawn = value => draw(ArrayBuffer.isView(value) ? Buffer.from(value.buffer, value.byteOffset, value.byteLength).toString("hex") : value);
  const chance = () => draw(randomUUID());
  around(Math, "random", null, drawn);
  for (const name of ["randomBytes", "randomInt", "randomFill", "randomFillSync"]) around(crypto, name, chance);
  if (globalThis.crypto) around(Object.getPrototypeOf(globalThis.crypto), "getRandomValues", chance);
  if (settings.mode !== "judge") {
    const Real = Date, { now } = Real, { pid } = process;
    around(crypto, "randomUUID", () => reads(randomUUID()));
    if (globalThis.crypto) around(Object.getPrototypeOf(globalThis.crypto), "randomUUID", () => reads(randomUUID()));
    around(Real, "now", null, reads);
    globalThis.Date = new Proxy(Real, {
      construct(kind, args, target) {
        const made = Reflect.construct(kind, args, target);
        if (!args.length) reads(Real.prototype.getTime.call(made));
        return made;
      },
      apply() { reads(now()); return Real(); },
    });
    Object.defineProperty(Real.prototype, "constructor", { value: globalThis.Date, writable: true, configurable: true });
    Object.defineProperty(process, "pid", { get() { reads(pid); return pid; }, enumerable: true, configurable: true });
    const device = args => { if (/^\/dev\/u?random$/.test(String(args[0]))) reads(randomUUID()); };
    for (const name of ["readFile", "open", "readFileSync", "openSync", "createReadStream"]) around(fs, name, device);
    for (const name of ["readFile", "open"]) around(fs.promises, name, device);
  }
  if (Object.keys(unseen).length) {
    for (const name of ["readFile", "readFileSync", "open", "openSync", "createReadStream", "copyFile", "copyFileSync"]) around(fs, name, args => use(args[0]));
    for (const name of ["readFile", "open", "copyFile"]) around(fs.promises, name, args => use(args[0]));
    const programs = require("node:child_process");
    around(programs.ChildProcess.prototype, "spawn", ([o]) => started(o?.file ?? "", o?.args ?? [], o?.cwd));
    for (const name of ["spawnSync", "execFileSync"])
      around(programs, name, ([file, args, o]) => started(file, Array.isArray(args) ? args : [], (Array.isArray(args) ? o : args)?.cwd));
    around(programs, "execSync", ([command, o]) => started(command, [], o?.cwd));
  }
  Module.syncBuiltinESMExports();
}

// Tests

let test = null, calls = [], direct = new Map(), depth = 0, failed = null, seen = 0;

function write(report) {
  const what = { within: process.env.PROOF_HARNESS_ADOPT_TEST, ...report, lines: lines(), calls, left_out: leftOut,
                 direct: [...direct].map(([key, count]) => [...JSON.parse(key), count]),
                 drew: drew ? [[drew.hash.digest("hex"), drew.at]] : [], used: [...used].sort(),
                 read: read ? [[read.hash.digest("hex"), read.at]] : [] };
  if (report.test !== null || calls.length || drew || used.size || read || Object.keys(what.lines).length) fs.appendFileSync(out, JSON.stringify(what) + "\n");
  calls = []; direct = new Map(); leftOut = {}; drew = null; used = new Set(); read = null;
}

function begin(name, file) {
  if (depth++) return; // A test in a test is a part of it.
  write({ test: null });
  test = { name, file, began: performance.now() };
  failed = null; seen++;
  process.env.PROOF_HARNESS_ADOPT_TEST = name;
}

function end(ok, why) {
  if (ok === false) failed ??= String(why ?? "");
  if (--depth || !test) return;
  delete process.env.PROOF_HARNESS_ADOPT_TEST;
  const { name, file, began } = test, now = performance.now();
  test = null;
  write({ test: name, file, ok: failed === null ? ok : false, why: failed === null ? "" : words(failed.slice(0, 300)),
          when: [began, now].map(at => (performance.timeOrigin + at) / 1e3),
          seconds: Math.round((now - began) * 10) / 1e4, unwanted: chosen ? !chosen.has(name) : false });
}

function nodeTests(runner) {
  runner.beforeEach(t => begin(`${main ?? "?"}::${t.fullName ?? t.name}`, main ?? null));
  runner.afterEach(t => end(t.passed, t.error && (t.error.cause?.message ?? t.error.message)));
}

function mocha(Runner) {
  const run = Runner.prototype.run;
  const name = t => `${tests.get(realpath(t.file ?? "")) ?? "?"}::${t.fullTitle()}`;
  Runner.prototype.run = function (...args) {
    if (chosen) this.suite.eachTest(t => { if (!chosen.has(name(t))) t.pending = true; });
    this.on("test", t => begin(name(t), tests.get(realpath(t.file ?? "")) ?? null));
    this.on("fail", (t, error) => { if (depth) failed ??= String(error?.message ?? ""); });
    this.on("test end", t => { if (depth) end(t.isPending() ? null : t.state === "passed", ""); });
    return run.apply(this, args);
  };
}

process.on("exit", code => {
  if (test) { failed ??= "it did not end"; depth = 1; end(false); }
  if (ofRunner && !seen) write({ test: main, file: main, ok: code === 0, why: code === 0 ? "" : `exit code ${code}` });
  else write({ test: null });
});

// Calls. A test gets a stand-in for each function of the product, which notes the call and passes it on.

const inside = new AsyncLocalStorage();
const stand = new WeakMap(), places = new WeakMap();

function place(fn, home) {
  if (places.has(fn)) return places.get(fn);
  const written = Function.prototype.toString.call(fn);
  let found = null;
  if (!written.includes("[native code]"))
    for (const file of [home, ...sources.keys()]) {
      const at = text(file).indexOf(written);
      if (at >= 0) { found = [sources.get(file), text(file).slice(0, at).split("\n").length, params(written)]; break; }
    }
  places.set(fn, found);
  return found;
}

function params(written) {
  const single = /^(?:async\s+)?([\w$]+)\s*=>/.exec(written);
  if (single) return [single[1]];
  if (/^class\b/.test(written)) written = /\bconstructor\s*\([^]*/.exec(written)?.[0] ?? "";
  const found = [];
  let deep = 0, now = "";
  for (const c of written.slice(written.indexOf("(") + 1)) {
    if (c === ")" && !deep || c === "," && !deep) { found.push(now); now = ""; if (c === ")") break; continue; }
    if ("([{".includes(c)) deep++;
    if (")]}".includes(c)) deep--;
    now += c;
  }
  return found.map((p, i) => /^\s*(?:\.\.\.)?([\w$]+)/.exec(p)?.[1] ?? `argument ${i + 1}`);
}

function note(fn, home, self, args, go) {
  const at = inside.getStore() ? null : place(fn, home);
  if (!at) return go();
  const key = JSON.stringify([at[0], at[1]]), count = (direct.get(key) ?? 0) + 1;
  direct.set(key, count);
  if (count > CALLS) return inside.run(true, go);
  const known = new Map(), call = { function: [at[0], at[1], own(fn, "name") ?? ""], in: {} };
  const object = self && typeof self === "object" && !types.isProxy(self) && !types.isModuleNamespaceObject(self) && !stand.has(self);
  if (object) call.this = plain(self, known);
  for (let i = 0; i < args.length; i++) call.in[at[2][i] ?? `argument ${i + 1}`] = named(at[2][i] ?? "", args[i], known, 0);
  calls.push(call);
  const after = () => { if (object) { const now = plain(self); if (JSON.stringify(now) !== JSON.stringify(call.this)) call["this after"] = now; } };
  const threw = error => {
    call.raises = types.isNativeError(error) ? own(own(Object.getPrototypeOf(error), "constructor") ?? {}, "name") ?? "Error" : plain(error);
    if (types.isNativeError(error)) call.message = words(String(own(error, "message") ?? ""));
    after();
  };
  try {
    const result = inside.run(true, go);
    if (types.isPromise(result)) Promise.prototype.then.call(result, value => { call.out = plain(value, known); after(); }, threw);
    else { call.out = plain(result, known); after(); }
    return result;
  } catch (error) { threw(error); throw error; }
}

function wrap(value, home) {
  if (value === null || typeof value !== "function" && typeof value !== "object" || types.isProxy(value)) return value;
  if (typeof value === "object" && (types.isModuleNamespaceObject(value) || ![Object.prototype, null].includes(Object.getPrototypeOf(value)))) return value;
  if (stand.has(value)) return stand.get(value);
  if (typeof value === "function" && /^class\b/.test(Function.prototype.toString.call(value))) methods(value.prototype, home);
  const made = new Proxy(value, {
    apply: (fn, self, args) => note(fn, home, self, args, () => Reflect.apply(fn, self, args)),
    construct: (fn, args, target) => note(fn, home, null, args, () => Reflect.construct(fn, args, target === made ? fn : target)),
    get(target, key, self) {
      const about = Object.getOwnPropertyDescriptor(target, key);
      const found = Reflect.get(target, key, self === made ? target : self);
      return about && typeof found === "function" && key !== "constructor" && (about.configurable || about.writable) ? wrap(found, home) : found;
    },
  });
  stand.set(value, made);
  return made;
}

function methods(prototype, home) {
  for (const key of Reflect.ownKeys(prototype)) {
    const about = Object.getOwnPropertyDescriptor(prototype, key);
    if (key === "constructor" || !about.configurable) continue;
    for (const part of ["value", "get", "set"])
      if (typeof about[part] === "function") {
        const fn = about[part];
        about[part] = new Proxy(fn, { apply: (_, self, args) => note(fn, home, self, args, () => Reflect.apply(fn, self, args)) });
      }
    Object.defineProperty(prototype, key, about);
  }
}

// Loading

const record = settings.mode === "record" && settings.calls !== false;
const load = Module.prototype.require;
let begun = false;
Module.prototype.require = function (request) {
  const got = load.call(this, request);
  if (request === "node:test" && !begun) { begun = true; nodeTests(got); }
  if (typeof got === "function" && /(^|[\\/])runner(\.js)?$/.test(request) && /[\\/]mocha[\\/]lib[\\/]/.test(this.filename) && !begun) { begun = true; mocha(got); }
  if (record && tests.has(this.filename)) {
    let file;
    try { file = Module._resolveFilename(request, this); } catch { return got; }
    if (sources.has(file)) return wrap(got, file);
  }
  return got;
};
const MARK = "proof-harness-watch";
globalThis[Symbol.for(MARK)] = wrap;
Module.registerHooks({
  resolve(specifier, context, next) {
    const found = next(specifier, context);
    if (specifier === "node:test" && !begun) { begun = true; nodeTests(load.call(module, "node:test")); }
    if (record && context.conditions?.includes("import") && context.parentURL?.startsWith("file:") && found.url.startsWith("file:")
        && tests.has(fileURLToPath(context.parentURL.replace(/[?#].*/, ""))) && sources.has(fileURLToPath(found.url)))
      return { url: `${found.url}?${MARK}`, format: "module", shortCircuit: true };
    return found;
  },
  load(url, context, next) {
    if (!url.endsWith(`?${MARK}`)) {
      const got = next(url, context);
      if (got.format !== "commonjs" || !context.conditions?.includes("import") || !url.startsWith("file:") || !tests.has(fileURLToPath(url))) return got;
      // A runner imports a CommonJS test. It loads with the usual `require`, as it does when nobody watches.
      return { format: "module", shortCircuit: true, source: `import { createRequire } from "node:module";\nexport default createRequire(import.meta.url)(${JSON.stringify(fileURLToPath(url))});\n` };
    }
    const real = url.slice(0, -MARK.length - 1), from = JSON.stringify(real);
    let known;
    try { known = load.call(module, fileURLToPath(real)); } catch { known = null; } // It waits as it loads, or fails: the test sees that itself.
    let source = `import * as real from ${from};\nexport * from ${from};\nconst wrap = globalThis[Symbol.for("${MARK}")];\n`;
    const home = JSON.stringify(fileURLToPath(real)), isModule = known !== null && types.isModuleNamespaceObject(known);
    if (known === null || !isModule || "default" in known) source += `const made = wrap(real.default, ${home});\nexport { made as default };\n`;
    if (known) Object.keys(known).filter(n => n !== "default" && /^[A-Za-z_$][\w$]*$/.test(n) && typeof known[n] === "function")
      .forEach((n, i) => { source += `const made${i} = wrap(real[${JSON.stringify(n)}], ${home});\nexport { made${i} as ${n} };\n`; });
    return { format: "module", source, shortCircuit: true };
  },
});
}
