"use strict";

// Compare the application's own global data before its first call and after its last one, as kept.py does for Python.
// Only the inspector can see the variables of a module or closure. It answers in this process, and nothing here calls
// the application.
const types = require("node:util/types");
const { basename, sep } = require("node:path");
const { fileURLToPath } = require("node:url");
const { builtinModules } = require("node:module");

const LIMIT = 100_000; // Objects. A walk over more would cost more than most proofs.
const ITEMS = 1_000_000; // Values in them.
const EARLY = 3; // Rows.
const SHOWN = 20; // Names in one answer.
const PACKAGES = /.*[\\/]node_modules[\\/]((?:@[^\\/]+[\\/])?[^\\/]+)/; // The innermost one.
const OWN = new Set(); // Installed packages that count as the application's own.
const LOADER = new Set(["exports", "require", "module", "__filename", "__dirname"]);
const NAMING = new Set(["length", "name", "prototype", "arguments", "caller"]);
const NUMBERED = new Set(["async_id_symbol", "trigger_async_id_symbol", "kResourceStore"]); // What Node writes on each promise.
const TEXT = Function.prototype.toString;
const FORMATS = Object.values(Object.getOwnPropertyDescriptors(Intl)).map(({ value }) => value)
  .filter(value => typeof value?.prototype?.resolvedOptions === "function").map(({ prototype }) => prototype);
// Objects of these types are read here, or hold nothing themselves.
const KNOWN = new Set([Object, Function, Array, Map, Set, WeakMap, WeakSet, WeakRef, Date, RegExp, Promise, Boolean, Number,
  String, Symbol, BigInt, Error, EvalError, RangeError, ReferenceError, SyntaxError, TypeError, URIError, AggregateError,
  ArrayBuffer, SharedArrayBuffer, DataView, Object.getPrototypeOf(Uint8Array), Int8Array, Uint8Array, Uint8ClampedArray,
  Int16Array, Uint16Array, Int32Array, Uint32Array, Float32Array, Float64Array, BigInt64Array, BigUint64Array,
  (async () => {}).constructor, (function* () {}).constructor, (async function* () {}).constructor]);
const PROTOTYPES = [...KNOWN].map(({ prototype }) => prototype).filter(Boolean);
const GLOBALS = new Set(Reflect.ownKeys(globalThis));
const FIXED = new Set([globalThis, module, module.constructor, process, ...KNOWN, ...PROTOTYPES]); // Never looked into.
const REGISTERED = new Set(Reflect.ownKeys(Symbol).map(name => Symbol[name]).filter(value => typeof value === "symbol"));

// Node's own objects and what each held before the application used it. An application can keep data there as well.
const NODE = new Map();
const listed = new Set(); // The built-in modules in it.

function remember(name, value) {
  if (Object(value) !== value || types.isProxy(value) || value === globalThis || value === process.env || NODE.has(value)) return false;
  const held = new Map();
  for (const key of Reflect.ownKeys(value)) held.set(key, Reflect.getOwnPropertyDescriptor(value, key));
  NODE.set(value, { name, held, often: value === process || name.endsWith(".globalAgent") });
  return true;
}

// What Node's built-in modules hold that are loaded by now.
function builtins(again = false) {
  if (again) {
    NODE.clear();
    listed.clear();
  }
  if (listed.size && listed.loaded === process.moduleLoadList.length) return;
  listed.loaded = process.moduleLoadList.length;
  remember("process", process);
  for (const entry of process.moduleLoadList) {
    const [, id] = entry.split("NativeModule ");
    if (!id || listed.has(id) || !builtinModules.includes(id)) continue;
    listed.add(id);
    const found = require(id);
    FIXED.add(found);
    if (!remember(id, found)) continue;
    for (const [key, { value }] of NODE.get(found).held) {
      if (typeof key === "string" && key.startsWith("_")) continue;
      const name = `${id.replace(/^_(http|tls)_.*/, "$1")}.${label(key)}`;
      if (remember(name, value) && typeof value === "function") remember(`${name}.prototype`, own(value, "prototype"));
    }
  }
}

