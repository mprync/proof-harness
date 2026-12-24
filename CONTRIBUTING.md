# Contributing

Thank you for helping. A fix, a plugin for your database, a clearer sentence in the docs and a report of a missed fault are all welcome.

## Set up

You need Python 3.11 or newer and stable Rust. Nothing else is installed: the launcher uses Python's standard library only.

```sh
git clone https://github.com/mprync/proof-harness
cd proof-harness
./ph prove examples/price/price.rf --call examples/price/shop.py:total
```

## Where things are

| Folder | What it holds |
| --- | --- |
| [`engine/`](engine/) | The Rust engine: reads rules, works out every expected value, compares and reports |
| [`agent/`](agent/) | The launcher's parts: callers for each language, scenarios, databases, browsers, `adopt`, `challenge` and the MCP server |
| [`plugins/`](plugins/) | Databases, services, steps and languages that plug in |
| [`examples/`](examples/) | Small applications with their rules |
| [`benchmark/`](benchmark/) | The gate, its cases and the speed measurements |
| [`docs/`](docs/) | The guides |

## Make a change

1. **Open an issue first** for a new capability or a change to the rule language. A bug fix can go straight to a pull request.
2. **Start with a failing check.** A bug gets a test or a case that fails before the fix.
3. **Run the gate.**

   ```sh
   ./ph gate                   # everything that your change can affect
   ./ph gate --only account    # one part, while you work on it
   ./ph gate --allow-missing   # without Docker, browsers or some of the languages
   ```

   It remembers what passed and runs only what a change can affect. An unchanged checkout takes a few seconds. A change to the engine runs nearly everything, which takes half an hour or more. Say in the pull request which tools were missing.
4. **Keep commits small**, one idea each, with a [Conventional Commits](https://www.conventionalcommits.org) title such as `fix(databases): close a cursor after a refused statement`.
5. **Add a line to [CHANGELOG.md](CHANGELOG.md)** under `Unreleased` if someone who uses Proof Harness can notice the change.

## What a change has to keep true

- **Never claim more than was run.** A sampled, skipped or unobservable check is never reported as a proof.
- **A new capability comes with a [case](benchmark/README.md#add-a-case)** that passes on a correct application and fails on planted faults, linked from its row in [coverage](docs/coverage.md).
- **No package in the application, no dependency in Proof Harness.** Database clients speak the server's own protocol.
- **Speed is a feature.** The gate compares work and time with [stored limits](benchmark/README.md#speed-limits). Explain in the commit why a limit has to grow.
- **Only measured numbers.** Name the command, the machine and the date with every figure.

## Write a plugin

A plugin is one small program in any language that answers JSON lines. `ph plugin new NAME PART` writes one that works, and `ph plugin check` holds it to the same checks as the plugins here. Read the [plugin guide](docs/plugins.md). A plugin can live in its own repository.

## Draw the pictures again

The README's pictures are drawn from [`docs/assets/draw.py`](docs/assets/draw.py), and the charts read the measured numbers from [`benchmark/compare/results.json`](benchmark/compare/results.json).

```sh
python3 -m benchmark.compare --out benchmark/compare/results.json
python3 docs/assets/draw.py
```

## Reports and licence

A useful bug report holds the rule, the smallest application that shows the problem, the reply of `ph` and your operating system. Remove private data first. Report a security problem [privately](SECURITY.md).

Everyone here follows the [code of conduct](CODE_OF_CONDUCT.md). Contributions use the [MIT licence](LICENSE).
