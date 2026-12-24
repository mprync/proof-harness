/* Everything an application does with mail, in three parts. The last argument names the part.

   service: plays the mail server that the application sends through.   smtp.js
   step: delivers a mail to an application that receives mail.          smtp.js
   database: the mailbox in which the application keeps its mail.       maildir.js
*/
"use strict";
const readline = require("node:readline");
const smtp = require("./smtp.js");

const waiting = new Map();
let number = 0;

const say = message => process.stdout.write(JSON.stringify(message) + "\n");

/** Tell Proof Harness what arrived. The answer is what to reply. */
function ask(request) {
  return new Promise(resolve => {
    waiting.set(++number, resolve);
    say({id: number, ...request});
  });
}

function step() {
  let port;
  return {
    begin: request => { port = Number(new URL(request.url).port); return {}; },
    act: async request => ({value: await smtp.send(port, request.step.mail)}),
    end: () => ({}),
  };
}

const part = {
  service: () => ({start: () => smtp.play(ask)}),
  step,
  database: () => require("./maildir.js"),
}[process.argv.at(-1)]();

async function answer({id, do: name, ...request}) {
  try {
    if (!Object.hasOwn(part, name)) throw new Error(`there is no request ${JSON.stringify(name)}`);
    say({id, ok: await part[name](request)});
  } catch (problem) {
    say({id, error: problem.message || String(problem)});
  }
}

readline.createInterface({input: process.stdin})
  .on("line", line => {
    const message = JSON.parse(line);
    if (message.do) return void answer(message);
    waiting.get(message.id)(message.ok);
    waiting.delete(message.id);
  })
  .on("close", () => process.exit(0));
