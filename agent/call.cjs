"use strict";

// Keep stdout for the engine even when the app logs during startup.
global.console = new console.Console(process.stderr);
const fs = require("node:fs");
const { resolve } = require("node:path");
const { OWN, Watch } = require("./kept.cjs");

const HEADER = 24;
const WORD = 8;
const BASE = 2 ** 32;
const REQUEST = Buffer.from("RFI1").readUInt32LE();
const RESPONSE = Buffer.from("RFO1").readUInt32LE();

let branches; // Only a caller that looks for inputs loads it.
let pushed; // One byte read ahead to tell binary requests from JSON.
let source = 0;
let sink = 1;

// Move the protocol streams away from the app and its own children.
function reserveStreams() {
  if (process.platform === "win32") return;
  source = fs.openSync("/dev/fd/0", "r");
  sink = fs.openSync("/dev/fd/1", "w");
  // Opening a file takes the lowest free descriptor.
  fs.closeSync(0);
  fs.openSync("/dev/null", "r");
  fs.closeSync(1);
  try {
    fs.openSync("/dev/fd/2", "a");
  } catch {
    fs.openSync("/dev/null", "a"); // Standard error can be a socket, which cannot be reopened.
  }
}

function fill(bytes, offset, length) {
  if (pushed === undefined) return fs.readSync(source, bytes, offset, length, null);
  bytes[offset] = pushed;
  pushed = undefined;
  return 1;
}

function readFully(bytes, start, end, allowEof = false) {
  let offset = start;
  while (offset < end) {
    const count = fill(bytes, offset, end - offset);
    if (count === 0) {
      if (allowEof && offset === start) return false;
      throw new Error("Truncated request frame");
    }
    offset += count;
  }
  return true;
}

function writeFully(bytes, end) {
  let offset = 0;
  while (offset < end) {
    const count = fs.writeSync(sink, bytes, offset, end - offset, null);
    if (count === 0) throw new Error("Short response write");
    offset += count;
  }
}

function decode(view, offset) {
  const low = view.getInt32(offset, true);
  const high = view.getInt32(offset + 4, true);
  if (high === (low >> 31)) return low;

  const value = high * BASE + (low >>> 0);
  if (!Number.isSafeInteger(value)) throw new RangeError("Unsafe integer input");
  return value;
}

function encode(view, offset, value) {
  if (!Number.isSafeInteger(value)) throw new RangeError("Expected a safe integer observation");
  const low = value | 0;
  // Floor preserves the borrow for negative values with a nonzero low word.
  const high = value === low ? low >> 31 : Math.floor(value / BASE);
  view.setInt32(offset, low, true);
  view.setInt32(offset + 4, high, true);
}

function unsupported(value, reason) {
  const type = value === null ? "null" : typeof value === "object" ? value.constructor?.name ?? "object" : typeof value;
  return { $unsupported: `${type}: ${String(reason).split("\n")[0].slice(0, 200)}` };
}

// Write every digit a whole number holds, and never an exponent.
function number(value) {
  if (!Number.isFinite(value)) return unsupported(value, value);
  if (Number.isInteger(value)) return Number.isSafeInteger(value) ? value : { $decimal: String(BigInt(value)) };
  const [digits, zeros] = String(Math.abs(value)).split("e-");
  if (!zeros) return value;
  return { $decimal: `${value < 0 ? "-" : ""}0.${"0".repeat(zeros - 1)}${digits.replace(".", "")}` };
}

// An application's object must never read as a form only a caller may write.
function genuine(value) {
  const [key, more] = Object.keys(value);
  const marker = more === undefined && ["$decimal", "$text", "$unsupported"].includes(key);
  return marker && typeof value[key] === "string" ? unsupported(value, `the key ${key}`) : value;
}

