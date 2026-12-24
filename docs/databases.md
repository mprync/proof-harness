# Databases and simultaneous requests

An [HTTP scenario](../examples/payments/README.md) can run the application against a real database server and observe the rows it committed. The application needs no Proof Harness package. Proof Harness needs no database driver. [Document, key and column databases](stores.md) such as MongoDB, Redis, Elasticsearch and DynamoDB work the same way, and [any other database](any-database.md) works through its own client program.

## Give each run its own database

```json
{
  "reuse": true,
  "database": {
    "engine": "postgres",
    "server": "$ENV:PROOF_HARNESS_PG",
    "schema": ["schema.sql", "CREATE INDEX by_owner ON account (owner)"],
    "env": "DATABASE_URL"
  },
  "reset": [["DELETE FROM account"], ["INSERT INTO account VALUES (1, ?)", "$0"]],
  "steps": [
    {"http": "POST /withdraw", "json": {"amount": "$1"}, "take": ["status"]},
    {"read": "SELECT balance FROM account WHERE id = 1"}
  ]
}
```

- **`server`** is an address such as `postgres://USER:PASSWORD@HOST:PORT`. Percent-encode special characters. Name a variable with `$ENV:` so the password stays out of the scenario. A server on another machine is refused unless the scenario adds `"remote":true`. The user must be allowed to create and drop databases.
- **`engine`** is optional. Proof Harness asks the server what it is, so a scenario that says `mysql` is refused by a MariaDB server. `"engine":"sqlite"` needs no `server`.
- **`schema`** entries that end in `.sql` are files beside the scenario. Other entries are statements. `GO` works for SQL Server, `DELIMITER` for MySQL, and a line with only `/` ends an Oracle block of PL/SQL.
- **`env`** names the variable that carries the address as a URL. Use an object of templates for any other form.

| Application | `env` |
| --- | --- |
| Node, Python, Go, Ruby | `"DATABASE_URL"` |
| .NET with Npgsql | `{"ConnectionStrings__Bank": "Host={host};Port={port};Database={name};Username={user};Password={password}"}` |
| .NET with SqlClient | `{"ConnectionStrings__Bank": "Server={host},{port};Database={name};User ID={user};Password={password};TrustServerCertificate=true"}` |
| .NET with Oracle | `{"ConnectionStrings__Bank": "Data Source={host}:{port}/{name};User Id={user};Password={password}"}` |
| Java | `{"SPRING_DATASOURCE_URL": "jdbc:postgresql://{host}:{port}/{name}", "SPRING_DATASOURCE_USERNAME": "{user}", "SPRING_DATASOURCE_PASSWORD": "{password}"}` |

Proof Harness knows these servers by name. Private databases, exact values, `together` and clean-up after a killed run are tested on each one, at the version shown.

| `engine` | Address | Tested on |
| --- | --- | --- |
| `postgres` | `postgres://` | 17, 18 |
| `timescaledb` | `postgres://` | latest on PostgreSQL 18 |
| `cockroachdb` | `postgres://` | 25.4 |
| `yugabytedb` | `postgres://` | 2025.2 |
| `mysql` | `mysql://` | 8.4, 9 |
| `mariadb` | `mariadb://` | 10.11, 11.8 |
| `tidb` | `mysql://` | 8.5 |
| `sqlserver` | `sqlserver://` | 2022 |
| `oracle` | `oracle://USER:PASSWORD@HOST:PORT/SERVICE` | 23ai Free, at 23.26 |