// The keys of one of Node's objects that hold something else now. Node writes to its own under a name with "_".
const altered = (value, held) => Reflect.ownKeys(value).filter(key => {
  const before = held.get(key);
  if (typeof key !== "string" || before && (key.startsWith("_") || key === "totalSocketCount")) return false;
  const now = Reflect.getOwnPropertyDescriptor(value, key);
  return !before || !Object.is(now.value, before.value) || now.get !== before.get;
});

// Whether the application keeps something on an object of Node's that a quick walk leaves out.
const elsewhere = () => [...NODE].some(([value, { held, often }]) => !often && altered(value, held).length > 0);

// Take away what the application gave to Node's objects, and put back what it replaced.
function reset(full = true) {
  for (const [value, { held, often }] of NODE) {
    if (!full && !often) continue;
    for (const key of altered(value, held)) {
      if (held.has(key)) Reflect.defineProperty(value, key, held.get(key));
      else if (!Reflect.deleteProperty(value, key)) throw new Error(`${NODE.get(value).name}.${key} is there for good`);
    }
    for (const [key, property] of held) if (!Object.hasOwn(value, key)) Reflect.defineProperty(value, key, property);
  }
}

const packages = new Map();
// The installed package that this file is from. Each promise asks for one.
function origin(file) {
  if (!packages.has(file)) packages.set(file, PACKAGES.exec(file)?.[1].replace("\\", "/"));
  return packages.get(file);
}

// Whether the application's authors wrote this file, rather than a package's or Node's.
const ours = file => !file.startsWith("node:") && !file.startsWith(__dirname + sep) && (origin(file) === undefined || OWN.has(origin(file)));

class Unread extends Error {}
class Full extends Error {}

// An object that was met before: the name of that data, and where in it.
class Same {
  constructor(name, at) { this.name = name; this.at = at; }
}

const native = value => TEXT.call(value).endsWith("{ [native code] }");
const own = (value, key) => Reflect.getOwnPropertyDescriptor(value, key)?.value;
// Whether this is an iterator of JavaScript itself. Nothing shows how far it is.
function steps(value) {
  for (let part = value; part; part = Object.getPrototypeOf(part)) {
    if (types.isProxy(part)) return false;
    const next = own(part, "next");
    if (next !== undefined) return typeof next === "function" && !types.isProxy(next) && native(next);
  }
  return false;
}
const label = key => typeof key === "symbol" ? `[${key.description}]` : key;

function connect() {
  const { Session } = require("node:inspector");
  const session = new Session();
  session.connect();
  const post = (method, params) => {
    let reply;
    session.post(method, params, (error, result) => { reply = { error, result }; });
    if (!reply || reply.error) throw new Unread(`${method} failed`);
    return reply.result;
  };
  const held = { value: undefined };
  const urls = new Map();
  const remotes = new Map();
  const key = Symbol("proof-harness");
  globalThis[key] = held;
  const { objectId } = post("Runtime.evaluate", {
    expression: `globalThis[Object.getOwnPropertySymbols(globalThis).find(key => key.description === "proof-harness")]` }).result;
  delete globalThis[key];
  return {
    post,
    functions: new WeakMap(), // What does not change about a function.
    urls,
    // The properties that only the inspector shows, by name.
    inside(value) {
      const kept = remotes.get(value);
      if (kept) return post("Runtime.getProperties", { objectId: kept, ownProperties: true });
      held.value = value;
      const { result } = post("Runtime.callFunctionOn", { objectId, functionDeclaration: "function () { return this.value }" });
      const found = post("Runtime.getProperties", { objectId: result.objectId, ownProperties: true });
      post("Runtime.releaseObject", { objectId: result.objectId });
      return found;
    },
    // Be quicker about a function that every walk looks into, until the application is loaded again.
    keep(value) {
      if (remotes.has(value)) return;
      held.value = value;
      remotes.set(value, post("Runtime.callFunctionOn", {
        objectId, functionDeclaration: "function () { return this.value }", objectGroup: "kept" }).result.objectId);
    },
    release() {
      if (remotes.size) post("Runtime.releaseObjectGroup", { objectGroup: "kept" });
      remotes.clear();
    },
    // The object itself that the inspector named.
    take(remote) {
      if (!remote?.objectId) return remote?.unserializableValue ? Number(remote.unserializableValue.replace("n", "")) : remote?.value;
      post("Runtime.callFunctionOn", { objectId, functionDeclaration: "function (value) { this.value = value }",
        arguments: [{ objectId: remote.objectId }] });
      const { value } = held;
      held.value = undefined;
      return value;
    },
    // Where each script came from. The names of the built-in ones start with "node:". The quick way leaves out scripts
    // of which nothing runs any more.
    scripts() {
      post("Profiler.enable");
      for (const { scriptId, url } of post("Profiler.getBestEffortCoverage").result) urls.set(scriptId, url);
      post("Profiler.disable");
    },
    // The sure way, which also hears of every later script until it is stopped.
    follow() {
      const heard = ({ params }) => urls.set(params.scriptId, params.url);
      session.on("Debugger.scriptParsed", heard);
      post("Debugger.enable");
      post("Debugger.setSkipAllPauses", { skip: true });
      return () => {
        post("Debugger.disable");
        session.off("Debugger.scriptParsed", heard);
      };
    },
  };
}

