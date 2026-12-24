# Move an existing product to rules

`ph adopt` lets any agent replace a product's tests with rules, one small piece at a time. Proof Harness plans the pieces, supplies the evidence and judges the result. It holds no model and uses no network. It never changes the product and never deletes a test.

Run every command in the product's folder, with the path of your Proof Harness launcher. Each prints one line of JSON and exits with 0 for a pass, 1 for a refusal and 2 for an error.

## Guide for an agent

1. **Plan.** `ph adopt` surveys the product, runs its tests and cuts it into pieces. If it cannot tell how the tests run, name the command last: `ph adopt --tests python -m pytest -q`.
2. **Take a piece.** `ph adopt next --agent NAME`, with a name of your own. The reply holds the source, its tests, recorded calls, an example rule, the file to write and the command to run. You need nothing else.
3. **Write the rule** in the product's `proofs/` folder, with an adapter if the example has one. Take each expected value from a test, a document or a person, never from the source. Say where it comes from:

   ```text
   # source: test test_shop.py::Shop::test_tax
   # source: document docs/prices.md:12
   # source: person "Ann from finance: rounding is down"
   # source: observed
   ```

   Use `observed` only when nothing but the product itself says what is right.
4. **Check.** Run the command in `then`. If it is refused, read `why`, `reason` and `missed`, improve the rule and check again. Never change the product or its tests to pass.
5. **Stop when the sources disagree.** `ph adopt question PIECE --agent NAME TEXT` waits for a person, who replies with `ph adopt answer PIECE TEXT`. If no rule can call the piece, use `ph adopt leave PIECE --agent NAME REASON`. Its tests stay.
6. **Repeat** from step 2 until no piece is left. Then `ph adopt tests` lists the tests that can go, and in `instead` the commands that take their place. It can add pieces for bugs that only a test still notices.

`ph adopt status` shows the whole state. After a change to the product, run `ph adopt` again. Accepted work stays, and `ph adopt check` without a piece judges the outdated rules again.

