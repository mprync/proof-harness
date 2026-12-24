# Measure an application under load

A `load` step of a [scenario](scenarios.md) sends one request many times at once. It observes how long the answers took and compares every one of them with the answer you expect. A slow answer and a wrong one are different faults, and load causes both.

```json
{"steps": [
  {"load": {"http": "POST /payments", "json": {"id": "$n", "quantity": 2}, "rate": 100, "seconds": 5,
            "expect": {"status": 201, "/id": "$n", "/total": 6}},
   "take": ["p95", "errors", "wrong"]},
  {"http": "GET /payments", "take": ["/payments"]}
]}
```

The rule sets the limits. Read a measured value with [`see`](format.md#check-values-nobody-can-predict), because nobody can predict it.

```text
flow pay
in attempt 1..1
see p95 decimal(3)
out errors = 0
out wrong = 0
out payments = 500
check in_time = p95 < 200
```

Try the [gate's own case](../benchmark/cases/load/), with a slow endpoint, a stall, one wrong answer in a hundred, a missing answer and a payment that is lost.

## What the result says

The result has `"coverage":"measured"`, lists the rules that measure in `measured` and describes the `machine`: its system, processor and number of cores. It has no `proof_sha256`, because another run gives other times. A pass is never stored, so `checkpoint` is refused, and so is `jobs`, because a measurement needs the machine to itself. A replay sends the load again and must fail again.

## Choose how the requests arrive

- **`rate`**: so many requests a second, whether or not earlier ones were answered, as from people who do not know about each other. `users` limits how many can be open at once, 50 by default. When all are waiting, the next request waits as well, and that wait is part of its time. One stall of a second therefore shows in every request that was due in that second.
- **`users` without `rate`**: each user sends the next request as soon as the last one is answered. This finds the most an application can do. It hides stalls, because nobody sends while everybody waits. Users start up to a millisecond apart.

`seconds` says how long requests are sent, at most 600. `within` is the longest wait for one answer, 5 seconds by default. Up to 1000 `users` and a `rate` of 100,000 are accepted, and both may be inputs. For an application that is slow at first, put a short `load` step before the one that counts.

The request takes the same fields as an [`http` step](scenarios.md#send-requests), including `headers`, `cookies` and values from earlier replies. `"$n"` is the number of the request, counted from 0. It stands alone as a JSON value, a header, a part of a list or a segment of the path.

## Observations

| `take` | Value |
| --- | --- |
| `p50`, `p95`, `p99`, `p99.9` or any other percentile | Milliseconds within which that share of the requests was answered. It is one of the measured times, not an estimate. |
| `max` | The longest time in milliseconds |
| `rate` | Answers a second |
| `count` | Requests sent |
| `errors` | Requests without a whole answer: refused, cut off, not valid HTTP or later than `within` |
| `wrong` | Answers that are not as `expect` says |

Times and the rate have three decimal places. Times are rounded up. A request without an answer counts as the longest wait, so failing quickly never looks fast.

**Right answers.** `expect` holds the same observations as an `http` step, such as `status`, `/total` or `@Location`, with inputs, earlier replies and `$n`. Without a `status`, any status from 200 to 299 is right. Errors and wrong answers are an error of the run unless the step takes `errors` or `wrong`. When it does, the result's `notes` give the reasons and the first wrong answer.

## What is an error

- No request got an answer.
- There are too few requests for a percentile. `p95` needs 20 and `p99` needs 100.
- This machine could not open another connection, or was too busy to send the requests when they were due.
- The answers to compare hold more than 256 MiB. Only the parts that `expect` names are kept.

## What it cannot tell

- The load comes from the machine that also runs the application, over its internal network. Compare results from one machine only, and expect other times in production.
- The requests are HTTP/1.1 without encryption, each user on one connection that is used again.
- The application runs with what [moves its timers](scenarios.md#after-the-last-observation). On Linux that added less than 1 ms to `p95`. `"late": 0` leaves it out.
- Other programs on the machine make every time longer. That can fail a good application, and not pass a slow one.
