// The same faults as app.py.
const fault = process.env.FAULT;
let last = null, calls = 0;

export function square(a, b) {
    const now = a * 8 + b, before = last;
    last = now;
    calls++;
    const wrong = {pair: before === 37 && now === 12, late: calls === 138};
    return now + (wrong[fault] ? 1 : 0);
}
