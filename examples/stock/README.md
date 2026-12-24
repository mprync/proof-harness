# STOCK-01 · Reserve, cancel or ship

Each case opens a fresh bin for one product. An order reserves its full quantity
or nothing. Retrying returns the original quantity even if the bin is now empty. The same order for another quantity is refused.
Keep the hold (0), cancel (1) or ship (2). Repeating a cancellation or shipment
moves zero units. The worker reads stock and revision directly from the bin.
Proof Harness checks these observations independently of the command replies.

With Python 3.11+ and Cargo, run this command from the repository root.

```sh
./ph prove examples/stock/proof.json
```

The [manifest](proof.json) creates a new [Inventory](service.py) per input, calls its methods and reads its fields. The [contract](stock.rf) checks 31,209 cases and 374,508 observations. Exit 0 means a final pass, 1 means a mismatch and 2 means incomplete verification.

For a [JavaScript rewrite](js/inventory.mjs) and Python together, use Node 24 and `./ph prove examples/stock/port.json`. Run it a second time to see two reused proofs. Pass `--fresh` to execute both again. Read the [checkpoint guide](../../docs/proofs.md) before enabling reuse elsewhere.

For repeated edits start `./ph project examples/stock/proof.json`. Send one request per line.

```jsonl
{"op":"discover","id":"STOCK-01"}
{"op":"get","id":"STOCK-01","observation":"available"}
{"op":"recheck","paths":["service.py"],"exhaustive":true,"summary":true}
{"op":"prove","summary":true}
```

Use `recheck` for provisional feedback. Only a full, final, exhaustive pass covers this project. End input to close the session.

Use `./ph check examples/stock/proof.json` for a 4,096-row sample. The [benchmark](../../benchmark/README.md) compares exhaustive execution to an independent loop.
