"use strict";

// An application that leaves its counting to an installed package.
const { one } = require("tally");

class Door {
  counts = 0;
  last = Promise.resolve();

  async count() {
    this.last = this.last.then(one); // The package does not wait for its own list.
    const more = await this.last;
    return this.counts += more;
  }

  total() {
    return this.counts;
  }
}

module.exports = { Door };
