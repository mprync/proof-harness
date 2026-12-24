# The gate and the release benchmark

## Check every change

```sh
./ph gate
```

Run this one command after every change to Proof Harness. It copies the project's files, builds the engine once, and runs every [case](cases), unit test and Rust check that the change can affect, several at a time. It prints a table, then one JSON line with the status, the path of the full report and its SHA-256 digest. The exit code is 0 for a pass, 1 for a failure and 2 when something could not be checked.

| Option | Meaning |
| --- | --- |
| `--fresh` | Run everything, also what has not changed. |
| `--only NAME` | Run one part, or a pattern such as `'cargo *'`. Repeat it for several. The status is then `partial`. |
| `--list` | Show every part and why it would run. |
| `--allow-missing` | Accept missing tools, browsers and servers. The result names them. |
| `--record` | Measure the speed of this machine and store it as the new [limits](#speed-limits). |
| `--jobs N` | Use `N` processor cores. By default the gate leaves the machine's other work its share. |

- **Nothing is reused that could be stale.** A stored pass holds the digest of every file the part may read, the version of every tool, the system and the identity of the server image. If one differs, the part runs again and the table says which. A failure is never stored.
- **Declared files only.** A part runs in a private folder that holds the files it declares and no others. An agent file that it does not declare reports its own use, which is an error. A unit test's imports are found by themselves. Declare anything else it uses in [units.py](units.py), where a new entry runs no other part again.
- **Nothing is skipped in silence.** A missing tool, browser or server is named, and the gate does not pass. A skipped unit test counts as missing unless another part ran it.
- **Linux too.** What depends on the system also runs in containers: Debian and Alpine on arm64, and Debian on x86-64. Docker emulates the processor that this machine does not have. The engine is compiled here for each. Late work of Go, Java and .NET, and two callers at once in these and in Rust, run in an image of their own on Debian, `proof-harness-gate-languages`, so nothing else waits for it. It takes 2.3 GB and a few minutes to build once. That needs Docker and `rustup target add aarch64-unknown-linux-gnu aarch64-unknown-linux-musl x86_64-unknown-linux-gnu`.
- **Nothing stays behind.** A separate process removes containers with their volumes, processes and folders, even after `kill -9`. A server image is fetched when its first case starts. With less than 25 GB of free disk, an image that the gate itself fetched goes again after its last case, and that case then runs again next time.
- **No result from an unfit machine.** The gate does not start with less than 10 GB of free disk or while more than 15 programs want each processor. It names the reason. Docker's own disk is separate and not measured. Keep 5 GB of it free: a server that stops for lack of space is an error, with the server's last words.
- **How long it takes** follows from what changed. On a busy laptop with 16 cores and `--jobs 2`: 2 to 3 seconds when nothing changed, 2.5 minutes after a change of the Redis adapter (22 of 763 parts), and about 2 hours after a change of the engine or a file that every worker loads. The sum of all parts gives about half an hour with `--jobs 8`. Large servers run one at a time.
- **One check stays outside.** The [official MCP client](../docs/mcp.md) is a package to install, so its check is a command of its own.

### Add a case

Every capability has a folder in `benchmark/cases` with a `case.json`, a rule and a small application. [Coverage](../docs/coverage.md) links each finished row to its cases, and the gate fails if one has none.

```json
{
  "covers": "MongoDB in a scenario",
  "needs": ["python", "docker:mongo:8"],
  "memory": 600,
  "inputs": ["agent/db_mongo.py"],
  "server": {"port": 27017, "address": "mongodb://{host}:{port}"},
  "runs": [
    {"name": "correct", "command": ["prove", "proof.json"], "expect": {"status": "pass"}},
    {"name": "lost update", "env": {"FAULT": "lost"}, "command": ["prove", "proof.json"],
     "expect": {"status": "fail"}, "because": "balance"}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `needs` | `python`, `node`, `ruby`, `php`, `dotnet`, `go`, `rust`, `java`, `kotlin`, `c`, `c++`, `swift`, `jq`, `docker`, `chrome`, `firefox`, `macos`, `linux` or `docker:IMAGE`. |
| `folder` | Where the runs start, such as an example application. By default the case's own folder. |
| `inputs` | More files, folders or patterns from the project. Name every agent file beyond the ones that [every proof runs](inputs.py). What such a file imports comes with it. |
| `memory`, `cores` | Megabytes, which also limit the server, and processor cores. A server above 700 MB runs alone. |
| `seconds` | The time limit for one run, 300 by default. |
| `build` | A program and its arguments that builds the application before every run, after the fault is planted. `PROOF_HARNESS` names the launcher. |
| `server` | How to reach an image that [the gate does not know](needs.py): `port`, `address`, `env` and `args`. `ready` is a command inside the container that succeeds once the server answers, for an address that Proof Harness cannot open, such as the `{container}` name itself. `variable` renames `PROOF_HARNESS_SERVER`. `{password}` in `env` and `address` is new for every container. |
| `runs` | Run in this order, in one private copy. |
| `parts` | Into how many independent parts the runs are split. They run at the same time, each in its own copy, so split only runs that need nothing from an earlier one. |

`docker:IMAGE` starts a throwaway container on a free port of this machine, waits until it answers a real connection and puts its address in `PROOF_HARNESS_SERVER`.

A run gives `command`, the arguments for `./ph`, and may give:

- `expect`: the fields of the reply to compare. Fields inside an object can be named alone. A pass must be `exhaustive` unless the case expects something else.
- `because`: for a run that fails or errors, the observation or a part of the reason. A failure for any other reason fails the case. A list states several, and each must occur.
- `env` or `edit`: the planted fault. `"edit": {"shop.py": ["+ 7", "+ 8"]}` replaces text that occurs exactly once, for this run only. An empty replacement removes it.
- `lines`: JSON requests for `project` or `exchange`. The last reply is compared.

At least one run must pass without a planted fault, and at least one with a planted fault must not.

### Speed limits

[speed.json](speed.json) holds two limits for every figure: the common path of each language, reuse, start-up, HTTP, a server that wakes twice a second to look whether it should stop, and a project proved with every pair of its rows. One such project has a function that takes a millisecond, the other 300 rules in one [group](../docs/agent.md#share-a-worker-only-for-stateless-flows).

- **Work** is the number of instructions that Proof Harness and the application execute. Other programs do not change it, and repeated counts differ by about 2 %. A figure may use 110 % of its budget.
- **Time** shows waiting, which executes nothing. The shortest of many samples is compared with the shortest run of a loop that is timed at the same moment, so a slower or busier machine changes both. A figure may use 120 %.

A figure that executes a quarter more or takes a quarter longer fails. While more than three programs want each processor, or when the shortest time is over the limit and never comes back, the part says "not measured" with the best numbers it saw. That is an error and not a pass. A wait of varying length ends the same way. These parts run last, one at a time.

A budget is measured in three sessions. The two shortest times must agree within 10 %, or the machine is too busy to record its speed. A budget belongs to one processor and one Python version. On any other the limits are missing until you run the following command, which also stores a new budget after a deliberate change. Commit the file, and say why a budget grew.

```sh
./ph gate --record
```

Counting instructions needs macOS. Compiled hooks are measured with text and whole numbers together.

## Release benchmark

Run from a source checkout with Python 3.11+ and Cargo. The command creates a temporary release bundle, measures it, validates the results and writes a new report under `.out/`. The launcher prints the report path and its SHA-256 digest. Record that digest separately.

```sh
./ph bench
./ph bench --flows 100000 --rounds 21
./ph bench --hooks
```

Use `--bundle DIR` for an existing [release](../docs/bundle.md) from this source, or `--out FILE` for a new report path. The large run creates 100,000 temporary rule files. Only request it when measuring scale. The default uses 32 files and 11 pairs.

To compare pytest instead of the standard library, use an environment with pytest installed. For example, with uv run the following command.

```sh
uv run --no-project --python "$(command -v python3)" --with pytest==9.2.0 python -B ./ph bench --pytest
```

### What is timed

- **Stock** alternates the order of two fresh processes per pair. The packaged project and [one conventional loop](stock.py) use the same Python class, all 31,209 inputs, twelve observations per input and matching ordered traces. Both include process startup, input generation, the application, comparisons, hashing and shutdown. The loop runs as one unittest or pytest test. Pytest plugin autoload and the cache provider are disabled.
- **Checkpoints** use a synthetic project with four inputs per file. `initial` and `restart` include startup through the first response. `warm` validates the entire open project. `scoped` requests one unchanged rule repeatedly. `changed` checks the whole project after a same-size edit with the original timestamp. `retry` and `repaired` check the affected rule, `confirmed` checks the project again and `forced` executes everything. The deliberately wrong rule must fail twice. Application calls are logged independently.
- Durations are wall-clock nanoseconds. The summary reports the median and nearest-rank p95. For phases with one sample both equal that sample. Provisioning, file creation, editing, offline audit and report writing are outside the timings. An unchanged scoped lookup measures reuse only. A whole-project scan still depends on project size.

### Optional compiled applications

`--hooks` adds [four implementations of the price rule](../examples/price/hooks.json) in a private copy. Put the .NET 10 SDK, Go, a JDK such as 21 and `rustc` on `PATH`. The report records tool versions and the checkpoint database size separately from the compiled products. The `--flows` option controls the synthetic checkpoint workload. Each compiled implementation always has 1,001 inputs.

- `hook_initial` includes process startup, four private builds and 4,004 live cases. Existing toolchain caches may be warm.
- `hook_warm` measures unchanged whole-project requests. `hook_restart` includes a new project process. `hook_net`, `hook_go`, `hook_java` and `hook_rust` measure unchanged requests scoped to one source. Each warm and scoped phase has `--rounds` samples.
- For each language the `_changed` phase changes the implemented fee from 7 to 8 while preserving file size and modification time. Exactly one flow must run and fail on every row. `_replay` must reproduce the first mismatch. `_repaired` restores the file and executes the affected proof.
- For each round `hook_rule_changed` changes only the expected fee from 7 to 8, preserving file size and modification time. All four applications must keep their original worker and observation hashes and fail on all 4,004 live cases. `hook_rule_repaired` restores the rule and must execute every case and reproduce the initial receipt.
- `hook_forced` rebuilds all four and must reproduce the original full receipt.

The audit independently derives the ordered input and observation hashes and reconstructs full and partial receipts from the fixture, runtime and recorded worker identities. The deliberate faults exercise invalidation in both the applications and the shared rule. These times measure this fixture on the reported host. Only the stock pair compares two runners.

### Audit offline

From the same source revision, supply the original digest from a trusted record.

```sh
./ph bench --audit "$report" "$sha256"
```

Audit checks the pin, source hashes, release file inventory, host fields, trial order, traces, calls, counters, scope, receipts and summaries. It does not launch Cargo, the engine or the application. The digest detects changed report bytes only if kept independently. Offline checks cannot establish the truth of a clock reading or authenticate its author.
