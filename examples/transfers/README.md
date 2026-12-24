# Two withdrawals at once

The [service](Program.cs) is an ordinary ASP.NET Core application that uses Npgsql. It has no Proof Harness code. With Python 3.11+, Cargo, the .NET 10 SDK and a PostgreSQL server on this machine, run this from the repository root.

```sh
export PROOF_HARNESS_PG=postgres://USER:PASSWORD@127.0.0.1:5432/postgres
./ph prove examples/transfers/proof.json
```

The [rule](withdraw.rf) says that neither withdrawal may be lost. The [scenario](withdraw.json) creates a private database, sends both requests together and reads the committed balance, once for every order of their database round trips.

Remove `FOR UPDATE` from the service and prove again. Each request alone still works, but the proof fails and names an order in which one withdrawal overwrites the other.

The [database guide](../../docs/databases.md) lists the other servers, the address forms and what this does not cover.