// Keep every value JSON would silently turn into null or an empty object.
function plain(key, value) {
  const raw = this[key]; // A toJSON method has already run on value.
  if (typeof value === "bigint") return { $decimal: String(value) };
  if (typeof value === "number") return number(value);
  if (typeof value === "string" && /\p{Surrogate}/u.test(value)) return unsupported(value, "half a character");
  if (raw instanceof Date && Number.isNaN(raw.getTime())) return unsupported(raw, raw);
  if (value === undefined && (raw !== undefined || Array.isArray(this))) return unsupported(raw, "undefined");
  if (typeof value === "function" || typeof value === "symbol") return unsupported(value, String(value));
  if (value === null || typeof value !== "object") return value;
  if (value instanceof Error) return unsupported(value, value);
  // JSON writes only the items of a list and the visible properties of an object.
  const [names, list] = [Object.getOwnPropertyNames(value), Array.isArray(value)];
  if (names.length !== (list ? value.length + 1 : Object.keys(value).length)) {
    const lost = names.find(name => list ? name !== "length" && !(name < value.length) : !Object.prototype.propertyIsEnumerable.call(value, name));
    return unsupported(value, lost === undefined ? "a gap in a list" : `JSON would drop its property ${lost}`);
  }
  if (list) return value;
  if (value instanceof Map) {
    const names = new Set([...value.keys()].filter(name => typeof name !== "symbol").map(String));
    return names.size === value.size ? genuine(Object.fromEntries(value)) : unsupported(value, "two keys with one name");
  }
  if (value instanceof Set) return [...value];
  const parent = Object.getPrototypeOf(value);
  const bare = parent && parent !== Object.prototype && Object.keys(value).length === 0;
  return bare ? unsupported(value, "no public fields") : genuine(value);
}

// A value that cannot be written is the caller's problem. It must never look like the application's error.
function text(value) {
  try {
    return JSON.stringify(value, plain) ?? JSON.stringify(unsupported(value, "undefined"));
  } catch (error) {
    return JSON.stringify(unsupported(value, error?.message));
  }
}

function raised(error) {
  const named = error?.name && error.name !== "Error" ? error.name : error?.constructor?.name;
  return JSON.stringify({ $raised: String(named ?? typeof error), message: String(error?.message ?? error) });
}

function* lines() {
  const chunk = Buffer.alloc(65536);
  let parts = [];
  for (let count; (count = fill(chunk, 0, chunk.length)) > 0;) {
    let start = 0;
    for (let end; (end = chunk.subarray(0, count).indexOf(10, start)) >= 0; start = end + 1) {
      parts.push(Buffer.from(chunk.subarray(start, end)));
      yield Buffer.concat(parts).toString();
      parts = [];
    }
    if (start < count) parts.push(Buffer.from(chunk.subarray(start, count)));
  }
  if (parts.length) throw new Error("Truncated JSON request");
}

// A long number may not fit a JavaScript number. Refuse to test a value the rule did not name.
function exactly(key, value, context) {
  if (typeof value === "number") {
    const places = context.source.split(".")[1]?.length ?? 0;
    if (value.toFixed(places) !== context.source) throw new RangeError(`Unsafe number input ${context.source}`);
  }
  return value;
}

function parse(line) {
  return /[\d.]{16}/.test(line) ? JSON.parse(line, exactly) : JSON.parse(line);
}

const waits = value => typeof value?.then === "function";
const drained = value => typeof value?.next === "function" && value[Symbol.iterator] ? [...value] : value;

class Stop extends Error {}

function make(Type) {
  try {
    return new Type();
  } catch (error) {
    throw new Stop(`the constructor raised ${error}`);
  }
}

// JavaScript fills a missing value with undefined, which can raise an error the application never meant.
function accept(target, name, width) {
  if (target.length > width) throw new Stop(`${name} needs ${target.length} values and the rule gives ${width}`);
}

// An application error is an observation, not a crash.
function direct(play) {
  const reply = play.planned
    ? values => `[${values.map(text).join(",")}]`
    : value => `{"$return":${text(value)}}`;
  let checked = false;
  return row => {
    if (!checked) play.accept?.(row.length);
    checked = true;
    let result;
    try {
      result = drained(play(row));
    } catch (error) {
      if (error instanceof Stop) throw error;
      return raised(error);
    }
    return waits(result) ? result.then(reply, raised) : reply(result);
  };
}