An agent that speaks MCP gets the same steps as [tools](mcp.md#move-a-product-to-rules).

## How a rule is judged

Proof Harness plants small bugs in private copies of the product, the same ones [`challenge`](challenge.md) uses. It runs the old tests that reach the changed line, and the rule, against each bug. A rule is accepted only if it notices every bug that the piece's tests notice.

| `why` | Meaning |
| --- | --- |
| `disagrees` | The rule does not pass on the product. Either the rule or the product is wrong. |
| `weaker` | The tests notice bugs that the rule does not. `missed` lists them by file and line. |
| `not run` | The rule passes without running the piece. |
| `asserts nothing` | The rule notices none of the bugs. |
| `no source` | No `# source:` line, or it names something that does not exist or has nothing to do with the piece. A program file is not a document, nor is anything in `proofs/`. |
| `needs the tests` | The rule passes only while the old test files are there. |
| `reads the source` | The rule fails after a change that nobody can see from outside: a comment and an unused name in the product. |
| `not listed` | The accepted rule is no longer in the manifest. |
| `broken rule` | The rule or its adapter cannot run. |
| `product changed`, `rule changed` | A file changed while it was judged, or since the plan. |
| `rule taken` | The rule already belongs to another piece. |

- `neither` lists the bugs that neither side notices. Some change nothing that anyone can see. Others are gaps in the old tests.
- `by_other_rules` counts bugs that another accepted rule already notices, so this one need not.
- `adopt status` lists rules that are only `observed`, and rules that first disagreed with the product, for a person to confirm.
- A test can go only when accepted rules notice every planted bug that it notices anywhere. A test that notices none stays, because nothing shows what replaces it.
- Rules are judged without the old test files.
- A test that draws random values which differ between two runs stays, and `random tests` names it. No fixed number of runs shows all that it can reach, so its verdicts are not used against a rule either. With a fixed seed it is like any other test. A test that uses Hypothesis always stays. So do the cases of a parametrised test whose values are drawn as the file loads. When their names change from run to run, the reason says so.
- A test stays too when it or the product asks for the time, a process number, the `hash` of a text, `/dev/urandom` or a new UUID, or when it gives a function of the product other values in each run or gets others back. The reason names the line or the function. Proof Harness cannot tell whether such a value matters, for example a `created_at` that no test looks at, so you decide. A test that sets the clock is like any other.
- A test that starts or reads a program in which no bug can be planted stays. `unknown` in the survey names every such file: shell and SQL files, build files, templates, notebooks and sources of other languages.
- `tests changed since the first plan` in `adopt status` lists test files that were changed or removed, and tests that no longer run, for a person to look at.

## What takes the place of the tests

Accepted rules are kept in two manifests. Run the commands in `instead` where the old test command ran:

```sh
ph prove proofs/proof.json
ph check proofs/sampled.json
```

- `proof.json` holds the rules that can be proved. `check` runs up to 1,000 rows of each, for a quick look while you work.
- `sampled.json` exists only if a rule has an [`any`](format.md#sample-inputs-that-cannot-be-listed) input. No proof can cover it, so it is judged and run with 1,000 rows of a fixed seed, and the result says `sampled`. `adopt status` lists it under `only sampled`. A range is stronger where one fits.
- Set another `count` or a seed in the manifest if you wish. Any difference from what was accepted, also a flow that is gone, is listed under `check again`, and no test goes on such a rule until `ph adopt check` has judged the manifest as it is now.

## Record requests and database round trips

Name the variable that gives the product the address of a service or database. While the tests run once, Proof Harness stands in between and passes everything on:

```sh
RATES_URL=http://127.0.0.1:8080 ph adopt --through RATES_URL
DATABASE_URL=postgres://… ph adopt --through DATABASE_URL --tests npm test
```

A piece then shows the `round trips` of its tests: HTTP requests with their answers, and PostgreSQL statements with their values and first rows. Use them in a [scenario](scenarios.md) that plays the service or fills the database, and check the piece with its `MANIFEST.json` instead of a rule file.

This reads unencrypted HTTP/1.1 and PostgreSQL. Other addresses are refused. A round trip belongs to the test that ran at that moment. When several ran, or none, the reply says how many were not shown.

## What is kept

The state is in `.proof-harness/adopt/`, which only you can read and Git ignores. Several agents can work at once: each piece has one holder, whose claim ends an hour after its last command. A killed command loses nothing that was accepted.

Headers, cookies and the environment are never stored. Fields, columns and arguments with names such as `password`, `token` or `email` are left out, and so are values that look like keys, card or account numbers and addresses. `left out` says what and how often. A secret under an ordinary name cannot be recognised, so use test data.

If recording would change what a test says, it is left out and `notes` says so.

## Limits

- **Your tests and the product run with your permissions**, also with bugs planted in them. Adopt only a product whose tests are safe to run. Databases and services are not copied, so point them at test instances.
- Private copies have no `.git` folder. A product whose tests need one cannot be judged.
- Calls are recorded for Python 3.11+, Node 22.15+ and Ruby. For other languages the brief shows the tests instead.
- Jest, Vitest, Cargo and other languages do not say what each test runs. Proof Harness finds out by breaking one function at a time.
- Code that no test runs is listed and gets no piece. No bug is planted in data files, so a test can go although it was the only one to notice a changed text or price in one.
- Python, Node and Ruby tests are seen when they start or read a program, and when they draw random values. The time, a process number and the like count when the test or the product asks for them itself, not when a library does, such as a logger or a date library, nor for a clock that only measures how long something took. For Python and Ruby, and for Node outside Jest and Vitest, a value that a library asked for is noticed when the test passes it to the product or gets it back, in the first 60 calls of each function. In other languages, and with Jest and Vitest, all of this is recognised only by words in the test, the test files that it names and the functions that it runs.
- Folders of installed packages and build results are not searched for programs. `unknown` names them.
- Proof Harness cannot tell who wrote a document or what a person said. It lists the sources, and a person reads them.
- The first plan is forgotten with `.proof-harness/adopt/`. Git still shows which tests changed.
- A rule needs a function that it can call. A private one can only be reached through a public one.
- Compiled languages build once for each bug, so a piece can take minutes.
- If the unmodified product stops building or passing while a piece is judged, the command ends with an error and no verdict. Run it again; the bugs already judged are kept.
- A test that allows a tolerance needs an exact value in the rule. A rule that first disagreed is listed for a person.
- The verdict covers the planted bugs only. A test may also check something that no small bug shows. Read a test before you delete it.
