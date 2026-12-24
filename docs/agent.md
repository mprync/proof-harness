# Check the flows affected by an edit

From the repository root, start one local session with Python 3.11+, Node 24 and Cargo.

```sh
./ph project examples/stock/port.json
```

Send one JSON object per line. Read one reply before making the next edit. Paths are relative to the manifest directory. End input to close the session.

```jsonl
{"op":"discover"}
{"op":"discover","path":"service.py"}
{"op":"discover","id":"STOCK-01.py"}
{"op":"get","id":"STOCK-01.py","observation":"after_retry"}
{"op":"recheck","paths":["stock.rf"]}
{"op":"check"}
```

`discover` matches exact files and declared directories. Selecting one ID lists its observation names, domain size (`null` above the row cap) and any declared checkpoint and tree settings. `get` returns the named output, its transitive definitions and relevant inputs in declaration order. For `after_retry` that means `after_reserve`, `reserved`, `opening` and `units`. Neither request runs a worker or returns the expanded pins.

The session indexes paths once at startup. A tree name covers descendants, including new or removed files. After each edit, send **all** changed paths. `recheck` runs the union of matching flows. One unknown or global path selects everything and sets `fallback`. A clean subset returns `partial`, a clean all-flow recheck returns `preview`. Both are provisional. Check `reports` by ID for mismatches, worker identity and the first failing input.

**For a bounded proof use [`prove`](proofs.md).** Add `"paths":["stock.rf"]` to scope it, or `"fresh":true` to bypass prior passes. A final partial receipt applies only to the selected flows. A full receipt requires a top-level `pass`, `full:true`, `final:true`, exhaustive coverage and a `proof_sha256`. For a provisional exhaustive preview add `"exhaustive":true` to `recheck`.

For a **sampled** decision use `check`. Its result says `"coverage":"sampled"`. It closes resident previews, starts fresh workers and requires successful worker shutdown. An observation mismatch returns `fail`. A missing or incorrect boolean `final` value, invalid rule, insufficient count for the pins or worker error returns `error`. Only exhaustive proofs on explicitly checkpointed flows can reuse a verdict. The process exit code describes session shutdown. Always read the JSON replies.

A full check compares file identities and change times before closing previews and after the last worker exits. Keep contracts, source dependencies, global files, the manifest and the engine present and stable throughout. Worker programs, file arguments and watched files must stay stable from the end of their build through verification. Without a build they must already be present. Missing files or a detected edit invalidate verification, even when a later flow changes an earlier flow’s files. Use a stable checkout for release checks. These comparisons cannot make concurrent filesystem edits atomic.

For a short reply, send `{"op":"check","summary":true}` or add `"summary":true` to a recheck. The reply includes the number of selected `flows`, the verified `rows` and `checks`, and only failures and errors under `reports`. Rejected batches contribute no rows or checks. Omit `summary` for all reports.

## Diagnose a failed flow

After `check` or `prove` returns `fail`, use one failing manifest ID in the same session, even if the check used `summary`.

```jsonl
{"op":"replay","id":"STOCK-01.py"}
{"op":"replay","id":"STOCK-01.py","budget":64}
```

Replay repeats that flow’s recorded run and returns the first mismatching field, input, expected values and actual values. If anything was not an integer, `values` shows all three by name. Read those and ignore the internal codes beside them. A decimal is written in quotes, as `"0.99"`, and a text returned in its place as `"0.99 (text, not a number)"`. A budget of 1 to 4,096 candidate inputs asks the engine to replay first, then try smaller inputs that fail on the same field. Compare `initial` with `shrunk`. The engine confirms the result in a fresh worker. It may find no smaller example.

A reproduced failure returns `"status":"fail"` and `"final":false`. Replay never rebuilds or accepts commands or paths. It uses a private temporary copy of the engine record. Changed project files or a failure that no longer reproduces cause an error. Each new proof, check or recheck clears the previous failures. After a repair, verify the affected flows.

## Share a worker only for stateless flows

Add the same optional `"group":"arithmetic"` to each suitable flow in the manifest. Use the same identifier syntax as a flow ID. The worker and build argument arrays, ordered watch list, working directory, trees, protocol and observation plan must match. Only group flows with equal input and output widths and compatible column meanings. Every row must start fresh, including across flow boundaries. Leave stateful workers ungrouped.

When a request selects two or more members, they run in manifest order in one fresh worker for that group. Each member keeps its own contract, count and seed. A single selected member follows the usual resident preview or fresh release path. Other flows never join implicitly. A group request allows up to 4,096 members and 16 MiB of encoded JSON.

