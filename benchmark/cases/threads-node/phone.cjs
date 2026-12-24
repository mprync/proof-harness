"use strict";

// What earlier phones leave behind: a line that only every third one finds closed, and data on one of Node's own objects.
const ring = () => 1;
let made = 0;
let line = { open: true };
let starting;

const connect = async () => {
  await null;
  return { open: true };
};

class Phone {
  calls = 0;
  started = 0;

  constructor() {
    made = (made + 1) % 3;
    if (made === 0) line = starting = undefined;
    process.bell = ring;
  }

  async connect() {
    if (!line) {
      starting ??= (this.started++, connect()); // Only one line, whoever finds it closed.
      line = await starting;
    }
    return this.started < 2 ? 1 : 0;
  }

  async call() {
    this.calls++;
    const { bell } = process; // Somebody may take it away after the check.
    await undefined;
    return bell ? bell() : 1;
  }

  async mute() {
    process.bell = undefined;
    return 1;
  }

  total() {
    return this.calls;
  }
}

module.exports = { Phone };
