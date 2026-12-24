# Proof Harness worker protocol 1

Use a [direct call](agent.md#connect-an-application), [JSON command](#positional-json-commands), [HTTP scenario](../examples/payments/README.md) or [external runner](#external-runners) when the application already has a suitable interface.

## Binary workers

The [compiled development callers](hooks.md) implement these frames automatically. For compatible stateless groups the project enables pipelining on exhaustive runs.

A worker receives requests on standard input and writes observations on standard output. Diagnostics go to standard error. It must process multiple frames and close successfully at an exact frame boundary on EOF. Any partial frame, bad header or invalid shape is an error. Use exact reads and flush the entire response per frame. Each row represents a **fresh** scenario. Never use previous rows or a previous batch to populate a result. After an exhaustive run whose rows all matched, the engine [sends some rows again](proofs.md#catch-answers-that-depend-on-earlier-calls) in ordinary frames, in another order and with their original row IDs.

All integers are little endian. The 24-byte header is identical on request and response apart from the magic.

| Byte offset | Data |
|---|---|
| 0 | Four ASCII bytes `RFI1` for request, `RFO1` for response |
| 4 | u32 row count 0..65536 |
| 8 | u32 input column count 1..256 |
| 12 | u32 output column count 1..256 |
| 16 | u64 sequence number, echo exactly |

Each request row is an opaque u64 row ID followed by one i64 per input in declaration order. Each response row is the same row ID followed by one i64 per output in declaration order. Retain row order. A frame with count 0 is a completion barrier. Respond with its 24-byte header only and continue serving. There is no padding, delimiter or text encoding on this channel.

Hosts must supply the observed values, including independently reading state after an action. The verifier calculates which values were required. A host has no way to assert a pass. Keep the target executable and all its dependencies trusted. The protocol isolates sessions but does not sandbox hostile programs.

## Resident trials and final results

`proof-harness serve` accepts one JSON request per line. For example, an agent can try a range twice, then validate the same range for a decision.

```jsonl
{"op":"run","count":512}
{"op":"run","count":512,"final":false}
{"op":"run","count":512,"final":true}
```

A run defaults to `"final":false`. Its report keeps `status`, `checks`, diagnostics and the other run fields. Both `pass` and `fail` are provisional while the worker stays open. The empty frame confirms the end of the batch. A worker can still emit extra bytes or crash at EOF.

**For `serve`, accept a pass only when that request returns both `"status":"pass"` and `"final":true`.** Send the complete run parameters again with `"final":true`. This executes the requested cases, closes worker input, requires exact EOF on output and waits for a successful exit before returning the result. A verified mismatch returns `"status":"fail","final":true` with the failure details. Earlier trials remain provisional. The next run starts a fresh worker.

A protocol error, timeout, failed file check, extra output or unsuccessful exit produces a request error with `"status":"error"`, `"final":false` and a reason. Discard that run. The server can accept another request.

Closing the server's input retires any remaining preview worker. No report becomes final, so the server skips file identity checks even if a build product has been removed or replaced since the preview. It still requires exact EOF and a successful exit within the shutdown deadline. A shutdown error produces an error line and exit code 2.

The executable, existing file arguments and explicit `--watch` files determine worker identity. A change between trials retires the old worker and starts a new one. A change detected during a trial or final shutdown invalidates its report. A missing or unreadable watch discards the worker. Restore the file before retrying.

`--timeout-ms` bounds a trial and separately bounds shutdown. In an exhaustive run it bounds each batch, so a long proof is not limited as long as the worker keeps answering. On Unix the worker starts in its own process group. The watchdog terminates that group on timeout or cancellation and clears remaining descendants on normal exit, even when the leader exits first. Helpers must stay in that group. A process that creates a separate session or group is outside this guarantee.

For Unix commands that use a worker, send `SIGINT` or `SIGTERM` to the CLI to cancel during launch, blocked pipe I/O, idle `serve` input or shutdown. The CLI gives the watchdog up to one second to kill the private worker group with `SIGKILL` and reap the leader. It exits with code 130 for `SIGINT` or 143 for `SIGTERM`.

Treat an interrupted run as incomplete. Cancellation cannot undo worker side effects. Cleanup cannot be guaranteed if the operating system stalls launch or termination. Sending `SIGKILL` to the CLI bypasses cleanup entirely.

Use `ph run --save` to create replay evidence. It writes the original single-shot format after clean shutdown. `replay` rejects resident responses with either value of `final` and requires an explicit worker command.

## One worker for an explicit batch

`proof-harness batch [--watch PATH ...] -- PROGRAM [ARGS...]` reads one UTF-8 JSON array from stdin through EOF. Supply 1 to 4096 objects with the three required fields below and an optional boolean `exhaustive`. The complete input, including whitespace, may occupy up to 16 MiB.

```json
[
  {"source":"flow debit\nin x 0..9\nout amount=x\ncase 2\n","count":8,"seed":42},
  {"source":"flow credit\nin x 1..8\nout amount=x\ncase 5\n","count":8,"seed":73}
]
```

`source` contains the full contract text, up to 1 MiB. `count` is an integer from 1 to 100,000,000 and `seed` is an unsigned 64-bit integer. The command line alone supplies the worker and watches.

A sampled item of a rule with an `any` input can add two fields. `rows` lists more rows that must run, each a list of cells as JSON text, such as `[["48213","\"admin'--\""]]`, and `count` must cover them. `most` is the largest number that the worker's language holds exactly, and no larger one is sent.

Every flow must have the same input and output column counts. Sampled runs must cover every pinned row, including expanded sweeps. For exhaustive items set `seed` to zero and `count` to the full domain size. Each starts at row zero with its own seed and frames of up to 512 rows. The worker receives a completion barrier after each flow. Use this command only for stateless workers that can handle all the flows on the same wire layout.

After the last barrier the engine requires exact EOF, successful exit and unchanged worker identity. It returns one object with `status`, `"final":true` and `reports` in input order. Every report also has `"final":true`. All matches give `pass` and exit 0. Any mismatch gives `fail` and exit 1 with all reports. An error gives one error object and exit 2 without reports. Item errors identify the zero-based index. Shutdown errors refer to the last item.

Projects opt in through a shared manifest `group` name with identical worker commands, watches and working directories. Ungrouped flows and single selections keep their usual launch behaviour. A grouped project `recheck` still marks reports `"final":false` and labels a successful result as a preview or partial check.

`batch --pipeline` can buffer consecutive small exhaustive binary requests while retaining ordered replies, per-contract barriers and deadlines. Ineligible batches still run serially. The deadline is checked during generation, verification, hashing and I/O. A single expression evaluation cannot be interrupted halfway through.

## Positional JSON commands

`--protocol jsonl` sends one integer array per line and expects one array of observations back. `--protocol json-batch` sends and expects an array of rows per line. Use the matching `protocol` in a manifest. For example, the [existing jq command](../examples/commands/proof.json) can be exercised directly.

```sh
./ph prove examples/commands/proof.json
```

Preserve row order and column counts. Flush after every line, emit diagnostics on stderr, and exit cleanly at EOF. Under an integer rule values must be signed 64-bit integers. Positional streams have no row labels or completion barriers. Use the indexed protocol below for explicit row identity.

### Typed values

[Typed rules](format.md#use-text-decimals-booleans-and-errors) send each input as its JSON value and accept these replies for a row. `--protocol json-values` allows the last three under integer rules too.

| Reply | Meaning |
| --- | --- |
| `["Paid",0.75,true]` | Observations in rule order, without `error`. |
| `{"label":"Paid","fee":0.75,"insured":true}` | Observations by name, in any order. |
| `{"$return":X}` | The value a function returned: a single observation, or one of the forms above. |
| `{"$raised":"ValueError","message":"no tier"}` | The application raised an error. |
| `{"$unsupported":"float: nan"}` | A value with no exact JSON form. Always a mismatch. |

Write a decimal as a plain JSON number, or as `{"$decimal":"0.10"}` when the serialiser would round it. `1.5e2` is read exactly as 150. A language without an exact decimal type can write text that is also a number as `{"$text":"1.50"}`. As an observation it matches the same text or an equal decimal, never an integer. Inside a list or record it is always text. Where a rule computes a decimal in an `if`, write `0.00` rather than `0`, so that both arms are decimals. A value the rule does not list is a mismatch, never an input error. An object that repeats a name at any depth is an error. A returned list is compared as a list, so `{"$return":[7]}` does not match an expected 7.

### Sequences

A rule with [`steps`](format.md#run-every-sequence-of-calls) adds the sequence as the last value of each input row. Each step is the action's name followed by its inputs. For the account example with an opening balance of 5, a row is

```json
[5,[["deposit",2],["withdraw",8]]]
```

Start from a fresh state and reply with a list that has one entry per step, in order. Each entry takes any form from the table above.

```json
[{"balance":7,"receipt":"9f86d081"},{"$raised":"ValueError","message":"not enough money"}]
```

An empty sequence replies `[]`. A missing or extra entry is an error. If the application cannot start, one `$raised` for the whole row is a mismatch.

### Several orders for one row

A worker that repeats a row under different schedules replies `{"$orders":[{"order":"ABAB","result":REPLY},...]}`, where each `REPLY` is one of the forms above. Order names must be unique, and there must be at least one. The engine judges every order, and a failure names the first that breaks the rule. The report counts them in `orders`. Under an integer rule use `--protocol json-values`.

### A case that cannot be observed

A worker that cannot run or observe a case replies `{"$error":"reason"}` in place of the whole line, also for a batch, and exits. It may also do so after the last reply. The run is an error with that reason.

### The last line of Proof Harness's own callers

After end of input the callers for Python, Node, Ruby and PHP write one more line, on every protocol: `{"$kept":{"changed":["app.last"],"unread":[]}}`. It says [what the application kept](proofs.md#data-an-application-keeps). It is an error from any other worker, as is any other output after the last reply.

### Two callers at once

A rule with [`threads 2`](threads.md) adds one sequence for each caller to the end of the row and expects this reply:

```json
{"$threads": {"switches": 2, "schedules": [
  {"order": "A first", "times": 3, "history": "AaBb", "replies": [[REPLY], [REPLY]], "after": [REPLY]},
  {"order": "A to bank.py:14 (12), B", "times": 1, "deadlock": "A waits for a lock at bank.py:14, B ended"}
]}}
```

- `switches` is the rule's limit and says that every schedule within it ran. A worker that only tried some sends `"sampled": true` instead, and the result is then `sampled`. It may add how many of the possible schedules of each kind it tried: `"tried": {"stops": [250, 8210], "pairs": [40, 40], "starts": [12, 12]}`. The result adds these up over all rows.
- `order` names a schedule, once. `times` is the number of schedules that ended in the same way, so that one entry can stand for all of them.
- `history` has a capital when a call of that caller began and a small letter when it ended. When two moments cannot be told apart, put the capital first.
- `replies` has one list for each caller. `after` has one reply for every action without inputs that changes no `state`, in rule order, once both callers have ended.
- `deadlock` replaces the last three when the callers cannot go on. `race` does so when the language's own detector saw both callers use the same memory at once.

The engine sends one row at a time.

### What every caller must do

The built-in callers follow these rules in every language. Follow them in your own.

- **Pass each input exactly or stop.** Stop if the parameter cannot hold the value, such as 16777217 for a 32-bit float, text for a number, a third item for a pair or an enum name in another case. Only a fractional decimal may become the nearest float. Stop if an object has a field the type lacks, or lacks a field the type requires.
- **Never guess which code to call.** Stop if two overloads take this many inputs, or if the only constructor needs other inputs.
- **Write each result exactly.** Write a whole float digit by digit. Write any other float as the shortest decimal that reads back as the same value of its own type. Never write an exponent.
- **Never lose or reorder part of a value.** Reply `$unsupported` for broken text, for two keys with one name, for a type you cannot fully describe and for an application's own object whose only key is `$decimal`, `$text` or `$unsupported` with a text value, because it would read as that form. Do the same for a property that the serialiser would leave out, such as a name set on a JavaScript array. Keep the name of a variant that carries data. Sort a set that has no order of its own by the JSON text of its items.
- **Name only what the application raised.** Use the type of the error the call itself raised, not its cause or a word of its message. Unwrap an error only if the caller did the wrapping. A caller's own failure stops the worker or replies `$unsupported`.

### Several workers for one proof

`ph run … --exhaustive --jobs N` may start up to `N` copies of the worker. Zero means three quarters of the processor cores. The run starts with one worker and adds copies only when the measured time left clearly exceeds their start-up. When rows [repeat in every order](proofs.md#catch-answers-that-depend-on-earlier-calls), each copy runs one part of that order and starts with the last row of the part before it. The first worker still answers the full number of calls. The receipt is identical to a serial run. Any copy that fails, stops early or shuts down badly rejects the whole run.

## External runners

Start `ph exchange CONTRACT --batch 1 --timeout-ms 15000` from the runner. By default batches contain at most 512 rows. Each case line on stdout has this shape. Substitute the actual digest received from Proof Harness.

```json
{"op":"cases","contract":"<sha256>","last":true,"rows":[[0,1,2]]}
```

For each input row, retain its first column as the index and run the application with the remaining columns. Write and flush one reply on stdin with the identical digest and one ordered row per index. After the index include exactly the observed columns, or one `$raised` object for an error. For example, a sum implementation could reply with the following line.

```json
{"contract":"<sha256>","rows":[[0,3]]}
```

After every row has matched, the engine sends rows [again in another order](proofs.md#catch-answers-that-depend-on-earlier-calls), so an index can come back. Answer it by calling the application again, never from memory. If a row did not match, one last message has no rows and `last:true`. Reply with an empty list. `--calls N` changes how many calls are sent, and `--fresh` sends each row once, for a runner that starts an application for every row. `$raised`, `$return`, `$unsupported` and `$orders` keep their meaning in the first column after the index.

After replying to `last:true`, close stdin and read the final result. Replies and final EOF have individual deadlines. Missing, out-of-order or extra rows, a wrong digest, malformed input or trailing output invalidate the exchange. Exit 0 with `status:verified` and `scope:external_observations` covers exactly the supplied observations. Exit 1 indicates a mismatch. Exit 2 indicates an error. The runner owns application identity, isolation and shutdown. No project pass or checkpoint is issued.

## Save and audit an exhaustive run

Use jq and a new destination file.

```sh
mkdir -p .out
./ph run examples/commands/pair.rf --exhaustive --save .out/pair.json \
  --protocol json-batch -- jq --unbuffered -c 'map([min,max,add])'
./ph audit examples/commands/pair.rf .out/pair.json
./ph replay examples/commands/pair.rf .out/pair.json \
  --protocol json-batch -- jq --unbuffered -c 'map([min,max,add])'
```

Audit reconstructs indexed inputs and expected observations from the contract and checks both complete traces of a passing exhaustive record. Its `verified` verdict has scope `contract_traces`. It requires no worker and cannot establish which application actually ran. It refuses rules with `see` and records with several orders or schedules, because the contract alone cannot reproduce their observations. Replay executes the specified application. Keep the record separately from project summaries and the local checkpoint.