The engine must finish the whole batch cleanly. A mismatch retains individual diagnostics. A missing or inconsistent report, insufficient pin coverage or failed shutdown rejects the group. Even after clean shutdown, grouped recheck reports carry `"final":false`. Only a full `check` or `prove` can return `pass` for the project.

## Declare a trusted project

Copy [the example manifest](../examples/stock/port.json). Version 1 requires a `global` path list and a non-empty `flows` array. Give each flow a unique stable `id`, a `contract`, extra `dependencies`, a `watch` list, a `worker` argument array or a [`hook` selector](hooks.md), `count` (1 to 100 million) and an unsigned 64-bit `seed`. Use empty lists where appropriate. Declare each path once per flow. The contract and watched files automatically count as dependencies. The optional worker `cwd` defaults to the manifest directory. Worker arguments are literal and interpreted there.

Only launch manifests and programs you trust. There is no sandbox. The session takes commands exclusively from the startup manifest. Never use evidence as a manifest. Restart after manifest or engine changes. Replacing the manifest with identical bytes also requires a restart. On local POSIX filesystems with stable inode numbers the session checks manifest metadata on each request without rereading the file. Elsewhere it also checks a content digest. The launcher builds the locked release once per invocation. Other commands run directly in the caller’s directory, for example `./ph inspect examples/stock/stock.rf`.

