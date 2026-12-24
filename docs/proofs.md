# Bounded proofs and local checkpoints

A Proof Harness contract says which inputs to vary and which outcomes to observe. A manifest connects that contract to an implementation. A checkpoint saves successful executions for one local manifest. Copy the contract across rewrites, adapt the manifest, and let each implementation earn its own pass.

Use the [release benchmark](../benchmark/README.md) to measure fresh proofs and checkpoint reuse.

## Try an implementation swap

Use Python 3.11+, Node 24 and a stable Rust toolchain with Cargo. From a fresh source checkout run these three commands in the same environment.

```sh
./ph prove examples/stock/port.json
./ph prove examples/stock/port.json
./ph prove examples/stock/port.json --fresh
```

The [manifest](../examples/stock/port.json) calls the unmodified [Python class](../examples/stock/service.py) and an independent [JavaScript class](../examples/stock/js/inventory.mjs). Both execute [the same contract](../examples/stock/stock.rf). Neither implements a test protocol. The actions, relative filenames and runtime choices live outside the rule.

| Request | Newly verified flows | Reused flows | Application cases executed |
| --- | ---: | ---: | ---: |
| Empty checkpoint | 2 | 0 | 62,418 |
| Unchanged | 0 | 2 | 0 |
| Forced | 2 | 0 | 62,418 |
| Change just the JavaScript implementation, then prove both | 1 | 1 | 31,209 |
| Change the shared rule, then prove both | 2 | 0 | 62,418 |

The example tests 101 opening quantities, 103 order sizes and 3 actions with 12 observations per case. An unchanged pass still covers 749,016 comparisons. The response distinguishes this total from work done now. A mismatch in one implementation never passes because the other one succeeded.

## Agent loop

Start `./ph project examples/stock/port.json` once. Send one JSON request per line and wait for its reply. These operations are also available [over MCP](mcp.md).

```jsonl
{"op":"discover","id":"STOCK-01.js"}
{"op":"get","id":"STOCK-01.js","observation":"after_retry"}
{"op":"recheck","paths":["js/inventory.mjs"],"exhaustive":true,"summary":true}
{"op":"prove","paths":["js/inventory.mjs"],"summary":true}
{"op":"prove","paths":["js/inventory.mjs"],"fresh":true,"summary":true}
{"op":"prove","summary":true}
```

Send every changed path relative to the manifest. `recheck` previews edits with resident workers. Use `prove` with paths for a final decision about those flows. Skip the preview when a final scoped proof is all you need. The indexed lookup avoids scanning the entire project for a known, narrow change. Full requests still inspect all relevant inputs. A global or unknown path selects all flows and forces execution. There is no background watcher.

| Result | What the agent can conclude |
| --- | --- |
| `pass`, `scope:"rule"`, `full:false`, `final:true`, `coverage:"exhaustive"`, receipt | A one-off command verified one rule. It makes no claim about other flows. |
| `partial`, `full:false`, `final:true`, `coverage:"exhaustive"`, receipt | The selected flows passed. Other flows remain outside this decision. |
| `pass`, `full:true`, `final:true`, `coverage:"exhaustive"`, receipt | Every project flow passed in its declared domain. Examine the checkpoint for live execution counts. |
| `coverage:"measured"`, `machine`, no receipt | A [load step](load.md) kept its limits on this machine, this time. |
| `preview` or `partial` with `final:false` | Provisional feedback. No proof is published. |
| `fail` | At least one observed value differed. Replay a failing ID before editing or checking again. |
| `error`, missing or inconsistent fields | Verification is incomplete. Fix the cause and retry. |

The receipt is a 64-character lowercase `proof_sha256`. It binds the manifest, engine, scope, additional source files and ordered traces for each flow. It can be identical on a forced repeat and a cache hit. It does not certify when a command ran. For a live run require zero reused flows. A project without checkpointing runs every selected flow and omits checkpoint fields.

A `check` uses the manifest's count and seed, even when it happens to cover the same number of rows as the domain. Its result says `coverage:"sampled"`, or `"measured"` with a load step. Only `prove` can issue an exhaustive project receipt. A `prove` says `sampled` too when a scenario could not try something that may hide a fault, such as [code inside the database](databases.md#what-this-covers) between two requests. It also does when [late work was watched after some cases only](scenarios.md#which-cases-are-watched). `notes` says what, there is no `proof_sha256`, and the pass is not stored, unless the notes describe a fixed choice of cases that another run would make again. Serialise requests per session and restart after changing the manifest or toolchain.

## Catch answers that depend on earlier calls

