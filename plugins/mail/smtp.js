/* Both ends of SMTP: a server for the application to send to, and a client that sends to the application. */
"use strict";
const net = require("node:net");
const {checked, need, read, write} = require("./letter.js");

const LARGEST = 1 << 20;
const PATIENCE = 15_000;

/** The lines of a connection, one at a time, as bytes in latin1. Null at its end. */
async function* lines(socket) {
  let rest = "";
  for await (const chunk of socket) {
    const parts = (rest + chunk.toString("latin1")).split("\r\n");
    rest = parts.pop();
    if (rest.length > LARGEST) throw new Error("a line of more than 1 MiB");
    yield* parts;
  }
  if (rest) throw new Error("a line without an end");
}

/** A letter up to the line with one dot. A dot that begins any other line was doubled by the sender. */
async function letter(from) {
  const found = [];
  for (let size = 0; ;) {
    const {value, done} = await from.next();
    need(!done, "a letter without an end");
    if (value === ".") return Buffer.from(found.map(line => line + "\r\n").join(""), "latin1");
    need(!/[\r\n]/.test(value), "a letter with a line that does not end with CR LF");
    need((size += value.length + 2) <= LARGEST, "a letter of more than 1 MiB");
    found.push(value.startsWith(".") ? value.slice(1) : value);
  }
}

async function serve(socket, ask) {
  const say = text => socket.write(text + "\r\n");
  const address = text => /^[^:]*:\s*<([^<>]*)>/.exec(text)?.[1];
  const from = lines(socket);
  let sender = null, people = [];
  say("220 localhost ready");
  for (let line; ({value: line} = await from.next()), line !== undefined;) {
    const word = line.split(/[ :]/)[0].toUpperCase();
    if (word === "EHLO") say("250-localhost\r\n250-8BITMIME\r\n250 SMTPUTF8");
    else if (word === "HELO" || word === "NOOP") say("250 localhost");
    else if (word === "QUIT") { say("221 bye"); return socket.end(); }
    else if (word === "RSET") { sender = null; people = []; say("250 forgotten"); }
    else if (word === "MAIL" && sender === null && address(line) !== undefined) { sender = address(line); say("250 sender"); }
    else if (word === "RCPT" && sender !== null && address(line)) { people.push(address(line)); say("250 recipient"); }
    else if (word === "DATA" && people.length) {
      say("354 go on");
      const {headers, body} = read(await letter(from));
      const reply = await ask({do: "arrived", method: "MAIL", path: "/" + people.map(encodeURI).join(","),
        headers: {...headers, "return-path": sender}, base64: body.toString("base64")});
      if (reply.drop) return socket.destroy();
      say(`${reply.status} ${Buffer.from(reply.base64, "base64").toString("latin1").replace(/\s+/g, " ") || "so be it"}`);
      sender = null; people = [];
    } else say(["MAIL", "RCPT", "DATA"].includes(word) ? "503 not now" : "502 not here");
  }
}

function play(ask) {
  const server = net.createServer(socket => {
    socket.on("error", () => {});  // The application went away. What it sent before that counts.
    serve(socket, ask).catch(async problem => {
      if (problem.code !== "ECONNRESET") await ask({do: "fault", reason: problem.message});
      socket.destroy();
    });
  });
  return new Promise((resolve, reject) => {
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => resolve({address: `smtp://127.0.0.1:${server.address().port}`}));
  });
}

/** Deliver a mail. The value is the answer to the letter, or to the command that the application refused. */
async function send(port, mail) {
  const {from, to, subject, text} = checked(mail);
  need(to.length, "a mail needs somebody to go to");
  const socket = net.connect(port, "127.0.0.1");
  let late = false;
  const timer = setTimeout(() => { late = true; socket.destroy(); }, PATIENCE);
  const heard = lines(socket);
  async function reply() {
    const told = [];
    for (;;) {
      const {value, done} = await heard.next();
      need(!done, "the application ended the connection without an answer");
      const [, code, more, rest] = /^([2-5]\d\d)(?:([ -])(.*))?$/.exec(value) ?? [];
      need(code, "the application did not answer in SMTP");
      told.push(rest ?? "");
      if (more !== "-") return {code: Number(code), text: Buffer.from(told.join("\n"), "latin1").toString()};
    }
  }
  try {
    let answer = await reply();
    const raw = write({from, to, subject, text}).toString("latin1").replace(/^\./gm, "..");
    for (const command of ["EHLO localhost", `MAIL FROM:<${from}>`, ...to.map(person => `RCPT TO:<${person}>`), "DATA", raw + "."]) {
      if (answer.code >= 400) break;
      socket.write(command + "\r\n", "latin1");
      answer = await reply();
    }
    socket.end("QUIT\r\n");
    return answer;
  } catch (problem) {
    throw late ? new Error("the application did not answer within 15 seconds") : problem;
  } finally {
    clearTimeout(timer);
    socket.on("error", () => {});
    socket.destroySoon();
  }
}

module.exports = {play, send};
