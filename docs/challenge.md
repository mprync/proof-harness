# Check that a rule would notice a bug

A rule can pass and still miss faults. `ph challenge` copies the project, plants one small bug at a time in the application's own source and proves again.

```sh
./ph challenge examples/price/fee.rf --call examples/price/shop.rb:fee
./ph challenge examples/stock/port.json --limit 50
```

The first command plants 22 bugs. The fee rule catches the 19 in `fee` and reports the three in `total`, which it never calls. Each survivor names the change and why it was missed.

```json
{"file":"shop.rb","line":5,"before":"def total(subtotal) = subtotal + 7","after":"def total(subtotal) = subtotal - 7","reason":"no observed value depends on this calculation"}
```

Add an input, an observation or a rule for each survivor, or accept it: a change such as `n >= 3` for `n > 3` may give the same results for every input.

## Options

| Option | Meaning |
| --- | --- |
| `--call`, `--hook`, `--jsonl`, `--json-batch`, `--http` | Connects a single `.rf` rule, as for `prove`. The last three take the rest of the line, so put other options first. A manifest needs none. |
| `--source FILE` | Changes this file only. Repeat it for several. By default every source file the flows declare or start is changed. |
| `--limit N` | Plants a sample of `N` bugs. The choice is the same every time. |
| `--jobs N` | Uses `N` private copies at once. The default is half the processor cores, up to four. |

Python, JavaScript, TypeScript, Ruby, PHP, Go, Java, C#, Rust, C, C++, Swift, Kotlin and SQL files are understood well enough to skip comments and ordinary text. Bugs change comparisons and their boundaries, arithmetic, boolean operators and literals, numbers by one unit, returned values, conditions and whole statements. SQL inside a string has its comparisons, `SET` and `WHERE` parts changed too.

## Read the result

| Field | Meaning |
| --- | --- |
| `caught` | A rule failed, or the application crashed. |
| `timed_out` | The application stopped answering. This also counts as noticed. |
| `survived` | Every rule still passed. |
| `invalid` | The changed source did not build or parse, and the original then proved again. This never counts as caught. |
| `sampled` | Rules with an [`any`](format.md#sample-inputs-that-cannot-be-listed) input, if there are any. No proof can cover them, so each bug met the same sampled rows: those of the manifest's `count` and `seed`, or 1,000 for a single rule. |
| `planted`, `found`, `coverage` | Bugs planted, bugs available, and `every bug` or `sampled`. |

`status` is `pass` with exit code 0 only when nothing survived and at least one bug was noticed. Survivors give `fail` and 1. Exit code 2 means the challenge could not be completed.

- The unmodified project must prove, or pass its sampled rows, in each copy before the first bug and after the last. A crash or timeout counts only after the original source has proved again in the same copy.
- A file that can be broken entirely without any rule noticing is one survivor, with the reason that no rule runs it.
- Your own files are never changed and no checkpoint is read or written.
- The copy covers the folder that holds every declared file, up to the nearest package or Git root. Version control data and Cargo build folders are left out.
- Databases, services and absolute paths outside the project are not copied. A planted bug runs with your permissions, so challenge only applications that are safe to run while broken.
