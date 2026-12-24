# Proof Harness table language · version 1

One source file specifies a pure call, a fresh stateful scenario or [every sequence of calls](#run-every-sequence-of-calls) up to a length. The order of inputs and outputs is the wire order. All computations are exact and checked for overflow. No floating point or implicit money conversions. Blank lines and `#` comments are ignored.

```text
flow stock
in start 0..100 0 1 50 100
in delta -1..101 -1 0 1 49 50 51 100 101
let valid = delta > 0 && delta <= start
out accepted = valid
out balance = if(valid, start - delta, start)
case 50 51
```

`flow` names the scenario. Each `in` gives a name, an inclusive range and optional boundary values. A `let` defines a reusable expression. An `out` names a required observation and gives its expected value. References to earlier outputs use the expected value. Observations cannot define their own expected values. Optional `case` rows pin input tuples before seeded exploration. Names are case-sensitive ASCII identifiers. The first character must be a letter or underscore.

## Use text, decimals, booleans and errors

The [fee example](../examples/price/fee.rf) combines them.

```text
flow fee
in tier "standard" "express" ""
in amount 0.00..2.50
in gift bool
fails tier == "" "ValueError"
let free = tier == "standard" && amount >= 2.00
out label = if(free, "Free", "Paid")
out fee = if(free, 0, round(amount * 0.125, 2)) + if(gift, 0.50, 0)
out insured bool = tier == "express"
```

- `in amount 0.00..2.50` visits every value with those decimal places, here 251 of them. Both bounds need the same number of places. A result must be exactly equal, so `0.30000000000000004` never matches `0.30`.
- `in gift bool` visits false and true.
- `in tier "standard" "express" ""` visits the listed JSON values only: text, numbers such as `in weight 100 6000`, `null`, arrays or objects. The proof makes no claim about other values. [Generated text and lists](#generate-text-and-lists) cover more.
- An `out` can yield text, `null`, a decimal or a listed JSON value. Object keys may come in any order, and `1.50` equals `1.5`. Add `bool` after the name to require true or false. Without it a comparison, `&&`, `||` or `!` expects 1 or 0. An `out` that is just `true` or `false`, or a boolean taken from a listed value, a `see` or a field, always expects a boolean.
- `fails CONDITION "NAME"` expects an error instead of a result. Put these lines after the inputs and before the first `out`. The first that holds applies. The name is the error's type, or its text for a plain Go `errors.New`. Messages are shown but not compared. An unexpected error, a different error or a missing error is a mismatch under the observation `error`.

- Named outputs ignore any other fields the application returns. To pin every field, use one output that holds the whole record, such as `out reply = {label: "Paid", fee: 0.50}`. That record is the whole reply, so returning it inside another object is a mismatch.
- A returned list is never unwrapped. If a single output expects 7, `[7]` is a mismatch.

Typed rules need a caller that exchanges JSON: a Python, Node, Ruby or PHP function, a [hook](hooks.md#text-decimals-errors-and-records) into compiled code, a [JSON command](wire.md#positional-json-commands) or an [HTTP scenario](agent.md#connect-an-application). Rules with only integers keep the faster binary exchange.

## Generate text and lists

```text
flow tags
in words list(0..3, "red" "blue" "")
in sep text(1..1, ",;")
let used = [w for w in words if w != ""]
out joined = join(used, sep)
out count = len(used)
out longest = if(count == 0, 0, max([len(w) for w in used]))
```

- `list(MIN..MAX, DOMAIN)` visits every list of those lengths. The domain is anything an `in` line accepts except `any`, including another list. Here there are 40 lists.
- `text(MIN..MAX, "ALPHABET")` visits every string of those lengths over the characters. Write the alphabet as JSON text.

The number of rows grows quickly, and `prove` refuses more than 100,000,000. Keep lengths short and choose items that reach different branches.

| Works on | Functions |
| --- | --- |
| Text | `upper(t)` `lower(t)` `trim(t)` `starts(t, part)` `ends(t, part)` `replace(t, old, new)` `split(t, separator)` |
| Lists | `sum(x)` `min(x)` `max(x)` `sort(x)` `unique(x)` `join(x, separator)` |
| Both | `len(x)` `x + y` `contains(x, part)` `find(x, part)` `slice(x, start, end)` `reverse(x)` `x[i]` |
| Numbers and booleans | `text(value)` |

- `[expr for item in list if condition]` builds a list. The `if` part is optional. `all(expr for item in list)` and `any(expr for item in list)` yield a boolean.
- `{name: value}` builds a record, `value.name` reads a field and `len` counts them.
- Positions start at 0. `slice` leaves out its end. `find` yields -1 when there is no match. A position outside the value, or the `min` of an empty list, makes the whole run an error. Guard it with `if`.
- Length and position count Unicode code points, so `len("é")` can be 1 or 2. `sort` orders text by code point.
- A comparison inside a list or record is a real boolean. Both arms of an `if` need the same type, or `null`.

## Check values nobody can predict

A generated ID or a timestamp has no expected value. Name it with `see` and state what must hold.

```text
flow signup
in name "Ada" "Bo"
see id int
see token text
check id_valid = id > 0
check token_length = len(token) == 32
out greeting = "Hello " + name
```

`see NAME TYPE` reads an observation. The type is `int`, `decimal(PLACES)`, `bool`, `text` or `json`, and any other value is a mismatch. `check NAME = CONDITION` must hold for the inputs and the values seen. An `out` may use them too. A `see` that no `check` or `out` uses is an error, because nothing would verify it. The application returns the `see` and `out` names, never the `check` names.

Two runs of such a rule see different values. Replay and shrink still require the same failing input and observation. [Trace audit](wire.md#save-and-audit-an-exhaustive-run) refuses the rule.

## Run every sequence of calls

The [account example](../examples/account/account.rf) covers every order of deposits, withdrawals and reads.

```sh
./ph prove examples/account/account.rf --call examples/account/account.py:Account
```

```text
flow account
in opening 0..2
steps 0..4
state balance = opening
do deposit amount 1..2
  set balance = balance + amount
  out balance = balance
do withdraw amount 1..3
  fails amount > balance "ValueError"
  set balance = balance - amount
  out balance = balance
```

- `steps MIN..MAX` runs every sequence of that many actions, each from a fresh start. It comes after the ordinary inputs, which describe the starting point.
- `state NAME = EXPRESSION` is what the rule remembers between steps.
- `do NAME` starts an action. Its own inputs follow on the same line, each as a name and a domain. An action needs at least one `out` or `see`.
- Inside an action write `fails`, then `set`, then `out`, `see` and `check`. All `set` lines read the old state and take effect together. The observations read the new state. A failed action changes nothing.

A failure names the step, counted from 1, the action and the observation, such as `withdraw.balance`. An empty sequence counts as one check. It shows that the application starts and does nothing. [Direct calls](agent.md#connect-an-application) use one object per sequence, and the [wire format](wire.md#sequences) suits any language.

Add `threads 2` after `steps` to [run two callers at once](threads.md) on the same object.

## Sample inputs that cannot be listed

`in n any int`, `in price any decimal(2)` and `in note any text` accept every whole number, amount or text. No proof can cover them. `check` samples them and its result says `"coverage":"sampled"`. `prove` refuses the rule and names the input.

`check` runs `count` rows of its own: boundary values, awkward text such as quotes, emoji and 4,001 characters, and then a seeded sample. It then adds rows of two kinds, up to `count` of the first:

- **What the source names.** Every number and text in the application's source files and in the rule, each number with its neighbours, texts of each length that the source names, and two literals that stand close together, in one row. So a fault for `n == 48213`, for the text `admin'--` or for `a == 7 and b == 990` is found at once. The files are the called module, the declared `dependencies` and `trees`, and every application file that a direct call in Python, Node or Ruby loads. This works for the [languages that `challenge` understands](challenge.md#options).
- **What a branch needs.** A final `check` of a direct call in Python, Node or Ruby also watches which branches run. A row that reaches a new one becomes the parent of the next rows, and the literals and named constants around the branches that are left are tried first, also as the distance between two inputs. This stops when every branch ran or twice `count` rows reached nothing new.

The same seed, rule and source give the same rows. A failure [replays](agent.md) and [shrinks](shrinking.md) like any other.

```json
"inputs": {"literals": 14, "left": 0, "bred": 3},
"branches": {"unreached": 1, "names": ["app.py:12: `n == 5.5` was never true"], "limits": ["a default value"], "unknown": 0}
```

| Field | Meaning |
| --- | --- |
| `literals`, `left` | Literals that got a row, and those that did not fit in `count` rows. Raise `count` if `left` is not 0. |
| `bred` | Rows that were added because they reached a new branch. |
| `most` | The largest number that was sent, for a language that cannot hold every 64-bit number. Node stops at 9,007,199,254,740,991, and at 15 digits for decimals. |
| `unread` | Applications in a language that came with a [plugin](plugins.md#language), so nothing looked for literals in their source. Add a `case` for the values that matter there. |
| `unreached` | Code that no row reached, in functions that did run: a way out of a condition, a loop or a `match`, an error handler, a function or block inside it that nobody called, and anything after a statement that always fails. Code behind another unreached branch is not named again. Look at each: it is dead code, or it needs a `case` that you can write. |
| `untold` | Places where the language does not say which side ran: `&&`, `\|\|`, `\|\|=` and `&&=` in Ruby, several `rescue` on one line, any `rescue` before Ruby 3.3, and `??=`, `\|\|=` and `&&=` in Node. Write an `if` there to have it counted. |
| `limits` | What a report for this language never names, wherever it is. |
| `unknown` | Flows whose branches nothing can report: PHP, a hook, a scenario, a rule with `threads`, a set clock or a worker of your own. |

Put `"branches": "all"` on a flow and an unreached or untold branch is an error instead of a note. The flow is also refused if its branches cannot be reported.

What this does not do: a value that the source only computes, such as a checksum over the whole text, is still a matter of luck. Literals longer than 200 characters are not tried. No report names a function that nothing called from a function that ran, a comparison whose value is only kept or returned, or a default value that was never used. Node does not name a condition that was always true, and Ruby does not tell the statements on one line apart. Add a `case` for each value that has broken the application before.

`any` works on an `in` line only, not inside `list(...)` or an action. A wide range such as `in n 0..1000000000` is sampled without these extra rows, so write `any int` if the application accepts every number. Whole numbers and the digits of decimals stay within 64 bits.

## Exhaust the declared domain

Use [`prove`](proofs.md) to visit the Cartesian product of all inclusive input ranges once. Index zero is the tuple of lower bounds. The last input advances fastest. Examples and pins do not add duplicate visits. The compiler still validates the whole contract. The project refuses a domain above 100,000,000 rows per flow. A stateful scenario without `steps` needs explicit inputs for every action order it claims to cover.

The pinning instructions below apply to sampled `check` runs.

## Sweep one input at a time

Add `sweep 50 50` to the stock example to vary each input around an exact sale. Like `case`, a sweep requires one value per input, in declaration order and inside its inclusive range. Declare all inputs first.

Values of a generated input count as neighbours in the order `prove` visits them, shortest first.

The compiler pins the anchor first. It then visits each input in declaration order, holding the others at their anchor values. For that input it tries both endpoints, their inward neighbours, both neighbours of the anchor and all declared examples. It uses distinct values in ascending order, skipping the unchanged value and anything outside the range. Neighbours never wrap at integer limits.

Both `sweep` and `cross` skip tuples pinned by any earlier case, sweep or cross. In the example, the earlier `case 50 51` keeps its position. An explicit `case` always adds a row, even a duplicate. Allow enough calls to cover every pin before seeded exploration.

## Cross pairs of inputs

`cross 50 50` takes the same anchor and first produces the entire `sweep 50 50` sequence. It then changes two inputs at a time, visiting pairs in declaration order. With four inputs the order is (1, 2), (1, 3), (1, 4), (2, 3), (2, 4), (3, 4).

For each input in a pair, take the endpoints, the two neighbours of its anchor and all declared examples. Drop the anchor, duplicates and values outside the domain. Inward endpoint neighbours appear only if another criterion includes them. For each first value in ascending order, try every second value in ascending order. All other inputs retain their anchors.

Both directives share a limit of 65,536 candidate rows and 1,048,576 cells (rows times input count). Each costs one row for the anchor plus six per input and one per declared example, including duplicates. A cross also costs the product of the two filtered value counts for each pair, even if earlier directives pinned those rows. The compiler checks both limits before expanding the directive.

## Expressions

Expressions support integers, decimals, quoted JSON values, `true`, `false`, names, parentheses, unary `-` and `!`. Binary operators in increasing precedence are `||`, `&&`, `|`, `&`, `== !=`, `< <= > >=`, `+ -`, `* / %`. Division truncates towards zero and keeps the decimal places of its left side. The divisor is an integer. The remainder keeps the same places, so `5.50 % 2` is `1.50`. Text, `null`, lists and records support `==`, `!=` and `if`. [Text, lists and records](#generate-text-and-lists) have their own functions. In an `out` without `bool`, comparison and logical operators yield 0 or 1. Zero is false. Logical operators short-circuit. `if(condition,yes,no)` evaluates only its selected arm. `even(n,d)` rounds an exact fraction to the nearest integer with ties to even for a positive denominator. `round(x,places)` rounds a decimal with ties to even. `min(x,y)` and `max(x,y)` select the lesser or greater value.

An `if`, `min` or `max` over numbers gives the decimal places of its most precise choice, so `if(free, 0, 1.50)` gives `0.00` or `1.50`. When a choice comes from the data and its places are not in the rule, use `round` before dividing it.

A `let` is always evaluated. Guard a division inside the `let` itself, as in `let share = if(n == 0, 0, total / n)`.

This language represents observable outcomes. Implement the behaviour with ordinary application state and independent reads of that state, not by calling the verifier or copying its expression evaluation algorithm.
