//! Generated text and lists, unpredictable values and sequences of calls.
use proof_harness_rules::{Judge, Plan, Value};

fn plan(source: &str) -> Plan {
    let plan = Plan::compile(source).unwrap_or_else(|e| panic!("{e}\n{source}"));
    assert!(plan.rich(), "{source}");
    plan
}
fn refused(source: &str, reason: &str) {
    let error = Plan::compile(source).err().unwrap_or_default();
    assert!(
        error.contains(reason),
        "{error:?} lacks {reason:?}\n{source}"
    );
}
/// The expected value of one expression over `w`, a list of words.
fn eval(expression: &str) -> Result<String, String> {
    let source = format!(
        "flow e\nin w list(3..3, \"b\" \"é👍\" \"a\")\nin n 7..7\nin d 2.50..2.50\nin b bool\nout y = {expression}\n"
    );
    let plan = Plan::compile(&source)?;
    let row = [plan.inputs()[0].lo + 5, 7, 250, 1]; // ["b","é👍","a"]
    let (named, _) = Judge::default().expect(&plan, &row)?;
    Ok(named["y"].to_string())
}
fn mismatch(plan: &Plan, row: &[i64], reply: &str) -> Option<String> {
    let reply = Value::read(reply).unwrap();
    let verdict = Judge::default().check(plan, row, &reply).unwrap();
    verdict
        .mismatch
        .map(|m| plan.outputs().nth(m.output).unwrap().name.clone())
}
fn invalid(plan: &Plan, row: &[i64], reply: &str) -> String {
    let reply = Value::read(reply).unwrap();
    Judge::default()
        .check(plan, row, &reply)
        .err()
        .expect("a protocol error")
}
fn rows(plan: &Plan) -> Vec<Vec<i64>> {
    let mut all = plan.enumerate().unwrap();
    let mut out = Vec::new();
    while let Some(row) = all.next_row() {
        out.push(row.to_vec());
    }
    out
}
fn sent(plan: &Plan, row: &[i64]) -> String {
    let mut text = String::new();
    Value::List(plan.values(row).unwrap().into()).send(&mut text);
    text
}

const ACCOUNT: &str = "flow account
steps 0..4
state balance = 0
do deposit amount 1..2
  set balance = balance + amount
  out balance = balance
do withdraw amount 1..2
  fails amount > balance \"ValueError\"
  set balance = balance - amount
  out balance = balance
";

