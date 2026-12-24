# Changelog

Changes that someone who uses Proof Harness can notice. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org).

## [Unreleased]

The first public version.

### Added

- `ph prove` runs a rule against every declared input of a function, class, command, HTTP service or web page, and gives a bounded proof or the first failing input.
- `ph project` keeps a session open for an agent and runs only what a change can affect.
- `ph adopt` moves an existing product's tests to rules, one piece at a time.
- `ph challenge` plants small bugs in a copy of the source and lists those that no rule notices.
- Direct calls for Python, Node, Ruby and PHP. Private callers for .NET, Go, Rust, Java, Kotlin, C, C++ and Swift.
- Scenarios with HTTP, databases, other services, files, clocks, browsers, load and simultaneous requests.
- Plugins for databases, services, steps and languages, with `ph plugin new`, `check`, `add` and `list`.
- An MCP server for agents.
