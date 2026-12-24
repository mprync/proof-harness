# Two editors and a committed payment

From the repository root with Python 3.11+, Cargo and Node 24, run the existing HTTP application.

```sh
./ph prove examples/payments/proof.json
```

The [rule](edit.rf) covers 27 combinations of initial amount, first replacement and late replacement. Each row has 13 observations. Two reads capture separate ETags. The first conditional write must succeed. The second must return 412. A separate SQLite connection checks both committed versions, an untouched payment and the total row count. A correct HTTP status cannot conceal a stray write.

The [manifest](proof.json) supplies the server command and the [scenario](edit.json) supplies the transport steps. The [server](server.mjs) accepts a database filename in place of `{db}`, reports its loopback URL on stdout and exits cleanly on SIGTERM. It has no Proof Harness code.

- `schema` initialises a temporary SQLite file. `reset` binds row values such as `"$0"` before each case.
- `http` takes a method and a local path. `id` names a response so another request can use a header such as `"@a.ETag"`. `take` collects integer values from JSON pointers, integer headers or the response status.
- `read` runs an independent SELECT after a request. Each query must return exactly one row. The harness rechecks the final reads across shutdown.

The default starts an application per case. This example explicitly sets `"reuse":true` in the scenario because the server keeps all mutable payment state in SQLite and the reset recreates it. This is process reuse within one execution. Proof checkpointing is off here.

This verifies one serial order of operations with isolated SQLite state. Use a [real database server and simultaneous requests](../../docs/databases.md) for production database behaviour and races.

## Browser

The server also serves [a page](form.html) that edits a payment. This run opens it twice in the installed Chrome and Firefox, without a window.

```sh
./ph prove examples/payments/form.rf --http examples/payments/form.json node examples/payments/server.mjs '{db}'
```

The [form rule](form.rf) and its [steps](form.json) follow two people. Both see the first amount. One saves. The late one is told **Conflict**, sees the saved amount and has overwritten nothing. A person's clicks and keys do all of this, and a read of the database checks every committed row. The rule above already covers all combinations of amounts, so this one needs few. See the [browser guide](../../docs/browser.md).