One application usually serves many rows. A cache or a shared variable could make an answer right only because of the rows before it. So after every row has matched once, Proof Harness sends rows again to the same process. A different answer is an `error` that names the input, the row before it and the number of calls so far, with no pass and no receipt.

- **Every pair.** Up to 64 rows run in an order in which every row directly follows every other row, and itself, once. The report says `"pairs":"every"`. A larger domain repeats 64 rows drawn at random plus one for every 64, up to 4,096, and says `"pairs":"sampled"`. The contract alone decides the order. A slow pure function that may run in [several processes](wire.md#several-workers-for-one-proof) shares this order between them, and every pair still runs within one of them.
- **Many calls.** The process then goes on in that order until it has answered 1,000 calls. A reused scenario stops at 100, because one of its cases costs as much as thousands of direct calls. Rules in one [group](agent.md#share-a-worker-only-for-stateless-flows) share a process and its calls.

`"calls": N` in a flow changes that number, from 1 to 100,000,000. It also decides the pairs: every pair runs if the ordered rows and all pairs fit in `N` calls, which takes `n * n + n + 1` for `n` rows. Raise it to prove every pair of a larger domain. Lower it for an application whose calls take milliseconds: Proof Harness then no longer looks for state that shows only after more than `N` calls, nor for every pair if they do not fit.

`repeated` counts these calls, never `executed` or `checks`. The `pairs` of a passing `prove` count its flows, such as `{"every": 5, "sampled": 1, "fresh": 2}`. A `fresh` flow starts an application for every row, so nothing can carry over: that is a scenario without `"reuse":true`.

This finds state that changes one answer after another, such as a total that keeps growing, a cache with the wrong key or a limit on calls. It does not find what needs a longer history than one earlier row within those calls, or a pair of rows from two different rules. To cover a known kind of state, write it as a [sequence rule](format.md#run-every-sequence-of-calls). A sampled `check` and a failed run repeat nothing.

### Data an application keeps

A direct call in Python, Node, Ruby or PHP also says what the application still held. Before the first call, early in the run and after the last call Proof Harness reads the global data of the application's own files: module and global variables, constants, class attributes, default arguments, static variables, what closures hold and every object these lead to. The passing result counts its flows:

```json
"kept": {"nothing": 4, "changed": 1, "names": ["app.RATES"]}
```

| Count | Meaning |
| --- | --- |
| `nothing` | Everything could be read and was the same after the last call as before the first. |
| `changed` | A call changed the data that `names` lists. That is no failure: a correct cache does it too. If you did not expect the name, look there first. |
| `unread` | Some of the data cannot be read, such as a generator, an open connection or a thread that still runs. `names` says which, with any changes. |
| `unknown` | The flow has no such caller: a hook, a scenario or a worker of your own. |

`nothing` speaks only of that data. It does not cover what a library or the language itself keeps, such as the state of Python's `random`, nor files, environment variables or other processes. A value that a call changes and a later one puts back can go unseen. More than 100,000 objects count as `unread`.

## Enable reuse safely

Put `"checkpoint": true` on each deterministic flow or once under `shared` for a deterministic project. Disabled by default. Declare what a build reads. What the application itself reads [is followed for you](#what-the-application-reads). This lets an agent replace the implementation, change languages or move packages without changing a business rule.

| Manifest field | What to include |
| --- | --- |
| `contract` | One rule file. Its contents are checked automatically. |
| `watch` | Files that restart a resident worker, and built products. A direct call's module and an HTTP scenario are added automatically. |
| `dependencies` | Exact source, configuration and build inputs that are not followed. Use `watch` for individual modules that must reload in a resident worker. |
| `trees` | Source directories to track recursively, including file additions, removals and renames. |
| `global` | Project-wide inputs such as lockfiles or shared runtime configuration. |
| `worker`, `build`, `cwd` | Trusted commands, working directory and any required compiler. Flows sharing a build include the union of its declared source inputs. |
| `hook` | [Compiled development target](hooks.md#checkpoint-boundaries) with automatic source and product checks. Declare additional inputs explicitly. |

Keep a source tree small and free of generated outputs. Choose a directory below or beside the manifest directory. It cannot contain the manifest, symbolic links, Git metadata or the checkpoint directory. A missing or unreadable input stops verification. Files must remain stable throughout a request. A source tree edit retires affected resident workers.

Proof Harness uses content hashes and the effective flow configuration, project path, tool files, executable and file arguments, build products and inherited environment. A new process hashes contents again. A live session on a local POSIX filesystem can reuse a parsed rule or full summary after checking file identity, size, modification time and change time. If the change time falls on a millisecond boundary, the file has no stable inode or the platform is not POSIX, the identity check also hashes file contents. A detected change during execution invalidates the result. Use a stable local checkout with reliable file metadata. These checks cannot make concurrent file edits atomic.

### What the application reads

On macOS and Linux, Proof Harness preloads a small library into every program that answers for the application: the process of a direct call, a [compiled hook](hooks.md) or a worker command, the server and the `run` steps of a scenario, a [plugin](plugins.md), and every program that one of these starts. The library notes each path they open, list, look for or run, whether it was there or not. You do not have to declare those files. The pass is used again only while all of this is the same:

- the content of each file that was read or only asked about, of each program and library that was loaded, and of the program that a script names in its first line. So a compiled template that is chosen by the date of its source is noticed too.
- the kind, permissions, number of names and, on macOS, flags of each of those paths, and which paths were missing
- the names in each folder that was listed
- where each link leads, and the places where a library or a program would have been found first.

Installed packages are followed like your own files, so they need no lock file in `global`. Only the standard library of Python and Ruby is not followed, nor what macOS seals, such as `/usr/lib`. A change to the language's own program is noticed. The C library reads a few files for itself. On Linux every program therefore counts as having read those for users, groups, host names, services and the time zone, such as `/etc/passwd` and `/etc/hosts`, and the archive of locales. On macOS the preferences of the application itself and those that all applications share count as files. Files that the application makes and removes itself do not count, also beside its source. Declared files still count as before, and a session reloads its worker only for paths under `watch`, `dependencies` or `trees`.

When Proof Harness cannot be sure what the answers came from, the proof runs and reports as usual, but its pass is not stored. `checkpoint.unstored` then gives the reason for each flow, and the next proof runs the flow again. This happens when the application:

| The application | Why its pass is not stored |
| --- | --- |
| is or starts a program that cannot load the library | On macOS these are Apple's own programs, such as `/bin/cat` and `/usr/bin/python3`, and programs that are signed to refuse it. `env` and a shell with [one plain command](scenarios.md#set-the-clock) are no problem. A version manager's shim, such as pyenv's, starts through one of them, so name the real interpreter. Everywhere they are static programs, programs for another processor, such as an Intel Java on an Apple processor, and programs started without the preload variable. On Linux this includes programs and libraries with Go code or the Rust library `rustix`, which call the kernel themselves, so a loaded library does not see what they ask. |
| changes or replaces a file or a link that was there, or leaves a new one behind | The next run would start from something else. A log file that grows counts too. In Rails, `config.log_level = :warn` in the test environment keeps `log/test.log` unchanged. |
| moves or copies a whole folder with one call | The files in it are not listed. |
| fails to load a library that is there, on macOS opens one by a name that starts with `@`, or on Linux uses a `glibc-hwcaps` folder | The linker does not tell everything it looked for. |
| opens a network connection, also to a server of its own, or looks up a host name | A stored pass cannot notice a different answer from the other side. On macOS a service of the system also looks up `localhost`. In a scenario, its own [services](scenarios.md) and [database server](databases.md#reuse-a-pass-that-used-a-server) are no problem. |
| opens a network port | Any program can send it something. In a scenario, the port that Proof Harness gave the server and one that the system chose are no problem. |
| connects to a local socket that it did not make, is reached over one by a program that is not followed, or names one for single messages | As for a network. A socket that is missing is only a missing path. |
| reads from a named pipe that was already there | Its content is gone after one reading. |
| uses shared memory, a message queue or a semaphore of System V that others can open too, reads the preferences of another application or extended attributes on macOS, or on Linux searches several folders with C's `glob` or `ftw` or reads translations through the C library, as the `sharp` package does on Debian | These answers are not recorded. |
| is killed while it writes to the log, or asks about too many files | The log is not complete. The limit is 64 MB for one run. |
| runs on Windows or an Intel Mac | The library does not follow files there. |

Some things cannot be seen, so turn checkpointing off if an answer depends on them:

- the date, owner, access list or inode number of a file, or an attribute read through an open file. Whether you may read, write or run the file is checked.
- the order of the names in a folder, the size of a folder on Linux or of a folder that holds the application, and free space
- a name that another program removes from a folder while the application makes files of its own there
- what is under `/proc`, `/sys` and `/dev`
- a file read by a direct system call instead of through the C library. Proof Harness recognises only the two kinds of code named above.
- what the C library on Linux reads from a folder of a locale, such as `/usr/lib/locale/C.utf8`, and what macOS answers about users, groups and the time zone
- what macOS notes in its shared preferences for itself, such as the last time that it looked for updates
- the date. If the application asked for the time of day and no [`clock`](scenarios.md#set-the-clock) is set, `notes` in the result say so, also when a stored pass is used. Python and Node also ask as they start, which does not count until they have read a file of yours. Ruby reads its script first, Java and .NET ask all the time, and the test framework in which a [hook](hooks.md) calls a Go function asks at its start, so all of these get the note. It does not tell whether the time changed an answer: a log line or a `Date` header is enough.
- environment or hardware state that is not a file, such as random numbers. The inherited environment is checked.
- which other Java programs run. Each keeps a file in `hsperfdata_USER` of the temporary folder.
- what another program sends to a port that the system chose for a scenario's server.

A `build` command is not followed, so declare what it reads. A [compiled hook](hooks.md#checkpoint-boundaries) checks its sources and products itself. A scenario with a database server also checks [the server](databases.md#reuse-a-pass-that-used-a-server). Prefer a conservative package directory to an incomplete list. Leave checkpointing off for mutable external state and nondeterminism. Use `fresh:true` after uncertain changes. A worker must start each case with independent state in both modes.

## Read the checkpoint

The project creates `.proof-harness/<manifest-name-hash>.sqlite3` beside the manifest. Ignore `.proof-harness/` in version control and keep it private to the checkout. The SQLite table holds one compact record per successful flow ID. Its payload starts at 168 bytes and includes the input fingerprint, check count, worker, input and observation hashes and an integrity checksum. It also holds the paths the application asked about and a hash of what it read, compressed, and any `notes` of the result. That adds a few kilobytes. IDs and database pages add overhead. No commands, environment values or raw rows are stored. The database is disposable and unsigned. Do not accept one from an untrusted source.

Writers serialise through SQLite. A busy database can produce an error. A bad record is a miss. A corrupt database header can be set aside for diagnosis when safe. An unsafe or unavailable database stops the proof. A forced refresh removes the old pass before launching the worker. Fresh results are published only after successful execution, clean shutdown and stability checks. Independently successful siblings can be retained after a completed mismatch. A failed flow must run again. A preview or sampled check never creates a pass and a reported mismatch invalidates the affected entry.

| Reply field | Meaning |
| --- | --- |
| `flows`, `rows`, `checks` | Total selected coverage on a completed proof, including reused passes. `checks` counts the values compared, so a case that expects an error counts once. |
| `fresh` | True if this checkpointed request reused nothing. |
| `checkpoint.executed`, `checkpoint.reused` | Counts of flows selected for execution and flows served from prior proofs. |
| `checkpoint.executed_rows`, `checkpoint.executed_checks` | Cases and comparisons performed now. |
| `checkpoint.unstored` | Flows that passed without a stored pass, each with the reason. Absent when every pass was stored. |
| `checkpoint.reasons` | Counts by `new`, `changed`, `unchanged`, `forced`, `fallback`, `damaged` or `always` for flows without reuse. |

Omit `summary` to see the reason per flow. Reused reports say `reused:true`, retain the three trace hashes and have no new process ID. Never infer live application activity from a receipt alone.

## What the proof covers

For a finite domain the engine enumerates the entire Cartesian product, last input varying fastest. It rejects more than 100,000,000 rows per flow before launching workers. It never silently switches to sampling. Split large obligations along justified business boundaries or label sampled evidence explicitly. Text and JSON inputs cover the listed or generated values only. An [`any`](format.md#sample-inputs-that-cannot-be-listed) input has no finite domain, so `prove` refuses it. The rule specifies the actions and the observations. It does not prove its own completeness, other inputs or unrelated side effects. Schedules are covered only as far as [`together`](databases.md#what-this-covers) goes.

- For units, [call an exported function or class](agent.md#connect-an-application), drive an existing [JSON command](wire.md#positional-json-commands) or use a [private development build](hooks.md).
- For integration, use [HTTP requests with independent SQLite reads](../examples/payments/README.md). Verify both the requested change and what must remain untouched. [Scenarios](scenarios.md) also play other services, run programs and set the clock.
- For end-to-end journeys, use [browser steps](browser.md) beside reads of the database. They also compare pictures and find what people cannot read or reach. [Load steps](load.md) measure times. For a phone or another device, let its own driver [exchange indexed observations](wire.md#external-runners).

The language needs a compatible boundary to observe an application. Arbitrary private functions in an unfamiliar runtime do not become callable automatically. A new implementation can reuse the same rules through any compatible boundary. Run [trace audit](wire.md#save-and-audit-an-exhaustive-run) to check a saved passing record without executing the application, or replay to require the application again.
