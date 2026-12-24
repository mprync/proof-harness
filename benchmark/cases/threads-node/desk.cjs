"use strict";

// What account.cjs does not have: data that the module starts once, and an order that a sleep gives.
const { setTimeout: sleep } = require("node:timers/promises");

let register;
let starting;

const start = async () => {
  await sleep(1);
  return new WeakMap();
};

async function registered() {
  return register ??= await (starting ??= start()); // Only one register for the whole application.
}

class Desk {
  counts = 0;
  opened = 0;
  version = 0;

  async number() {
    const numbers = await registered();
    const number = (numbers.get(this) ?? 0) + 1;
    numbers.set(this, number);
    return number;
  }

  async count() {
    return ++this.counts;
  }

  async open() {
    this.opened = 1;
    const seen = this.version; // Before it waits.
    await sleep(1);
    return seen;
  }

  async upgrade() {
    if (!this.opened) {
      this.version = 1;
      return 0;
    }
    await sleep(1);
    this.version = 1;
    return 1;
  }

  latest() {
    return this.version;
  }
}

module.exports = { Desk };
