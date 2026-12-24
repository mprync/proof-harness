<div align="center">

# Proof Harness

**Write the rule once. Every input gets checked. Your application stays as it is.**

[![CI](https://img.shields.io/github/actions/workflow/status/mprync/proof-harness/ci.yml?branch=main&label=CI&logo=github)](https://github.com/mprync/proof-harness/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![macOS | Linux](https://img.shields.io/badge/runs%20on-macOS%20%7C%20Linux-555)](#what-it-reaches)
[![Packages in your app: 0](https://img.shields.io/badge/packages%20in%20your%20app-0-0a8a1c)](#how-it-works)
[![MCP server](https://img.shields.io/badge/MCP-server-6e40c9)](#made-for-coding-agents)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero.dark.svg">
  <img alt="Five example tests touch 5 of 1,506 inputs and all pass, so the bug at 2.00 is missed. One rule checks all 1,506 inputs and names the first that fails." src="docs/assets/hero.light.svg" width="100%">
</picture>

</div>

<br>

A unit test checks the inputs that somebody thought of. A rule says what must be true, and Proof Harness checks it against the real application for **every input the rule declares**: functions, classes, HTTP services, databases, web pages and two callers at once. You get a proof with an exact scope, or the first input that breaks it.

This is the whole rule behind the picture:

```text
flow fee
in tier "standard" "express" ""
in amount 0.00..2.50
in gift bool
fails tier == "" "ValueError"
let free = tier == "standard" && amount >= 2.00
out label = if(free, "Free", "Paid")
out fee = if(free, 0, round(amount * 0.125, 2)) + if(gift, 0.50, 0)
out insured bool = tier == "express"
```

## Install

You need Python 3.11 or newer and [Rust](https://rustup.rs). There is nothing else to install.

```sh
curl --proto '=https' --tlsv1.2 -fsSL https://raw.githubusercontent.com/mprync/proof-harness/main/install.sh | sh
```

This builds the engine and puts one command, `ph`, in `~/.local/bin`. From a checkout, `./install.sh` does the same, or run `./ph` without installing.

## Try it

```sh
git clone https://github.com/mprync/proof-harness && cd proof-harness
ph prove examples/price/fee.rf --call examples/price/shop.py:fee
```

Now break [`shop.py`](examples/price/shop.py): change `amount >= 2` to `amount > 2` and run it again. The reply names the input and both results:

```json
{"input":    {"tier": "standard", "amount": "2.00", "gift": false},
 "expected": {"label": "Free", "fee": "0.00", "insured": false},
 "actual":   {"label": "Paid", "fee": "0.25", "insured": false}}
```

Bring your own code next: [get started](docs/start.md), or let an agent [move your existing tests](#bring-the-tests-you-have).

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/how.dark.svg">
  <img alt="A rule gives every input and its expected result. Proof Harness calls the real application with each input, compares, and answers pass with a proof, fail with the first wrong input, or error when something could not be checked." src="docs/assets/how.light.svg" width="100%">
</picture>

- **The rule is the only thing you write.** A Rust engine lists the inputs and works out each expected value. The application never judges itself.
- **Nothing goes into your application.** Proof Harness starts it and controls what surrounds it: arguments, requests, database, other services, clock and files.
- **It looks for what tests forget.** It calls again in another order to find state that leaks between calls. It moves the clock an hour on after a request to catch a late write or a crash. It reads the database itself, so a correct status code cannot hide a wrong row.
- **It never claims more than it ran.** A sample is called a sample. Something it could not see is an error, not a pass.

## How fast it is

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/speed.dark.svg">
  <img alt="Median times from a cold start. 31,209 inputs of a Python class: Proof Harness 179 ms, pytest 10.4 s. The same inputs of a JavaScript class: Proof Harness 230 ms, node --test 3.19 s. 1,506 inputs of a Python function: Proof Harness 235 ms, pytest 608 ms." src="docs/assets/speed.light.svg" width="100%">
</picture>

A test runner prepares, runs and reports every test on its own. Proof Harness sends the inputs to your code in batches and compares the answers in Rust.

The larger gain comes on the next run. With [`"checkpoint": true`](docs/proofs.md#enable-reuse-safely) each pass is kept with a digest of everything it depended on, so an edit runs only what it could change:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/again.dark.svg">
  <img alt="A suite of 63,951 inputs. pytest and node --test take 14.4 s each time. Proof Harness takes 3.34 s on the first run, 291 ms after one file changed and 134 ms when nothing changed." src="docs/assets/again.light.svg" width="100%">
</picture>

In a session that stays open, as an editor or an agent has it, the last two take 163 ms and 4 ms.

**Where it is not faster:**

- One hand-written loop over the 31,209 inputs takes 73 ms. It gives up at the first fault and does not say which other inputs fail.
- The first run of a small HTTP service takes 3.06 s, and pytest 275 ms. Proof Harness repeats requests in another order and lives through an hour of the server's time after each case, 100 hours in all. You can [ask for less](docs/scenarios.md#after-the-last-observation).

Every runner had to catch the same planted bug before it was timed. [See how it was measured, and run it yourself](benchmark/compare/README.md).

## What it replaces

| Today you write | With a rule |
| --- | --- |
| Unit tests with hand-picked examples | [Every declared input](docs/format.md) of a function, or [every sequence of calls](docs/format.md#run-every-sequence-of-calls) on an object |
| Integration tests with fixtures and mocks | [Scenarios](docs/scenarios.md) with real requests, a private [database](docs/databases.md) per proof, scripted [services](docs/scenarios.md) and a clock you can move |
| Race tests that sleep and hope | Two callers at once: [every order of their database round trips](docs/databases.md#run-requests-together), and [races in shared memory](docs/threads.md) |
| Browser tests | [Steps in Chrome and Firefox](docs/browser.md), with pictures and accessibility checks |
| Load scripts | [Load steps](docs/load.md) with limits on time and errors |
| Mutation testing | [`ph challenge`](docs/challenge.md) plants small bugs in a copy of your source and lists those that no rule notices |

[Coverage](docs/coverage.md) lists every capability, and links each to the cases that prove it, planted bugs included.

## What it reaches

| | |
| --- | --- |
| **Direct calls** | Python, Node, Ruby, PHP |
| **[Private callers](docs/hooks.md)**, absent from your release build | .NET, Go, Rust, Java, Kotlin, C, C++, Swift |
| **Any other program** | JSON lines, a command or HTTP |
| **[SQL databases](docs/databases.md)** | PostgreSQL, TimescaleDB, CockroachDB, YugabyteDB, MySQL, MariaDB, TiDB, SQL Server, Oracle, SQLite |
| **[Other stores](docs/stores.md)** | MongoDB, Redis, Valkey, Cassandra, ScyllaDB, Memcached, ClickHouse, Elasticsearch, OpenSearch, CouchDB, Neo4j, ArangoDB, InfluxDB, DynamoDB, Qdrant |
| **Anything else** | [Its own client program](docs/any-database.md), or a [plugin](docs/plugins.md): one small program in any language |

It runs on macOS and Linux.

```sh
ph plugin new mystore database   # writes a plugin that already works, for you to change
ph plugin check mystore          # holds it to the same checks as the built-in ones
```

## Made for coding agents

An agent is only as good as the check it runs after each edit. Proof Harness gives it a fast one, with an answer it cannot misread: one JSON line, the first wrong input, and an exit code.

- **An open session.** `ph project proof.json` takes one request per line and runs only what a change can affect.
- **[MCP](docs/mcp.md).** Seven tools to find, prove, replay and challenge rules.
- **[Replay and shrink](docs/shrinking.md).** A failure replays exactly, and shrinks to a smaller input that still fails.

### Bring the tests you have

```sh
cd your-product
ph adopt
```

[`ph adopt`](docs/adopt.md) runs your tests, cuts the product into small pieces and hands them out, one at a time, to any agent or person. It plants bugs in private copies and accepts a rule only if it notices every bug that the old tests notice. It never changes your product and never deletes a test. Python and Node products work best today.

## What a pass means

A pass says that the application gave the declared results for every declared input, on this machine, with these versions. It says nothing about inputs or effects the rule leaves out. An input too large to list can be [sampled](docs/format.md#sample-inputs-that-cannot-be-listed), and the result then says `sampled`. Read [what a proof covers](docs/proofs.md).

## Documentation

- **Start:** [get started](docs/start.md) · [write rules](docs/format.md) · [move a product](docs/adopt.md)
- **Whole applications:** [scenarios](docs/scenarios.md) · [databases](docs/databases.md) · [other stores](docs/stores.md) · [browser](docs/browser.md) · [two callers at once](docs/threads.md) · [load](docs/load.md)
- **Agents and automation:** [sessions](docs/agent.md) · [MCP](docs/mcp.md) · [what is reused](docs/proofs.md) · [challenge](docs/challenge.md) · [shrinking](docs/shrinking.md)
- **Extend and ship:** [plugins](docs/plugins.md) · [compiled callers](docs/hooks.md) · [wire format](docs/wire.md) · [package a runtime](docs/bundle.md)

## Contributing

Issues, plugins and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) explains the layout and the one command that checks a change, `./ph gate`. Report a security problem [privately](SECURITY.md).

[MIT](LICENSE)