#[test]
fn generated_lists_and_text_visit_every_member_once_shortest_first() {
    let p = plan(
        "flow g\nin w list(0..2, \"red\" \"\")\nin t text(1..2, \"é,\")\nout n = len(w) + len(t)\n",
    );
    assert_eq!(p.domain_size(), Ok(7 * 6));
    let all: Vec<String> = rows(&p).iter().map(|r| sent(&p, r)).collect();
    assert_eq!(all[0], r#"[[],"é"]"#);
    assert_eq!(all[2], r#"[[],"éé"]"#);
    assert_eq!(all[41], r#"[["",""],",,"]"#);
    let distinct: std::collections::BTreeSet<_> = all.iter().collect();
    assert_eq!(distinct.len(), 42);
    let nested = plan(
        "flow g\nin w list(0..2, list(0..1, 1..3))\nin d list(1..1, 0.00..0.10)\nout n = len(w)\n",
    );
    assert_eq!(nested.domain_size(), Ok((1 + 4 + 16) * 11));
    assert_eq!(sent(&nested, &[20, 10]), "[[[3],[3]],[0.10]]");
}

#[test]
fn functions_follow_their_definitions() {
    for (expression, expected) in [
        ("w", r#"["b","é👍","a"]"#),
        ("join(sort(w), \"-\")", r#""a-b-é👍""#),
        ("len(w[1])", "2"),
        ("\"é👍\"[1]", r#""👍""#),
        ("upper(w[1]) + lower(\"ÀB\")", r#""É👍àb""#),
        ("trim(\"  a b\\n\")", r#""a b""#),
        ("[contains(w, \"a\"), contains(\"cat\", \"at\"), starts(\"cat\", \"c\"), ends(\"cat\", \"c\")]", "[true,true,true,false]"),
        ("replace(\"aXbX\", \"X\", \"--\")", r#""a--b--""#),
        ("split(\"a,,b\", \",\")", r#"["a","","b"]"#),
        ("slice(\"é👍xy\", 1, 3)", r#""👍x""#),
        ("slice(w, 0, 1)", r#"["b"]"#),
        ("find(\"é👍x\", \"x\")", "2"),
        ("find(\"abc\", \"z\")", "-1"),
        ("text(d) + text(n) + text(b)", r#""2.507true""#),
        ("sum([1, 2.5, n])", "10.5"),
        ("sum([])", "0"),
        ("[min([3, 1, 2]), max([3, 1.5]), min(2, 1), max(d, n)]", "[1,3,1,7]"),
        ("sort([3, 1.5, 2])", "[1.5,2,3]"),
        ("reverse([1, 2])", "[2,1]"),
        ("unique([2, 1, 2.0, \"2\"])", r#"[2,1,"2"]"#),
        ("[len(x) for x in w if x != \"a\"]", "[1,2]"),
        ("[[y * x for y in [1, 2] if y < x] for x in [1, 2, 3]]", "[[],[2],[3,6]]"),
        ("all(len(x) > 0 for x in w)", "1"),
        ("any(x == \"z\" for x in w)", "0"),
        ("all([])", "1"),
        ("{name: w[0], \"paid\": n > 1, lines: [{n: n}]}", r#"{"lines":[{"n":7}],"name":"b","paid":true}"#),
        ("{a: {b: 5}}.a.b", "5"),
        ("[1] + [2]", "[1,2]"),
        ("d / 2 + len(w)", "4.25"),
        ("round(d * 0.125, 2) * len(w)", "0.93"),
        ("if(len(w) == 0, w[0], \"safe\")", r#""safe""#),
        ("len(w) == 0 || w[0] == \"b\"", "1"),
        ("{\"a\": [1.50, null, true]}", r#"{"a":[1.5,null,true]}"#),
        ("9223372036854775807 * len(w)", r#"{"$decimal":"27670116110564327421"}"#),
    ] {
        assert_eq!(eval(expression).as_deref(), Ok(expected), "{expression}");
    }
}

#[test]
fn undefined_results_are_rule_errors_with_a_line() {
    for expression in [
        "w[3]",
        "w[-1]",
        "w[0.5]",
        "slice(w, 2, 1)",
        "slice(\"ab\", 0, 3)",
        "min(split(\"\", \",\"))",
        "split(w[0], \"\")",
        "replace(w[0], \"\", \"x\")",
        "{a: 1}.b",
        "len(w) / 0",
        "sort([1, \"a\"])",
        "sum(w)",
        "w[0] + 1",
        "w[0] == 1",
        "join([1], w[0])",
        "1 / d * len(w)",
        "170141183460469231731687303715884105727 + len(w)",
        "if(w[0], 1, 2)",
        "[true][0] == 1",
        "sum([sum([z for z in range]) for range in [[x for x in [1]]] ]) / 0",
    ] {
        let error = eval(expression).unwrap_err();
        assert!(error.contains("line 6: "), "{expression}: {error}");
    }
    let long = "sum([sum([sum([sum([1 for a in l]) for b in l]) for c in l]) for d in l])";
    refused(
        &format!("flow long\nin l list(100..100, 1..1)\nout y = {long}\n"),
        "too much work",
    );
    let pairs = |n| {
        let items = "split(replace(join(l, \"\"), \"a\", \"x,\"), \",\")";
        format!("flow long\nin l list({n}..{n}, \"aaaaaaaaaa\")\nout y = len(unique({items}))\n")
    };
    refused(&pairs(1_000), "too much work");
    plan(&pairs(100));
}

#[test]
fn mistakes_are_refused_before_anything_runs() {
    let head = "flow x\nin s text(0..1, \"ab\")\nin n 0..2\n";
    for (line, reason) in [
        ("out y = len(s, 1)", "needs 1"),
        ("out y = upper(n)", "cannot use"),
        ("out y = [x for y in s]", "unknown value"),
        ("out y = [n for n in [1]]", "duplicate name"),
        ("out y = [x for x in [1]] + x", "unknown value"),
        ("out y = s.name", "only a record"),
        ("out y = {a: 1, a: 2}", "duplicate name"),
        ("out y = {\"$return\": 1}", "reserved"),
        ("see id int", "uses the value seen as id"),
        (
            "see id int\nlet copy = id\nout z = n",
            "uses the value seen as id",
        ),
        ("see id float\ncheck c = id > 0", "expected int"),
        ("check c = n >= 0", "no observations"),
        ("set y = 1", "belongs to an action"),
        ("do x\nout y = 1", "steps"),
        ("out y = s < s", "numbers"),
    ] {
        refused(&format!("{head}{line}\n"), reason);
    }
    for (source, reason) in [
        ("in w list(2..1, 1..2)\nout y = len(w)", "lengths"),
        ("in w list(0..2 1..2)\nout y = len(w)", "comma"),
        ("in t text(0..2, \"aa\")\nout y = len(t)", "once"),
        ("in t text(0..2, \"\")\nout y = len(t)", "once"),
        ("in t any json\nout y = 1", "any int"),
        ("steps 0..0\ndo a\nout y = 1", "steps MIN..MAX"),
        ("steps 0..2", "no actions"),
        ("steps 0..2\ndo a n 1..2", "needs an out"),
        ("steps 0..2\ndo a\ncheck c = 1 > 0", "needs an out"),
        (
            "steps 0..2\ndo a\nout y = 1\ndo a\nout y = 1",
            "duplicate action",
        ),
        ("steps 0..2\ndo a n any int\nout y = n", "finite domain"),
        (
            "steps 0..2\nstate s = 0\ndo a\nout y = s\nset s = 1",
            "order",
        ),
        (
            "steps 0..2\nstate s = 0\ndo a\nset s = 1\nset s = 2\nout y = s",
            "already set",
        ),
        (
            "steps 0..2\nstate s = 0\ndo a\nset s = 1\nfails s > 0 \"E\"\nout y = s",
            "before observations",
        ),
        (
            "steps 0..2\ndo a n 1..2\nout y = n\ndo b\nout y = n",
            "unknown value",
        ),
        ("steps 0..2\nout y = 1", "belong to an action"),
        ("steps 0..2\ndo a\nsee id int", "seen as id"),
    ] {
        refused(&format!("flow x\n{source}\n"), reason);
    }
}

#[test]
fn a_reply_must_match_in_value_and_type() {
    let p = plan("flow r\nin w list(0..1, \"a\")\nout n = len(w)\nout first = if(len(w) == 0, null, w[0])\nout some bool = len(w) > 0\n");
    for reply in [
        r#"[1,"a",true]"#,
        r#"{"some":true,"first":"a","n":1.0,"extra":9}"#,
        r#"{"$return":{"n":1,"first":"a","some":true}}"#,
        r#"{"$return":[1e0,"a",true]}"#,
    ] {
        assert_eq!(mismatch(&p, &[1], reply), None, "{reply}");
    }
    for (reply, field) in [
        (r#"["1","a",true]"#, "n"),
        (r#"[1,"A",true]"#, "first"),
        (r#"[1,"a",1]"#, "some"),
        (r#"[true,"a",true]"#, "n"),
        (r#"{"n":1,"some":true}"#, "first"),
        (r#"{"$return":1}"#, "first"),
        (r#"[1,{"$unsupported":"a"},true]"#, "first"),
        (r#"{"$raised":"KeyError","message":"x"}"#, "n"),
        (r#"{"$return":{"$unsupported":"x"}}"#, "n"),
        (r#"{"$return":null}"#, "n"),
    ] {
        assert_eq!(mismatch(&p, &[1], reply).as_deref(), Some(field), "{reply}");
    }
    for reply in [
        "[1,\"a\"]",
        "[1,\"a\",true,0]",
        "1",
        "null",
        r#"{"$raised":5}"#,
        r#"{"$return":1,"x":2}"#,
        r#"{"$raised":"E","$return":1}"#,
    ] {
        invalid(&p, &[1], reply);
    }
}

#[test]
fn a_lone_record_is_taken_whole_only_when_the_rule_expects_one() {
    let p = plan("flow r\nin n 0..1\nin w list(0..1, 1..1)\nout total = [len(w), {total: len(w), n: n}][n]\n");
    assert_eq!(
        mismatch(&p, &[0, 1], r#"{"$return":{"total":1,"other":2}}"#),
        None
    );
    assert_eq!(mismatch(&p, &[0, 1], r#"{"$return":1}"#), None);
    assert_eq!(
        mismatch(&p, &[0, 1], r#"{"$return":[1]}"#).as_deref(),
        Some("total")
    );
    assert_eq!(
        mismatch(&p, &[1, 1], r#"{"$return":{"total":1,"n":1}}"#),
        None
    );
    assert_eq!(
        mismatch(&p, &[1, 1], r#"{"$return":{"total":1,"n":1,"m":0}}"#).as_deref(),
        Some("total")
    );
    assert_eq!(
        mismatch(&p, &[1, 1], r#"{"$return":{"total":1}}"#).as_deref(),
        Some("total")
    );
}

#[test]
fn marked_text_is_text_or_an_exact_decimal_and_nothing_else() {
    for (line, text, matches) in [
        ("out x = [1.50, 0][0]", "1.5", true),
        ("out x = [1.50, 0][0]", "1.51", false),
        ("out x = [\"1.50\"][0]", "1.50", true),
        ("out x = [\"1.50\"][0]", "1.5", false),
        ("out x = [5][0]", "5", false),
        ("out x = [true][0]", "true", false),
        ("see x decimal(2)\ncheck c = x == 1.5", "1.50", true),
        ("see x decimal(1)\ncheck c = x != 9", "1.55", false),
        ("see x int\ncheck c = x != 9", "5", false),
        ("see x text\ncheck c = x == \"5\"", "5", true),
        ("see x json\ncheck c = x == \"5\"", "5", true),
    ] {
        let p = plan(&format!("flow marked\nin n 1..1\n{line}\n"));
        assert!(p.rich(), "{line}");
        let found = mismatch(&p, &[1], &format!(r#"{{"$return":{{"$text":"{text}"}}}}"#));
        assert_eq!(found.is_none(), matches, "{line} {text}: {found:?}");
    }
}

#[test]
fn marked_text_inside_a_list_or_record_is_ordinary_text() {
    let reply = r#"{"$return":{"$text":"5"}}"#;
    let nested = r#"{"$return":[{"$text":"5"},{"a":{"$text":"5"}}]}"#;
    for (line, reply, matches) in [
        (
            "see x json\ncheck c = x != [\"5\", {\"a\": \"5\"}]",
            nested,
            false,
        ),
        (
            "see x json\ncheck c = x == [\"5\", {\"a\": \"5\"}]",
            nested,
            true,
        ),
        ("see x json\ncheck c = !contains(x, \"5\")", nested, false),
        ("see x json\ncheck c = x[1].a == \"5\"", nested, true),
        ("out x = [\"5\", {a: \"5\"}]", nested, true),
        ("out x = [5, {a: 5}]", nested, false),
        ("out x = [\"5\"] + []", reply, false),
    ] {
        let p = plan(&format!("flow marked\nin n 1..1\n{line}\n"));
        let found = mismatch(&p, &[1], reply);
        assert_eq!(found.is_none(), matches, "{line}: {found:?}");
    }
}

#[test]
fn seen_values_must_have_their_type_and_satisfy_the_checks() {
    let p = plan(
        "flow s\nin n 1..3\nsee id int\nsee token text\nsee raw json\nout copy = id\n\
         check id_valid = id > 0\ncheck size = len(token) == n\ncheck inner = raw.items[0] == n\n",
    );
    let reply =
        |id: &str, token: &str, raw: &str, copy: &str| format!("[{id},{token},{raw},{copy}]");
    let good = r#"{"items":[2]}"#;
    assert_eq!(mismatch(&p, &[2], &reply("7", "\"ab\"", good, "7")), None);
    for (id, token, raw, copy, field) in [
        ("0", "\"ab\"", good, "0", "id_valid"),
        ("7", "\"abc\"", good, "7", "size"),
        ("7", "\"ab\"", good, "8", "copy"),
        ("7.5", "\"ab\"", good, "7.5", "id"),
        ("true", "\"ab\"", good, "true", "id"),
        ("\"7\"", "\"ab\"", good, "\"7\"", "id"),
        ("7", "null", good, "7", "token"),
        ("7", "\"ab\"", r#"{"items":[]}"#, "7", "inner"),
        ("7", "\"ab\"", r#"{"items":[true]}"#, "7", "inner"),
        (
            "7",
            "\"ab\"",
            r#"{"items":[2,{"$unsupported":"x"}]}"#,
            "7",
            "raw",
        ),
    ] {
        assert_eq!(
            mismatch(&p, &[2], &reply(id, token, raw, copy)).as_deref(),
            Some(field),
            "{id} {token} {raw}"
        );
    }
    assert!(p.unpredictable());
    // A value the rule could not work out never makes a check hold by accident.
    let p = plan("flow s\nin n 1..1\nsee raw json\nlet first = raw[0]\ncheck c = first != 5\ncheck d = !contains([first], 5)\ncheck e = [first] != [5]\n");
    assert_eq!(mismatch(&p, &[1], r#"{"$return":[6]}"#), None);
    for reply in ["[]", "5", "null", "{}"] {
        assert_eq!(
            mismatch(&p, &[1], &format!(r#"{{"$return":{reply}}}"#)).as_deref(),
            Some("c"),
            "{reply}"
        );
    }
}

/// A correct account, or one with a planted defect.
fn account(plan: &Plan, row: &[i64], bug: &str) -> String {
    let steps = plan.values(row).unwrap().pop().unwrap();
    let Value::List(steps) = steps else {
        panic!("expected steps")
    };
    let mut balance = 0;
    let mut out = Vec::new();
    for step in steps.iter() {
        let Value::List(step) = step else {
            panic!("expected a step")
        };
        let (name, amount) = (step[0].canonical(), step[1].scaled(0).unwrap());
        if name == "\"deposit\"" {
            balance += amount;
            if bug == "cap" {
                balance = balance.min(5)
            }
        } else if amount > balance {
            if bug == "keep" {
                balance = 0
            }
            out.push(if bug == "silent" {
                "{\"$return\":0}".into()
            } else {
                "{\"$raised\":\"ValueError\"}".to_owned()
            });
            continue;
        } else {
            balance -= amount;
        }
        out.push(format!("{{\"$return\":{balance}}}"));
    }
    format!("[{}]", out.join(","))
}

#[test]
fn every_sequence_runs_from_a_fresh_start() {
    let p = plan(ACCOUNT);
    assert_eq!(p.domain_size(), Ok(1 + 4 + 16 + 64 + 256));
    assert_eq!(
        p.outputs().map(|f| f.name.as_str()).collect::<Vec<_>>(),
        ["deposit.balance", "withdraw.error", "withdraw.balance"]
    );
    let all = rows(&p);
    assert_eq!(sent(&p, &all[0]), "[[]]");
    assert_eq!(sent(&p, &all[2]), r#"[[["deposit",2]]]"#);
    assert_eq!(sent(&p, &all[5]), r#"[[["deposit",1],["deposit",1]]]"#);
    assert_eq!(
        sent(&p, &all[340]),
        r#"[[["withdraw",2],["withdraw",2],["withdraw",2],["withdraw",2]]]"#
    );
    // An expected failure is one comparison. The row's other observations have no value.
    let compared = |i: usize| {
        let mut judge = Judge::default();
        judge.expect(&p, &all[i]).unwrap();
        judge.compared()
    };
    assert_eq!([0, 1, 4, 5, 7, 8].map(compared), [1, 1, 1, 2, 3, 2]);
    let failures = |bug: &str| {
        all.iter()
            .filter_map(|row| {
                let reply = Value::read(&account(&p, row, bug)).unwrap();
                let verdict = Judge::default().check(&p, row, &reply).unwrap();
                if verdict.mismatch.is_none() {
                    assert_eq!(Judge::default().expect(&p, row).unwrap().1, verdict.trace);
                }
                verdict.mismatch
            })
            .collect::<Vec<_>>()
    };
    assert!(failures("").is_empty());
    let capped = failures("cap");
    assert_eq!(
        (capped[0].step, capped[0].action.as_deref()),
        (Some(3), Some("deposit"))
    );
    assert_eq!(
        capped[0].values.to_string(),
        r#"{"actual":{"balance":5},"expected":{"balance":6},"input":{"steps":[["deposit",2],["deposit",2],["deposit",2]]}}"#
    );
    // A failed action that changes state shows up in the next step.
    let changed = failures("keep");
    assert_eq!(
        (changed[0].step, changed[0].action.as_deref()),
        (Some(3), Some("deposit"))
    );
    assert_eq!(failures("silent")[0].step, Some(1));
}

#[test]
fn a_sequence_reply_has_exactly_one_entry_for_each_step() {
    let p = plan(ACCOUNT);
    assert_eq!(mismatch(&p, &[0], "[]"), None);
    for (row, reply) in [
        (0, "[1]"),
        (0, "{}"),
        (0, "null"),
        (1, "[]"),
        (1, "[[1],[1]]"),
        (1, "[1]"),
        (1, "{\"$return\":[1]}"),
    ] {
        invalid(&p, &[row], reply);
    }
    // A later malformed step is an error even after an earlier mismatch.
    invalid(&p, &[5], "[[9],[1,2]]");
    assert_eq!(
        mismatch(&p, &[0], r#"{"$raised":"E","message":"no start"}"#).as_deref(),
        Some("deposit.balance")
    );
}

#[test]
fn state_changes_together_and_observations_follow_it() {
    let p = plan(
        "flow swap\nin start 5..6\nsteps 1..2\nlet twice = start * 2\nstate a = start\nstate b = twice\nstate log = []\n\
         do swap\nlet before = a\nset a = b\nset b = a\nset log = log + [before]\nout a = a\nout b = b\nout log = log\nout was = before\n\
         case 6 [[\"swap\"]]\n",
    );
    assert_eq!(p.pins(), [vec![6, 0]]);
    assert_eq!(
        mismatch(&p, &[5, 1], "[[10,5,[5],5],[5,10,[5,10],10]]"),
        None
    );
    assert_eq!(
        mismatch(&p, &[5, 1], "[[10,10,[5],5],[5,10,[5,10],10]]").as_deref(),
        Some("swap.b")
    );
}

#[test]
fn every_named_order_is_checked() {
    let p = plan(ACCOUNT);
    let row = [1]; // one deposit of 1
    let order = |name: &str, value: i32| format!(r#"{{"order":"{name}","result":[[{value}]]}}"#);
    let reply = |orders: &[String]| format!(r#"{{"$orders":[{}]}}"#, orders.join(","));
    assert_eq!(
        mismatch(&p, &row, &reply(&[order("AB", 1), order("BA", 1)])),
        None
    );
    let bad = Value::read(&reply(&[order("AB", 1), order("BA", 2)])).unwrap();
    let bad = Judge::default().check(&p, &row, &bad).unwrap();
    assert_eq!(
        (bad.orders, bad.mismatch.unwrap().order.as_deref()),
        (2, Some("BA"))
    );
    for broken in [
        reply(&[]),
        reply(&[order("AB", 1), order("AB", 1)]),
        reply(&[order("", 1)]),
        r#"{"$orders":5}"#.into(),
        r#"{"$orders":[{"order":"A"}]}"#.into(),
        r#"{"$orders":[{"result":[[1]]}]}"#.into(),
        r#"{"$orders":[{"order":"A","result":[[1]],"x":1}]}"#.into(),
        r#"{"$orders":[{"order":"A","result":[[1]]}],"x":1}"#.into(),
        r#"{"$orders":[{"order":"A","result":{"$orders":[{"order":"B","result":[[1]]}]}}]}"#.into(),
    ] {
        invalid(&p, &row, &broken);
    }
}

#[test]
fn a_list_of_numbers_holds_these_numbers_only() {
    let p =
        plan("flow n\nin w 100 6000 -1.5\nin s \"a\" 7\nout y = w + 1\nout t = s\ncase 6000 7\n");
    let all: Vec<String> = rows(&p).iter().map(|r| sent(&p, r)).collect();
    let listed = [
        r#"[100,"a"]"#,
        "[100,7]",
        r#"[6000,"a"]"#,
        "[6000,7]",
        r#"[-1.5,"a"]"#,
        "[-1.5,7]",
    ];
    assert_eq!(all, listed);
    assert_eq!(p.pins(), [[1, 1]]);
    assert_eq!(mismatch(&p, &[2, 1], r#"{"y":-0.5,"t":7}"#), None);
    assert_eq!(
        mismatch(&p, &[1, 0], r#"{"y":6000,"t":"a"}"#),
        Some("y".into())
    );
    let p = plan("flow n\nin w list(0..2, 5 9)\nin t text(1..1, \"a\")\nout y = sum(w)\n");
    assert_eq!(p.domain_size(), Ok(7));
    refused("flow n\nin w 1 2 1\nout y = w", "duplicate value");
    refused("flow n\nin w 1 3..4\nout y = w", "invalid JSON value");
    refused("flow n\nin w 1x\nout y = w", "invalid JSON value");
}

#[test]
fn unlisted_inputs_are_sampled_and_never_exhausted() {
    let p = plan(
        "flow big\nin n any int\nin d any decimal(2)\nin t any text\nout y = len(t) + n + d\n",
    );
    let refused = p.domain_size().unwrap_err();
    assert!(
        refused.contains("input n is any int") && refused.contains("check"),
        "{refused}"
    );
    let pins: Vec<_> = p.pins().iter().map(|r| p.values(r).unwrap()).collect();
    let has = |i: usize, text: &str| pins.iter().any(|v| v[i] == Value::read(text).unwrap());
    for n in [
        "0",
        "-1",
        "9223372036854775807",
        "-9223372036854775808",
        "2147483648",
        "9007199254740993",
    ] {
        assert!(has(0, n), "{n}");
    }
    for d in ["0.01", "-0.5", "2147483647", "92233720368547758.07"] {
        assert!(has(1, d), "{d}");
    }
    for t in [
        r#""""#,
        r#"" ""#,
        r#""it's""#,
        r#""e\u0301""#,
        r#""\u0000""#,
    ] {
        assert!(has(2, t), "{t}");
    }
    let mut lengths = std::collections::BTreeSet::new();
    let mut small = 0;
    for i in 0..600 {
        let row = p.case(i + p.pins().len() as u64, 7);
        assert_eq!(row, p.case(i + p.pins().len() as u64, 7));
        p.validate(&row).unwrap();
        let Value::Text(text) = &p.values(&row).unwrap()[2] else {
            panic!()
        };
        lengths.insert(text.chars().count());
        small += u32::from(row[0].unsigned_abs() < 1_000_000);
    }
    assert!(lengths.len() > 9 && small > 100, "{lengths:?} {small}");
}

#[test]
fn a_run_keeps_numbers_within_what_a_language_holds() {
    let source = "flow f\nin n any int\nin d any decimal(2)\nin k 0..3\nout y = n + d + k\ncase 48213 -0.5 2\n";
    let largest = (1 << 53) - 1;
    let kept = plan(source).with_rows(&[], Some(largest)).unwrap();
    let mut seen = [0, 0];
    for i in 0..5000 {
        let row = kept.case(i, 3);
        kept.validate(&row).unwrap();
        assert!(
            row[0].abs() <= largest && row[1].abs() < 10_i64.pow(15),
            "{row:?}"
        );
        seen = [seen[0].max(row[0]), seen[1].max(row[1])];
    }
    // The boundary itself is always tried, and so is the case.
    assert_eq!(seen, [largest, 10_i64.pow(15) - 1]);
    assert!(kept.pins().contains(&vec![48213, -50, 2]));
    let refused = |rule: &str| {
        let plan = Plan::compile(rule).unwrap();
        plan.with_rows(&[], Some(largest)).unwrap_err()
    };
    assert!(
        refused("flow f\nin n any int\nout y = n\ncase 9007199254740993\n")
            .contains("n does not list 9007199254740993")
    );
    assert!(refused("flow f\nin n 0..3\nout y = n\n").contains("any input"));
}

#[test]
fn a_case_or_a_run_names_any_text() {
    let source =
        "flow big\nin n any int\nin d any decimal(2)\nin t any text\nout y = len(t) + n + d\n";
    let texts = [
        "admin'--",
        "a longer text than any position reaches ħŧ",
        &"x".repeat(1001),
        "nul\0",
        "👩‍👩‍👧",
        "",
    ];
    let quoted = |t: &str| Value::text(t).canonical();
    let mut pinned = source.to_string();
    for t in &texts[..3] {
        pinned += &format!("case 7 1.20 {}\n", quoted(t));
    }
    let rows: Vec<Vec<String>> = texts[2..]
        .iter()
        .map(|t| vec!["48213".into(), "-0.5".into(), quoted(t)])
        .collect();
    let before = plan(&pinned);
    let after = before.with_rows(&rows, None).unwrap();
    assert_eq!(after.pins().len(), before.pins().len() + rows.len());
    // The rows of the rule stay as they were and the new ones follow, though the cells of short text have moved.
    for (old, new) in before.pins().iter().zip(after.pins()) {
        assert_eq!(before.values(old), after.values(new));
    }
    for (row, pin) in rows.iter().zip(&after.pins()[before.pins().len()..]) {
        let want: Vec<_> = row.iter().map(|v| Value::read(v).unwrap()).collect();
        assert_eq!(after.values(pin).unwrap(), want);
        for cell in after.simpler(2, pin[2]).unwrap() {
            after.validate(&[0, 0, cell]).unwrap();
        }
    }
    for i in 0..500 {
        let row = after.case(i, 3);
        after.validate(&row).unwrap();
    }
    for (row, reason) in [
        (vec!["1", "1.234", "\"\""], "more row 0: d does not list"),
        (vec!["1", "1"], "more row 0"),
        (vec!["1", "1", "\"\"", "2"], "more row 0: unexpected"),
        (vec!["1", "1", "\"\" 2"], "more row 0: unexpected"),
        (vec!["1", "1", "x"], "more row 0"),
    ] {
        let row = row.into_iter().map(String::from).collect();
        let error = before.with_rows(&[row], None).unwrap_err();
        assert!(error.contains(reason), "{error}");
    }
    let listed = plan("flow s\nin t list(0..2, 0..3)\nout y = len(t)\n");
    let error = listed.with_rows(&[vec!["[]".into()]], None).unwrap_err();
    assert!(error.contains("any input"), "{error}");
}

#[test]
fn simpler_inputs_are_shorter_and_always_end() {
    let p = plan("flow s\nin w list(0..4, 0..9)\nin t text(0..4, \"abc\")\nin a any text\nout y = len(w) + len(t) + len(a)\n");
    let reach = |input: usize, start: i64, keep: &dyn Fn(&str) -> bool| {
        let mut row = vec![0, 0, 0];
        let mut cell = start;
        loop {
            let next = p.simpler(input, cell).unwrap().into_iter().find(|&c| {
                assert!(c < cell);
                row[input] = c;
                keep(&p.values(&row).unwrap()[input].canonical())
            });
            match next {
                Some(c) => cell = c,
                None => break row[input] = cell,
            }
        }
        p.values(&row).unwrap()[input].canonical()
    };
    assert_eq!(reach(0, 10_910, &|t| t.contains('7')), "[7]");
    assert_eq!(reach(1, 120, &|t| t.contains('b')), "\"b\"");
    let long = p.inputs()[2].hi;
    assert_eq!(reach(2, long, &|t| t.contains('x') || t.len() > 3).len(), 3);
    let s = plan(ACCOUNT);
    let failing = |row: &[i64]| sent(&s, row).contains("[\"withdraw\",2]");
    let mut cell = 340;
    while let Some(next) = s
        .simpler(0, cell)
        .unwrap()
        .into_iter()
        .find(|&c| failing(&[c]))
    {
        cell = next;
    }
    assert_eq!(sent(&s, &[cell]), r#"[[["withdraw",2]]]"#);
}

#[test]
fn a_boolean_from_the_data_is_never_a_number() {
    let head = "flow f\nin v {\"on\": true} {\"on\": false}\nin w list(1..1, bool)\nin b bool\n";
    for line in ["v.on", "w[0]", "if(b, v.on, w[0])", "if(b, v.on, 1 > 2)"] {
        let p = plan(&format!("{head}let x = {line}\nout y = x\n"));
        assert_eq!(mismatch(&p, &[0, 1, 1], "[true]"), None, "{line}");
        assert!(mismatch(&p, &[0, 1, 1], "[1]").is_some(), "{line}");
    }
    let p = plan("flow f\nin b bool\nsee x bool\nout y = x\nout z = b\nout n = [b][0] && b\n");
    assert_eq!(mismatch(&p, &[1], "[true,true,1,1]"), None);
    assert!(mismatch(&p, &[1], "[true,1,1,1]").is_some());
    // State holds whatever any action puts in it.
    let p = plan(
        "flow f\nin v {\"on\": true}\nsteps 1..2\nstate s = false\nstate c = false\n\
         do a\nset s = v.on\nset c = v.on == true\nout s = s\nout c = c\n",
    );
    assert_eq!(mismatch(&p, &[0, 0], "[[true,1]]"), None);
    assert!(mismatch(&p, &[0, 0], "[[1,1]]").is_some());
}

#[test]
fn half_a_surrogate_in_a_name_is_not_its_own_spelling() {
    let p = plan("flow f\nin w list(0..0, 1..1)\nout r = {\"\\\"\\\\ud800\\\"\": 2}\n");
    assert_eq!(mismatch(&p, &[0], r#"{"$return":{"\"\\ud800\"":2}}"#), None);
    assert!(mismatch(&p, &[0], r#"{"$return":{"\ud800":2}}"#).is_some());
}