// Each line is a batch of rows.
async function serveValues(reply, watch) {
  for (const line of lines()) {
    const replies = [];
    for (const row of parse(line)) {
      watch.row();
      const entry = reply(row);
      replies.push(typeof entry === "string" ? entry : await entry);
    }
    const bytes = Buffer.from(`[${replies.join(",")}]\n`);
    writeFully(bytes, bytes.length);
  }
}

// Read observations by name from a map, a record or the object under test.
async function pick(from, names) {
  const found = [];
  for (const name of names) {
    let shown;
    try {
      if (from instanceof Map ? !from.has(name) : !(name in from)) continue;
      const value = from instanceof Map ? from.get(name) : from[name];
      shown = text(await (typeof value === "function" ? value.call(from) : value));
    } catch (error) {
      shown = JSON.stringify(unsupported(error, error?.message)); // The action itself raised nothing.
    }
    found.push(`"${name}":${shown}`);
  }
  return found;
}

async function observed(owner, value, names) {
  const record = value !== null && typeof value === "object" &&
    !(Array.isArray(value) || value instanceof Set || value instanceof Date);
  if (record || value === undefined || names.length > 1) {
    const found = await pick(record ? value : owner, names);
    if (found.length || !(names.length === 1 || Array.isArray(value))) return `{${found.join(",")}}`;
  }
  return `{"$return":${text(value)}}`;
}

// Make one new object, and check it against the rule the first time.
function maker(Type, name, actions) {
  let checked = false;
  return async start => {
    if (!checked) accept(Type, name, start.length);
    const owner = await (Type.prototype ? new Type(...start) : Type(...start));
    for (const action of checked ? [] : Object.keys(actions)) {
      if (typeof owner?.[action] !== "function") throw new Error(`${name} has no method ${action}`);
      accept(owner[action], `${name}.${action}`, actions[action][0].length);
    }
    checked = true;
    return owner;
  };
}

// Each row's last two values are the calls of two callers that use one new object at once.
function together(name, { do: actions, switches, after }, application, note) {
  const { Schedules, fault } = require("./schedules.cjs");
  let sampled = false;
  const step = (owner, [action, ...values]) => ({
    call: () => owner[action](...values),
    raised,
    reply(value) {
      const names = actions[action][1];
      const lost = value === undefined && names.find(field => field in owner);
      if (lost) {
        fault(`${name}.${action} returns nothing, and another caller may change ${lost} before it is read. Return it, ` +
          `or name an observation that ${name} does not have and expect null`);
      }
      return observed({}, drained(value), names); // Only what it returned counts.
    },
  });
  const read = async (owner, action) => {
    try {
      return await observed(owner, drained(await owner[action]()), actions[action][1]);
    } catch (error) {
      return raised(error);
    }
  };
  const begin = (Type, row) => {
    const given = () => structuredClone(row); // The application may keep or change what it is given.
    return {
      make: () => maker(Type, name, actions)(given().slice(0, -2)),
      calls: (owner, caller) => given().at(caller - 2).map(values => step(owner, values)),
      async after(owner) {
        const found = [];
        for (const action of after) found.push(await read(owner, action));
        return found;
      },
    };
  };
  const schedules = new Schedules(switches, application, begin, (text, matters = true) => {
    note(text);
    sampled ||= matters;
  });
  const reply = async row => {
    const found = await schedules.explore(row);
    const shown = [...found.values()].map(([order, times, deadlock, history, replies, others, reads]) => {
      const head = `{"order":${JSON.stringify(order)},"times":${times}`;
      if (deadlock) return `${head},"deadlock":${JSON.stringify(deadlock)}}`;
      return `${head},"history":"${history}","replies":[[${replies}],[${others}]],"after":[${reads}]}`;
    });
    return `{"$threads":{${sampled ? '"sampled":true' : `"switches":${switches}`},"schedules":[${shown}]}}`;
  };
  reply.kept = { changed: schedules.changed, modules: () => application.spaces };
  return reply;
}

// Tell the project what a result does not cover, each thing once.
function noting(path) {
  const told = new Set();
  return text => {
    if (path && !told.has(text)) fs.appendFileSync(path, `${text}\n`);
    told.add(text);
  };
}

