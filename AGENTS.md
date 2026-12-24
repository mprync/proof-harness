# Working on Proof Harness with a coding agent

Read [CONTRIBUTING.md](CONTRIBUTING.md) first. It says where things are and what a change has to keep true. These notes add what an agent needs.

- **Reach before you build.** Use an existing export, JSON command or HTTP service before adding a hook. Keep application code in `examples/` and measurements in `benchmark/`.
- **Plug in, do not special-case.** Reach a new database, kind of service, step or language with a [plugin](docs/plugins.md), not with a condition in `agent/`. `./ph plugin new NAME PART` writes one that works. Change `check.json` and the case to your system, see `./ph plugin check NAME` fail, then change the program until it passes. After any change in `plugins/`, run that check again and commit `proof.lock` with it.
- **Expected values never come from the source.** To move a product's tests to rules, run `ph adopt` in its folder and follow the [guide](docs/adopt.md). Take expected values from its tests, documents or people. Never change the product and never delete a test.
- **Run the gate** with `./ph gate` after every change and before a merge. Use `--only NAME` while working on one part. A new capability needs a [case](benchmark/README.md#add-a-case) with planted faults, linked from its row in [coverage](docs/coverage.md).
- **Say what ran.** In one project session, send all changed paths to `prove`. Reuse passes only for deterministic flows with complete declared inputs. Report the scope, the executed counts and the reuse. A project-wide claim needs a full, final, exhaustive pass. Use `fresh` when live execution is required.
- **Measure, then write.** Keep benchmarks reproducible and keep planted faults, measured results and proposals apart.
- **Work in parallel in separate checkouts.** Two agents that edit one checkout make each other's gate stale.
- **Plain British English** in docs, messages and commits: short sentences, common words, no filler.
