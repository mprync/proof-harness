# Run two callers at once

`threads 2` in a rule with [`steps`](format.md#run-every-sequence-of-calls) lets two callers use one object at the same time. It finds lost updates, double spends, torn reads, unsafe lazy starts and deadlocks without a new expectation, because the rule already says what each order of its actions gives.

```text
flow account
in opening 0..1
steps 0..1
threads 2
state balance = opening
do deposit
  set balance = balance + 1
  out balance = balance
do withdraw amount 1..1
  fails amount > balance "ShortError"
  set balance = balance - amount
  out balance = balance
do read
  out balance = balance
```

```bash
./ph prove account.rf --call account.py:Account
```

- Each caller runs its own sequence, so this rule has 2 × 4 × 4 = 32 rows. The inputs are named `thread A` and `thread B` in a failure.
- **What must match.** The replies must be those of at least one order in which the actions could have run one after another. An action that ended before another began comes first in that order. Each caller's own order always holds.
- **What a read shows afterwards.** When both callers have finished, every action that has no input and changes no `state` runs once more, and must match the same order. That is how a lost update shows. A rule without such an action that shows a `state` is an error.
- **How much runs.** `threads 2 switches 1` limits how often one caller is interrupted, from 0 to 4 times. The default is 2, which finds most real races. Waiting for a lock, sleeping and ending hand over to the other caller for free.
- A row already runs under many schedules, so rows repeat about once instead of [until 1,000 calls](proofs.md#catch-answers-that-depend-on-earlier-calls). `"calls"` asks for more. A race that only shows in the repeat is a failure like any other.
- The result gives `schedules`, with the number that ran and the limit: `{"count": 1204, "switches": 2}`. It is `exhaustive` for that number of switches and says nothing about more.

A failure names the schedule, both sequences and what each call returned:

```json
{"action": "deposit", "thread": "B", "step": 1, "order": "A to account.py:12 (5), B, A",
 "values": {"input": {"opening": 0, "thread A": [["deposit"]], "thread B": [["deposit"]]},
            "expected": {"balance": 2}, "actual": {"balance": 1},
            "returned": {"A": [{"$return": 1}], "B": [{"$return": 1}], "after": [{"$return": 1}]}}}
```

Here A was interrupted before line 12, at its fifth point, B ran to its end and A went on. `replay` runs the failure again and `replay` with a budget finds a [smaller pair](shrinking.md). A deadlock has `"end": "deadlock: A waits for a lock at bank.py:20, B waits for one at bank.py:31"` as its actual value.

## Languages

| Language | What can interrupt a caller | Strength |
| --- | --- | --- |
| Python 3.11 or later, ordinary methods | Every instruction that could touch something shared | `exhaustive` for the switches |
| Python, `async def` methods | Every `await` that really waits | `exhaustive` for the switches |
| Ruby | Every line, method call and return of the application | `exhaustive` for the switches |
| Node | Every `await`, promise reaction, timer and queued callback | `exhaustive` for the switches |
| Go | Every statement of the application, under Go's race detector | `sampled` |
| C and C++ | Every branch, read and write of the application, under ThreadSanitizer | `sampled` |
| Swift, also actors and `async` methods | Every read and write of the application, under ThreadSanitizer | `sampled` |
| Rust | Every branch, read and write of the application | `sampled` |
| Java and Kotlin | Every field, array, call and lock instruction of the application | `sampled` |
| .NET, also `async` methods | Every field, array and call instruction of the application | `sampled` |

A language that cannot do this refuses the rule by name. PHP has no threads in one process, so its callers meet in the database or a service: prove the [HTTP application](#an-http-application).

## Python, Ruby and Node

Every schedule makes a new object and follows one plan, so the same rule always gives the same result.

**`exhaustive` covers these waits only.** A small model of each language and thousands of random programs in our own tests agree on them:

| Language | Covered, with time limits of 0, below a second and above |
| --- | --- |
| Python threads | `Lock`, `RLock`, `Condition`, `Event`, `Semaphore`, `Queue` with and without a size, `SimpleQueue`, `time.sleep` |
| Python `asyncio` | The same but for `RLock` and `SimpleQueue`, `wait_for`, `timeout`, `sleep`, `gather`, `TaskGroup`, `create_task`, `cancel`, an `await` of something that is ready |
| Ruby | `Mutex`, `Monitor`, `try_lock`, `ConditionVariable`, `Queue`, `SizedQueue`, `sleep`, `Mutex#sleep`, `Thread.pass` |
| Node | `await` of a plain value, a settled or waiting promise or an object with `then`, `Promise.all` and `race`, `process.nextTick`, `queueMicrotask`, `setImmediate`, timers, `AbortSignal`, `once` of an event, an `import` during a call |

What a library builds from these is covered too, such as Python's `Barrier`. For everything else the result says so:

| What the application does | Result |
| --- | --- |
| It waits in another way: a socket, a pipe, `select`, another process, a SQLite connection. In Node a file, a hash or a key | `sampled`, and the `notes` name it |
| A call runs code of an [installed package or gem](#installed-packages-and-compiled-modules) | `sampled`, and the `notes` name it |
| It loads a compiled module that is not part of the language, or calls C with `ctypes` or `fiddle` | `sampled`, and the `notes` name it |
| A time limit of one second or more runs out where the other caller could still go on | `sampled`, and the `notes` name the line |
| It starts a thread or a worker, uses the network from an event loop or in Node, or waits for compressed data, `Atomics.waitAsync` or `navigator.locks` in Node | An error by name |
| It waits three seconds for something that no caller can end, such as a lock between processes | An error by name |
| It runs in a loop without waiting: 100,000 steps, or 15 seconds in Node | An error by name |
| It takes another path the second time, as with random numbers from the system | An error by name |

- **Return what you observe.** Another caller may change the object before Proof Harness reads it, so an action that returns nothing while the object holds that name is an error.
- **Time stands still while code runs.** It moves when a sleep or a time limit ends, and every clock and date of the language shows that. The sleeps and limits of both callers end in the order of their times, and two of them can run out before anybody goes on. A limit of 0 answers at once.
- **A caller can be slow.** A sleep may last as long as any number of steps of the other caller. A time limit below one second may run out although the other caller could go on, which costs one forced switch. A limit of one second or more is taken to be longer than those steps, except when the other caller has not begun or sleeps longer. Where that left something out, the result is `sampled` and the `notes` name the limit. In Node a sleep cannot be told from a limit, so this holds for every timer. A shorter limit in the test earns `exhaustive` again.
- **What earlier calls leave counts.** Every row starts from each state of the application's own data that earlier rows left in its modules, classes and globals, beginning with the state after loading. The `order` of a failure then ends with `for the first time in this process` or `after earlier calls`. More than eight states, or data that Proof Harness cannot read or put back, makes the result `sampled` with the name of the data.
- **Only the application's own code is interrupted.** That includes code made at run time, such as `exec`, `class_eval` or a data class. A call into the language's own library is one step.
- One row may need up to 200,000 schedules. More is an error. Fewer steps or switches bring it down. So is a row that takes 30 minutes.
- Two callers are explored, not three. The switches are between threads of one process, never between processes.

### Installed packages and compiled modules

A race inside a package would not show, so a call that enters one makes the result `sampled`. A package that is only loaded, or only used while the application loads, costs nothing.

- **To earn `exhaustive`, name the package as your own.** `--own tally` after `--call`, or `"own": ["tally"]` inside `call`, explores it like the application. Several names may follow. The name is the folder in `site-packages`, the gem without its version, or the npm name such as `@shop/tally`. This makes more schedules, so name what holds shared data. In Python and Ruby, the package that the object under proof comes from is explored anyway.
- **What a package means for the search.** Python threads and Ruby run its code as one step. Python's `asyncio` and Node switch at its awaits too, but do not read what it keeps between calls, so a race in its first use can be missed.
- **Compiled code is one step, also when it waits.** Nobody sees when it is entered, so a compiled module counts as soon as it is loaded: a C extension, a gem with one, a native addon in Node, and whatever `ctypes` or `fiddle` opens. An action that is itself written in C counts too. Naming the package does not help here.
- **The language's own library is trusted**, with its compiled parts: Python's standard library, Ruby's with its default gems, and Node's `node:` modules. The waits in the first table agree with the model, and the other waits that Proof Harness knows make a sample. Of the installed gems only `bigdecimal` is trusted, which calculates and never waits.

### Python and Ruby

- The callers of a schedule run in a copy of the process where that is needed. The copies share the files and connections that the application opened while it loaded. Open them in the object instead, or on the first call.
- **Python: one action that is `async def` is enough** for both callers to be tasks on one event loop. The application keeps that loop for all its objects. Ordinary methods then run in one go.
- **Ruby: two variables used on one line without a call in between are one step.** CRuby does not switch threads there. JRuby and TruffleRuby do, so this says nothing about them. Where CRuby itself could switch, as in `@a ? 1 : @b`, the result is `sampled` and names the line.
- **Ruby cannot undo everything.** When a call freezes kept data, defines a method again or adds a module to a class, the next schedule starts with that. The result is `sampled` and says so.
- Ruby's `Timeout` starts a thread, so it is an error. So is a `sleep` until somebody wakes it.

### Node

JavaScript runs one caller until it waits, so that is where a schedule can hand over. Methods without `async` or promises never interrupt each other.

- **An `await` of a plain value** such as `await null` lets the other caller go on by the steps that it has ready, one forced switch for each. A failure then says `B for one step`.
- **Node's own order runs too.** The second caller begins 0 to 99 promise steps or timers after the first one, and nothing is forced. A failure then says `A, then B after 3 steps`. The first caller begins in a turn of its own, as for a request, and also from a promise when `process.nextTick` is used.
- **The parts of one call keep their order.** When one call starts several promises, only the other caller is moved between them.
- For each state the application is loaded again: its own modules, installed packages, the globals it added, its `process.env` and what it keeps on Node's own objects. An application that cannot be loaded again is `sampled`, and its `notes` say why: a CommonJS file requires an ES module, or the application opens a connection, a process or a worker while it loads.
- `Math.random()` gives the same numbers in every schedule.
- A timer that is left when both callers have ended still rings before the reads. One that the application starts when it loads never does, and the result is `sampled`.

## Compiled languages

The callers are two real threads, so an order cannot be replayed exactly. Each row runs a fixed number of times, however long that takes, with a new object each time. The result is `sampled`: it gives the number of runs and has no `proof_sha256`, because a rare order can still be missed.

```json
{"status": "pass", "coverage": "sampled", "rows": 72, "schedules": {"count": 5490,
  "stops": {"tried": 792, "of": 792}, "pairs": {"tried": 2974, "of": 2974}, "starts": {"tried": 208, "of": 210}}}
```

- **Most runs are directed.** One caller stops at one step until the other has ended or can no longer go on. Each row has up to 250 of these stops, and all of them when there are no more. Then come pairs of stops, one for each caller: the second caller stops at one of the steps that it takes while the first one waits. Again it is all of them up to 250, and none twice.
- **When there are more, the choice is the same in every run.** Steps at a place that a caller comes to for the first time go before those that repeat it, as in a loop. The rest are spread evenly over the whole call.
- **The result says how much was tried**, as above, over all rows. A schedule that was not tried may still hold a fault, so compare the two numbers. A shorter action has fewer steps.
- A caller can no longer go on when the operating system or the runtime says that it waits, when it does nothing for 0.1 seconds, or when it has made ten times the steps that it ever needs alone, as in a loop that waits. A caller that works for more than 0.1 seconds inside a library counts as waiting, so the stopped one goes on too early for that schedule.
- **A row that comes back** is explored again only when the application goes another way or answers otherwise than before. Its two orders without a stop always run.
- **One run in four is left alone.** The second caller starts at a random moment of the first, and nothing stops. These runs depend on the moment, so they can only add a failure. Do not count on one that they alone find.
- **What starts once is met before its start.** A static or global variable often keeps data that the first call makes. So a row also runs in a copy of the application that nobody has called yet. When the application goes another way there or answers otherwise, up to 50 stops for each caller follow, each in a copy of its own: first the steps at places that no later call comes to, then those around them, then at most ten others. `starts` counts them. The `order` of a failure then ends with `for the first time in this process`.
  - C, C++, Rust and Swift copy the process before the application's first code runs. Go and .NET start a new process. Java and Kotlin load the classes again in a new class loader, so the JDK's own classes keep their state.
  - A native library can only be loaded once in Java. An application that needs one is met after its start alone, and the result's `notes` say so.
  - These runs have one stop at most. A row has none when its steps met each other in such a copy in an earlier row.
- **Atomic variables are steps too.** In C and C++ that is every load, store and update of a `std::atomic`, an `atomic_flag` or a `shared_ptr`, with any order. The race detector also follows fences there. Two orders that only another processor would show, such as those of `memory_order_relaxed`, are not found.
- **Go, C, C++ and Swift: a data race is a failure even when every answer was right:** `"end": "data race: read at account.c:41, write at account.c:52"`. The race detector sees two uses that no lock orders, also when they did not meet in that run.
- **A deadlock** is two callers that do not end within five seconds: `"end": "deadlock: A does not end after account.c:58, B does not end after account.c:71"`. An endless loop and a wait of more than five seconds count as one too. A lock that a finished caller kept shows as `the reads after both callers do not end`.
- The `order` of a failure says how the callers met, such as `run 14: A stops at account.c:65`. `replay` samples the same row again, so a rare failure may need more than one replay.
- **An action must return what it shows.** Reading it from the object afterwards would be a call that the rule does not know, so it is an error.
- **A library is one step**, and so is the standard library. The race detector sees inside Go packages and C++ headers, which are compiled with the application, but not inside a compiled library.
- **Swift:** the object must be a class or an actor, because each caller has its own copy of a struct. An actor can be entered by the other caller at every `await`, and that is sampled too.
- **Rust, Java, Kotlin and .NET have no race detector here.** Safe Rust cannot have a data race. A race shows only when it gives a wrong answer. A missing `volatile`, whose effect depends on the processor, is not found.
- **Java and Kotlin** run with JDK 9 or later. Proof Harness adds the stops to its own copy of the class folders and of the jar that holds the selected class. Any other jar is a library, so it is one step.
- **.NET:** the stops go into the private build of the selected project. A referenced project is a library, so it is one step: select a hook inside it to look closer. Both callers stay apart across every `await`, on whichever thread it goes on. What another thread does first can differ, so the numbers of stops and pairs can differ a little between runs of an application that awaits.
- **Rust** needs the stable compiler alone, and `cc`, which links Rust programs anyway. Two threads can only share an object that is `Send` and `Sync` and whose actions take `&self`, so the compiler refuses any other by name. With `Cargo.toml` only the selected package stops, and its dependencies are libraries.
- Work that the application starts on its own threads runs, but in C, C++, Swift, Rust, Java and Kotlin nothing stops it, and the result's `notes` say so. In .NET it belongs to the caller that started it. In Go every goroutine can be stopped.
- **C and C++ need clang to stop at every read and write.** Other compilers stop at branches alone, which finds fewer orders. The race detector works the same. Alpine has none, so there the build ends with an error.
- Tested on macOS with Go 1.22, Apple clang 21, Swift 6.3, Rust 1.99, JDK 17, 21 and 27, Kotlin and .NET 10, and on Linux with GCC 14, Go 1.27, Rust 1.99, JDK 25 and .NET 10. Swift and Kotlin are not tested on Linux.

## An HTTP application

The same rule works with [`--http`](scenarios.md) and `actions`. Two callers then send their requests at the same time, over connections of their own. Any language will do. In a Python or Ruby application, Proof Harness also stops a caller between two steps of the application's own code.

```json
{
  "reuse": true,
  "services": {"ledger": {"env": "LEDGER_URL", "replies": [{"on": "POST /*", "json": 0}]}},
  "steps": [{"http": "POST /open", "json": "$0", "id": "opened"}],
  "actions": {
    "deposit": [{"http": "POST /deposit", "take": [""]}],
    "read": [{"http": "GET /", "take": [""]}],
    "calls": [{"service": "ledger", "take": ["count"]}]
  }
}
```

- **Each action is one `http`, `read` or `service` step.** Between two steps the other caller could come in, and the rule could not say what that gives. More steps are an error.
- **Runs with a stop.** One caller is held until the other has ended or can no longer go on. It is held at a request to the database or a declared service, at the answer to one, or between two steps inside the application (see below).
- **Runs with two stops.** Each caller is held once. All pairs of requests and answers are possible, and pairs with a step inside the application.
- **Runs without a stop.** Both requests are sent except for their last bytes. Those follow within microseconds, or a moment apart, so both are inside the application together. There are 30 of them for a row, or 10 when every run starts the application again.
- **How many.** For each row up to 250 runs with one stop, 250 with two stops at requests and answers, and 50 with a step inside the application. When there are no more places than that, every one has its turn. Otherwise the choice is spread evenly and is the same in every proof. No place is taken twice.
- **What the result says.** It is `sampled`. `schedules` holds the number of runs in `count`, and `tried` and `of` for `stops`, `pairs` and `starts`: how many of how many possible places had their turn. `switches` changes nothing. The number of possible pairs can differ a little between two proofs, because the system decides which thread goes on.
- **Set `"reuse": true`.** A start of the application for every run is slow.
- **What starts once is met before its start.** With `"reuse": true`, each pair of actions also meets in applications that were just started and that only the `steps` have called. The places that a later request does not come to are stopped at first, up to 50 of them. The `order` of a failure then ends with `in a new application`, and `starts` counts these places.
- **A row that comes back** is explored again only if the callers, each alone, get other answers or go another way through the application than before. Two equal callers stand for each other.
- **Late work** is watched after at most three runs of a row. The result gives their number in `notes`. See [which cases are watched](scenarios.md#which-cases-are-watched).
- **A deadlock** is a request without an answer for five seconds, or for one second after the first deadlock. `within` in a step sets another time. The application is then ended and started again.
- The `order` of a failure says how the callers met: `run 3: A stops at the call to ledger`, `run 33: A stops at counter.rb:15` or `run 14: call 1 of B comes 0 µs after call 1 of A`.
- SQLite and a database on another machine cannot be held at. The result says so in its notes. The other runs still happen.

### Stops inside the application

| Application | Where a caller can stop |
| --- | --- |
| Python 3.12 or later | Between two steps of its own code: a read or a write of something shared, a call |
| Ruby 3.1 or later | At its lines, calls and blocks |
| Node | Nowhere, and it needs no stop: one thread runs its code, so the other caller comes in only at an `await`, and the runs without a stop meet there |
| Any other | Only at requests to a service or the database, and at their answers |

- **A result without steps says so in a note:** `the callers were not stopped inside the application, but only where it asked a service or the database`. A race in its memory may then have been missed. Two threads that change one number without waiting in between passed in our Go server on every try. This also holds for Python started with `-I` or `-E`, which keeps Proof Harness out.
- **Installed packages count as one step,** and so does Python or Ruby itself. A race inside a package is not looked for.
- **A step that a request makes more than 100 times** is a place to stop only for the first 100.
- **A background thread's steps count as the caller's** while that caller goes on alone.
- **An application that serves one caller at a time** is stopped only at the first and the last step, because the other caller takes no step in between.
- **A caller that takes no step for 50 ms waits for the other one,** and the run goes on. At a step inside the application where that happened before, 5 ms are enough if the system also says that the thread waits. Where that step sends a request to the database, the database must say that it waits for a lock. So a caller that is only slow for longer can be taken for one that waits. The schedule is then another one than planned, but its answers are compared all the same.

Close the gap in a language without stops inside in one of two ways:

- Prove the class itself with `threads 2`, as above.
- Start a server that was built with a race detector and ends at the first race: `go build -race` with `GORACE=halt_on_error=1`, or `-fsanitize=thread` with `TSAN_OPTIONS=halt_on_error=1`. It needs two requests inside the application together, not the exact moment. The report is on standard error and the result is an error, never a pass. We tested this with Go.

For every order of the round trips instead of samples, use [`together`](databases.md).