// What the application's global data holds, as facts that are the same when the application is loaded again.
class Walk {
  constructor(look, { roots = [], modules, full = true, keep = false } = {}) {
    Object.assign(this, { look, modules, keep, found: new Map(), unread: new Map(), seen: new Map(), scopes: new Map(),
      classes: new Map(), items: 0, queue: [...roots], weak: [], packages: new Map() });
    builtins();
    for (const key of Reflect.ownKeys(globalThis)) {
      if (!GLOBALS.has(key) && !String(key).startsWith("Symbol(undici.")) this.queue.push([`global.${label(key)}`, own(globalThis, key)]);
    }
    for (const [value, { name, held, often }] of NODE) {
      if (full || often) for (const key of altered(value, held)) this.queue.push([`${name}.${key}`, own(value, key)]);
    }
    this.queue.push(["process.env", { ...process.env }], ["process.on", process.eventNames().map(name => [name, process.listenerCount(name)])]);
    for (const [file, { exports }] of Object.entries(require.cache)) {
      if (ours(file)) this.exports(file, exports);
      else if (Object(exports) === exports) this.packages.set(exports, file);
    }
    for (const [file, exports] of modules ?? []) this.exports(file, exports);
    try {
      for (const [name, value] of this.queue) this.data(name, value);
      while (this.weakly()) for (const [name, value] of this.queue) if (!this.found.has(name)) this.data(name, value);
    } catch (error) {
      if (!(error instanceof Full)) throw error;
      this.unread.set("the data", `more than ${LIMIT} objects`);
    }
    // Keep nothing alive that the application would let go.
    this.seen = this.scopes = this.classes = this.queue = this.weak = this.packages = this.modules = null;
  }

  // The names of the data that differ.
  changes(before) {
    return [...new Set([...before.found.keys(), ...this.found.keys()])].filter(name => !equal(before.found.get(name), this.found.get(name)));
  }

  // Those that hold something else, rather than only an object that changed data holds as well. That is named itself.
  altered(before) {
    const moved = new Set(this.changes(before));
    const settled = facts => facts?.map(fact => fact instanceof Same && moved.has(fact.name) ? fact.name : fact);
    const found = [...moved].filter(name => !equal(settled(before.found.get(name)), settled(this.found.get(name))));
    return found.length ? found : [...moved];
  }

  // Look at what weak collections hold under objects that something else keeps. What only they know depends on when memory
  // was freed, and the application cannot ask for it. False when there is nothing new.
  weakly() {
    let more = false;
    for (const { name, value, done } of this.weak) {
      const inner = this.look.inside(value).internalProperties.find(({ name }) => name === "[[Entries]]");
      const entries = inner ? Object.values(this.look.take(inner.value)) : [{ value: WeakRef.prototype.deref.call(value) }];
      const found = entries.map(entry => "key" in entry ? [entry.key, entry.value] : [entry.value, undefined])
        .filter(([key]) => !done.has(key) && (this.seen.has(key) || FIXED.has(key)));
      const at = new Map(found.map(([key]) => [key, this.seen.has(key) ? `${this.seen.get(key).name} ${this.seen.get(key).at}` : ""]));
      for (const [key, held] of found.sort(([a], [b]) => at.get(a) < at.get(b) ? -1 : 1)) {
        done.add(key);
        this.data(name, key);
        this.data(name, held);
        more = true;
      }
    }
    return more;
  }

