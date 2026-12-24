# Document, key and column databases

The [database guide](databases.md) explains private databases, `env`, `reset` and `together`. This page says what differs for databases with a protocol of their own that is not SQL, and for [databases that speak HTTP](#databases-that-speak-http). Proof Harness needs no driver for any of them. [Any other database](any-database.md) works through its own client program.

| Database | Address | What a run gets | Checked with |
| --- | --- | --- | --- |
| MongoDB | `mongodb://USER:PASSWORD@HOST:27017` | A database | 7, replica set and single server. [Not 8](#mongodb-8) |
| Redis | `redis://:PASSWORD@HOST:6379` | A key prefix, and a user that can reach nothing else | 8 |
| Valkey | `redis://…` with `"engine": "valkey"` | The same | 8 |
| Cassandra | `cassandra://USER:PASSWORD@HOST:9042` | A keyspace | 5 |
| ScyllaDB | `cassandra://…` with `"engine": "scylladb"` | The same | 6.2 |
| [Firebird](../plugins/firebird/) | `firebird://USER:PASSWORD@HOST:3050/FOLDER` | A database file | 5, SQL without `together` |
| [Memcached](../plugins/memcached/) | `memcached://HOST:11211` | The whole of an empty server | 1.6, text protocol |

`rediss://`, `cassandras://` and `https://` use TLS, as `mongodb://…?tls=true` does. [`sslmode` and `sslrootcert`](databases.md#what-happens-to-the-database) say how the certificate is checked. A certificate from another authority or for another host name is refused, and `together` refuses an encrypted address by name. This is tested through an encrypting tunnel in front of Redis, MongoDB, Cassandra and CouchDB. The servers' own TLS settings are not tested. MongoDB sign-in supports SCRAM-SHA-256 and SCRAM-SHA-1.

### MongoDB 8

MongoDB 8 is not tested. It refuses to start on Linux 6.19.0 to 7.0.13 and says so itself ([SERVER-121912](https://jira.mongodb.org/browse/SERVER-121912)). The computer on which this was tried has such a kernel, which comes with Docker Desktop. Proof Harness does not refuse version 8.

### Firebird

`FOLDER` is where the server keeps the file of a run, `/tmp` if left out. `env` can use `{path}`, the file on the server, beside `{url}`, `{host}`, `{port}`, `{user}` and `{password}`. `schema` and `reset` take SQL with `?` for each value, and `SET TERM` works in a schema file. `read` runs in a transaction that cannot write, and gives a list of rows with the names of their columns, which Firebird writes in capitals: `"take": ["/0/BALANCE"]`. Numbers are exact, up to 38 digits. A column of bytes has to be read as text. Sign-in is Srp256 and the connection is encrypted with Arc4, so Firebird has to be on this machine.

## Commands

A command is written as the database's own documentation writes it. MongoDB takes one JSON object, Redis and Memcached a list of words, and Cassandra a CQL statement with `?` for each value.

```json
{
  "reuse": true,
  "database": {
    "server": "$ENV:PROOF_HARNESS_REDIS",
    "env": {"REDIS_URL": "{url}", "PREFIX": "{name}"}
  },
  "reset": [["SET", "{name}:balance", "$0"]],
  "steps": [
    {"http": "POST /withdraw", "json": {"amount": "$1"}, "take": ["status"]},
    {"read": ["GET", "{name}:balance"]}
  ]
}
```

- **`{name}`** in `schema`, `reset` and `read` is the name of the run. Every Redis key must start with it, so give it to the application through `env`.
- **`schema`** entries may be commands. A `.json` file holds a list of them, and a `.cql` file holds CQL statements.
- **`read`** accepts only commands that cannot write. `take` names parts of what it found, as for an [HTTP reply](scenarios.md): `"/0/balance"`, `"count"`, or `"?/0/note"`, which tells a missing field from null. Without `take`, the whole value is observed. If a read finds several documents, `take` must include `"count"` or `""`, so none goes unseen.

A MongoDB transaction example, a Redis `WATCH` example and a Cassandra lightweight transaction example are in the gate cases for [MongoDB](../benchmark/cases/mongodb/), [Redis](../benchmark/cases/redis/) and [Cassandra](../benchmark/cases/cassandra/).

### Exact values

- **MongoDB** follows its Extended JSON. A whole number, a double and a `Decimal128` are observed as exact numbers. Write a decimal as `{"$numberDecimal": "$0"}`. Dates, object identifiers and binary data are observed as `{"$date": …}`, `{"$oid": …}` and `{"$binary": …}`. A document that merely holds such a key, because the application stored JSON text without converting it, is observed as `{"$literal": {"$date": …}}`, so it never passes for a date.
- **Redis, Valkey and Memcached** hold bytes. A value that is written like a number is observed as that number, and bytes that are not UTF-8 as `{"$base64": …}`.
- **Cassandra and ScyllaDB** decimals, `varint` and `bigint` are exact. Dates, times and UUIDs are text. A vector is refused by name.

## Databases that speak HTTP

The address is `http://USER:PASSWORD@HOST:PORT` or `https://…`, and `engine` names the product. A key or token takes the place of the password: `http://:TOKEN@HOST:PORT`.

| `engine` | What a run gets | What is not a request | Checked with |
| --- | --- | --- | --- |
| `clickhouse` | A database | SQL, with `?` for values | 25.8 |
| `couchdb` | A database | | 3 |
| `arangodb` | A database | AQL, with an object of values | 3.12 |
| `influxdb` | A database | SQL reads | 3 Core |
| `influxdb2` | A bucket | InfluxQL reads | 2 |
| `neo4j` | The whole of an empty server | Cypher, with an object of values | 5 Community |
| `elasticsearch`, `opensearch` | Names that start with `{name}` | | 9.2, 3 |
| `dynamodb` | Table names that start with `{name}` | The name of an operation and its object | DynamoDB local 3.3 |
| `qdrant` | Collection names that start with `{name}` | | 1.21 |

```json
{
  "database": {
    "server": "$ENV:PROOF_HARNESS_ELASTIC", "engine": "elasticsearch",
    "schema": [["PUT /{name}-account", {"settings": {"number_of_replicas": 0}}]],
    "env": {"ELASTIC_URL": "{url}", "PREFIX": "{name}"}
  },
  "reset": [["PUT /{name}-account/_doc/1", {"balance": "$0"}]],
  "steps": [
    {"http": "POST /withdraw", "json": {"amount": "$1"}, "take": ["status"]},
    {"read": "GET /{name}-account/_doc/1", "take": ["/_source/balance"]}
  ]
}
```

- A command is `"METHOD /path"`, or a list of that, a body and headers. An object is sent as JSON and text as it is. The third column says what else a command may be. Each engine has a [case](../benchmark/cases/) with a complete scenario.
- `{url}` already leads to the private database where there is one, so `GET /account` reads a document of the run's CouchDB database.
- A `read` is a `GET`, a query, or one of the product's requests that only search. `take` may include `"status"`, to observe that a document is gone. Anything but success is otherwise an error, also when the product reports a failure inside an answer with status 200.
- Numbers are exact. ClickHouse, DynamoDB and others write some numbers as text, and Proof Harness reads those as numbers.

### Add a product

A product is one JSON file in [`agent/products/`](../agent/products/) and no code. [`agent/db_http.py`](../agent/db_http.py) describes every field, and [`couchdb.json`](../agent/products/couchdb.json) is a short example. Add the server to `agent/test_stores.py`, which checks private places, clean-up after a kill, exact values and planted races.

## A server for one run

Memcached and Neo4j Community cannot keep two runs apart. Start an empty server for the test and add `"whole": true` beside `server`. Proof Harness refuses a server that holds anything, empties it when the run ends or is killed, and makes other Proof Harness runs on this machine wait for it.

Redis, Valkey, Elasticsearch, OpenSearch, DynamoDB local and Qdrant accept `"whole": true` too, for an application whose names cannot get a prefix. Without it, Redis and Valkey refuse an application that reaches a key outside the prefix or uses a command for the whole server, such as `FLUSHALL`. An application can hide such a refusal, so `notes` lists what was refused, because the command would work on its own server. The other four do not: what the application writes under another name is neither seen nor removed.

`"whole": true` does not work with `"jobs"` above 1.

## Requests that run together

[`together`](databases.md#run-requests-together) orders whole requests of these protocols, including several sent at once on one connection. A lost update shows when a Redis application reads and then sets without `WATCH` or a script, when a MongoDB application finds and then updates, when a Cassandra application writes without `IF`, and when an application of an HTTP database writes what it read without a condition such as a revision, `if_seq_no` or `ConditionExpression`.

An application that tries again when someone else was first, such as one that holds a lock with `SET … NX`, could try for ever while the other group waits. Add `"retries": 1` to the `together` step. A group that was refused that many times in a row then waits until another group has moved.

These are errors by name, because their order cannot be controlled or seen:

- requests of two groups on one Redis, MongoDB or Memcached connection at the same time, as with one shared StackExchange.Redis connection. Use a pool, or a connection for each request;
- a Redis message published to a subscriber;
- encrypted or compressed connections, writes that ask for no answer, and Memcached's binary protocol;
- HTTP/2, `Expect: 100-continue`, and an HTTP answer without a length.

A lightweight transaction, a Lua script, a pipeline command or an HTTP request is one round trip. Some requests make the server do several things that another group can come in between: a MongoDB command for many documents outside a transaction, a Cassandra batch, a Memcached `get` of several keys, and a bulk request of an HTTP database. `notes` names them and the result says [`sampled`](databases.md#what-this-covers). What happens between the nodes of a cluster is not explored.

## What to know about each one

- **MongoDB** needs a replica set for transactions. One node is enough. If the application leaves a transaction open, the run cannot drop its database until the server ends the transaction, which takes up to a minute. `reset` is not one transaction, but nothing else runs while it does its work.
- **Redis and Valkey:** `SCAN`, `DBSIZE` and `RANDOMKEY` see the whole server unless the run has it to itself. Read `EXPIRETIME`, not `TTL`, to check when a key ends: `TTL` counts down by itself, and a value that changes after the last step is an error.
- **Cassandra and ScyllaDB** keep the write with the latest time. Use `TRUNCATE` in `reset`, not `DELETE`, especially with a fixed `clock`. Clients that offer a newer protocol are asked to use version 4. A new keyspace has one replica.
- **DynamoDB local** must be started with `-sharedDb`. Otherwise it shows each access key and region tables of its own.
- **Elasticsearch and OpenSearch** are refreshed before every `read`. An application that searches before its own write is visible is therefore not caught.
- **Neo4j** applications mostly use the Bolt protocol, and ClickHouse applications may use its native one. `together` orders their HTTP requests only.
- **CouchDB** documents keep their revision, so a scenario with `reuse` needs an update function for `reset`, as in the [case](../benchmark/cases/couchdb/).
- **InfluxDB** replaces a point that has the same time and tags. Version 1 has no description yet.
