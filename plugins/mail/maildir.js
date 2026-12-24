/* A mailbox as a Maildir: one file for each letter, in `new` until somebody has seen it and then in `cur`.

   ["fill", FOLDER, [MAIL, ...]]   the folder holds exactly these      read: FOLDER

   A MAIL is {"from", "to", "subject", "text"}. The folder "" is the inbox. Folders have no order, so letters come sorted.
*/
"use strict";
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {checked, need, read: opened, write} = require("./letter.js");

const PARTS = ["tmp", "new", "cur"];
let home;

function box({name}) {
  need(/^\w+$/.test(name), "a name has letters, digits and _");
  return path.join(home, name);
}

function folder(request, name) {
  need(typeof name === "string" && /^[\w-]*$/.test(name), "a folder has letters, digits, _ and -");
  return path.join(box(request), name && "." + name);
}

function make(place) {
  for (const part of PARTS) fs.mkdirSync(path.join(place, part), {recursive: true});
}

function understood(statement) {
  need(Array.isArray(statement) && statement.length === 3 && statement[0] === "fill" && Array.isArray(statement[2]),
    'a statement is ["fill", FOLDER, [MAIL, ...]]');
  return {name: statement[1], letters: statement[2].map(mail => write(checked(mail)))};
}

function fill(request, statements) {
  const todo = statements.map(understood).map(({name, letters}) => ({place: folder(request, name), letters}));
  need(fs.existsSync(box(request)), "there is no such mailbox");
  for (const {place, letters} of todo) {
    for (const part of PARTS) fs.rmSync(path.join(place, part), {recursive: true, force: true});
    make(place);
    letters.forEach((letter, i) => {
      const name = `${i}.proof-harness.localhost`;
      fs.writeFileSync(path.join(place, "tmp", name), letter);
      fs.renameSync(path.join(place, "tmp", name), path.join(place, "new", name));
    });
  }
  return {};
}

function letter(file) {
  const {headers, body} = opened(Buffer.from(fs.readFileSync(file, "latin1").replace(/\r?\n/g, "\r\n"), "latin1"));
  const header = name => [headers[name] ?? ""].flat().join(", ");
  return {from: header("from"), to: header("to"), subject: header("subject"), text: body.toString()};
}

module.exports = {
  open({settings}) {
    home = fs.realpathSync(settings.folder || os.tmpdir());
    return {engine: "maildir"};
  },
  create(request) { make(box(request)); return {}; },
  place: request => ({path: box(request)}),
  load: request => fill(request, [request.entry]),
  reset: request => fill(request, request.statements.map(([statement, values]) => values.length ? [statement, ...values] : statement)),
  read(request) {
    const place = folder(request, request.query);
    need(fs.existsSync(box(request)), "there is no such mailbox");
    const files = ["new", "cur"].map(part => path.join(place, part)).filter(fs.existsSync)
      .flatMap(part => fs.readdirSync(part).filter(name => !name.startsWith(".")).map(name => path.join(part, name)));
    return {value: files.map(letter).map(found => JSON.stringify(found)).sort().map(JSON.parse), one: true};
  },
  drop(request) { fs.rmSync(box(request), {recursive: true, force: true}); return {}; },
};
