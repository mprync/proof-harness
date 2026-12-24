// The same as app.py, with data that only this module can see.
const keep = process.env.KEEP;
const rates = {a: 8, b: 1};
let last = null;
const rows = keep === "unreadable" ? (function* () { for (;;) yield 1; })() : null;

class Totals {
    static #calls = 0;
    static count() { Totals.#calls++; }
}

export function square(a, b) {
    if (keep === "global") last = a;
    else if (keep === "class") Totals.count();
    else if (keep === "unreadable") rows.next();
    return a * rates.a + b * rates.b;
}