Declare exact files under `dependencies` or recursive directories under `trees`. Directory membership changes also refresh the worker. Keep generated files outside these directories. See [dependency boundaries](proofs.md#enable-reuse-safely). What the application reads is [followed for you](proofs.md#what-the-application-reads). Hooks add [language-specific source checks](hooks.md#checkpoint-boundaries). The manifest has no glob expansion or filesystem monitor. List runtime files under `watch` to refresh a resident worker when they change. Contracts reload independently. For a compiled worker without a `build` or `hook`, rebuild it yourself before requesting verification. The session keeps at most four engine hosts, evicting the least recently used. Keep files stable during each request.

When a directory link precedes `..`, Proof Harness follows the link before going up a directory. If `alias` points to `real/inner`, both `alias/../fee.rs` and `real/fee.rs` select the same source. Restart the session if the link changes which parent it reaches. A missing directory, broken link or loop blocks proofs that need that input.

For Python workers, include every imported project module in a watch list or source tree.
The engine bypasses stale bytecode for watched Python sources, including equal-size
edits that preserve timestamps. Use a direct CPython program where possible.

## Connect an application

Start from the interface the application already exposes. Use trusted code and keep expected values in the rule. For a single rule the launcher resolves paths from the caller's directory. It does not create a manifest or checkpoint.

```sh
./ph prove examples/price/price.rf --call examples/price/shop.py:total
./ph prove examples/commands/pair.rf --json-batch jq --unbuffered -c 'map([min,max,add])'
./ph prove examples/payments/edit.rf --http examples/payments/edit.json node examples/payments/server.mjs '{db}'
```

- **Function.** Use `--call MODULE:EXPORT`. The equivalent flow fields are `"worker":["python3","shop.py"],"call":{"name":"total"}`. Python, Node, Ruby and PHP source files work the same way. Inputs are positional. Use `"input":"row"` inside `call` for one list or array. Return one integer or a list, tuple or array in output order. Direct functions and registered service methods may be async.
- **Method.** Use `--call shop.php:Shop:total` in Ruby or PHP. A static or class method is called directly. An instance method gets a new object for each input, so the class must need no constructor arguments.
- **Class.** Use a [construction and observation plan](../examples/stock/port.json). Each input creates a fresh instance. `new` lists constructor arguments. `take` reads fields by name, calls methods such as `["reserve","A","$1"]` and sums collections with `{"sum":"holds"}`. Inputs start at `"$0"`. A selector such as `{"by":"$2","methods":[null,"cancel","ship"]}` chooses by zero-based input value. A null choice skips the action and returns zero. Class plans require synchronous methods.
- **Every sequence of calls.** Use `--call account.py:Account` with a [sequence rule](format.md#run-every-sequence-of-calls). Each row creates one object from the `in` values and calls the method named by each action. With `threads`, `--own NAME` explores an [installed package](threads.md#installed-packages-and-compiled-modules) too.
- **Command.** Use `--jsonl` or `--json-batch` with an existing [positional JSON command](wire.md#positional-json-commands). In a manifest set `protocol` to `jsonl` or `json-batch`. The default is binary.
- **HTTP.** Give the server command and a manifest-relative `scenario`. The [payment example](../examples/payments/README.md) observes both responses and committed rows. A scenario can also use a [private PostgreSQL, MySQL, SQL Server or Oracle database](databases.md) and send requests together. The [scenario guide](scenarios.md) covers other services, command-line programs, files, the clock and sequences of calls.
- **Development hook.** Use [`--hook`](hooks.md) to call a .NET service or library, Go package, Java or Kotlin class, or a Rust, C, C++ or Swift function. A manifest `hook` supplies its own build, worker and binary protocol. Omit `build`, `worker`, `call`, `protocol` and `scenario`.
- **External runner.** Have a driver run [`exchange`](wire.md#external-runners) and return indexed observations. The driver owns the application lifecycle.

Use at most one of `call`, `protocol` and `scenario` per flow. The launcher watches the module or scenario automatically. It also checks executables and existing file arguments. Declare imported modules, settings and helper files for selection and reload. Set common fields once under `shared`. A flow cannot override a shared field.

Direct calls support Python source files, modules Node can load with `require()`, Ruby 3.2 or later and PHP 8. Use Node 24 for the examples, including TypeScript with erasable types. PHP needs a POSIX system and no optional extension. Compile files that need a build first. Keep JavaScript numbers within the safe integer range. Under an integer rule Python observations must be signed 64-bit integers.

[Typed rules](format.md#use-text-decimals-booleans-and-errors) pass decimals to Python as `Decimal`, or as `float` or an `Enum` where the parameter is annotated so. JavaScript receives numbers, Ruby `BigDecimal` and PHP a numeric string, which PHP converts for a `float` parameter. PHP parameters typed as a backed enum or `BcMath\Number` receive one. Lists and records arrive as the language's own lists and dictionaries, with symbol keys in Ruby. Return a dictionary, object, dataclass or list for several observations. If a direct call or hook raises under an integer rule, Proof Harness runs the proof again with JSON to name the failing input. That second run can only report a failure, never a pass.

A slow exhaustive proof of a plain exported function, static .NET method or function in another compiled language can run in [several processes](wire.md#several-workers-for-one-proof). A project also runs up to eight such flows at the same time when each has at most 20,000 rows. Set `"jobs":1` on a flow if copies of it, or other flows, would share a file, port or database with it. Those flows run one after another. A rule with `steps` and an object with `new` use one worker, because their calls may change something that two copies would share. Other flows use one worker too, unless you set `jobs` from 2 to 128, or 0 to choose from the processor cores.

The caller checks the number of inputs against the function's signature once and stops if they differ. Give an optional TypeScript parameter a default value, because `name?: string` still counts as required. An input that the caller cannot convert also stops it. Neither is reported as the application's error. A returned value with no exact JSON form, such as `NaN` or a circular list, is a mismatch.

Standard output belongs to the protocol. The built-in callers send everything the application prints to standard error and give it empty standard input.

Use [`ph challenge`](challenge.md) to see whether the rules would notice a bug in the application.

### Call a configured service

If the application constructs a service at startup, let its factory accept an optional callback. Proof Harness imports the module in a child process and supplies the callback. A normal call to `createApp()` has no callback and runs without Proof Harness. Keep the listener in the normal entry point so importing the factory never starts a public server.

For example, Fastify can supply the decorated application to a plugin.

```js
import Fastify from "fastify"

export function createApp(harness) {
  const app = Fastify()
  app.decorate("fee", 7)
  app.decorate("total", function (subtotal) { return subtotal + this.fee })
  if (harness) app.register(harness)
  return app
}
```

Run `./ph prove examples/price/price.rf --call app.mjs:createApp:total` or use `"worker":["node","app.mjs"],"call":{"init":"createApp","name":"total"}`. Fastify invokes the plugin as the app becomes ready. Proof Harness calls the named method with the registered service as its receiver. No package, environment flag or test route is required in the application.

A Python factory can pass the configured service directly. Here `pricing` is the application's existing object with a `total` method.

```python
def create_app(harness=None):
    app = FastAPI()
    app.state.pricing = pricing
    if harness:
        harness(app.state.pricing)
    return app
```

Use `--call app.py:create_app:total`. Register exactly one object before the factory finishes. If the returned owner has a `close()` method, the caller waits for it before reporting a final pass. A registered service is reused across inputs in its process. Use a fresh class instance per row when state would otherwise leak.

For compiled services choose a [development hook](hooks.md) for a direct call or the normal API to cover the HTTP boundary. For an ASP.NET Core service that accepts `POST /price` and returns `{"total":7}` for a subtotal of zero, save this as `quote.json`.

```json
{
  "listen": "Now listening on:",
  "reuse": true,
  "steps": [{"http":"POST /price","json":{"subtotal":"$0"},"take":["/total"]}]
}
```

```sh
./ph prove examples/price/price.rf --http quote.json dotnet Shop.dll --urls http://127.0.0.1:0
```

The server must report its loopback URL on stdout, such as `http://127.0.0.1:8080`. An application that speaks something else names that, as in `smtp://127.0.0.1:2525`. `https` is refused. By default this is the first line. With `listen` the runner reads up to 64 bounded lines to match the prefix. Enable `reuse` only when each input starts from a known state. A proof [sends some inputs again](proofs.md#catch-answers-that-depend-on-earlier-calls) to notice when it does not. Proof Harness stops the server with SIGTERM. It can handle the signal and exit with 0 or simply end by it. Any other exit code, or stopping earlier, prevents a pass.

A path segment or query value such as `$0` in `GET /price/$0?day=$1` takes the corresponding integer, decimal or text input, encoded for the URL. Part of a segment or value remains literal. Use `"take":[""]` for a value at the JSON root or `"take":["/total"]` for a field. See the [published ASP.NET example](hooks.md#verify-the-published-application).

## Temporary folders

Each run keeps its databases, browser profiles and other files in one private folder, `rf-USER` in the temporary folder, and removes it when it ends, fails or is interrupted. If the launcher itself is killed, the next run removes the folder. It does so only once no process of the killed run is left, which a held file lock shows. A copy of the engine is kept in the same way in `.rf` beside the engine.

## Build a compiled worker

```sh
./ph prove examples/price/proof.json
```

The [price manifest](../examples/price/proof.json) runs a [locked Cargo build](../examples/price/build.py) and then drives a [plain JSON command](../examples/price/main.rs). The example keeps a private target, checks its inputs and products and publishes only a successful build. Changes to a source file with a restored modification time still invalidate reuse.

Two launchers can run this example against the same stable sources. The builder serialises access to one private Cargo directory per worker. It keeps an identical executable in place so another session can still replay a failure. With `--fresh`, the proof runs again and Cargo may reuse validated build products. Use separate checkouts for parallel edits.

On POSIX, sending `SIGINT` or `SIGTERM` to the launcher stops its build group and removes temporary input lists. If compilation stops before publication, the previous worker stays in place. The next build discards incomplete output. A forced process kill can leave files of the build behind. Custom build commands must manage their own locking and publication.

Set a flow’s optional `build` to a non-empty array of literal arguments in the trusted startup manifest. The project runs it in the flow’s `cwd` without a shell, with closed input and diagnostics on stderr. Discovery and inspection never build. A launch failure, non-zero exit or 120-second timeout stops verification. The next request retries the build.

List source files, build scripts and compiler settings in `dependencies`. Shared inputs such as lockfiles can go in `global`. Contracts and watches are automatic selection paths. Put generated runtime files such as a DLL in `watch`. The worker executable is tracked automatically. These outputs may be absent before the first build.

Every `check` and forced proof runs the build. A checkpointed `prove` can skip a build after verifying all selected passes and products for that task. For [compiled hooks](hooks.md#checkpoint-boundaries), a live session can also reuse a verified build while executing a changed or previously failing rule. A `recheck` builds on first use, after a source edit, for global or unknown changes, or when a tracked product changes or disappears. A warm rule-only edit can reuse the executable if the caller still accepts the same arguments.

Flows with identical build arguments and working directory share one build per request and the union of their source dependencies. Only selected flows run. The build tool is responsible for producing current outputs on success.

Build commands can read `PROOF_HARNESS_BUILD_INPUTS`. It names a temporary UTF-8 JSON file containing a sorted array of absolute paths. The project supplies the same normalised paths it checks before and after this build, including the manifest, global files and declared sources of every flow sharing the build. It excludes unrelated flows, generated products and rule files unless you explicitly declare them as inputs. Read the file during the command. Its location changes and it expires when the command finishes.

Run the synthetic acceptance checks with `python3 -m unittest agent.test_project agent.test_build agent.test_replay agent.test_shared`.

With the release engine already built, run `python3 -B -m unittest agent.test_cargo` to exercise real Cargo builds on temporary copies. The tests include a compiler error and an inconsistent lockfile.
