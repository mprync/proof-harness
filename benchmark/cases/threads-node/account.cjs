class ShortError extends Error {
  name = "ShortError";
}

// One holder at a time, in the order they asked.
class Lock {
  last = Promise.resolve();

  async hold(work) {
    const before = this.last;
    let free;
    this.last = new Promise(done => { free = done; });
    await before;
    try {
      return await work();
    } finally {
      free();
    }
  }
}

const open = work => work();

class Account {
  constructor(opening) {
    Object.assign(this, { balance: opening, saved: 0, counter: null, lock: new Lock(), other: new Lock() });
  }

  async look(name) {
    await new Promise(done => setTimeout(done, 1));
    return this[name];
  }

  deposit() {
    return this.lock.hold(async () => { // One deposit at a time.
      const balance = await this.look("balance");
      this.balance = balance + 1;
      return balance + 1;
    });
  }

  withdraw(amount) {
    return this.lock.hold(async () => { // The balance must not change after the check.
      if (amount > await this.look("balance")) throw new ShortError("short");
      this.balance -= amount;
      return this.balance;
    });
  }

  save() {
    return this.lock.hold(() => this.other.hold(async () => { // Always in this order.
      if (!await this.look("balance")) throw new ShortError("short");
      this.balance -= 1;
      await null;
      this.saved += 1;
      return this.saved;
    }));
  }

  ticket() {
    return this.lock.hold(async () => { // Only one counter.
      if (this.counter === null) {
        await null;
        await this.other.hold(() => { this.counter = [0]; });
      }
      return ++this.counter[0];
    });
  }

  totals() {
    return this.lock.hold(async () => { // Both values from one moment.
      const balance = await this.look("balance");
      return { balance, saved: await this.look("saved") };
    });
  }
}

module.exports = { Account, open };
