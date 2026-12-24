# Any other database

The [database guide](databases.md) and the page on [document, key and column databases](stores.md) list the databases that Proof Harness speaks to itself. Every other one works through its own client program: DuckDB, Firebird, SurrealDB, Db2, Snowflake or one that does not exist yet. A database that speaks HTTP can get [a description](stores.md#add-a-product) instead, which also allows `together`.

```json
{
  "database": {
    "engine": "command",
    "create": ["sh", "-c", "echo \"CREATE DATABASE '/data/{name}.fdb';\" | isql -quiet -bail"],
    "run": ["isql", "-quiet", "-bail", "/data/{name}.fdb"],
    "read": ["isql", "-quiet", "-bail", "/data/{name}.fdb"],
    "drop": ["sh", "-c", "echo 'DROP DATABASE;' | isql -quiet -bail /data/{name}.fdb"],
    "schema": ["schema.sql"],
    "env": {"BANK": "/data/{name}.fdb"}
  },
  "reset": [["INSERT INTO account VALUES (1, ?)", "$0"]],
  "steps": [
    {"http": "POST /pay", "json": {"amount": "$1"}, "take": ["status"]},
    {"read": "SET HEADING OFF; SELECT '{\"balance\":' || balance || '}' FROM account", "take": ["/balance"]}
  ]
}
```

| Command | What it does |
| --- | --- |
| `create`, `drop` | Make and remove the private database `{name}`. Use both or neither |
| `run` | Executes `schema` and `reset` |
| `read` | Answers one query on standard output |

- Each command is a list of arguments, without a shell. It starts in the folder in which your application's command starts.
- **`{name}`** is a new name for every run and **`{dir}`** a new private folder on this machine. Every command must use one of them, so that it cannot reach a database that existed before. A database that is a file needs no `create` and `drop`: put it in `{dir}`, as `["duckdb", "-json", "{dir}/shop.db"]` does.
- A statement arrives on standard input, or in place of `{sql}` in an argument. All statements of a `reset` go to one client, in order. They are one transaction only if you write `BEGIN` and `COMMIT`.
- Each `?` takes a value, written as standard SQL writes it. A text value with a backslash is refused, because databases disagree about it.
- **Passwords:** a client reads its password from its environment. Never write one into a command.

## What a read prints

JSON is the default: one value, or one on every line, which makes a list. `"output": "csv"` reads a heading line and rows. `take` names the parts, as `"/0/balance"` and `"count"` do for [other reads](stores.md#commands). A list with several entries needs `"count"` or `""`, so none goes unseen.

Numbers are exact as far as the client prints them so. In CSV, a field without quotes that is written like a number is a number, an empty one is null, and anything in quotes is text. Prefer JSON when the client offers it: several clients print null as a word or text without quotes in CSV.

## What is checked, and what is not

A keeper process runs `drop` and removes `{dir}` when the run ends, fails or is killed, as it does for [every database](databases.md#what-happens-to-the-database). These are errors, not answers:

- a client that ends with a failure, writes anything to standard error, prints nothing for a `read` or takes longer than 20 seconds;
- a client that reports success for a wrong statement. Proof Harness tries one on `run` and `read` before the first case. Use the option that stops at an error, such as `-bail` or `ON_ERROR_STOP`.

Proof Harness cannot see three things here, so they are yours to check:

- some clients notice a statement that cannot be read, but hide one that fails while it runs. `surreal sql` does, so its [case](../benchmark/cases/surrealdb/) uses `surreal import`;
- a `read` could change data. Use the client's read-only option if it has one;
- the commands decide which server they reach. Nothing refuses one on another machine.

`together` is refused, because a client program shows no round trips.

The gate cases [duckdb](../benchmark/cases/duckdb/), [firebird](../benchmark/cases/firebird/) and [surrealdb](../benchmark/cases/surrealdb/) are complete examples. The last two run the client inside the server's container.
