/* A letter between its form on the wire and plain text. What this file does not know is an error, never a guess. */
"use strict";

const PLAIN = /^[\t\n\x20-\x7e]*$/;

function need(condition, problem) {
  if (!condition) throw new Error(problem);
}

function decoded(bytes, charset) {
  return new TextDecoder(charset.toLowerCase() === "us-ascii" ? "utf-8" : charset, {fatal: true, ignoreBOM: true}).decode(bytes);
}

function base64(text) {
  need(/^[A-Za-z0-9+/\s]*(=\s*){0,2}$/.test(text), "a letter with broken base64");
  return Buffer.from(text, "base64");
}

function quoted(text) {
  need(!/=(?![0-9A-Fa-f]{2})/.test(text), "a letter with broken quoted-printable");
  return Buffer.from(text.replace(/=([0-9A-Fa-f]{2})/g, (_, hex) => String.fromCharCode(parseInt(hex, 16))), "latin1");
}

/** `=?utf-8?q?Caf=C3=A9?=` as "Café". Two such words next to each other are one text, also within a letter. */
function words(value) {
  return value.replace(/=\?[^?\s]+\?[bq]\?[^?\s]*\?=(?:\s+=\?[^?\s]+\?[bq]\?[^?\s]*\?=)*/gi, found => {
    const parts = found.split(/\s+/).map(word => word.split("?"));
    const bytes = parts.map(([, , how, text]) => /b/i.test(how) ? base64(text) : quoted(text.replaceAll("_", " ")));
    const same = parts.every(([, charset]) => charset === parts[0][1]);
    return same ? decoded(Buffer.concat(bytes), parts[0][1]) : parts.map(([, charset], i) => decoded(bytes[i], charset)).join("");
  });
}

/** The headers by their name in lower case, and the body as bytes of UTF-8 with "\n" between lines and none after the last. */
function read(raw) {
  const text = raw.toString("latin1").replaceAll("\r\n", "\n");
  const end = text.startsWith("\n") ? 0 : text.indexOf("\n\n") + 1;
  need(end > 0 || text.startsWith("\n"), "a letter without an empty line after its headers");
  const headers = {};
  for (const line of text.slice(0, end).replace(/\n(?=[ \t])/g, "").split("\n").filter(Boolean)) {
    const [, name, value] = /^([!-9;-~]+):[ \t]*(.*?)[ \t]*$/.exec(line) ?? [];
    need(name, "a letter with a line that is no header");
    const shown = words(decoded(Buffer.from(value, "latin1"), "utf-8"));
    const key = name.toLowerCase();
    headers[key] = Object.hasOwn(headers, key) ? [headers[key], shown].flat() : shown;
  }
  return {headers, body: Buffer.from(plain(headers, text.slice(end + 1)).replace(/\r?\n$/, ""))};
}

function plain(headers, body) {
  const kind = String(headers["content-type"] ?? "").toLowerCase();
  need(!kind.startsWith("multipart/"), "a letter with several parts, which this plugin cannot read");
  const how = String(headers["content-transfer-encoding"] ?? "7bit").toLowerCase();
  need(["7bit", "8bit", "binary", "base64", "quoted-printable"].includes(how), `a letter encoded as ${how}`);
  const bytes = how === "base64" ? base64(body)
    : how === "quoted-printable" ? quoted(body.replace(/[ \t]*=[ \t]*\n/g, "")) : Buffer.from(body, "latin1");
  return decoded(bytes, /charset="?([^";\s]+)/.exec(kind)?.[1] ?? "utf-8").replaceAll("\r\n", "\n");
}

/** A mail of a scenario, checked. */
function checked(mail) {
  need(mail && typeof mail === "object" && !Array.isArray(mail), "a mail is an object");
  for (const name of Object.keys(mail)) need(["from", "to", "subject", "text"].includes(name), `a mail has no ${name}`);
  const {from = "", to = [], subject = "", text = ""} = mail;
  for (const [name, value] of Object.entries({subject, text})) need(typeof value === "string", `the ${name} of a mail is a text`);
  need(!/[\r\n]/.test(subject), "the subject of a mail is one line");
  need(!text.includes("\r"), 'the text of a mail has "\\n" between its lines');
  const people = [to].flat();
  for (const person of [from, ...people]) need(/^([!-;=?-~]+@[!-;=?-~]+)?$/.test(person), "an address of a mail is like desk@example.org");
  return {from, to: people, subject, text};
}

/** The same mail always gives the same bytes, so it has no date and no number. */
function write({from, to, subject, text}) {
  const simple = PLAIN.test(text) && text.split("\n").every(line => line.length <= 900);
  const headers = {
    From: from, To: to.join(", "),
    Subject: PLAIN.test(subject) && subject.trim() === subject && !subject.includes("=?") && subject.length < 900 ? subject : folded(subject),
    "MIME-Version": "1.0", "Content-Type": "text/plain; charset=utf-8", "Content-Transfer-Encoding": simple ? "7bit" : "base64",
  };
  const body = simple ? text.replaceAll("\n", "\r\n") : Buffer.from(text.replaceAll("\n", "\r\n") + "\r\n").toString("base64").replace(/.{76}(?=.)/g, "$&\r\n");
  return Buffer.from(Object.entries(headers).map(([name, value]) => `${name}: ${value}\r\n`).join("") + `\r\n${body}\r\n`);
}

function folded(subject) {
  const parts = [...subject].reduce((parts, letter) => {
    if (Buffer.byteLength(parts.at(-1) + letter) > 42) parts.push("");
    parts[parts.length - 1] += letter;
    return parts;
  }, [""]);
  return parts.map(part => `=?utf-8?b?${Buffer.from(part).toString("base64")}?=`).join("\r\n ");
}

module.exports = {checked, need, read, write};
