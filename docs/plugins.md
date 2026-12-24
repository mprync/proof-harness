# Plugins

A plugin lets Proof Harness reach something new: another database, another kind of service, a new step or another programming language. It is a small program in any language. It needs no package, and Proof Harness needs no change.

A plugin **reaches**, it never **judges**. It does what it is told and says what it saw. Rules, inputs, expected values, comparing, coverage and the result stay in Proof Harness.

```console
./ph plugin new mystore database  # a working plugin in plugins/mystore, to change
./ph plugin check mystore         # Proof Harness's own checks, then the cases of the plugin
./ph plugin add SOURCE            # a plugin from a folder, an archive or a Git address
./ph plugin list                  # what rules here can use, and whether it passed
```

Each prints one line of JSON and ends with 0 for a pass, 1 for a failure and 2 for an error.

## Write one in one sitting

1. Run `plugin new NAME PART`. The part is `database`, `service`, `step` or `language`. You get a small plugin of that part that passes all checks.
2. Run `plugin check NAME` and see it pass.
3. Put your own system into `check.json` and into the case in `cases/`. Run the check and see it fail.
4. Change the program until it passes. The reason of a failure names the request and what was wrong with the answer.
5. Break the application of your case in one more way that matters, and add that as a planted fault.
6. Commit `plugins/NAME` and `proof.lock`.

Any language will do, and the whole contract is on this page. These plugins came about that way:

