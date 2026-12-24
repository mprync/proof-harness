"use strict";

// Say which rows ran code that no earlier row had run, and which code nothing ran. V8 counts every block itself.
const fs = require("node:fs");
const { Session } = require("node:inspector");
const { fileURLToPath } = require("node:url");
const { ours } = require("./kept.cjs");

const LONGEST = 60; // Characters of source in one description.
const LIMITS = ["a comparison whose value is kept or returned", "a default value", "a condition that was always true"]; // What this never names.
const session = new Session();
session.connect();

function post(method, params) {
  let reply;
  session.post(method, params, (error, result) => { reply = { error, result }; });
  if (!reply || reply.error) throw new Error(`${method} failed`);
  return reply.result;
}

// V8 only counts the blocks of code that it compiles from now on.
post("Profiler.enable");
post("Profiler.startPreciseCoverage", { callCount: true, detailed: true });

const scripts = new Map(); // The source text of each application file, or null if something else runs.
const called = new Set(); // Every function that has run.
let functions = new Map(); // The spans that no row has run yet, for each function that has run.

function file({ url }) {
  const name = url.startsWith("file:") ? fileURLToPath(url) : url;
  return name.startsWith("/") || /^[A-Za-z]:\\/.test(name) ? name : "";
}

// The parts of a function that did not run. An inner range replaces its part of the outer one.
function idle([whole, ...inner]) {
  const spans = [];
  const add = (start, end, count) => {
    if (start < end && count === 0) spans.push([start, end]);
  };
  const open = [whole];
  let at = whole.startOffset;
  const upTo = end => {
    while (open.length && open.at(-1).endOffset <= end) {
      const { endOffset, count } = open.pop();
      add(at, endOffset, count);
      at = endOffset;
    }
  };
  for (const range of inner) {
    upTo(range.startOffset);
    add(at, range.startOffset, open.at(-1).count);
    at = range.startOffset;
    open.push(range);
  }
  upTo(whole.endOffset);
  return spans;
}

const both = (one, other) => one.flatMap(([start, end]) => other
  .map(([from, to]) => [Math.max(start, from), Math.min(end, to)]).filter(([from, to]) => from < to));

// A span of brackets and space holds no code.
const real = (text, [start, end]) => /[^\s{}();,]/.test(text.slice(start, end));

const place = (name, start) => `${name}:${start}`;

// The functions in this one, but not those in them.
function within(all, [start, end]) {
  const found = [];
  for (const { ranges: [{ startOffset, endOffset }] } of all) {
    if (startOffset < start || endOffset > end || startOffset === start && endOffset === end) continue;
    if (!found.some(([from, to]) => from <= startOffset && endOffset <= to)) found.push([startOffset, endOffset]);
  }
  return found;
}

// Take what ran since the last look. True if some of it had never run before.
function look() {
  let found = false;
  for (const script of post("Profiler.takePreciseCoverage").result) {
    const name = file(script);
    if (!name || !ours(name)) continue;
    if (!scripts.has(name)) {
      const [{ ranges: [whole] }] = script.functions;
      const text = fs.readFileSync(name, "utf8").replace(/^\uFEFF/, "");
      // Node blanks out types and adds a line. After any other change the places in the file are not known.
      const added = whole.endOffset - text.length;
      scripts.set(name, added === 0 || added === `\n\n//# sourceURL=${script.url}`.length ? text : null);
    }
    const text = scripts.get(name);
    if (text === null) continue;
    for (const { functionName, ranges, isBlockCoverage } of script.functions) {
      const [{ startOffset, endOffset, count }] = ranges;
      if (count) called.add(place(name, startOffset));
      if (!count || !isBlockCoverage || startOffset === 0 && endOffset >= text.length) continue;
      const line = text.slice(0, startOffset).split("\n").length;
      const key = `${name}:${line}:${functionName}:${startOffset}`;
      const before = functions.get(key);
      if (before && !before.left.length) continue;
      const now = idle(ranges).filter(span => real(text, span));
      const left = before ? both(before.left, now).filter(span => real(text, span)) : now;
      const size = spans => spans.reduce((sum, [start, end]) => sum + end - start, 0);
      if (!before || size(left) < size(before.left)) found = true;
      functions.set(key, { name, text, left, span: [startOffset, endOffset], inner: before?.inner ?? within(script.functions, [startOffset, endOffset]) });
    }
  }
  return found;
}

// What no row reached: the function, the file, the line, what to say of it, and what it is. Only the start of a span has
// something to say, but another flow may reach a part of the span, so every word in it is a place.
function unreached() {
  return [...functions].flatMap(([key, { name, text, left, inner }]) => {
    const line = at => text.slice(0, at).split("\n").length;
    const show = code => {
      code = code.replace(/\s+/g, " ");
      return code.length > LONGEST ? `${code.slice(0, LONGEST)}…` : code;
    };
    const idle = left.flatMap(([start, end]) => [...text.slice(start, end).matchAll(/[\w$]+|[^\s\w{}();,$]/g)].map(({ index }, nth) =>
      [key, name, line(start + index), nth ? "" : `\`${show(text.slice(start + index, end).replace(/[\s{}]+$/, ""))}\` never ran`, String(start + index)]));
    const uncalled = inner.filter(([start]) => !called.has(place(name, start))).map(([start, end]) => {
      const behind = left.some(([from, to]) => from <= start && end <= to);
      return [key, name, line(start), behind ? "" : `\`${show(text.slice(start, end))}\` was never called`, `${start} called`];
    });
    return [...idle, ...uncalled];
  });
}

// V8 does not count the right side of these.
function untold() {
  return [...functions.values()].flatMap(({ name, text, left, span: [from, to] }) => [...text.slice(from, to).matchAll(/(?:&&|\|\||\?\?)=/g)]
    .map(({ index, 0: sign }) => [from + index, sign])
    .filter(([at]) => !left.some(([start, end]) => start <= at && at < end))
    .map(([at, sign]) => [name, text.slice(0, at).split("\n").length, `Node.js does not tell whether \`${sign}\` ran its right side`]));
}

// Taking the counts costs more than most rows. So take them after the batch, and send its rows again one at a time only
// if one of them ran something new.
async function fresh(reply, rows) {
  const before = new Map(functions);
  for (const row of rows) await reply(row);
  if (!look()) return [];
  const together = functions;
  functions = before;
  const found = [];
  for (const [at, row] of rows.entries()) {
    await reply(row);
    if (look()) found.push(at);
  }
  for (const [key, item] of together) {
    const alone = functions.get(key);
    functions.set(key, alone ? { ...item, left: both(item.left, alone.left) } : item);
  }
  // What only shows after earlier rows needs all of them.
  return found.length ? found : [...rows.keys()];
}

// Each line is a batch of rows. The last line says what the rows reached together.
async function explore(reply, lines, write) {
  look(); // Loading the application is not a row.
  functions.clear();
  called.clear();
  const known = new Set();
  for (const rows of lines) {
    const found = await fresh(reply, rows);
    const files = [...scripts.keys()].filter(name => !known.has(name));
    files.forEach(name => known.add(name));
    const left = unreached().filter(([, , , said]) => said).map(([, name, line]) => [fs.realpathSync(name), line]);
    write(JSON.stringify({ new: found, left, files }));
  }
  const unread = [...scripts].filter(([, text]) => text === null).map(([name]) => name);
  write(JSON.stringify({ entered: [...functions.keys()], unreached: unreached(), untold: untold(), limits: LIMITS, unread }));
}

module.exports = { explore };
