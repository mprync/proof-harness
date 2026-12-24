# Get started

An agent writes a rule once, runs it against the application and gets a bounded proof or a concrete failing input. The rule describes behaviour. A command or manifest selects the implementation.

With Python 3.11+ and a current stable Rust toolchain, run this from the checkout.

```sh
./ph prove examples/price/price.rf --call examples/price/shop.py:total
```

The first invocation builds the locked release. The [rule](../examples/price/price.rf) covers all 1,001 subtotals.

```text
flow price
in subtotal 0..1000
out total = subtotal + 7
```

A one-rule pass is final for that rule. Exit codes are 0 for success, 1 for a mismatch and 2 for incomplete verification. Exhaustive coverage applies to the declared inputs and observations. Missing requirements and unobserved effects remain outside the proof.

## Use an existing application

| What the app exposes | Example |
| --- | --- |
| Python, Node, Ruby or PHP function | `--call shop.py:total`, `--call shop.mjs:total` or `--call shop.rb:total` |
| Ruby or PHP method | `--call shop.php:Shop:total` |
| Service created at startup | [Optional development callback](agent.md#call-a-configured-service) with `--call app.mjs:createApp:total` |
| Compiled program that reads JSON lines | `./ph prove examples/price/proof.json` builds and runs [Rust](../examples/price/main.rs) against the same price rule |
| Existing batch command | `./ph prove examples/commands/proof.json` uses jq |
| HTTP service | `./ph prove examples/payments/proof.json` checks [responses and committed rows](../examples/payments/README.md) with Node 24 |
| Service with PostgreSQL, MySQL, SQL Server or Oracle | [Private database and simultaneous requests](databases.md), with an [ASP.NET Core example](../examples/transfers/README.md) |
| Service with MongoDB, Redis, Cassandra, Elasticsearch, DynamoDB or another store | [The same for document, key and column databases](stores.md) |
| Service with a database that is not listed | [Its own client program](any-database.md) |
| Compiled code behind an API | [Development hooks](hooks.md) for .NET, Go, Rust, Java, Kotlin, C, C++ and Swift, including `--hook Shop.csproj:Total` |
| Web page | [Browser steps](browser.md) in an installed Chrome, Edge, Chromium or Firefox, with pictures and accessibility. [Example](../examples/payments/README.md#browser) |
| Speed under load | [Load steps](load.md) |
| Another language, database, kind of service or device | [A plugin](plugins.md): one small program in any language that answers JSON lines, such as [Perl](../plugins/perl/) |
| Another runner | [Exchange indexed observations](wire.md#external-runners) from it |

The application needs no Proof Harness package. A compatible command or HTTP endpoint works across languages. [Connection options](agent.md#connect-an-application) cover classes, async calls and TypeScript.

For a compiled service, Proof Harness can build a private caller. In the [ASP.NET example](../examples/price/native/Program.cs) the only registration is guarded by `#if PROOF_HARNESS`. A normal build omits the entire block. With the .NET 10 SDK installed, run the same 1,001 cases against that service.

```sh
./ph prove examples/price/price.rf --hook examples/price/native/Shop.csproj:Total
```

## Use real values

Rules cover integers, exact decimals, booleans, text, lists, JSON values and expected errors. The [fee rule](../examples/price/fee.rf) checks 1,506 orders, including the one that must be refused.

```sh
./ph prove examples/price/fee.rf --call examples/price/shop.py:fee
```

A failure names the input and both results, such as `{"tier":"standard","amount":"2.00","gift":false}` with an expected label of `Free` and an actual label of `Paid`.

Rules can also generate [text and lists](format.md#generate-text-and-lists), check [IDs and timestamps nobody can predict](format.md#check-values-nobody-can-predict) and run [every sequence of calls](format.md#run-every-sequence-of-calls) on an object. The [account rule](../examples/account/account.rf) covers 4,665 sequences of deposits, withdrawals and reads.

```sh
./ph prove examples/account/account.rf --call examples/account/account.py:Account
```

## Iterate on a change

```sh
./ph project examples/stock/port.json
```

This [stock example](../examples/stock/README.md) runs one rule against Python and Node 24. Send one JSON line at a time. After changing only the JavaScript implementation, ask for the affected proof.

```jsonl
{"op":"prove","paths":["js/inventory.mjs"],"summary":true}
```

The project reuses verified passes across restarts for flows marked `"checkpoint":true`. Include all dependencies and send every changed path. A scoped reply covers only the selected flows. For a whole-project receipt send `{"op":"prove","summary":true}`. Add `"fresh":true` to force execution. [Read the guarantees](proofs.md).

## Reference

- [Write rules](format.md) · [Scenarios](scenarios.md) · [Browser](browser.md) · [Load](load.md) · [Databases](databases.md) · [Two callers at once](threads.md) · [Plugins](plugins.md) · [Agent requests](agent.md) · [MCP tools](mcp.md)
- [Package a runtime](bundle.md) · [Replay and shrink failures](shrinking.md)
- [Move an existing product to rules](adopt.md) one piece at a time, with any agent
- [Challenge a rule](challenge.md) with small bugs planted in a copy of the application
- [Check a change to Proof Harness itself](../benchmark/README.md) with `./ph gate`
- [Run and audit the benchmark](../benchmark/README.md#release-benchmark) with `./ph bench`. Add `--hooks` for all four compiled callers.

The Rust compiler and verifier live in `engine/`. The launcher, project sessions and built-in callers live in `agent/` and `ph`. Application examples and benchmark code stay outside the release runtime.
