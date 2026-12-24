# The same checks in Proof Harness, pytest and Node

The [README's](../../README.md) figures come from here. Each program checks the same inputs and the same values on the same applications, in a private copy of the [examples](../../examples/).

```sh
python3 -m benchmark.compare                                   # needs pytest and Node 24
python3 -m benchmark.compare --rounds 11 --out benchmark/compare/results.json
```

| Check | Inputs | Values compared | Proof Harness | Compared with |
| --- | --- | --- | --- | --- |
| A Python function | 1,506 | 3 for each, or the error | [fee.rf](../../examples/price/fee.rf) | [pytest](test_fee.py), one test for each input |
| A Python class with state | 31,209 | 12 for each | [stock.rf](../../examples/stock/stock.rf) | [pytest](test_stock.py), one test for each input, and [one hand-written loop](../stock.py) |
| The same class in JavaScript | 31,209 | 12 for each | The same rule | [`node --test`](stock.test.mjs), one test for each input |
| An HTTP service with SQLite | 27 | 13 for each | [edit.rf](../../examples/payments/edit.rf) | [pytest](test_payments.py) with one server and one connection for all tests |
| All of them | 63,951 | | [One manifest](suite.json) | pytest, then `node --test` |

- **First every runner has to be right.** Each must pass on the correct applications and fail on the same planted bug. Only then is anything timed.
- **Whole processes.** A time runs from the start of the command to its exit. The order of the runners turns every round. The figure is the median.
- **Quick test runners.** pytest runs without its cache, plugins or bytecode files, and Node with its shortest report.
- **Reuse is measured on its own.** `unchanged` asks for the whole suite again when nothing changed, `one file changed` after an edit of `shop.py`. `ph, open session` sends the same question to a session that is already open. pytest and Node do not reuse passes by themselves, so they run everything again.
- **Proof Harness also does more.** It repeats rows in another order to find state that leaks from one call to the next, and looks an hour ahead after each request for late work. These are part of its times.
- **That makes the small HTTP service slower than pytest.** Its 27 inputs become 100 cases with the repeats. After each, the server lives through an hour in which Node checks its connections every 30 seconds: 12,000 timers in all. `"late": 60` in the scenario looks only a minute ahead and takes about a third of the time.

One test for each input is what gives a test runner's user the same answer: which input failed. One loop inside one test is quicker, because it prepares nothing and stops at the first fault. Its time is in the results too.

Close other programs first. A result says how many programs wanted each processor when the timing began.
