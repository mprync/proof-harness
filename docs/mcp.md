# Proof Harness over MCP

Configure the agent's MCP client to launch this command from the repository root with uv, Python 3.11+ and Cargo available.

```sh
uv run --no-project --with mcp==2.4.0 python -B -m agent.mcp_server examples/stock/port.json
```

The client owns stdin and stdout for the session. The server opens no network listener. The [official Python MCP SDK 2.4.0](https://pypi.org/project/mcp/2.4.0/) is optional. The [project CLI](agent.md) works without it.

Choose a **trusted manifest** at startup. The launcher builds the locked engine once. The manifest controls which files and worker commands the project uses. Workers run with local permissions and can have side effects. The stock example uses Python and Node 24 to run one rule against two independent implementations. Restart after changing the manifest or engine.

## Agent workflow

The agent can discover, inspect, verify and diagnose rules through seven tools. It needs no separate shell commands to request checks. Use paths relative to the manifest directory. Requests run serially. Keep files stable until each reply arrives.

For [compiled services](hooks.md), start the server with `examples/price/hooks.json`. Call `discover_rules` with `{"id":"price.net"}` to see the configured hook without building the app. The manifest selects the callable at startup. A client cannot supply a new target to `prove`.

| Tool | Example arguments | Result |
| --- | --- | --- |
| `discover_rules` | `{}`, `{"path":"service.py"}` or `{"id":"STOCK-01.py"}` | List flows, match a dependency or list one flow's observations. |
| `get_observation` | `{"id":"STOCK-01.py","observation":"after_retry"}` | Read the output expression, inputs and definitions. |
| `recheck` | `{"paths":["service.py","stock.rf"]}` | Send every changed path. Unknown or shared paths select all flows and set `fallback`. |
| `prove` | `{"paths":["stock.rf"],"summary":true}` or `{"fresh":true}` | Verify every declared input for selected flows. Omit paths for a whole project. Force live execution with `fresh`. |
| `check_all` | `{}` | Sample every flow at its configured count and verify shutdown. The result says `coverage:"sampled"` and is never a proof. |
| `replay_failure` | `{"id":"STOCK-01.py"}` or `{"id":"STOCK-01.py","budget":64}` | Reproduce one failed flow from the last completed proof or full check. A budget requests a smaller example. |
| `challenge` | `{}` or `{"limit":50,"jobs":2}` | [Plant small bugs](challenge.md) in private copies of the declared source and list those no rule noticed. The default limit is 200. |

For large suites, pass `{"summary":true}` to `prove` or `check_all`, or `{"paths":["service.py"],"summary":true}` to `recheck`. This omits successful reports while keeping failures and errors. The same flows run. Omit `summary` or set it to `false` for full reports.

For [bounded proofs](proofs.md) accept a whole project only when `prove` returns `pass`, `full:true`, `final:true`, exhaustive coverage and a receipt. A final `partial` proves only selected flows. Checkpoint counters separate reused and executed proofs. A `check_all` pass covers the configured sample budget only. A rule with an [`any`](format.md#sample-inputs-that-cannot-be-listed) input can only be sampled, and `prove` names that input. Add `"exhaustive":true` to `recheck` to preview the full domain. A clean recheck returns `partial` for a subset or `preview` for every flow. Both are provisional. Inspect `reports` for failures and errors. Invalid selectors return MCP tool errors. Close the client session to release resident workers.

Call `replay_failure` in the same session before editing files or requesting another check or recheck. Only IDs that failed a completed `check_all` or `prove` with status `fail` qualify. Supply an integer budget of 1 to 4,096 to minimise the input after exact replay. A reproduced failure returns `fail` with `final` set to false. The tool never runs a build. Stale evidence and changed observations produce tool errors. See [diagnosis details](agent.md#diagnose-a-failed-flow).

## Move a product to rules

```sh
python -B -m agent.mcp_server /path/to/product --adopt --tests python -m pytest -q
```

This server offers the steps of [`ph adopt`](adopt.md) for one product. `--tests` is only needed if Proof Harness cannot find the command, and only the person who starts the server can set it.

| Tool | Arguments | Purpose |
| --- | --- | --- |
| `adopt_plan` | `{}` | Survey the product, run its tests and make the pieces |
| `adopt_next` | `{"agent":"a1"}` | Claim a piece and get all that it needs |
| `adopt_check` | `{"piece":"shop.py:tax","agent":"a1","rule":"proofs/tax.rf","call":"shop.py:tax"}` | Judge the rule. `hook` takes the place of `call` for a compiled language. A manifest needs neither. |
| `adopt_question`, `adopt_leave` | `{"piece":"shop.py:tax","agent":"a1","text":"…"}`, or `reason` | Wait for a person, or give the piece up |
| `adopt_recheck`, `adopt_tests`, `adopt_status` | `{}` | Judge outdated rules again, list the tests that can go, show the state |

`adopt_plan`, `adopt_check`, `adopt_recheck` and `adopt_tests` also take `jobs`. There is no tool to answer a question: a person does that with `ph adopt answer`. Tests, rules and adapters run with the permissions of the server.

## Check the integration

Run the SDK client against two temporary arithmetic flows. It checks invalid requests, a missing dependency and recovery, full and summary replies, failure replay and minimisation, worker exit when the client disconnects, a challenge that leaves the project unchanged, and a client that cancels a proof and leaves no database of it behind.

```sh
uv run --no-project --with mcp==2.4.0 python -B -m agent.check_mcp
```

Add `--hooks` to exercise the four compiled implementations, a same-timestamp C# edit, replay and recovery. Set `PROOF_HARNESS_CLI` to the path of a packaged launcher to run the checks against that release.
