# Replace unit and integration tests

The goal is that every assertion a team writes in a unit or integration test can move into a rule, with at least the same strength and no Proof Harness package in the application. This page is the shared design. A row is finished when the [quality gate](../benchmark/README.md) runs its cases, which include planted faults that must fail.

| What a test checks today | How a rule checks it | State | Cases |
| --- | --- | --- | --- |
| A pure function: numbers, money, flags, listed values, expected errors | `in`, `out`, `fails` | Ready | [call-python](../benchmark/cases/call-python/), [call-node](../benchmark/cases/call-node/), [call-ruby](../benchmark/cases/call-ruby/), [call-php](../benchmark/cases/call-php/) |
| Text and collections: parsing, formatting, sorting, totals | [Generated text and list inputs](format.md#generate-text-and-lists), text and list functions | Ready | [text-lists](../benchmark/cases/text-lists/) |
| Values nobody can predict: generated IDs, timestamps, tokens | [`see` and `check`](format.md#check-values-nobody-can-predict) | Ready | [account](../benchmark/cases/account/) |
| A stateful object or service over several calls | [`state` and `do`](format.md#run-every-sequence-of-calls), every sequence up to a length | Ready | [account](../benchmark/cases/account/) |
| Inputs too large to list | [`any`](format.md#sample-inputs-that-cannot-be-listed), sampled and always reported as sampled | Ready | [sampled](../benchmark/cases/sampled/) |
| HTTP API with SQLite | HTTP scenario | Ready | [payments](../benchmark/cases/payments/) |
| PostgreSQL, TimescaleDB, CockroachDB, YugabyteDB, MySQL, MariaDB, TiDB, SQL Server, Oracle | [`database`](databases.md) in a scenario | Ready | [database-postgres](../benchmark/cases/database-postgres/), [database-timescaledb](../benchmark/cases/database-timescaledb/), [database-cockroachdb](../benchmark/cases/database-cockroachdb/), [database-yugabytedb](../benchmark/cases/database-yugabytedb/), [database-mysql](../benchmark/cases/database-mysql/), [database-mariadb](../benchmark/cases/database-mariadb/), [database-tidb](../benchmark/cases/database-tidb/), [database-sqlserver](../benchmark/cases/database-sqlserver/), [database-oracle](../benchmark/cases/database-oracle/), [transfers](../benchmark/cases/transfers/) |
| MongoDB, Redis, Valkey, Cassandra, ScyllaDB, Memcached | [`database`](stores.md) in a scenario | Ready | [mongodb](../benchmark/cases/mongodb/), [redis](../benchmark/cases/redis/), [valkey](../benchmark/cases/valkey/), [scylladb](../benchmark/cases/scylladb/), [cassandra](../benchmark/cases/cassandra/), [memcached](../benchmark/cases/memcached/) |
| ClickHouse, Elasticsearch, OpenSearch, CouchDB, Neo4j, ArangoDB, InfluxDB, DynamoDB local, Qdrant, over HTTP | [`database`](stores.md#databases-that-speak-http) in a scenario | Ready | [clickhouse](../benchmark/cases/clickhouse/), [elasticsearch](../benchmark/cases/elasticsearch/), [opensearch](../benchmark/cases/opensearch/), [couchdb](../benchmark/cases/couchdb/), [neo4j](../benchmark/cases/neo4j/), [arangodb](../benchmark/cases/arangodb/), [influxdb](../benchmark/cases/influxdb/), [dynamodb](../benchmark/cases/dynamodb/), [qdrant](../benchmark/cases/qdrant/) |
| Any other database, through its own client program | [`"engine": "command"`](any-database.md) in a scenario | Ready | [duckdb](../benchmark/cases/duckdb/), [firebird](../benchmark/cases/firebird/), [surrealdb](../benchmark/cases/surrealdb/) |
| Calls to another service, including its failures | [`services`](scenarios.md) in a scenario: Proof Harness plays the other service | Ready | [quote](../benchmark/cases/quote/) |
| Command-line programs and files | [`run` steps, `file` observations](scenarios.md#run-programs-and-read-files) | Ready | [quote](../benchmark/cases/quote/) |
| Code that reads the time | [`clock`](scenarios.md#set-the-clock) in a scenario, on macOS and Linux | Ready | [quote](../benchmark/cases/quote/) |
| Two requests racing on the same rows | [`together`](databases.md#run-requests-together), every order of database round trips | Ready | [transfers](../benchmark/cases/transfers/), [database-postgres](../benchmark/cases/database-postgres/), [database-mysql](../benchmark/cases/database-mysql/), [database-mariadb](../benchmark/cases/database-mariadb/), [database-sqlserver](../benchmark/cases/database-sqlserver/) |
| Whether the tests would notice a bug | [`ph challenge`](challenge.md) | Ready | [challenge](../benchmark/cases/challenge/) |
| Python, Node, Ruby, PHP | [Direct call](agent.md#connect-an-application) | Ready | [call-python](../benchmark/cases/call-python/), [call-node](../benchmark/cases/call-node/), [call-ruby](../benchmark/cases/call-ruby/), [call-php](../benchmark/cases/call-php/), [stock](../benchmark/cases/stock/) |
| .NET, Go, Rust, Java, Kotlin, C, C++, Swift | [Development hook](hooks.md) | Ready | [hook-dotnet](../benchmark/cases/hook-dotnet/), [hook-go](../benchmark/cases/hook-go/), [hook-rust](../benchmark/cases/hook-rust/), [hook-java](../benchmark/cases/hook-java/), [hook-kotlin](../benchmark/cases/hook-kotlin/), [hook-c](../benchmark/cases/hook-c/), [hook-cpp](../benchmark/cases/hook-cpp/), [hook-swift](../benchmark/cases/hook-swift/) |
| Any other language | JSON lines, HTTP or a command | Ready | [jsonl-rust](../benchmark/cases/jsonl-rust/), [batch-jq](../benchmark/cases/batch-jq/), [payments](../benchmark/cases/payments/) |

## Principles

- **No package in the application.** Proof Harness starts the application and controls what surrounds it: arguments, requests, database, other services, clock and files. A development hook is the only optional change and is absent from production builds.
- **No dependency in Proof Harness.** The release needs Python's standard library and the Rust engine only. Database clients speak the server's own protocol.
- **Never claim more than was run.** `prove` means every declared input ran. Sampled inputs never yield a proof. An incomplete, skipped or unobservable check is an error, not a pass.
- **The application never judges itself.** Steps and callers return observations. Only the engine compares them with the rule.
- **Integer rules stay as fast as they are.** New value types use their own evaluator and never slow the existing path.

## Rule language additions

### Text and lists

```text
flow tags
in words list(0..3, "red" "blue" "")
in sep text(1..1, ",;")
out joined = join([w for w in words if w != ""], sep)
out count = len([w for w in words if w != ""])
```

- `list(MIN..MAX, DOMAIN)` visits every list with a length in that range whose items come from the domain. `text(MIN..MAX, "ALPHABET")` visits every string over those characters.
- Text: `len`, `+`, `upper`, `lower`, `trim`, `contains`, `starts`, `ends`, `replace`, `split`, `join`, `slice`, `find`, `text(value)`. Length and positions count Unicode code points.
- Lists: `len`, `+`, `sum`, `min`, `max`, `sort`, `reverse`, `unique`, `contains`, `find`, `slice`, `x[i]`, `[expr for item in list if condition]`, `all(...)` and `any(...)`.
- Records: `{name: value}` builds a JSON object and `value.name` reads one.

### Values nobody can predict

```text
see id int
see token text
check id_valid = id > 0
check token_length = len(token) == 32
```

`see NAME int|decimal(N)|bool|text|json` reads an observation without an expected value. `check NAME = CONDITION` must hold for the inputs and the values seen. A `see` that no `check` or `out` uses is an error, because it would hide an unverified result.

### Every sequence of calls

```text
flow account
steps 0..4
state balance = 0
do deposit amount 1..2
  set balance = balance + amount
  out balance = balance
do withdraw amount 1..2
  fails amount > balance "ValueError"
  set balance = balance - amount
  out balance = balance
```

Every sequence of zero to four calls runs, each from a fresh start. `set` lines take effect together after the failure check and before the observations. A failed action leaves the state unchanged. Every action needs an `out` or a `see`. An empty sequence counts as one check, because its empty reply is compared. Ordinary `in` lines may come first and describe the starting point.

**Wire format.** The sequence is the last value of the input row: `[["deposit",2],["withdraw",1]]`. The reply for the row is a list with one entry per step, in order. Each entry is what a normal row would be: positional observations, an object of named observations, `{"$return":value}` for the whole return value, or `{"$raised":"Name","message":"..."}`. A failure names the step number, action and observation. An empty sequence replies `[]`. Sequence flows always use the JSON protocols.

**Direct calls.** `--call bank.py:Account` with a sequence rule creates one new object for each row, passes any `in` values to its constructor and calls the method named by each action. `do deposit` with no matching method is an error, not a failure. A step's observations are matched by name against a returned object. If the method returns a plain value, an action with one observation takes it. Otherwise each observation is read from the object's attribute or zero-argument method of the same name. An observation that cannot be found or read is always a mismatch, never the action's own error. Every language follows the same rules, and a [development hook](hooks.md#sequences-of-calls) names the type or its factory: `--hook Bank.swift:Account`. A C struct is passed to functions such as `account_deposit`. A `see` is sent for the application to return. A `check` stays in the engine.

### Large inputs

`in n any int`, `any decimal(2)` and `any text` on an `in` line cover values that cannot be listed. `check` runs boundary values, awkward values, a seeded sample, [the literals of the source and rows that reach new branches](format.md#sample-inputs-that-cannot-be-listed), and its result says `"coverage":"sampled"`. `prove` refuses these rules and names the input.

## Scenario additions

A [scenario](scenarios.md) is a trusted JSON file. `$0`, `$1` and so on are the rule's inputs. In a sequence flow, `actions` maps each action name to its steps, where `$0` onwards are the action's own values and `$in.0` onwards are the starting inputs.

```json
{
  "database": {"engine": "postgres", "server": "$ENV:PROOF_HARNESS_PG", "schema": ["schema.sql"], "env": "DATABASE_URL"},
  "services": {"rates": {"env": "RATES_URL", "replies": [{"on": "GET /rate", "status": "$1", "json": {"rate": "$2"}}]}},
  "clock": "$3",
  "steps": [
    {"http": "POST /payments", "json": {"amount": "$0"}, "take": ["status", "/id"]},
    {"read": "SELECT count(*) FROM payments"},
    {"service": "rates", "take": ["count", "/0/path"]}
  ]
}
```

- **`database`** creates a uniquely named database on the server, loads the schema, gives the application its address and drops the database at the end. It never opens an application's existing database. `reset` and `read` work as they do for SQLite. The [database guide](databases.md) has the address forms for each language.
- **`services`** starts a local HTTP server for each dependency and gives the application its address. An unexpected request is an error. `{"service": NAME, "take": [...]}` observes the requests that arrived.
- **`clock`** sets the application's wall clock for each case. The run is an error if the application did not load the clock. The [guide](scenarios.md#set-the-clock) lists what it cannot control.
- **`run`** starts a program with arguments, standard input and files, and observes `exit`, `stdout`, `stderr`, JSON in `stdout` or `file:PATH`. A failed exit must be observed or named by `error`.
- **`together`** runs groups of steps at once and repeats the case for every order of their round trips to the database and calls to services: `{"together": [[step, ...], [step, ...]], "bound": 100}`. The scenario replies with `{"$orders": [{"order": "ABAB", "result": REPLY}, ...]}` and the engine judges every order. Orders may give different observations, as long as each obeys the rule. More orders than `bound` is an error. For threads inside the application use [`threads 2`](threads.md).

## Challenge a rule

[`ph challenge MANIFEST`](challenge.md) copies the project, plants one small bug at a time in the application's source and proves again. A bug that still passes is a survivor, reported with its file, line, change and a reason. A rule set with survivors is too weak, or the change made no difference to behaviour. Bugs that do not build and bugs that never answer are counted separately.

## Closing the remaining limits

This section is the shared design for the limits that the first release documented. A row is finished when its case passes in the [quality gate](#the-quality-gate), and its text then moves to the guide it belongs to.

| Limit | What closes it | State | Cases |
| --- | --- | --- | --- |
| Four database families | [Relational](databases.md), [document, key, column and HTTP](stores.md) and [any other](any-database.md) databases | Ready | [database-postgres](../benchmark/cases/database-postgres/), [mongodb](../benchmark/cases/mongodb/), [elasticsearch](../benchmark/cases/elasticsearch/), [duckdb](../benchmark/cases/duckdb/), and every other one in the rows above |
| Passes that use a database are never reused | [Reuse a pass that used a server](databases.md#reuse-a-pass-that-used-a-server) | Ready for SQL databases | [database-reuse](../benchmark/cases/database-reuse/) |
| Work after the answer is missed | [Virtual time](scenarios.md#after-the-last-observation) | Ready | [late-work](../benchmark/cases/late-work/), [late-polls](../benchmark/cases/late-polls/), [passed-time](../benchmark/cases/passed-time/) |
| The clock is refused for PHP, `env` and `sh -c` on macOS | [Set the clock](scenarios.md#set-the-clock) | Ready | [clock-starters](../benchmark/cases/clock-starters/) |
| The clock is refused for Go and static programs on Linux | [Set the clock](scenarios.md#set-the-clock) | Ready | [clock-go](../benchmark/cases/clock-go/) |
| Threads inside the application are not explored | [Threads](threads.md) | Ready | [threads-python](../benchmark/cases/threads-python/), [threads-ruby](../benchmark/cases/threads-ruby/), [threads-node](../benchmark/cases/threads-node/), [threads-go](../benchmark/cases/threads-go/), [threads-c](../benchmark/cases/threads-c/), [threads-cpp](../benchmark/cases/threads-cpp/), [threads-swift](../benchmark/cases/threads-swift/), [threads-java](../benchmark/cases/threads-java/), [threads-kotlin](../benchmark/cases/threads-kotlin/), [threads-dotnet](../benchmark/cases/threads-dotnet/), [threads-rust](../benchmark/cases/threads-rust/), [threads-http](../benchmark/cases/threads-http/), [threads-http-ruby](../benchmark/cases/threads-http-ruby/), [threads-http-node](../benchmark/cases/threads-http-node/), [threads-database](../benchmark/cases/threads-database/), [together-services](../benchmark/cases/together-services/) |
| State that shows after many calls or one pair of rows is missed | [Repeated rows](proofs.md#catch-answers-that-depend-on-earlier-calls), [kept data](proofs.md#data-an-application-keeps) | Ready | [hidden-state](../benchmark/cases/hidden-state/), [kept-state](../benchmark/cases/kept-state/) |
| Unlimited inputs are only sampled at random | [Literals and branches](format.md#sample-inputs-that-cannot-be-listed) | Ready | [unlimited-inputs](../benchmark/cases/unlimited-inputs/) |
| Browser, appearance, accessibility and load need other tools | [Browser steps](browser.md), [load steps](load.md) | Ready | [browser](../benchmark/cases/browser/), [payments-form](../benchmark/cases/payments-form/), [appearance](../benchmark/cases/appearance/), [audit](../benchmark/cases/audit/), [load](../benchmark/cases/load/) |
| Only Proof Harness itself can add support for something new | [Plugins](plugins.md) | Ready | [file](../plugins/file/), [firebird](../plugins/firebird/), [flatfile](../plugins/flatfile/), [http](../plugins/http/), [line](../plugins/line/), [mail](../plugins/mail/), [memcached](../plugins/memcached/), [perl](../plugins/perl/), [php](../plugins/php/), [terminal](../plugins/terminal/) |
| Moving an existing product over is left to the reader | [Adopt an existing product](adopt.md) | Ready | [adopt](../benchmark/cases/adopt/) |

The [principles](#principles) stay as they are. A result always says how strong it is: `exhaustive`, `sampled` or `measured`. When a new watcher cannot do its work, the result says so or is an error. It never becomes a silent pass.

### Threads

`threads 2` in a sequence rule runs two callers at once on one object or HTTP application. The answers, and what a read shows afterwards, must match at least one order of the same actions. The [guide](threads.md) has the details.

- **`exhaustive` for a number of forced switches:** Python, Ruby and Node, when callers wait only in the [ways that the guide lists](threads.md#python-ruby-and-node). Any other wait, an installed package that a call enters and a compiled module make the result `sampled` and are named. A failure names the schedule and replays exactly.
- **`sampled`, with the number of schedules in the result:** Go, C, C++, Swift, Java, Kotlin, .NET, Rust and any HTTP application. Go, C, C++ and Swift run under a race detector, which also reports a race that gave the right answer.
- [`together`](databases.md#run-requests-together) also orders the calls to [`services`](scenarios.md#two-requests-during-one-call).
- **Not covered:** more than two callers, PHP objects, code inside a language's own library or a compiled module, and over HTTP [a race in the memory of a server](threads.md#stops-inside-the-application) that is not written in Python, Ruby or Node and has no race detector.

### Adopt an existing product

An agent writes the rules, because only it can read what a product means. Proof Harness plans the work, supplies the evidence and decides when each piece is good enough. It contains no model and needs no key: any agent works through the command line or MCP. The [guide](adopt.md) has the steps, the judge and the limits.

**A rule copied from the code proves nothing about whether the code is right.** Each rule therefore says where its expectation comes from: an existing test, a document, a person, or only what the product does today. The last kind is `observed`. It guards against change and is listed for a person to confirm.

## The quality gate

`./ph gate` is the one command to run after every change to Proof Harness. Each capability has a folder in `benchmark/cases` with a small application, a rule and a `case.json`. A case runs the correct application, which must pass, and versions with one planted fault each, which must fail for the stated reason. The gate also runs the unit, Cargo, formatting and lint checks. The [guide](../benchmark/README.md) says how to add a case.

A finished row links its cases in the last column, as `[name](../benchmark/cases/name/)`. A row that is ready without a case fails the gate.

## What stays outside

No tool that runs a program can prove behaviour for unlimited inputs, or for every schedule of threads it does not control. Proof Harness states the inputs and schedules it ran. Whether a person likes a page is not a rule.