  exports(file, exports) {
    const base = this.base(file);
    if (Object(exports) !== exports || types.isProxy(exports)) return this.queue.push([base, exports]);
    if (typeof exports === "function") this.queue.push([`${base}.${own(exports, "name") || "default"}`, exports]);
    // A module of its own kind shows its exports only when they are read, and one can still have no value.
    for (const key of Reflect.ownKeys(exports)) {
      if (!NAMING.has(key)) this.queue.push([`${base}.${label(key)}`, own(exports, key)]);
    }
  }

  base(file) {
    const name = basename(file).replace(/\.[^.]*$/, "") || "eval";
    return origin(file) ? `${origin(file)}/${name}` : name;
  }

  script(id) {
    const { urls } = this.look;
    if (!urls.has(id)) this.look.follow()();
    const url = urls.get(id) ?? "";
    return url.startsWith("file:") ? fileURLToPath(url) : url;
  }

  data(name, value) {
    const facts = this.found.get(name) ?? [];
    this.found.set(name, facts);
    const pending = [value];
    while (pending.length) {
      value = pending.pop();
      if (typeof value === "symbol" ? REGISTERED.has(value) || Symbol.keyFor(value) !== undefined
        : Object(value) !== value || FIXED.has(value) || this.packages.has(value)) {
        facts.push(this.packages.get(value) ?? value);
        continue;
      }
      const known = this.seen.get(value);
      if (known) {
        facts.push(known);
        continue;
      }
      this.seen.set(value, new Same(name, facts.length));
      if (this.seen.size > LIMIT) throw new Full();
      if (typeof value === "symbol") {
        facts.push(String(value));
        continue;
      }
      try {
        const [fact, inside] = typeof value === "function" ? this.function(value) : this.object(value, name);
        this.items += inside.length;
        if (this.items > ITEMS) throw new Full();
        facts.push(fact, inside.length);
        for (let i = inside.length - 1; i >= 0; i--) pending.push(inside[i]);
      } catch (error) {
        if (error instanceof Full) throw error;
        if (!this.unread.has(name)) this.unread.set(name, error instanceof Unread ? error.message : String(error?.name));
      }
    }
  }

  // Every property with its value, or with its accessors, which are not called.
  properties(value, skipped = new Set()) {
    const found = [Object.isExtensible(value)];
    for (const key of Reflect.ownKeys(value)) {
      if (skipped.has(key) || typeof key === "symbol" && NUMBERED.has(key.description)) continue;
      const property = Reflect.getOwnPropertyDescriptor(value, key);
      if (property) found.push(key, ...("value" in property ? [property.value] : [property.get, property.set]));
    }
    return found;
  }