A [plugin](plugins.md#database) adds an engine that is not listed here or among the [other stores](stores.md).

`"engine":"postgres"` also accepts a server that has TimescaleDB. It refuses CockroachDB and YugabyteDB, because they answer differently when requests meet.

Templates know `{url}`, `{host}`, `{port}`, `{name}`, `{user}` and `{password}`, with `{user_url}` and `{password_url}` for use inside a URL. SQLite has `{path}` and `{url}`. The application does not inherit the variable that names the server.

With `"reuse":true` one application and one database serve every case, and `reset` prepares the rows. Without it each case gets a new application and a new database. Each `?` in `reset` takes one value. Its statements run in one transaction. A `read` must be a `SELECT` that returns one row. It runs on its own connection, so it sees committed rows only.

Whole numbers and decimals are exact. `NaN` and infinity are no numbers a rule can name: such an observation never matches, and the failure shows `$unsupported` with the value. Read it as text if the application may store it. Dates, times and UUIDs are text, in UTC where the type has a time zone. PostgreSQL and MySQL `json` columns are JSON values. An Oracle `DATE` has a time, and Oracle's empty text is `null`. Cast a MySQL `FLOAT`, or a type Proof Harness names in an error, to an exact type.

### What happens to the database

A separate keeper process creates each `proof_harness_*` database and drops it when the run ends, fails, times out or is killed. A run whose database cannot be dropped is an error. Only losing the machine, the server or the keeper itself can leave one behind. Proof Harness signs in to the server's `postgres` or `master` database, or the one named in the address, to create and drop databases. It changes nothing there and never touches a database it did not create.

In Oracle a schema is a user, so each run gets a user of its own in the service that the address names. The administrator, such as `SYSTEM`, needs the DBA role. The user of the run may create tables, views, sequences, triggers and stored code, and has no right to see other users' data.

Addresses and passwords never appear in receipts, errors or command lines. The application receives the password in its environment, so its own logs are its responsibility.

A connection uses TLS when the server offers it. Add `?sslmode=disable`, `require`, `verify-ca` or `verify-full` to choose, and `sslrootcert=FILE` to name a certificate authority. On this machine the certificate is only checked with a `verify` mode. A remote server needs `verify-full` unless the address says otherwise. SQL Server connections are always encrypted. PostgreSQL sign-in supports SCRAM-SHA-256, MD5 and trust. MySQL sign-in supports `caching_sha2_password` and `mysql_native_password`. Oracle sign-in needs a 12c password verifier and a database in AL32UTF8. Versions 12.2 to 21c speak the same protocol but are not tested, and neither is Oracle over TLS: `sslmode=require` asks for it, and without it the connection is not encrypted.

### What no step reads

A rule says nothing about a table that no `read` names. Proof Harness compares every table before and after some of the cases, and `notes` names those that changed without being read: `the application changed what no step reads: charges, log`. This is no error, because most applications keep a log. Add a `read` if the table matters. A table counts as read if a query takes rows from it, not if the query only has a column of that name. `notes` also says when a case ended with a transaction still open that had changed rows: whatever it wrote is lost when the application stops.

This works on PostgreSQL, TimescaleDB, MySQL, MariaDB, SQL Server, SQLite, MongoDB, Redis and Valkey, where it names keys instead. On any other database `notes` says that Proof Harness did not look. The open transaction is named on PostgreSQL, MySQL and MariaDB. What it does not find:

- other rows of a table that a step reads. `SELECT balance FROM account WHERE id = 1` does not show that account 2 was deleted. Add a `read` such as `SELECT count(*), sum(balance) FROM account`;
- a change in a case that it did not look at. It looks at the 1st, 2nd, 3rd, 5th, 8th, 12th and so on, 16 of the first 1,000;
- changes in a table with more than 1,000 rows, or in Redis if the run has more than 1,000 keys. `notes` names these;
- a change to another database on the same server, or to users, sequences and settings.

### Reuse a pass that used a server

With [`"checkpoint": true`](proofs.md#enable-reuse-safely) a pass is stored if every connection the application opened, and every program it started, led to the server of the scenario or a service that it declares. Before it is used again, Proof Harness asks the server what it is, in a new and empty private database. That takes 0.2 to 1 second, and 4 or more on YugabyteDB. The proof runs again after a change of:

- the server's version, or any setting that a new connection finds: of the server, of the database, of the user and, in PostgreSQL, of its extensions and those with a name of your own, such as `app.mode`
- what a new database starts with, whoever put it there: in PostgreSQL and its relatives every row of every catalogue, so also a grant, a comment, a large object or a changed built-in function; in SQL Server everything that `model` passes on
- the users, their rights and the time zones of the server, and in MySQL and MariaDB its plugins and loaded functions
- the scenario, its schema files, a file that the flow declares or any other file that [the application read](proofs.md#enable-reuse-safely).

The address is part of the environment, so a server that comes back on another port runs the proof again too. Keep one server running to reuse passes.

A pass is not stored, and [`checkpoint.unstored`](proofs.md#read-the-checkpoint) says why, when:

- the application connects to anything else, looks up a host name that its scenario did not provide or starts a program that [cannot be followed](proofs.md#enable-reuse-safely). It counts even if nothing answers;
- the server's description changed while the proof ran;
- SQL Server's `model` holds tables, functions or other objects of its own. Their contents are not compared;
- the user in the address may not read what has to be compared. In PostgreSQL only a superuser may read the settings with a name of your own;
- a settings file of a PostgreSQL server changed and the server has not read it yet;
- the engine cannot describe itself yet. PostgreSQL, TimescaleDB, CockroachDB, YugabyteDB, MySQL, MariaDB, TiDB, SQL Server and Oracle can. [Other databases](stores.md) and [client programs](any-database.md) cannot, so their proofs run every time.

A stored pass does not notice a change of these, so prove with `--fresh`, or leave `checkpoint` off, if an answer depends on:

- another database on the same server, or in Oracle an object of another user
- another server, through a link or a foreign table
- the server's clock or random numbers, its files or its load.

If a statement of the application, its scenario or its schema asks for one of them, such as with `now()`, `gen_random_uuid()` or `other.table`, `notes` in the result name it. A reused pass says it again. Proof Harness finds them by their names, also in a comment or for a column that is only a default. It does not find a function that an extension, a template or a driver adds under another name, nor a `TIMESTAMP` column that MySQL fills by itself. To read the statements it passes the connection through a port of its own on `127.0.0.1`, unchanged. The result says when it could not read them:

- the connection is encrypted, as many clients of SQL Server, MySQL and MariaDB do by default. MySQL itself keeps a list of the statements, which Proof Harness then reads. For the others, let the application connect without TLS.
- the server is on another computer, or its address asks to verify its certificate.

The case [database-reuse](../benchmark/cases/database-reuse/) shows a stored pass and five changes that make it run again.

## Run requests together

```json
{"steps": [
  {"together": [
    [{"http": "POST /withdraw", "json": {"amount": "$1"}, "take": ["status"]}],
    [{"http": "POST /withdraw", "json": {"amount": "$2"}, "take": ["status"]}]
  ], "bound": 100},
  {"read": "SELECT balance FROM account WHERE id = 1"}
]}
```

Each group is a list of steps. Proof Harness runs the groups at the same time and repeats the case, from `reset`, for every order in which their database round trips can happen. The rule must hold in every order. The [transfer example](../examples/transfers/README.md) finds a lost update this way.

A round trip is one request from the application and the answer to it. A call to one of the scenario's [`services`](scenarios.md#two-requests-during-one-call) takes turns too, two for each call. `ABAB` means one from the first group, one from the second, and so on. The letters in a failure name the order that broke the rule. When one group waits for a lock that another holds, the others go on and the waiting group continues once the lock is free. Deadlocks are left to the database, and the application's answer to them is observed. So is a refused change: CockroachDB, and MariaDB from 11.6, reject one that follows a stale read, and the application has to try again or say so.

Observations come back group by group, in the order written. Put a `read` after the groups, not inside them. An application should normally set `"reuse":true`, so each order takes milliseconds. When a reused application gets a row [again](proofs.md#catch-answers-that-depend-on-earlier-calls), the row runs in one of its orders, a different one each time.

### What this covers

It covers every order of the requests that the groups send to the database and to `services`, for the inputs in the rule. That finds lost updates, missing locks, checks that go stale and deadlocks.

It does not cover:

- **Threads inside the application.** Between two round trips only one group runs, so a race on memory, a cache or a file is not explored. A [rule with `threads 2`](threads.md) looks for those.
- **Other processes.** Two copies of the application, scheduled jobs and other clients are outside the run.
- **What the server does inside one round trip.** Another group can come in between the parts of three things, and `together` cannot stop there:
  - several statements that are sent at once;
  - a statement that reads one thing to change another, such as `INSERT ... SELECT ... FROM`, an `UPDATE` with a subquery, or `MERGE`. An `UPDATE` that only uses the old value of its own row is one step, however many rows it changes;
  - a function, procedure or trigger that uses a table. Proof Harness asks the server's catalogue what a statement can start, so it also finds what a view, a default, a check, a foreign key, an operator, a cast or a type starts.

  When a group uses one of these, `notes` names it, the result says `"coverage":"sampled"` and its pass is not stored. Every order of the round trips still ran. Code that cannot be read counts as using tables. So can a name that only looks like the name of such code. SQL Server with `Encrypt=true` hides its statements, so its result is `sampled` too: use `Encrypt=false` or `Encrypt=optional` in a test on this machine.
- **Requests that change nothing another connection can see.** Signing in, a plain `BEGIN`, its Oracle form and a MySQL `PREPARE` are sent at once and get no letter. An encrypted SQL Server `BEGIN` does get one. So does every `BEGIN` in CockroachDB and TiDB, where it decides which commits the transaction will see.
- **Networks and crashes.** Lost connections, slow replicas and failover are not simulated.

### When it is an error

Proof Harness reports an error, never a pass, when it cannot finish the exploration:

- a case needs more orders, or more round trips, than `bound` (100 by default, at most 10,000);
- the application sends two round trips at once within a group, or uses the database or a service when no group is running, as a polling job does;
- a group waits for another inside the application, for example on a mutex, a pool with one connection or a server that handles one request at a time;
- the same order does not repeat the same kinds of request, even after six attempts. Every attempt that ran is still judged, so a wrong result from a cold start fails;
- a case can end in a deadlock on CockroachDB, which picks the loser at random, so the order cannot be repeated;
- no group reaches the database through the address the application was given, or a service if there is no database.

`together` needs a database server on this machine, or a service. It cannot order the round trips to SQLite, which has no server. The application must use the address in `env`. PostgreSQL and MySQL connections to the ordering proxy are not encrypted, so do not require TLS in the application's address. A secure CockroachDB node needs `--accept-sql-without-tls`. SQL Server may use `Encrypt=true` with `TrustServerCertificate=true`, but not `Encrypt=strict`.