| Plugin | Part | Written in |
| --- | --- | --- |
| [flatfile](../plugins/flatfile/) | database: a JSON file | Python |
| [memcached](../plugins/memcached/) | database: a server with its own protocol | Python |
| [line](../plugins/line/) | service: one line of text each way | Python |
| [firebird](../plugins/firebird/) | database: a server with its own protocol, sign-in and encryption | Python |
| [mail](../plugins/mail/) | service: a mail server for the application; step: deliver a mail to it; database: its mailbox | Node |
| [http](../plugins/http/) | service: every HTTP service in a scenario | Python |
| [file](../plugins/file/) | step: `{"file":…}` | Python |
| [terminal](../plugins/terminal/) | step: [a program in a terminal](scenarios.md#use-a-terminal) | Python |
| [perl](../plugins/perl/) | language | Perl |
| [php](../plugins/php/) | language, with sequences and kept data | PHP |

## The folder

A plugin is a folder with `plugin.json`, its program, `check.json` and its cases.

```json
{"name":"flatfile","version":"1.0.0","contract":1,"run":["python3","store.py"],
 "parts":{"database":{"engines":["flatfile"],"fields":["folder"]}}}
```

- `run` starts the program with its folder as the working folder. `python3` is the Python that runs Proof Harness. A part that is a file in the folder may be written as it is. The name of the part (`database`, `service` or `step`) follows as the last argument.
- `parts` has one entry or several. A plugin with several parts is one program that looks at its last argument.
- `seconds` is the time limit for one request, 20 if it is left out. `cases` names the folder of its cases, `cases` if it is left out.

The program gets the variables `PATH`, `HOME`, `TMPDIR`, `LANG`, `USER` and those that start with `DOCKER_`, and no other. What it needs from a scenario arrives in a request. A text field of a scenario that says `$ENV:NAME` arrives as the value of that variable, so nobody writes a password into a file.

## One line in, one line out

Every request is one line of JSON on standard input. Every answer is one line of JSON on standard output, with the `id` of its request:

```json
{"id":1,"do":"read","name":"proof_harness_5f3a","query":"balance"}
{"id":1,"ok":{"value":70.10}}
```

What went wrong is an answer too, and never holds a password: `{"id":1,"error":"there is no table balance"}`.

Read numbers as exact decimals. `70.10` and `12345678901234.5678` must arrive in the database, and come back, digit for digit. When standard input ends, stop everything you started and exit with 0. Write what a person should read to standard error.

A whole database plugin fits in one short file: [Memcached](../plugins/memcached/memcached.py), a server with its own protocol, or [flat files](../plugins/flatfile/store.py), which `plugin new` starts from. The end of each is the same in Python:

```python
for line in sys.stdin:
    request = json.loads(line, parse_float=Decimal)
    try:
        told = {"ok": answer(request)}
    except Exception as problem:
        told = {"error": str(problem)}
    print(line_of({"id": request["id"], **told}), flush=True)
```

`line_of` writes a `Decimal` with all its digits, which `json` alone does not. Node does the same with the source text that `JSON.parse` passes to a reviver and with `JSON.rawJSON`.

## What Proof Harness never accepts

Each of these ends the run with an error that names the plugin and the request. None can become a pass.

- a verdict: `pass`, `fail`, `status`, `verdict`, `expected`, `coverage` or the like beside or in place of an answer;
- a field the request does not list, a missing one, or a value of another type;
- no answer in time, two answers, an answer to a request that was not made, or anything after the end;
- a line that is not one JSON object, repeats a name, or is longer than 4 MiB;
- an end that comes too early, or an exit code other than 0.

An observed object that looks like one of Proof Harness's own forms, such as `{"$decimal":"1"}`, is refused as well. Known passwords are taken out of every message before it is shown.

`can` lists the optional abilities of a part. Without one, a scenario that needs it is refused by name, or the result says what it does not cover.

## Database

```json
"database":{"engines":["flatfile"],"fields":["folder"],"can":[]}
```

A scenario says `"database":{"engine":"flatfile",…}` with `schema`, `env`, `reset` and `read` [like any other](databases.md). `engines` are the names it can use. A database behind an address has `"schemes":["firebird"],"port":3050` and takes `"server"`. Any other has `fields`, what the scenario says instead. `"login":true` says that an address needs a user name, and `"whole":"must"` that the server cannot keep two runs apart, so that a run needs an empty one to itself (`"may"` lets the scenario choose).

| Request | Fields | Answer |
| --- | --- | --- |
| `open` | `engine`; `server`: `scheme`, `host`, `port`, `user`, `password`, `path`, `options`, `tls`, `roots`; `settings` | `engine`, and `version` if you like. Reach the server and say what it really is |
| `create` | `name` | nothing: `{}`. Make an empty private database |
| `place` | `name`, and `port` if the application has to go through Proof Harness | the texts that `env` can use, such as `{"url":"…"}`. `{name}` is there without it |
| `load` | `name`, `entry`: a statement, a list or object, or the text of a schema file | `{}` |
| `reset` | `name`, `statements`: a list of `[statement, [value, …]]` | `{}`. All of them, or an error |
| `read` | `name`, `query` | `value`, any JSON, or `base64`, bytes that `take` can read as text or JSON. Only what is committed |
| `drop` | `name` | `{}`. Nothing of the database is left. Dropping one that is not there is not an error |

`open` comes first and once in each process. Two processes can use one database: one creates and drops it, so that a killed run leaves nothing behind, and the other prepares and reads it. A list as `value` counts as several rows, so a scenario has to say how many it expects, unless `"one":true` beside it says that the list is one value.

| `can` | Requests | Without it |
| --- | --- | --- |
| `tls` | none. `server.tls` is `disable`, `prefer`, `require`, `verify-ca` or `verify-full`, and `roots` a file of certificates or null | an encrypted address is refused, and a server on another machine too |
| `together` | `asked`: `data` → `size`, `kind`, `several`; `told`: `data`, `request` → `size`, `refused`, `open`; `waiting`: `name` → `count` | [`together`](databases.md#run-requests-together) is refused |

For `together`, Proof Harness stands between the application and the server and asks where one message ends. `data` is what has arrived so far, in base64. `size` is the length of the first whole message, or null if more has to come. `kind` is the same whenever the application repeats a request, and null if no other connection can notice it. `several` may be left out: true says that the server does several things for this request, and that another group can come in between, so the result is [`sampled`](databases.md#what-this-covers) and names it. Say so too for a request that runs code inside the database, because Proof Harness cannot tell. `refused` says that the server turned the request down for now, `open` that a transaction is open after this answer. `waiting` counts the requests that wait for a lock.

## Service

```json
"service":{"kinds":["smtp"],"can":["text","drop"],
           "status":{"least":200,"most":599,"usual":250,"unexpected":550}}
```

The plugin plays another system for the application, on 127.0.0.1. It only translates: it tells Proof Harness what arrived, and Proof Harness tells it what to reply. A scenario adds `"kind":"smtp"` to a [service](scenarios.md). Requests, replies, their order, times and delays, and the error for a request nobody expected, work as they do for HTTP.

| Request | From | Fields | Answer |
| --- | --- | --- | --- |
| `start` | Proof Harness | `kind` | `address`, which the variable of the service gets |
| `arrived` | plugin | `method`: capitals; `path`: starts with `/`; `headers`: names in lower case, each with a text or a list of texts; `base64`: the body | `status`, `headers`, `base64`, `drop` |
| `fault` | plugin | `reason` | `{}`. Something arrived that is no valid request. The rule ends with this error |

The plugin numbers its own requests, from 1. It may ask about a second request before the first is answered. `drop` tells it to end the connection without a reply. `status` in `plugin.json` holds the smallest and the largest status, the usual one and the one for a request nobody expected.

| `can` | Without it |
| --- | --- |
| `headers` | a reply cannot have `headers` |
| `text` | a reply cannot have a body |
| `drop` | a reply cannot use `drop` |

## Step

```json
"step":{"kinds":["terminal"],"settings":["size"],"fields":["wait"],"needs":["app"],"can":["look","exact"]}
```

A step does something with the application that is not a request, a program or a file, and says what it saw. In a scenario it is `{"terminal":…,"take":[…]}`, with the `fields` beside it. `settings` lists what the scenario may say once, under the same name. `needs` can be `url`, if the application has to be listening, and `app`, how to start its program.

| Request | Fields | Answer |
| --- | --- | --- |
| `begin` | `kind`, `settings`, `dir`: the private folder of the case, `url`, `app`: `args`, `env` | `{}`. A new case. Nothing of an earlier one is left |
| `act` | `step`: the kind and the fields, with every input filled in | `value`, any JSON, or `base64`, bytes or null if there is nothing |
| `look` | `step` | the same as `act`, as it is now. Changes nothing |
| `end` | none | `{}`. The case is over: stop what you started |

`take` reads the answer as it reads an HTTP reply: `"/screen/0"`, `""`, and for bytes also `"text"` and `"raw"`. `take` in `plugin.json` is what a step takes when it does not say.

| `can` | Without it |
| --- | --- |
| `look` | `until` is refused, and the result says that nobody looked again after the last step |
| `reads` | the step counts as a change of the application, so earlier readings are out of date |
| `exact` | the result is `measured`, never `exhaustive` |
| `repeat` | the scenario cannot use `checkpoint` |

A step that needs `app` cannot be used with a clock, because Proof Harness cannot see that the program got it.

## Language

```json
"language":{"files":[".pl"],"name":"Perl","runtime":"perl","caller":"call.pl","can":["sequence"]}
```

This part makes `--call shop.pl:total` work. The caller is a program in that language which speaks [the protocol for JSON values](wire.md) with the engine, one line for each batch of rows. It is started once and stays, so a plugin costs a rule nothing per call. Proof Harness starts

```text
perl [FLAGS] call.pl FILE NAME PLAN [INIT]
```

with the protocol on descriptors 4 (in) and 3 (out), because standard output belongs to the application. `PLAN` is `args`, `row` or an object that describes [the sequence](wire.md#sequences). [What every caller must do](wire.md#what-every-caller-must-do) holds here too.

`flags` lists the options a manifest may pass to the runtime, `loads` the other files of the caller and `names` a regular expression for what can be called. `largest` is the largest whole number that the language holds exactly. Leave it out if that is 2^63 - 1 or more.

| `can` | Without it |
| --- | --- |
| `sequence` | a rule with `do` is refused |
| `init` | `FILE:INIT:NAME` is refused |
| `row` | `"input":"row"` is refused |
| `kept` | the result counts what the application kept as unknown |
| `threads` | a rule with `threads` is refused |

For [inputs without a limit](format.md#generate-text-and-lists), Proof Harness does not read the literals in the source of a plugin's language, and nobody reports its branches. The result says so: `"inputs":{"unread":["shop.pl"]}` and `"branches":{"unknown":1}`.

## Check a plugin

`plugin check NAME` runs the same checks for every plugin, then its own cases. It works on a copy, and always with the plugin in a process of its own. A pass is noted in `proof.lock` together with the hash of what passed. `plugin check` without a name checks every plugin of the project, and each has to be the one in the lock file.

`check.json` gives the examples that the checks need, one entry for each part:

```json
{"database":{"scenario":{"engine":"flatfile"},"schema":[["set","amount",0]],"write":["set","amount","$0"],"read":"amount",
             "values":[0.10,12345678901234.5678,9007199254740993,"Ångström; 'x'",null],"wrong":["delete","nothing"]}}
```

| Part | `check.json` | Checked |
| --- | --- | --- |
| Database | `scenario`; `write`, a statement with `$0` for the value; `read`; `values`; `wrong`, a statement that must fail; and if needed `schema`, `take`, and `more`, a list of further places with their own `write`, `read`, `take` and `values`, for columns that hold one type each | every value comes back exactly; the same request gives the same answer; two runs stay apart; a change by another process is seen; a wrong statement, a lost connection and a wrong password are errors; `drop` and a killed run leave nothing |
| Service | `kind`; `client`, a program that sends `{text}` to `{address}` and prints the reply; `on`, which matches that request; and if needed `take` | text arrives exactly; two equal requests arrive as two; two services stay apart; the client sees which reply was given; a killed run leaves nothing listening |
| Step | `kind`; `steps`, a list of `do`, `take` and the `value` it must give; and if needed `app`, `settings`, `files` | the values are right in two cases side by side and again in two new ones; `look` sees the same; a killed run leaves no process |
| Language | `file`, with the functions `same`, which returns what it is given, `fail`, which raises an error, and `noisy`, which prints an answer and returns its input | numbers, text, lists and objects pass exactly; an error is named; what the application prints is no answer |

Every part is also asked for something that does not exist, which has to be an error. No message may hold a password.

- `"needs"` at the top lists tools such as `node`, or one server such as `docker:memcached:1.6-alpine`. Its address is in the variable `PROOF_HARNESS_SERVER`, so the scenario says `"server":"$ENV:PROOF_HARNESS_SERVER"`. `"server"` says [how to start an image](../benchmark/README.md) that Proof Harness does not know.
- `values` needs a decimal of 16 digits or more, a whole number above 2^53, text with a quote and a letter beyond ASCII, and null, so that rounding cannot hide. A database that has no such value says so, as in `"cannot":["null"]`, and the result repeats it. A language may say `"cannot":["a decimal","an empty object"]`.
- The result lists as `limits` what the checks could not see, such as `together`. Show that in a case.

The cases have the form of [Proof Harness's own](../benchmark/README.md): a folder with `case.json`, rules, an application, and at least one **planted fault** that must fail for the reason you name. A plugin without one does not pass. A case uses only its own folder.

## Add a plugin

```console
./ph plugin add https://example.com/kafka-1.0.0.tar.gz
./ph plugin add https://example.com/kafka.git
```

This copies the plugin to `plugins/kafka` beside the `proof.lock` of the project, or makes that file in the current folder. The lock file notes where the plugin came from, the hash of all its files and whether that content passed `plugin check`. Commit both. The hash leaves nothing out. So a plugin that holds a `__pycache__`, `.git` or `.DS_Store`, a link or an empty folder cannot be used until you remove that, and `plugin add` leaves out the `.git` of a repository. A plugin that does not match its hash cannot be used: `plugin check kafka`, or `plugin add plugins/kafka` without a check, accepts a change of your own. A plugin of your project takes the place of one with the same name that came with Proof Harness. It cannot take the name of anything built in.

Only this command ever uses the network, and only for the address you typed. An archive with a link, a path that leads out of it, more than 2,000 files or more than 64 MiB is refused.

**A plugin is a program that runs with your rights.** Read it before you add it. Adding one runs nothing.

Every result names the plugins it used, with version and hash, and whether they passed their checks:

```json
"plugins":{"firebird":{"version":"1.0.0","sha256":"9f2c…","checked":true}}
```

A stored pass depends on the files of the plugin, so a changed plugin runs every rule again. What a plugin reads elsewhere is [followed like the application](proofs.md#what-the-application-reads). A plugin that ends but leaves a program running that holds its output is named under `notes`, and the pass is not stored.

## What is not a plugin

A plugin costs one line each way for each request. With a process of its own that took 0.2 to 0.3 ms in Python and Node on a busy laptop, and 0.003 ms for a plugin that came with Proof Harness in Python, which is loaded into the process that runs the scenario instead. It answers the same requests and passes the same checks, which always use a process. A case of an HTTP scenario takes 0.4 ms at the least, so a request more or less does not show. A caller in another language costs nothing per call.

These parts of Proof Harness stay direct:

- **SQL databases, Redis, MongoDB, Cassandra and databases over HTTP** share fast clients that prepare statements and keep connections, and their `together` reads every message of the server.
- **HTTP requests, programs and the clock** are how Proof Harness controls the application. A plugin that did this could hide what ran.
- **`load`** compares every answer with the rule while it measures, and a plugin never sees a rule.
- **The browser** makes thousands of observations for one page.
- **Python, Node and Ruby callers** also read kept data and run threads in every order, which changes with the caller.
