"use strict";

// What desk.cjs does not have: time limits, a clock and awaits of plain values.
const { setTimeout: sleep, setImmediate: pause } = require("node:timers/promises");

class Shop {
  counts = 0;
  till = ["till"];

  async count() {
    const never = new Promise(() => {});
    await Promise.race([never, sleep(20)]); // Nobody comes, so both may give up at the same time.
    const counts = this.counts + 1;
    this.counts = counts; // Before it waits again.
    await pause();
    return counts;
  }

  async quick() {
    const end = Date.now() + 1500;
    while (!this.till.length && Date.now() < end) await sleep(1000); // A caller who comes second waits after all.
    const till = this.till.pop();
    if (!till) return 0;
    const count = ++this.counts;
    await null;
    this.till.push(till);
    return count;
  }

  total() {
    return this.counts;
  }
}

module.exports = { Shop };
