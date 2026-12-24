# Run Proof Harness without rebuilding the engine

From a trusted source checkout, use Python 3.11+ and Cargo to create a **new** directory. The parent directory must exist.

```sh
python3 -B -m agent.bundle ../proof-harness-local
```

This invokes the source launcher’s locked release build once. The bundle includes the launcher, native engine, optional MCP server, checkpoint support, scenarios with their database clients, scripted services, the preload library that sets the clock and follows a direct call's files, Python, Node, Ruby and PHP call drivers, [`challenge`](challenge.md), [`adopt`](adopt.md) and [development hook templates](hooks.md). It also holds the bytecode of its own Python modules for the Python version that built it, so they are not compiled on every start. Another Python version still works and compiles them in memory. The launcher checks every file, bytecode included, before it runs anything else. It leaves projects, application workers and their dependencies in their own checkouts. A hook requires the toolchain for the selected language on `PATH`.

## Use the bundle

Move the whole directory together, preserving executable permissions. Use a compatible operating system, CPU and system libraries. The CLI needs `python3` (3.11+) on `PATH`. It needs no Cargo installation or third-party Python packages. A project’s own worker or declared build can still require additional tools.

From a project checkout, set `ph` to the absolute path of the packaged launcher. These examples use the stock project in this repository.

```sh
ph=/absolute/path/to/proof-harness-local/ph
"$ph" inspect examples/stock/stock.rf
"$ph" prove examples/stock/proof.json
"$ph" project examples/stock/proof.json
```

The launcher preserves the caller’s working directory. Use the [project protocol](agent.md) for the last command. For [optional MCP access](mcp.md), run the documented SDK command from the bundle directory with `python -B -m agent.mcp_server` and an absolute manifest path. Keep `-B` to avoid writing bytecode into the bundle.

## Keep the directory immutable

Several checkouts can share the same read-only bundle. Keep [checkpoints](proofs.md) local to each project. Each launcher invocation checks its inventory and SHA-256 hashes once at startup. The `files` object in `bundle.json` covers every other file by relative path. A missing, extra, linked or modified file invalidates the package. Keep logs, caches and projects outside it. Start a fresh session when switching versions.

The hashes detect accidental changes. They provide no signature or proof of origin. Trust the package supplier, the manifest and its commands. The bundle captures one build and cannot detect newer source commits. Create a new directory to upgrade. The launcher in a source checkout always uses the locked build.
