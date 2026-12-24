# Test a whole application with a scenario

A scenario is a trusted JSON file that starts the real application, controls what surrounds it and says what to observe. The application needs no Proof Harness package. Only the engine compares the observations with the rule. Try the [quote example](../examples/quote/steps.json), which runs a program against a scripted rate service on four declared dates.

```sh
./ph prove examples/quote/quote.rf --http examples/quote/steps.json python3 examples/quote/quote.py
```

Each case runs the `steps` in order. The `take` lists of all steps, joined in order, are the rule's `out` values in order. Anything unexpected or unreadable is an error, never a pass. So is an observation that is missing. What the application does and no step observes is outside the rule: Proof Harness names the [tables that changed and that no step reads](databases.md#what-no-step-reads), but not a file that no step looks at.

Work that the application does after its last observation, such as a second charge it never waits for, a write or a crash, is an error too. See [after the last observation](#after-the-last-observation).

## Values in a scenario

| Write | To get |
| --- | --- |
| `"$0"` | The first input of the rule, with its type |
| `"$in.0"` | In a sequence flow, the first starting input. `$0` is then the action's own first value |
| `"@login/token"` | A JSON value from the earlier step with `"id": "login"` |
| `"@login.ETag"` | A header of that reply |
| `["Bearer ", "@login/token"]` | Joined text, in a header, argument, file, text body, environment value or clock |
| `{"json": {"n": "$0"}}` | JSON text, in the same places |

A reference must be the whole string. `"cost-$0"` is literal text, so write `["cost-", "$0"]`. In the path of a request it may also be a whole segment or query value, as in `"GET /rates/$0?day=$1"`.

Every input that the rule varies must reach the application in some step, `reset`, reply, file, variable or clock. Otherwise the scenario is an error, because the rule would claim cases that never ran.

## Send requests

```json
{"http": "POST /login", "json": {"user": "$0"}, "id": "login"},
{"http": ["GET /orders/", "@login/order"], "cookies": "login",
 "headers": {"Authorization": ["Bearer ", "@login/token"]}, "take": ["status", "/lines", "?@X-Warning"]}
```

- Give one body: `json`, `text`, `form` (an object, with lists for repeated fields) or `raw` (Base64).
- `take` reads `status`, `@Header`, `text`, `raw` (Base64) or a JSON pointer. `""` is the whole JSON body and `/lines` may be a whole list or object. `?` in front gives `null` if the value or header is absent. A value that is present but `null` is then an error.
- A header holding an ordinary integer is a number. Any other spelling, such as `007`, stays text. Quotes around an ETag are removed.
- A body with the `Content-Encoding` `gzip` or `deflate` is read as what it holds, also in a request to a [service](#play-another-service). One that is not what the header says is an error. For any other encoding, such as `br`, only `raw` can be read, which always gives the bytes as they were sent.
- Every byte must belong to an answer. Bytes after the length that `Content-Length` gives are an error, even when they come within [the hour after the last step](#after-the-last-observation). Announcements before the answer, such as `103 Early Hints`, are skipped and cannot be observed.
- `cookies` sends the cookies set by one earlier reply or a list of them, each only below its `Path` and until a reply deletes it. A [browser step](browser.md) also applies `Domain`, `Secure` and `SameSite`.
- `error` names the observation that holds the error's name, such as `"/code"`. If the status is 400 or more the case ends with that error, for a rule's `fails` line. A case that ends this way still needs every service request observed, so observe `status` instead when a failing case calls a service.

The application prints its loopback URL first, as described in [Connect an application](agent.md#connect-an-application). `{app}`, `{db}`, `{dir}` and `{project}` in arguments and `env` stand for the application's command, the SQLite file, the case's private folder and the project directory.

## Wait for a result

```json
{"http": ["GET /jobs/", "@job/id"], "until": {"/state": "done"}, "within": 5, "take": ["/lines"]}
```

`until` repeats a GET, `file`, `service` or `read` step until its observations have these values. For `read`, give a list of columns. Reaching the deadline, 5 seconds by default, is an error.

## Play another service

```json
"services": {"rates": {"env": "RATES_URL", "replies": [
  {"on": "GET /rates/$1", "status": 503, "times": 1},
  {"on": "GET /rates/*", "json": {"rate": 2}, "headers": {"X-Day": "$2"}}
]}}
```

Proof Harness starts one local server per service and puts its address in the environment variable. The first reply that matches the method and path answers. `times` limits its use, so a list forms a sequence. A reply may set `status`, `headers`, one body, `delay` in seconds or `drop` to close the connection without an answer. `*` stands for one path segment. A query in `on` must match in full. Without one, any query matches.

```json
{"service": "rates", "take": ["count", "/0/path", "/0/headers/x-key", "/-1/json/total", "/*/query/day"]}
```

- Number the requests from 0, or from the end with -1. `*` lists a field of every request. The fields are `order`, `method`, `path`, `query`, `headers`, `json`, `text`, `form` and `raw`. `order` counts the case's requests to all services from 1.
- `on` selects some requests and `"new": true` those no earlier step selected. `count` and `*` look at every selected request and an index only at that one, so a second charge cannot hide behind `/0/json/total`. `{"service": "rates", "replies": [...]}` changes the script during a case.
- `"kind"` beside `env` names another kind of service than HTTP, which a [plugin](plugins.md#service) plays. It says what `on` looks like and which fields it has.
- A request without a declared reply is an error, even if the application hides the failure. So is a request that no step looked at, a service that no step observes and a request that arrives [after the last observation](#test-a-whole-application-with-a-scenario) while Proof Harness still looks.

### Two requests during one call

An application that waits for a service lets other requests in. `together` runs groups of steps at once, for every order of their calls. It needs no database, and [works with one too](databases.md#run-requests-together).

```json
{"together": [
  [{"http": "POST /buy", "json": "$1", "take": ["status"]}],
  [{"http": "POST /buy", "json": "$2", "take": ["status"]}]
]}
```

- Each call waits for two turns: to be served, and to give the application the answer. So the other group can run while a call is on its way and while its answer is, and answers can arrive in another order than their calls. Two groups with one call each have 10 orders.
- This finds what a program does wrong around its own waiting: a check that is out of date after the `await`, a value that was read before it and written after it, and an old answer that replaces a newer one. The [seat shop](../benchmark/cases/together-services/) has one of each.
- Between two calls only one group runs. A race between two threads that do not wait for a service needs a rule with [`threads 2`](threads.md#an-http-application).
- Two calls at once within a group are an error, as is a group that holds a lock of its own during a call, because the other group then never gets to its turn. `threads 2` allows both.

## Run programs and read files

```json
{"run": ["{app}", "--in", "in.csv"], "stdin": "$1", "env": {"LEVEL": "$2"}, "files": {"in.csv": ["id,", "$0", "\n"]},
 "take": ["exit", "stdout", "/total", "file:out.json#/total", "files"]}
```

Each case has an empty private folder, which is also the program's working directory. `take` reads `exit`, `stdout`, `stderr`, a JSON pointer into standard output, `file:PATH`, `file:PATH#/pointer` or `files`, the sorted names of all files. An absent file is `null`. A program that fails is an error unless a step takes `exit` or names its `error`. So is one that runs longer than `within`, 10 seconds by default.

`{"file": "report.txt", "take": ["text"]}` reads a file in that folder at any point, also one written by a server that was given `{dir}`. A file that changes after its last observation is an error. A link out of the folder is refused. Top-level `files` and `env` apply to every case.

A scenario with only `run` steps starts no server.

## Use a terminal

```json
{"terminal": {"size": [60, 12]}, "steps": [
  {"terminal": "", "wait": "Amount: ", "take": ["/screen/0"]},
  {"terminal": ["$0", "\r"], "wait": "Amount: ", "take": ["/screen/3"]},
  {"terminal": "q\r", "wait": null, "take": ["/exit"]}
]}
```

The first step of a case starts the application in a terminal, and every step types its text. Then it waits until the cursor stands right behind the text in `wait`, which is how a person knows that the program is ready. With `null` it waits for the end of the program. It gives up after 15 seconds.

`take` reads `/screen`, the lines as a person sees them, `/cursor`, its row and column from 0, and `/exit`, the exit code or null. `size` is columns and rows, 80 by 24 if left out. Full-screen programs work too, and see a `vt100`. A sequence that this terminal does not know is an error. Colours are not observed.

## Send and receive mail

```json
{"database": {"engine": "maildir", "env": {"MAILBOX": "{path}"}},
 "services": {"relay": {"kind": "smtp", "env": "RELAY", "replies": [{"on": "MAIL /*"}]}},
 "steps": [
   {"mail": {"from": "ann@example.org", "to": ["desk@example.org"], "subject": "$0", "text": "$1"}, "take": ["/code"]},
   {"read": ""},
   {"service": "relay", "take": ["/*/path", "/*/headers/subject", "/*/text"]}
]}
```

The three parts work alone or together, as in [the help desk](../plugins/mail/cases/desk/):

- **`mail`** delivers a mail to an application that listens for SMTP and prints an address such as `smtp://127.0.0.1:2525` first. `take` reads `/code` and `/text` of its answer. If it refuses the sender or a recipient, that is the answer. A mail has no date and no number, so the same inputs always send the same bytes.
- **`"kind": "smtp"`** plays the mail server that the application sends through. `on` is `MAIL /` and the recipients, with commas between them. Headers and `text` are decoded, and `return-path` is the sender of the envelope. A reply may have `status`, 250 by default, `text` and `drop`. A mail with several parts, or with lines that do not end with CR LF, is an error. There is no encryption and no sign-in.
- **`maildir`** is a mailbox on disk. `["fill", FOLDER, [MAIL, …]]` in `schema` or `reset` makes a folder hold exactly these. `read` names a folder, `""` for the inbox, and gives a list of `from`, `to`, `subject` and `text`. A Maildir has no order, so the list is sorted.

These parts come from a [plugin](../plugins/mail/) in Node, which has to be installed.

## Use a browser

`{"browser": "open", "path": "/pay"}`, `click`, `fill` and other steps drive an installed browser, and `see` reads what a person would see. The [browser guide](browser.md) describes them.

## Send many requests at once

`{"load": {"http": "GET /pay", "users": 20, "seconds": 5}, "take": ["p95", "wrong"]}` measures how fast the application answers and compares every answer. The [load guide](load.md) describes it.

## Set the clock

`"clock": "$2"` shows the application a frozen wall clock in each case. Give seconds since 1970 or ISO 8601 text, in UTC unless it has an offset. `{"clock": "2028-03-01"}` changes it during a case and `{"clock": {"plus": 3600}}` moves it on. What the application would do within two milliseconds after such a step belongs to it, because many programs round their timers up to a millisecond. The application's time zone is UTC unless `env` sets `TZ`.

`plus` also fires the timers, sleeps and timeouts that are due in that span, in order, and the next step sees what they did. A timer that repeats fires every time, so an hour with a one-second heartbeat runs 3600 heartbeats. Setting a time outright moves the wall clock only, as when an administrator changes it.

A manifest flow with a direct call, hook or JSON command takes `"clock": "$0"` too.

Proof Harness preloads a small library into the application on macOS and Linux. The library replaces the C library's wall-clock functions and announces itself. On Linux, Proof Harness also follows the application through the kernel's tracing interface, `ptrace`, as a debugger does. That gives the clock to programs that load no library, such as Go and static ones. A default Docker container allows it.

A program that gets the clock in neither way, or that started a program which does not, is an error.

| Program | macOS | Linux |
| --- | --- | --- |
| Python, Node, Java, .NET, Ruby | Tested | Tested on Debian 12, ARM64 |
| PHP | Tested, also as a [direct call](../benchmark/cases/clock-starters/) | Expected to work, not tested |
| C and other programs that use the shared C library | Tested | Tested on Debian 12, ARM64 |
| Go | Tested | [Tested](../benchmark/cases/clock-go/) on Debian 12 and Alpine, ARM64 |
| Static programs | None exist | Tested on Debian 12 and Alpine, ARM64 |
| Programs built for musl, such as on Alpine | - | Python, Node and Ruby tested, ARM64 |
| Intel and AMD processors | Expected to work, not tested | Python and Go tested on Alpine in an emulated machine |
| `/usr/bin/env NAME` and scripts that start with it | [Works](../benchmark/cases/clock-starters/) | As other programs |
| `/bin/sh -c` with one plain command | [Works](../benchmark/cases/clock-starters/) | As other programs |
| Other shell lines and scripts, and Apple's own programs such as `/bin/date` | Refused: macOS protects them | As other programs |
| Windows | - | Not supported |

macOS takes the library away from its own programs. When `env` or a shell would only start one other program, Proof Harness starts that program itself, with the same arguments and variables. A shell line is plain if it has only words, quotes and variables in front, such as `A=1 node 'my app.js'`, and does not name a command of the shell itself. A version manager's shim, such as pyenv's, is a longer script, so name the real interpreter. Homebrew's PHP does not start when the clock shows exactly 1970-01-01T00:00:00Z.

Code that reads the time from another machine, such as a database server, is not controlled. On macOS, neither is code that makes the system call itself. State the expected time in the rule: a program that shows the real time then fails.

## After the last observation

When a case has given its last observation, Proof Harness moves the timers of the application and of the programs it started up to one hour forward. A charge that it would make half an hour later happens now, while Proof Harness looks. It is an error if a service receives a request that no step observed, a file or table changes after it was last read, or the application stops.

Time moves only while every thread waits and no request to a service, database or other peer is unanswered, so a correct application does not notice. Its heartbeats, pools and idle timeouts just fire. A peer that does not answer within 5 seconds, such as a query that waits for a lock, is not waited for any longer. The result then has `notes` that name it, because what the application does after that answer was not looked for.

The pages of a [browser](browser.md#after-the-last-step) are moved in the same way.

Every timer fires, one after the other, however short it is, and none is ever leapt over because of what its thread did before. So work that waits half an hour in steps of a second is found too, and a failure that this finds is never tried again. What it costs depends on what the application does while nobody calls it:

| Application that waits for a call | Timers in an hour | Time for the whole hour on macOS | Cases that get their hour |
| --- | --- | --- | --- |
| Go, Ruby or a Node server | Hardly any | Milliseconds | All |
| Python's `serve_forever` | 7,200 | 0.1 seconds | 64 |
| Python's `asyncio` with something that polls every 0.1 seconds, as `uvicorn` does | 36,000 | 1.5 seconds | 8 |
| A small .NET server | 10,000 | 1.1 seconds | 32 |
| Java | 95,000. With `-XX:-UsePerfData`, 27,000 | 4 seconds. With it, 1 | 4. With it, 16 |

What the application itself starts comes on top, such as a heartbeat. On Linux Python takes about as long. Go and Java need about 0.2 milliseconds for each timer there, so an hour of a small Java server takes 24 seconds.

### Which cases are watched

A case gets its whole hour or none of it. The proof of one rule has a fixed amount of late work, about 524,000 timers. A question to a database or a service counts as 128 of them. While that is enough, every case is watched. Otherwise a fixed choice is: the first case, the last, some with the lowest and highest value of each input, and an even spread over the rest. The choice depends on the rule and on the number of timers that the watched cases set, never on time. That number is rounded up to a power of two, so another run usually makes the same choice. It is not certain: an application can set a few timers more or fewer in each run, and if that crosses a power of two, about half or twice as many cases are watched, and others. A fault that only one case causes can then be found in one run and not in the next. `"late": {"every": true}` has no such choice.

The result then says so. `notes` give the number of cases that were watched, and `coverage` is `"sampled"`, never `"exhaustive"`, without a `proof_sha256`. **A fault that only an unwatched case causes later is not seen.** A project may store such a pass for reuse, and repeats the notes with it.

- With `"reuse": true` the hour passes between two cases, before anything is reset. What an unwatched case began is still seen if it shows at the end of a later watched one, or of the last. A late change to a row or file that a `reset` or another case replaced first is missed.
- With `"reuse": true` and a [clock step](#set-the-clock) that moves time on, every case is watched whatever it takes, because what one case began would otherwise come while a later one passes time. `"late": {"every": false}` keeps to the fixed amount.
- When [two callers](threads.md#an-http-application) meet, a row runs hundreds of times, and at most three of them are watched: the first, the ninth and the 65th. `notes` say so.
- The cases that a proof [sends again](proofs.md#catch-answers-that-depend-on-earlier-calls) share an eighth of that work on their own. `notes` say how many were watched. This does not change `coverage`, because each of them was watched the first time or is counted there.

`"late": {"every": true}` watches every case, whatever it takes. A shorter `late` makes each case cheaper, so more of them are watched.

One case fires 3,000,000 timers at most. If the application sets more, no later case is watched, and `notes` say that late work is not proved and for how many cases. A clock step then reaches its time in growing leaps and is named in the same way. Such a pass is `"sampled"` and never stored.

| Setting | Effect |
| --- | --- |
| `"late": 86400` | Looks a day ahead, which is the most. It is an error if time cannot be moved |
| `"late": {"seconds": 600, "every": true}` | Looks ten minutes ahead after every case, whatever it takes. Without `seconds` it is an hour |
| `"late": 0` | Does not look ahead |
| `"quiet": 0.5` | Also waits half a second of real time after every case |

If time cannot be moved, Proof Harness watches for 0.1 seconds after the first case, or for `quiet` after every case. The result then has `notes` that give the reason, its `coverage` is `"sampled"`, and a project does not store that pass for reuse. This is so for a program that uses a timer Proof Harness cannot move, for a program that macOS protects, and where Linux refuses `ptrace`, as some containers do and x86-64 images on a Mac with Apple silicon. State such late work in the rule with a step that has `until`.

On macOS the application counts as at rest only when each of its threads is in a wait that is known to be idle, such as a sleep or a wait for a connection. A thread that waits for the answer of a system service, for a file lock or in a way Proof Harness does not know is still working. If that lasts 10 seconds, late work is not proved and `notes` say why. On Linux the same is so if a thread waits for a time that Proof Harness did not note. On macOS a question to a system service also counts as work until its answer has been received, whether a thread, a dispatch queue or a set of Mach ports takes it. One kind of question is not recognised: one that gives the service a lasting right to send to a port, or puts the right to answer inside the message, instead of the usual right to one answer. Nothing then shows that an answer is due, so it can come after the hour has passed, and no note says so. The system's own libraries use the usual right. Programs that ask through the newest calls of the system need macOS 13 or later.

[Late charges, writes and crashes](../benchmark/cases/late-work/), [work that a polling server does at one later moment](../benchmark/cases/late-polls/), also [in Go](../benchmark/cases/clock-go/), and [a job that ends while the clock moves](../benchmark/cases/passed-time/) show both.

## Test every sequence of calls

`actions` gives the steps for each action of a sequence rule. `steps` may come first to prepare the case and observes nothing.

```json
{"steps": [{"http": "POST /accounts", "id": "account"}],
 "actions": {"deposit": [{"http": ["POST /accounts/", "@account/id", "/deposit"], "json": {"amount": "$0"},
                          "error": "/code", "take": ["/balance"]}]}}
```

## Databases

`{db}` in the command is the path of a private SQLite file, filled by `schema` and `reset`. The [database guide](databases.md) covers `database` for PostgreSQL, MySQL, SQL Server and Oracle, `read` and `together`. [Document, key and column databases](stores.md) and [any other database](any-database.md) have their own pages. Requests in a `together` group cannot use `until` or `error`, and a sequence cannot use `together`. A program started by `run` gets the database address too.

## Reuse one process

By default each case starts the application afresh. Set `"reuse": true` only if every case starts from a known state. Services, the private folder and the clock are reset for each case in both modes. A proof then [sends cases again](proofs.md#catch-answers-that-depend-on-earlier-calls) until the application has answered 100, and `"calls"` in the flow changes that number.