  function(value) {
    let known = this.look.functions.get(value);
    if (known && !(known.first && !this.scopes.get(known.script)?.some(({ first }) => first === known.first))) return this.parts(value, known, []);
    if (types.isProxy(value)) throw new Unread("Proxy");
    const { internalProperties = [], privateProperties = [] } = this.look.inside(value);
    const inner = new Map(internalProperties.map(({ name, value }) => [name, value]));
    if (inner.has("[[TargetFunction]]")) {
      return ["bound", [...["[[TargetFunction]]", "[[BoundThis]]", "[[BoundArgs]]"].map(name => this.look.take(inner.get(name))),
        ...this.properties(value, NAMING)]];
    }
    const place = inner.get("[[FunctionLocation]]")?.value;
    if (!place) return [`native ${own(value, "name")}`, native(value) ? [] : this.properties(value)];
    const scopes = Object.values(this.look.take(inner.get("[[Scopes]]"))).filter(({ description }) => description !== "Global");
    const file = this.script(place.scriptId);
    const written = ours(file);
    const last = scopes.at(-1);
    const shared = last && this.shared(last, file, written);
    if (shared) scopes.pop();
    // The number of a script changes when it is loaded again.
    const fact = `${file || TEXT.call(value)}:${place.lineNumber}:${place.columnNumber}`;
    const factory = shared && scopes.some(({ description }) => description.startsWith("Closure"));
    const first = known?.first;
    known = { fact, script: place.scriptId, base: this.base(file), written, factory, still: !written && !scopes.length };
    // Nothing can name a module that only an expression loads.
    if (written && !this.modules && /\bimport\s*\(/.test(TEXT.call(value))) {
      this.unread.set(`${known.base}.${own(value, "name") || "default"}`, "import()");
    }
    if (written && shared) {
      known.first = this.variables(known, last.object, first ?? value);
      if (this.keep && known.first === value) this.look.keep(value);
    }
    // The rest of a function without variables of its own is found without the inspector, which takes most of the time.
    if (!scopes.length && !privateProperties.length) this.look.functions.set(value, known);
    const inside = known.still ? [] : scopes.flatMap(({ object }) => this.properties(object));
    for (const { name, value: field } of privateProperties) if (field) inside.push(name, this.look.take(field));
    return this.parts(value, known, inside);
  }

  parts(value, { fact, base, written, factory, still }, inside) {
    if (still) return [fact, []];
    if (!written || factory) {
      return [fact, [...inside, ...this.properties(value, NAMING), ...this.properties(own(value, "prototype") ?? {}, NAMING)]];
    }
    const named = `${base}.${own(value, "name") || "default"}`;
    for (const part of [value, own(value, "prototype")]) {
      if (Object(part) !== part) continue;
      for (const key of Reflect.ownKeys(part)) {
        if (part === value ? NAMING.has(key) : key === "constructor") continue;
        const { value: field, get, set } = Reflect.getOwnPropertyDescriptor(part, key);
        this.queue.push([`${named}.${label(key)}`, get || set ? [get, set] : field]);
      }
    }
    return [fact, inside];
  }

  // Whether the outermost variables are those of a whole file, which every function of it shares.
  shared(scope, file, written) {
    if (scope.description === "Module" || file.startsWith("node:")) return true;
    if (scope.description !== "Closure") return false;
    if (written) return true;
    // Another copy of a package's closure can hold data of the application.
    const { exports } = require.cache[file] ?? {};
    const functions = [exports, ...(Object(exports) === exports ? Reflect.ownKeys(exports).map(key => own(exports, key)) : [])]
      .filter(value => typeof value === "function" && !types.isProxy(value)).slice(0, 1);
    return functions.some(value => {
      const inner = this.look.inside(value).internalProperties?.find(({ name }) => name === "[[Scopes]]");
      const outer = inner && Object.values(this.look.take(inner.value)).findLast(({ description }) => description === "Closure");
      return outer && equal(this.properties(outer.object), this.properties(scope.object));
    });
  }

  // The variables of one of the application's files, and the function that they were first read through. A second copy of
  // a closure at the end of the chain has other values.
  variables({ base, script }, object, first) {
    const values = this.properties(object);
    const copies = this.scopes.get(script) ?? [];
    this.scopes.set(script, copies);
    const same = copies.find(copy => equal(copy.values, values));
    if (same) return same.first;
    copies.push({ first, values });
    for (const key of Reflect.ownKeys(object)) {
      if (!LOADER.has(key)) this.queue.push([`${base}.${label(key)}`, own(object, key)]);
    }
    return first;
  }

  object(value, name) {
    if (types.isProxy(value)) throw new Unread("Proxy");
    if (types.isModuleNamespaceObject(value)) {
      return ["module", FIXED.has(own(value, "default")) ? [] : this.properties(value)];
    }
    if (types.isTypedArray(value)) return ["", [Object.getPrototypeOf(value), value.buffer, value.byteOffset, value.length]];
    const inside = [Object.getPrototypeOf(value), ...this.properties(value)];
    let fact = "";
    if (types.isMap(value)) inside.push(...[...Map.prototype.entries.call(value)].flat());
    else if (types.isSet(value)) inside.push(...Set.prototype.values.call(value));
    else if (types.isDate(value)) fact = Date.prototype.getTime.call(value);
    else if (types.isRegExp(value)) fact = RegExp.prototype.toString.call(value);
    else if (types.isBoxedPrimitive(value)) inside.push(value.valueOf());
    else if (types.isAnyArrayBuffer(value)) fact = Buffer.from(value).toString("latin1");
    else if (types.isDataView(value)) inside.push(value.buffer, value.byteOffset, value.byteLength);
    else if (types.isWeakMap(value) || types.isWeakSet(value)) this.weak.push({ name, value, done: new Set() });
    else if (types.isPromise(value)) {
      const inner = new Map(this.look.inside(value).internalProperties.map(({ name, value }) => [name, value]));
      fact = inner.get("[[PromiseState]]").value;
      if (fact === "pending") throw new Unread("a pending Promise");
      inside.push(this.look.take(inner.get("[[PromiseResult]]")));
    } else if (own(Object.getPrototypeOf(value) ?? {}, Symbol.toStringTag) === "WeakRef") {
      this.weak.push({ name, value, done: new Set() });
    } else if (FORMATS.includes(Object.getPrototypeOf(value))) {
      return [JSON.stringify(value.resolvedOptions()), []];
    } else if (types.isExternal(value) || steps(value)) throw new Unread("an iterator");
    if (this.hidden(value)) {
      for (const { name, value: field } of this.look.inside(value).privateProperties ?? []) {
        if (field) inside.push(name, this.look.take(field));
      }
    }
    return [fact, inside];
  }

  // Whether a class of this object has private fields. One made by native code can hold what nobody can read.
  hidden(value) {
    let found = false;
    for (let part = value; part; part = Object.getPrototypeOf(part)) {
      const made = own(part, "constructor");
      if (typeof made !== "function" || types.isProxy(made)) continue;
      if (!this.classes.has(made)) {
        const text = TEXT.call(made);
        this.classes.set(made, text.endsWith("{ [native code] }") && !KNOWN.has(made) ? undefined : text.includes("#"));
      }
      const known = this.classes.get(made);
      if (known === undefined) throw new Unread(own(made, "name") || "a native object");
      found ||= known;
    }
    return found;
  }
}

function equal(a, b) {
  return a?.length === b?.length && (a ?? []).every((value, i) => Object.is(value, b[i]) ||
    value instanceof Same && b[i] instanceof Same && value.name === b[i].name && value.at === b[i].at);
}

// What keeps running. Standard error can be a pipe or a terminal.
const running = () => process.getActiveResourcesInfo?.().filter(name => !/^(TTY|Pipe)Wrap$/.test(name)) ?? [];

class Watch {
  constructor(roots, { changed = new Set(), modules } = {}) {
    Object.assign(this, { roots, changed, modules });
    this.running = running().length;
    this.look = connect();
    this.look.scripts();
    this.before = this.walk();
    this.rows = 0;
    this.unread = new Map(this.before.unread);
  }

