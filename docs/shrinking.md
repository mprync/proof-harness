# Shrink a recorded failure

Run from the repository root after building the engine. The `wrong` fixture
intentionally breaks `sum` when the first input reaches 7. Expect exit 1
from each command that reproduces it.

```sh
ph=./ph
d=$(mktemp -d)
cat > "$d/sample.rf" <<'EOF'
flow sample
in a 0..20
in b -5..5
out sum = a+b
out diff = a-b
case 20 -5
EOF
"$ph" run "$d/sample.rf" --count 1 --save "$d/run.json" -- python3 engine/test/echo.py wrong
"$ph" shrink "$d/sample.rf" "$d/run.json" --budget 64 --save "$d/small.json" -- python3 engine/test/echo.py wrong
"$ph" replay "$d/sample.rf" "$d/small.json" -- python3 engine/test/echo.py wrong
```

The JSON summary shows `initial` of `[20,-5]`, `shrunk` of `[7,0]`, the
first failing `field`, expected and actual observations, and the number of
distinct candidate inputs `attempted`. The `reason` is `budget` when all
attempts were used or `no_progress` after a full pass without improvement.
An unchanged input can still reproduce a failure. Optional `--save` creates
a new ordinary single-input report for replay and refuses existing paths.

## What is checked

Supply the trusted command after `--` every time. Repeat any `--watch` paths
before `--` for dependencies outside the command. Records contain data only.
Shrink first replays the whole original request, matching the contract and
worker identities, both digests, counts and first mismatch. Only the process
ID may differ. The first failing row must also reproduce in isolation with
row ID zero and identical expected and actual values. If anything was not an
integer, `values` shows the input and both results by name.

A failure under one [order of requests](databases.md#run-requests-together) must
fail again under the same order, and a smaller input must break that order too.
With [two callers at once](threads.md) any schedule may break the smaller input.
If the rule reads [values nobody can predict](format.md#check-values-nobody-can-predict),
those values and the observation digest may differ, while the input and the
failing observation must not.

The search tries one input at a time in declaration order, starting at zero
or the nearest allowed value. It tries domain endpoints and declared examples
(up to the budget per input), then bisects towards the current value.
It keeps only strictly smaller magnitudes with the same first failing field
and revisits earlier inputs after progress. A fresh worker must reproduce the
entire chosen report, including exact end of output and successful exit.
Generated text, lists and sequences shrink towards the shortest one that still
fails.

`--budget` allows 1 to 4,096 candidate inputs and defaults to 64. Original
replay, isolation and final confirmation are additional. The worker timeout
applies per request. A confirmed failure returns `status=fail` and exit 1.
A passing record, drift, protocol fault or evaluation error returns
`status=error` and exit 2. This bounded search can miss smaller examples
when failures are discontinuous or several inputs must change together.