// Each row makes one new object, then calls the methods its last value names.
function sequence(Type, name, actions) {
  const make = maker(Type, name, actions);
  return async row => {
    const owner = await make(row.slice(0, -1));
    const entries = [];
    for (const [action, ...values] of row.at(-1)) {
      let value;
      try {
        value = drained(await owner[action](...values));
      } catch (error) {
        entries.push(raised(error));
        continue;
      }
      entries.push(await observed(owner, value, actions[action][1]));
    }
    return `[${entries.join(",")}]`;
  };
}

async function serve(held, play, reply = direct(play)) {
  if (branches) {
    const rows = (function* () { for (const line of lines()) yield parse(line); })();
    await branches.explore(reply, rows, line => {
      const bytes = Buffer.from(`${line}\n`);
      writeFully(bytes, bytes.length);
    });
    return;
  }
  const watch = new Watch(held, reply.kept); // Schedules bring the application back, so they tell what they changed.
  await answer(play, reply, watch);
  const last = Buffer.from(watch.close());
  writeFully(last, last.length);
}

async function answer(play, reply, watch) {
  const first = Buffer.alloc(1);
  if (fs.readSync(source, first, 0, 1, null) === 0) return;
  pushed = first[0];
  if (pushed === 0x5b) return serveValues(reply, watch);
  if (!play) throw new Error("A sequence rule needs the JSON protocol");

  let inputs, outputs;
  let bytes = new Uint8Array(HEADER);
  let view = new DataView(bytes.buffer);

  while (readFully(bytes, 0, HEADER, true)) {
    if (inputs === undefined) {
      inputs = view.getUint32(8, true);
      outputs = view.getUint32(12, true);
      if (inputs < 1 || inputs > 256 || outputs < 1 || outputs > 256) throw new Error("Invalid column count");
      play.accept?.(inputs);
    }
    const rows = view.getUint32(4, true);
    if (view.getUint32(0, true) !== REQUEST || rows > 65_536 ||
        view.getUint32(8, true) !== inputs || view.getUint32(12, true) !== outputs) {
      throw new Error("Invalid request header or shape");
    }

    const inputSize = WORD * (inputs + 1);
    const end = HEADER + rows * WORD * (Math.max(inputs, outputs) + 1);
    if (end > bytes.length) {
      const grown = new Uint8Array(end);
      grown.set(bytes.subarray(0, HEADER));
      bytes = grown;
      view = new DataView(bytes.buffer);
    }

    // Right-align requests and write responses from the left. Even expanding
    // rows can only overwrite input that has already been consumed.
    let src = end - rows * inputSize;
    let dst = HEADER;
    readFully(bytes, src, end);
    view.setUint32(0, RESPONSE, true);

    for (let row = 0; row < rows; row++) {
      watch.row();
      if (dst !== src) bytes.copyWithin(dst, src, src + WORD);
      dst += WORD;
      src += WORD;

      // Give each call its own input so a module may retain or mutate it.
      const input = new Array(inputs);
      for (let i = 0; i < inputs; i++, src += WORD) input[i] = decode(view, src);
      let result = play(input);
      if (result && typeof result.then === "function") result = await result;
      if (typeof result === "number") result = [result];
      else if (outputs === 1 && !play.planned) throw new Error("A list of one item is not the item itself");
      if (!Array.isArray(result) || result.length !== outputs) {
        throw new Error("Invalid observation array or length");
      }
      for (let i = 0; i < outputs; i++, dst += WORD) encode(view, dst, result[i]);
    }
    writeFully(bytes, dst);
  }
}

class Unobservable extends Error {}