  walk() {
    return new Walk(this.look, { roots: this.roots, modules: this.modules?.() });
  }

  // Before each row. Compare early as well, because data can be back where it was after the last row, which is often the
  // first. A value that goes back and forth is away after an odd number of rows.
  row() {
    if (this.rows++ === EARLY) this.glance();
  }

  glance() {
    const after = this.walk();
    for (const name of after.altered(this.before)) this.changed.add(name);
    for (const [name, reason] of after.unread) this.unread.set(name, reason);
  }

  // The last line of a worker, after its last row: the names of the data that changed, and what could not be read.
  close() {
    this.glance();
    if (running().length > this.running) this.unread.set("a timer or connection", "it is still open");
    return farewell([...this.changed].filter(name => !this.unread.has(name)),
      [...this.unread].map(([name, reason]) => `${name} (${reason})`));
  }
}

function farewell(changed, unread) {
  const cut = names => [...names.slice(0, SHOWN), ...(names.length > SHOWN ? [`${names.length - SHOWN} more`] : [])]
    .map(name => name.slice(0, 200));
  return `${JSON.stringify({ $kept: { changed: cut(changed), unread: cut(unread) } })}\n`;
}

builtins(); // Before the application is loaded.

module.exports = { FIXED, Walk, Watch, builtins, connect, elsewhere, equal, farewell, origin, ours, reset, OWN };
