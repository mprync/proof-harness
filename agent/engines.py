"""Every database engine by name. To add one, write a plugin, or its module and name its class here.

An engine is one class. `db_wire.Session` holds what the SQL engines share and describes each part:

- SCHEMES and PORT, for its addresses, and LOGIN, False if an address needs no user name;
- names(), what the connected server really is, most specific first;
- create(admin, name) and drop(admin, name) for a private database, and place(address, name) for its address;
- WHOLE, "never" if the server keeps databases apart, "may" if it can only keep names apart and "must" if
  it keeps nothing apart, so that a run needs an empty server to itself;
- script(text) for the schema, apply(statements) for `reset` and read(query) for one committed row or a
  `db_store.Found`;
- patient(), so nothing waits for a lock for ever, protect(), so an observer cannot change anything, and close();
- waiting(), how many of the application's requests now wait for a lock;
- Order, which reads the application's requests for `together`. None refuses `together` by name;
- identity(), asked in a private database without a schema: the server's version and every setting that can change its
  answers, as JSON that is the same each time, or a DatabaseError if something else in there can. With None, a pass
  that used the engine is never stored.

An engine without a server address also has FIELDS, what a scenario says instead, check(spec) for them, and
locate(spec) for what stands in the place of the address. Its host is None if no address can be followed.
"""
from importlib import import_module
from pathlib import Path

# The scheme of an address names the protocol. `engine` in a scenario names the server, which must agree.
ENGINES = {
    "postgres": "db_postgres.Postgres",
    "postgresql": "db_postgres.Postgres",
    "timescaledb": "db_postgres.Postgres",
    "cockroachdb": "db_postgres.Cockroach",
    "yugabytedb": "db_postgres.Yugabyte",
    "mysql": "db_mysql.MySQL",
    "mariadb": "db_mysql.MySQL",
    "tidb": "db_mysql.TiDB",
    "sqlserver": "db_sqlserver.SqlServer",
    "mssql": "db_sqlserver.SqlServer",
    "oracle": "db_oracle.Oracle",
    "mongodb": "db_mongo.Mongo",
    "redis": "db_redis.Redis",
    "rediss": "db_redis.Redis",
    "valkey": "db_redis.Redis",
    "cassandra": "db_cassandra.Cassandra",
    "cassandras": "db_cassandra.Cassandra",
    "scylladb": "db_cassandra.Cassandra",
    "command": "db_command.Command",
}
# A database that speaks HTTP needs no module, only a file that describes it.
PRODUCTS = tuple(sorted(Path(__file__).parent.glob("products/*.json")))
ENGINES |= {"http": "db_http.Http", "https": "db_http.Http"} | {path.stem: f"db_http.{path.stem}" for path in PRODUCTS}
MODULES = tuple(sorted(path.stem for path in Path(__file__).parent.glob("db_*.py")))
# A schema entry that ends so is a file beside the scenario. Any other is a statement.
FILES = (".sql", ".cql", ".cypher", ".aql", ".json")


def client(name):
    """The class of an engine. Its module is only loaded when a scenario uses it."""
    module, _, member = ENGINES[name].partition(".")
    return getattr(import_module(f".{module}", __package__) if __package__ else import_module(module), member)
