# Call compiled code during development

Use [an existing export, command or HTTP API](agent.md#connect-an-application) when it exposes the behaviour you need. For code behind that boundary, `--hook` compiles a private caller with the application's own toolchain. The caller uses standard input and output. It adds no application package, HTTP route or installed service.

## Try the same rule in four languages

Each command runs [the same rule](../examples/price/price.rf) on all 1,001 subtotals. Choose a command for a toolchain you have. Use a [packaged launcher](bundle.md) or run from this checkout with Python 3.11+ and Cargo.

```sh
./ph prove examples/price/price.rf --hook examples/price/native/Shop.csproj:Total
./ph prove examples/price/price.rf --hook examples/price/native/shop.go:pricing:total
./ph prove examples/price/price.rf --hook examples/price/native/Shop.java:pricing:total
./ph prove examples/price/price.rf --hook examples/price/main.rs:total
```

A standalone command resolves paths from the caller's working directory and removes the temporary build on exit. Its scope is one rule. With all four toolchains on `PATH` run the [example project](../examples/price/hooks.json) for a full receipt.

```sh
./ph prove examples/price/hooks.json --fresh
./ph project examples/price/hooks.json
```

In the project session send one JSON request per line. The first inspects a flow without starting the application. The second requests only the flows affected by the C# edit. The last verifies the whole project.

```jsonl
{"op":"discover","id":"price.net"}
{"op":"prove","paths":["native/Program.cs"],"summary":true}
{"op":"prove","summary":true}
```

## .NET applications and libraries

For an ASP.NET Core application, add this block after building the app and before starting listeners, jobs or other side effects. The [sample application](../examples/price/native/Program.cs) registers a singleton.

```csharp
#if PROOF_HARNESS
if (ProofHarness.Run(app.Services.GetRequiredService<Pricing>())) return;
#endif
```

Use `Shop.csproj:Total` to call one unambiguous public instance method on that service. For a scoped service, create and dispose a scope inside the guard. For a private method, register a delegate where the method is accessible. For example, use `if (ProofHarness.Run("fee", CalculateFee)) return;` inside the guard and select `Shop.csproj:fee`. Register one service or delegate per startup path. Overloaded methods need an explicitly typed delegate.

A class library can expose a public or internal static method directly, for example `Fees.csproj:Accounts.Prices.Total`. The compiler checks access and the caller checks that the method belongs to the selected assembly. For a constructed service, put `ProofHarness.Run(new Pricing(7));` in a top-level statement under `#if PROOF_HARNESS` in the library. Proof Harness creates a temporary executable for that build only. The qualified static form is restricted to libraries.

The private Debug build imports a temporary MSBuild target and defines `PROOF_HARNESS` only for the selected project. Never define it in the application's project or release pipeline. Ordinary Debug and Release builds omit the block and the caller. The worker sets `DOTNET_ENVIRONMENT` and `ASPNETCORE_ENVIRONMENT` to `Development` before application startup. Code that runs before registration still executes. Use isolated development configuration and data. Keep the manifest outside the web project directory so default JSON content rules cannot publish it.

Use a single-target SDK-style C# project, as in the .NET 10 example. Inputs are `int` or `long` parameters, or one `long[]`. Return `int`, `long` or `long[]` directly or via `Task<T>` or `ValueTask<T>`. Narrowing to `int` is checked.

### Verify the published application

Publish normally, then run the same rule through the public endpoint. The [HTTP scenario](../examples/price/http.json) requests `GET /price/$0` for every subtotal and reads the returned integer. This exercises routing and serialisation as well as the service.

```sh
dotnet publish examples/price/native/Shop.csproj -c Release --artifacts-path .out/shop-build -o .out/shop
./ph prove examples/price/price.rf --http examples/price/http.json dotnet .out/shop/Shop.dll --urls http://127.0.0.1:0
```

## Go, Rust, Java, Kotlin, C, C++ and Swift

Three more commands run [one postage rule](../examples/postage/postage.rf), with exact money, in C, C++ and Swift:

```sh
./ph prove examples/postage/postage.rf --hook examples/postage/postage.c:postage
./ph prove examples/postage/postage.rf --hook examples/postage/postage.cpp:postage.quote
./ph prove examples/postage/postage.rf --hook examples/postage/Postage.swift:postage
```

Use `FILE:FUNCTION` for a function or static method and `FILE:FACTORY:METHOD` for an instance. The factory takes no arguments and runs once per worker. The compiler must be able to resolve the call. Keep every row independent. Identifiers are case-sensitive and start with an ASCII letter followed by letters, digits or underscores.

| Target | How Proof Harness calls it | Inputs and observations |
| --- | --- | --- |
| [Go](../examples/price/native/shop.go) | A temporary `go test -c` overlay in the package can call unexported functions. It excludes existing `*_test.go` files. Put optional setup in a file with `//go:build proof-harness`. An `io.Closer` owner is closed. | `int64` arguments. Return `int`, `int64` or `[]int64` with an optional `error`. |
| [Standalone Rust](../examples/price/main.rs) | A private Rust 2021 crate includes the file as a module with `--cfg proof-harness`. Local functions can be private. Use the Cargo option for crate dependencies. Whole-number overflow stops the call, as in `cargo test`. A release build wraps instead, so use `checked_add` or `wrapping_add` where a rule can overflow. | `i64` arguments. Return `i32`, `i64`, `[i64; N]` or `Vec<i64>`, optionally in a `Result` with a debuggable error. |
| Rust library | `Cargo.toml:pricing:total` builds a locked Cargo library into a private target. Provide a current `Cargo.lock` and a public function or factory and method. A dev-only export can use `#[cfg(proof-harness)]` on the selected crate. | Same types as standalone Rust. |
| [Java](../examples/price/native/Shop.java) | `javac` compiles a caller in the same package. Name the file after the class. Package-private members work. An `AutoCloseable` owner is closed. Use a JDK such as 21. Add a classpath after commas: `Shop.java,build/libs:total`. A folder can hold class files, jars or both. | `int` or `long` arguments. Return a value convertible to `long` or a `long[]`, directly or in a future. |
| Java or Kotlin classes | Build the project as usual, then name its output and any jars: `build/classes,kotlin-stdlib.jar:shop.PricesKt.total`. Kotlin puts top-level functions in a class named after the file, such as `PricesKt`. Select types and methods that the same package can reach. Proof Harness does not run your build, so rebuild after an edit. | Same types as Java. |
| [C](../examples/postage/postage.c) | `cc -std=gnu17` includes the file in a private program. Static functions work and the file's own `main` never runs. The function must be defined in that file or its headers. `CFLAGS` and `LDFLAGS` are honoured. | Any integer type, `bool`, `float`, `double` or `char *`. Return one, or a struct with a field for each observation. |
| [C++](../examples/postage/postage.cpp) | `c++ -std=c++20` does the same. A dot stands for `::`, as in `postage.cpp:postage.quote`. Members must be public. An overloaded function, a template or a choice of constructors is refused. `CXXFLAGS` and `LDFLAGS` are honoured. | See the table below. |
| [Swift](../examples/postage/Postage.swift) | `swiftc` compiles the one file with a private `main.swift`. Internal members work, `private` ones do not. A name is refused when several overloads take this many inputs, or when optional or repeated inputs allow more than one call. | See the table below. |

In all languages arguments and observations follow rule declaration order. Standard output is reserved for the [protocol](wire.md#binary-workers). What your code prints is sent to standard error, but not during Go package initialisation. A wrong result length, exception, failed cleanup or incomplete worker shutdown prevents a pass.

## Text, decimals, errors and records

[Typed rules](format.md#use-text-decimals-booleans-and-errors) work in every language. Each argument is read into the type your code declares. A value the type cannot hold, such as `null` for a Java `long` or 300 for a `uint8_t`, stops the run with an error that names both. The callers follow [the same rules for exact values](wire.md#what-every-caller-must-do) that a worker of your own must follow.

If a caller refuses to choose between overloads, name a small function of your own that calls the one you want. Keep it beside the application code and give it no logic.

| | Decimals | Records and lists | Expected errors | Awaited |
| --- | --- | --- | --- | --- |
| .NET | `decimal` | Anything `System.Text.Json` reads. Property names are camel case. | Exception type | `Task`, `ValueTask` |
| Go | `json.Number`, or a type with its own JSON reader | Structs, slices, maps | Error type, or the text of a plain `errors.New`. A panic is `panic`. | |
| Rust | A type with `FromStr` and `Display` or `Debug` | `Vec` arguments. Return any `#[derive(Debug)]` struct, list or option. | The `Err` value's variant or type, or the text of a string. A panic is `panic`. | Futures that need no runtime |
| Java, Kotlin | `BigDecimal` | Records, data classes, enums, `List`, `Map`, `Optional` | Exception type | `CompletableFuture` |
| C | `char *`, which also takes numbers | Struct results only | None. Return a status and observe it. | |
| C++ | A type built from `std::string` and written with `<<` | List-like containers and `std::optional` as arguments. Return those, maps or tuples. A class result gives one public field or method for each observation. | Exception type, or thrown text | `std::future` |
| Swift | `Decimal` | `Decodable` arguments. Return any struct, enum, list or dictionary. | Enum case or error type | `async` and actors |

- Text returned from C or C++ that is written as a number, such as `"1.50"`, matches a decimal observation exactly or a text observation letter by letter. It never matches an integer or Boolean.
- Not-a-number, infinity and other values with no exact JSON form are always a mismatch. They are never reported as the application's own error.
- C, C++, Rust and Swift write a whole `double` digit by digit and any other as the shortest decimal that reads back the same. A 32-bit float is written for its own size, so `0.1` matches `0.1`. Only a fraction may be rounded to fit a float input. A whole number must fit exactly.
- Broken text is always a mismatch, and so is a map with two equal keys. C++, Rust and Swift map keys can be text, whole numbers, Booleans or enum cases. Swift sets are sorted, because they have no order of their own.
- A Rust or Swift enum case keeps its name when it carries data. A Rust enum's own `None` or `Some` is a name, not an empty value. A Rust error is named by its `Debug` text only when that is one name, with or without a payload. Otherwise its type is the name.
- C++ calls a function only with the exact parameter type. A class of your own needs a constructor that takes `std::string`.
- One observation is the whole return value. A list of one item is not that item.
- A typed Rust function takes at most 12 inputs and no struct arguments. Rust, C, C++ and Swift end the process on a memory fault, `abort` or `fatalError`, which is an error rather than an expected failure. Kotlin `suspend` functions need a plain function around them.

### What stops or mismatches in Go, Java, Kotlin and .NET

- **Numbers:** a whole number that the parameter cannot hold exactly stops the run, also inside a record, a list or a Go `any`. Text is never read as a number, and a number is never read as text or as an enum. Enum names must match exactly.
- **Missing fields:** a missing Go field keeps its zero value. A missing Java or Kotlin object is null, even where Kotlin has a default, and a missing primitive stops the run. In .NET a constructor value may be missing only if it has a default or can be null. A field the type does not have always stops the run.
- **Overloads:** two methods that take this many inputs stop the run, also when default values make them match. Give the one to prove its own name.
- **.NET signatures:** `async void`, `ref`, span and open generic methods stop the run. Return `Task` instead of `async void`.
- **Variants:** a type from a sealed Java or Kotlin family is `{"Paid":{"amount":5}}`, or `"Unpaid"` when it has no fields. So is a .NET record from an abstract class whose constructor is private.
- **Sets:** a set without an order of its own is a list sorted by the JSON text of its items.
- **Errors:** an error keeps the type your code raised. Proof Harness takes an error out of a future or task only when it waited for that future or task itself.
- **Work nobody waits for:** a panic in a goroutine, an error on a Java or .NET thread and a failed .NET task that nobody waited for stop the run if they happen before it ends. Proof Harness cannot see an error stored in a discarded Java future, or anything that background work does after the last row. Wait for such work in the method you prove.

## Sequences of calls

A [sequence rule](coverage.md#every-sequence-of-calls) names a type, or a function that makes the object: `Bank.swift:Account`, `bank.cpp:shop.Account`, `Bank.csproj:Shop.Account`, `bank.c:account_new`. Every row makes a new object from the `in` values and calls the method named by each action. Go also finds `NewAccount` and spells names with a capital. .NET needs the type's namespace. A constructor or Go `NewAccount` that needs other inputs than the rule gives stops the run.

An action's observations come from the returned object, or from the returned value if there is only one. Otherwise each is read from the object's field, property or method without arguments, after the call. In C the object is the first argument, and `account_deposit` or `deposit` both serve the action `deposit`. The object is closed, disposed or freed after the row unless the rule has a `close` action. Rust uses `new`, and `Default` only when there is no `new` and the rule has no `in` values. A `new` that takes other inputs is refused. C looks for `account_free`, `account_close`, `account_destroy` or `account_delete`.

## Keep the harness separate

In a trusted manifest set `"hook":"native/Shop.csproj:Total"` in place of `worker` and `build`. Omit `call`, `scenario` and `protocol`. The source path is relative to the manifest. Set `cwd` if the service reads settings relative to a particular directory. A [group](agent.md#share-a-worker-only-for-stateless-flows) can share a stateless caller across compatible rules. [MCP](mcp.md) clients can select rules but cannot supply a new hook or command.

Project builds live beside the manifest in `.proof-harness/hooks/`. Keep `.proof-harness/` out of version control and deployment. Publish the normal application with its usual toolchain. Build scripts, application code and factories run with local permissions. Proof Harness provides no sandbox.

### Checkpoint boundaries

Enable `checkpoint` only for deterministic flows with complete build inputs. What the application reads while it runs [is followed](proofs.md#what-the-application-reads), and a pass that cannot be followed is not stored. Proof Harness watches the caller, compiler command and built files. It tracks common C# source and project files in the project and literal project references, Go sources in the enclosing module, Java sources in the package tree, every folder and jar on a Java classpath, Rust sources in the file directory or locked Cargo workspace, and C, C++ and Swift sources and headers below the file's directory. A Rust hook also tracks `.cargo/config.toml` and `rust-toolchain` files. The implicit scans skip generated state and filter by language.

For checkpointed builds, reported MSBuild compile items, local Go package and embedded files, and Rust, C and C++ compiler dependencies must belong to the proof inputs. So must every project file that MSBuild imports, every assembly referenced by path, every file copied beside the application, every jar named inside another jar and every header that a Go package includes through cgo. The SDK, versioned packages and a project file named by an environment variable count as installed tools. A C or C++ header from any folder counts, except those of the compiler and the system. A checkpointed C or C++ hook refuses `LDFLAGS`, and any object or library named in `CFLAGS` or `CXXFLAGS`, because it cannot list what they link. A checkpointed cgo package needs `clang` and refuses linked libraries for the same reason. A Rust build script follows Cargo's own rule. Unless the script prints `cargo:rerun-if-changed` for the files it reads, every file of its package counts and must be among the proof inputs. Declare additional files under `dependencies` or entire directories under `trees`. Use a directory for wildcards so new matches also invalidate reuse. Include external build scripts, generated inputs and local packages outside those roots. Use `watch` for runtime files that should restart a preview worker. Restart the session and force a fresh proof after changing SDKs or other external tools. Keep reuse off for mutable external state.

Within a project session, editing only a rule's expected value runs the affected cases again in a new process. A checkpointed hook can reuse the compiled caller after checking the build inputs, toolchain, environment and products. Changing the number of arguments rebuilds callers that compile the argument list. A failed proof always runs again on the next request that selects it.

An unchanged receipt can include [reused passes](proofs.md#read-the-checkpoint). Inspect `checkpoint.executed_rows` to count live cases. Use `fresh:true` to rebuild and rerun. To measure the packaged release and exercise deliberate faults in the four implementations and shared rule, run [`./ph bench --hooks`](../benchmark/README.md).
