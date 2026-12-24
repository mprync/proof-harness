//! Two sequences of calls at once: every reply must fit one order of the rule's own calls.
use proof_harness_rules::{Judge, Plan, Schedules, Tried, Value, Verdict};

const ACCOUNT: &str = "flow account
in opening 0..5
steps 0..2
threads 2
state balance = opening
do deposit amount 1..3
  set balance = balance + amount
  out balance = balance
do withdraw amount 1..3
  fails amount > balance \"ShortError\"
  set balance = balance - amount
  out balance = balance
do read
  out balance = balance
";

fn plan(source: &str) -> Plan {
    Plan::compile(source).unwrap_or_else(|e| panic!("{e}\n{source}"))
}
fn refused(source: &str, reason: &str) {
    let error = Plan::compile(source).err().unwrap_or_default();
    assert!(error.contains(reason), "{error:?} lacks {reason:?}");
}
/// The row for an opening balance and the steps of each caller.
fn row(plan: &Plan, opening: i64, a: &str, b: &str) -> Vec<i64> {
    let source = format!("{ACCOUNT}case {opening} {a} {b}\n");
    let pinned = Plan::compile(&source).unwrap_or_else(|e| panic!("{e}"));
    let row = pinned.pins()[0].to_vec();
    plan.validate(&row).unwrap();
    row
}
fn check(plan: &Plan, row: &[i64], reply: &str) -> Result<Verdict, String> {
    Judge::default().check(plan, row, &Value::read(reply).unwrap())
}
/// Judge one schedule of deposit 1 beside deposit 2, from an opening balance of 0.
fn pair(history: &str, a: &str, b: &str, after: &str) -> Verdict {
    let p = plan(ACCOUNT);
    let row = row(&p, 0, r#"[["deposit",1]]"#, r#"[["deposit",2]]"#);
    let reply = format!(
        r#"{{"$threads":{{"switches":2,"schedules":[{{"order":"s","times":2,"history":"{history}","replies":[[{a}],[{b}]],"after":[[{after}]]}}]}}}}"#
    );
    check(&p, &row, &reply).unwrap()
}

const NONE: Schedules = Schedules {
    count: 0,
    switches: None,
    stops: None,
    pairs: None,
    starts: None,
};

#[test]
fn a_sample_says_how_much_it_tried() {
    let p = plan(ACCOUNT);
    let row = row(&p, 0, "[]", "[]");
    let reply = |head: &str| {
        let one = r#"{"order":"s","history":"","replies":[[],[]],"after":[[0]]}"#;
        format!(r#"{{"$threads":{{{head},"schedules":[{one}]}}}}"#)
    };
    let said = |tried: &str| {
        check(
            &p,
            &row,
            &reply(&format!(r#""sampled":true,"tried":{tried}"#)),
        )
    };
    let found = said(r#"{"stops":[3,3],"pairs":[250,900]}"#)
        .unwrap()
        .schedules
        .unwrap();
    let pairs = Some(Tried {
        tried: 250,
        of: 900,
    });
    assert_eq!(
        (found.stops, found.pairs, found.starts),
        (Some(Tried { tried: 3, of: 3 }), pairs, None)
    );
    let both = Schedules::join(Some(found), Some(found)).unwrap();
    assert_eq!(
        (both.count, both.pairs),
        (
            2,
            Some(Tried {
                tried: 500,
                of: 1800
            })
        )
    );
    for wrong in [
        "[]",
        r#"{"stops":[4,3]}"#,
        r#"{"stops":3}"#,
        r#"{"other":[1,1]}"#,
        r#"{"stops":[1,1,1]}"#,
        r#"{"stops":[-1,1]}"#,
    ] {
        assert!(said(wrong).is_err(), "{wrong}");
    }
    assert!(check(&p, &row, &reply(r#""switches":2,"tried":{"stops":[1,1]}"#)).is_err());
}

#[test]
fn a_rule_gives_each_caller_its_own_sequence() {
    let p = plan(ACCOUNT);
    assert!(p.threads() && p.sequence());
    let names: Vec<_> = p.inputs().iter().map(|d| d.name.as_str()).collect();
    assert_eq!(names, ["opening", "thread A", "thread B"]);
    assert_eq!(p.domain_size().unwrap(), 6 * 57 * 57);
    let row = row(&p, 4, r#"[["deposit",1],["read"]]"#, r#"[["withdraw",3]]"#);
    let mut sent = String::new();
    Value::List(p.values(&row).unwrap().into()).send(&mut sent);
    assert_eq!(sent, r#"[4,[["deposit",1],["read"]],[["withdraw",3]]]"#);
    let (expected, _) = Judge::default().expect(&p, &row).unwrap();
    assert_eq!(expected["B"][0]["balance"], 2);
    assert_eq!(expected["after"][0]["balance"], 2);
}

#[test]
fn a_reply_must_fit_one_order_of_the_calls() {
    for (history, a, b, after) in [
        ("AaBb", 1, 3, 3),
        ("BbAa", 3, 2, 3),
        ("ABab", 1, 3, 3),
        ("ABab", 3, 2, 3),
    ] {
        let verdict = pair(
            history,
            &format!("[{a}]"),
            &format!("[{b}]"),
            &after.to_string(),
        );
        assert!(verdict.mismatch.is_none(), "{history} {a} {b}");
        assert_eq!(
            verdict.schedules,
            Some(Schedules {
                count: 2,
                switches: Some(2),
                ..NONE
            })
        );
    }
    // A finished before B began, so B cannot have come first.
    let found = pair("AaBb", "[3]", "[2]", "3").mismatch.unwrap();
    assert_eq!((found.thread.as_deref(), found.step), (Some("A"), Some(1)));
    assert_eq!(found.order.as_deref(), Some("s"));
}

#[test]
fn a_lost_update_shows_in_the_replies_or_in_the_read_after_them() {
    // Both saw 0. The second write wins.
    let found = pair("ABab", "[1]", "[2]", "2").mismatch.unwrap();
    assert_eq!((found.thread.as_deref(), found.step), (Some("B"), Some(1)));
    assert_eq!(found.values["expected"]["balance"], 3);
    assert_eq!(found.values["actual"]["balance"], 2);
    assert_eq!(found.values["returned"]["A"][0][0], 1);
    // Correct replies over a lost write.
    let found = pair("ABab", "[1]", "[3]", "2").mismatch.unwrap();
    assert_eq!((found.thread, found.step), (None, None));
    assert_eq!(found.action.as_deref(), Some("read"));
    assert_eq!(found.values["expected"]["balance"], 3);
}

#[test]
fn an_expected_error_depends_on_the_order_too() {
    let p = plan(ACCOUNT);
    let row = row(&p, 3, r#"[["withdraw",3]]"#, r#"[["withdraw",2]]"#);
    let reply = |a: &str, b: &str, after: i64| {
        format!(
            r#"{{"$threads":{{"sampled":true,"schedules":[{{"order":"s","history":"ABba","replies":[[{a}],[{b}]],"after":[[{after}]]}}]}}}}"#
        )
    };
    let short = r#"{"$raised":"ShortError"}"#;
    let good = check(&p, &row, &reply("[0]", short, 0)).unwrap();
    assert!(good.mismatch.is_none());
    assert_eq!(good.schedules, Some(Schedules { count: 1, ..NONE }));
    assert!(check(&p, &row, &reply(short, "[1]", 1))
        .unwrap()
        .mismatch
        .is_none());
    // The double spend: both passed the check.
    let spent = check(&p, &row, &reply("[0]", "[-2]", -2))
        .unwrap()
        .mismatch
        .unwrap();
    assert_eq!(spent.values["expected"]["error"], "ShortError");
    assert!(check(&p, &row, &reply(short, short, 3))
        .unwrap()
        .mismatch
        .is_some());
}

#[test]
fn a_deadlock_fails_by_name() {
    let p = plan(ACCOUNT);
    let row = row(&p, 0, r#"[["deposit",1]]"#, r#"[["deposit",2]]"#);
    let reply = r#"{"$threads":{"switches":2,"schedules":[
        {"order":"ok","history":"AaBb","replies":[[[1]],[[3]]],"after":[[3]]},
        {"order":"stuck","deadlock":"A waits for x, B waits for y"}]}}"#;
    let found = check(&p, &row, reply).unwrap().mismatch.unwrap();
    assert_eq!(found.order.as_deref(), Some("stuck"));
    assert_eq!(
        found.values["actual"]["end"],
        "deadlock: A waits for x, B waits for y"
    );
    let found = check(&p, &row, r#"{"$raised":"TypeError","message":"no"}"#).unwrap();
    assert_eq!(
        found.mismatch.unwrap().values["actual"]["start"],
        "raised TypeError: no"
    );
}

#[test]
fn a_data_race_fails_by_name() {
    let p = plan(ACCOUNT);
    let row = row(&p, 0, r#"[["deposit",1]]"#, r#"[["deposit",2]]"#);
    let reply = r#"{"$threads":{"sampled":true,"schedules":[
        {"order":"1","times":3,"race":"read at a.go:4, write at a.go:5"}]}}"#;
    let found = check(&p, &row, reply).unwrap().mismatch.unwrap();
    assert_eq!(found.values["expected"]["end"], "no data race");
    assert_eq!(
        found.values["actual"]["end"],
        "data race: read at a.go:4, write at a.go:5"
    );
}

#[test]
fn a_malformed_or_weaker_reply_is_an_error() {
    let p = plan(ACCOUNT);
    let row = row(&p, 0, r#"[["deposit",1]]"#, r#"[["deposit",2]]"#);
    let good = r#"{"order":"s","times":2,"history":"AaBb","replies":[[[1]],[[3]]],"after":[[3]]}"#;
    let whole = |head: &str, schedules: &str| {
        format!(r#"{{"$threads":{{{head},"schedules":[{schedules}]}}}}"#)
    };
    assert!(check(&p, &row, &whole(r#""switches":2"#, good)).is_ok());
    let mut broken = vec![
        whole(r#""switches":1"#, good),
        whole(r#""switches":3"#, good),
        whole(r#""sampled":false"#, good),
        whole(r#""switches":2,"sampled":true"#, good),
        whole(r#""switches":2"#, ""),
        whole(r#""sampled":true"#, ""),
        whole(r#""switches":2"#, &format!("{good},{good}")),
        // Only one schedule cannot be all of them.
        whole(r#""switches":2"#, &good.replace(r#""times":2,"#, "")),
        whole(r#""switches":2,"x":1"#, good),
        format!(r#"{{"$threads":{{"schedules":[{good}]}}}}"#),
        "[[[1]],[[3]]]".into(),
        "[]".into(),
        r#"{"$return":1}"#.into(),
        r#"{"$orders":[{"order":"AB","result":[[1]]}]}"#.into(),
    ];
    for (from, to) in [
        ("AaBb", "AaB"),
        ("AaBb", ""),
        ("AaBb", "AAab"),
        ("AaBb", "aABb"),
        ("AaBb", "AaBbAa"),
        ("AaBb", "AaCc"),
        ("AaBb", "AaB b"),
        (r#""times":2"#, r#""times":0"#),
        (r#""times":2"#, r#""times":"2""#),
        (r#""order":"s""#, r#""order":"""#),
        (r#"[[[1]],[[3]]]"#, r#"[[[1]]]"#),
        (r#"[[[1]],[[3]]]"#, r#"[[[1]],[]]"#),
        (r#"[[[1]],[[3]]]"#, r#"[[[1]],[[3,4]]]"#),
        (r#""after":[[3]]"#, r#""after":[]"#),
        (r#""after":[[3]]"#, r#""after":[[3]],"x":1"#),
    ] {
        let changed = good.replace(from, to);
        assert_ne!(changed, good);
        broken.push(whole(r#""switches":2"#, &changed));
    }
    for reply in broken {
        assert!(check(&p, &row, &reply).is_err(), "{reply}");
    }
}

#[test]
fn a_rule_must_make_the_final_state_visible() {
    let rule = |threads: &str, tail: &str| {
        format!("flow c\nsteps 1..1\n{threads}\nstate n = 0\ndo add\n  set n = n + 1\n  out n = n\n{tail}")
    };
    let read = "do read\n  out n = n\n";
    plan(&rule("threads 2", read));
    plan(&rule("threads 2 switches 3", read));
    plan(&rule(
        "threads 2",
        "do read\n  let twice = n * 2\n  out shown = twice\n",
    ));
    let needs = "needs an action that has no inputs";
    refused(&rule("threads 2", ""), needs);
    refused(&rule("threads 2", "do read x 1..2\n  out n = n\n"), needs);
    refused(&rule("threads 2", "do read\n  out ok = 1\n"), needs);
    for threads in [
        "threads",
        "threads 1",
        "threads 3",
        "threads 2 2",
        "threads 2 switches",
        "threads 2 switches 9",
        "threads 2 switches -1",
    ] {
        refused(&rule(threads, read), "expected threads 2");
    }
    refused(&rule("threads 2\nthreads 2", read), "declare threads once");
    refused("flow c\nthreads 2\nin x 1..2\nout y = x\n", "after steps");
    refused(
        &rule("threads 2", &format!("{read}threads 2\n")),
        "before actions",
    );
}

#[test]
fn long_sequences_do_not_repeat_failed_positions() {
    // Without a memory of failed positions this would try 40 choose 20 orders.
    let steps = format!("[{}]", vec![r#"["add"]"#; 20].join(","));
    let p = plan(&format!(
        "flow c\nsteps 0..20\nthreads 2\nstate n = 0\ndo add\n  set n = n + 1\n  out ok = 1\ndo read\n  out n = n\ncase {steps} {steps}\n"
    ));
    let replies = vec!["[1]"; 20].join(",");
    let reply = |after: u32| {
        format!(
            r#"{{"$threads":{{"sampled":true,"schedules":[{{"order":"s","history":"{}{}","replies":[[{replies}],[{replies}]],"after":[[{after}]]}}]}}}}"#,
            "AB".to_owned() + &"abAB".repeat(19),
            "ab"
        )
    };
    let row = p.pins()[0].to_vec();
    assert!(check(&p, &row, &reply(40)).unwrap().mismatch.is_none());
    assert!(check(&p, &row, &reply(39)).unwrap().mismatch.is_some());
}