function objectCall(Type, plan) {
  function argument(value) {
    if (typeof value === "number" && !Number.isSafeInteger(value)) throw new RangeError("Unsafe literal");
    if (typeof value !== "string" || !value.startsWith("$")) return () => value;
    const index = Number(value.slice(1));
    return row => {
      if (index >= row.length) throw new Unobservable("Missing input");
      return row[index];
    };
  }
  function read(step) {
    if (typeof step === "string") return obj => obj[step];
    if (!Array.isArray(step)) return obj => {
      const values = obj[step.sum];
      if (!(values instanceof Map || Array.isArray(values) ||
            (values && Object.getPrototypeOf(values) === Object.prototype))) {
        throw new Unobservable("Expected a mapping or sequence");
      }
      let result = 0n;
      for (const entry of values instanceof Map || Array.isArray(values) ? values.values() : Object.values(values)) {
        if (!Number.isSafeInteger(entry)) throw new Unobservable("Expected integer collection entries");
        result += BigInt(entry);
      }
      return Number(result);
    };
    const [method, ...args] = step;
    const params = args.map(argument);
    const selector = typeof method === "string" ? null : argument(method.by);
    return (obj, row) => {
      const values = params.map(param => param(row));
      const name = selector ? method.methods[selector(row)] : method;
      if (name === null) return 0;
      if (typeof name !== "string") throw new Unobservable("Method selector out of range");
      if (typeof obj[name] !== "function") throw new Unobservable(`No method ${name}`);
      return obj[name](...values);
    };
  }
  const initial = plan.new.map(argument);
  const steps = plan.take.map(read);
  function play(row) {
    const obj = new Type(...initial.map(param => param(row)));
    return steps.map(step => step(obj, row));
  }
  play.planned = true;
  return play;
}

async function main(file, name, mode, init) {
  if (file === "--branches") {
    branches = require("./branches.cjs"); // Before the application is compiled.
    [, file, name, mode, init] = arguments;
  }
  reserveStreams();
  const note = noting(process.env.PROOF_HARNESS_NOTES);
  delete process.env.PROOF_HARNESS_NOTES;
  const choose = api => {
    const key = init || name;
    let found = api != null && Object.hasOwn(api, key) ? api[key] : undefined;
    if (typeof api === "function" && !found && (key === "default" || api.name === key)) found = api;
    if (typeof found !== "function") throw new Error("Expected a named function export");
    return found;
  };
  let application;
  const plan = mode.startsWith("{") ? JSON.parse(mode) : undefined;
  if (plan?.switches !== undefined) { // Before the application keeps a timer of its own.
    plan.own.forEach(name => OWN.add(name));
    application = new (require("./schedules.cjs").Application)(module, resolve(file), choose);
  }
  let target = application ? await application.first() : choose(require(resolve(file)));
  const held = [];
  let owner;
  let call;
  try {
    if (init && /^class\b/.test(Function.prototype.toString.call(target))) {
      const Type = target;
      const fixed = typeof Type[name] === "function" && !(name in Function.prototype);
      if (!fixed && typeof Type.prototype[name] !== "function") throw new Error(`${init} has no method ${name}`);
      target = (fixed ? Type : Type.prototype)[name];
      call = (...args) => (fixed ? Type : make(Type))[name](...args);
    } else if (init) {
      const services = [];
      // Works as a direct callback and as a callback-style application plugin.
      owner = await target(function harness(service, options, done) {
        services.push(service);
        if (typeof done === "function") done();
      });
      if (services.length !== 1) throw new Error("Initializer must register exactly one service");
      const service = services[0];
      if (typeof service?.[name] !== "function" || service[name] === Object.prototype[name]) {
        throw new Error("Expected a registered service method");
      }
      target = service[name].bind(service);
      held.push(["the service", service]);
    }
    if (plan) {
      if (application) await serve(held, null, together(name, plan, application, note));
      else if (plan.do) await serve(held, null, sequence(target, name, plan.do));
      else await serve(held, objectCall(target, plan));
    } else if (mode === "args" || mode === "row") {
      call ??= target;
      const play = mode === "args" ? row => call(...row) : row => call(row);
      play.accept = width => accept(target, name, mode === "args" ? width : 1);
      await serve(held, play);
    } else {
      throw new Error("Unexpected call mode");
    }
  } finally {
    if (typeof owner?.close === "function") await owner.close();
  }
}

main(...process.argv.slice(2)).catch(error => {
  console.error(error instanceof Error ? error.message : error);
  process.exitCode = 1;
});
