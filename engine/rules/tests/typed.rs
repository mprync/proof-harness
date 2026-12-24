//! Text, booleans, exact decimals and expected errors.
use proof_harness_rules::{Kind, Plan};

fn plan(source: &str) -> Plan {
    Plan::compile(source).unwrap_or_else(|e| panic!("{e}\n{source}"))
}
fn refused(source: &str, reason: &str) {
    let error = Plan::compile(source).err().unwrap_or_default();
    assert!(
        error.contains(reason),
        "{error:?} lacks {reason:?}\n{source}"
    );
}
fn shown(plan: &Plan, input: &[i64]) -> Vec<String> {
    let cells = plan.evaluate(input).unwrap();
    let show = |(kind, cell): (Kind, i64)| match kind {
        Kind::Value => plan.symbol(cell).unwrap().to_owned(),
        kind => kind.number(cell),
    };
    plan.output_kinds().zip(cells).map(show).collect()
}

#[test]
fn listed_values_select_text_null_and_structures() {
    let p = plan(
        "flow label\nin status \"draft\" \"se#nt\" null {\"b\":1, \"a\":[2]}\nin urgent bool\n\
         out text = if(status == null, \"none\", if(urgent && status == \"se#nt\", \"Now\", status)) # why\n",
    );
    assert_eq!(p.domain_size().unwrap(), 8);
    assert!(p.typed());
    assert_eq!(shown(&p, &[0, 1]), ["\"draft\""]);
    assert_eq!(shown(&p, &[1, 1]), ["\"Now\""]);
    assert_eq!(shown(&p, &[2, 0]), ["\"none\""]);
    assert_eq!(shown(&p, &[3, 0]), ["{\"a\":[2],\"b\":1}"]);
}

#[test]
fn decimals_stay_exact_and_round_half_even() {
    let p = plan(
        "flow tax\nin price 0.00..2.50\nin rate -1..3\nlet gross = price * 0.075\n\
         out tax = round(gross, 2)\nout sum = price + 1\n",
    );
    assert_eq!(shown(&p, &[100, 0]), ["0.08", "2.00"]); // 0.075 rounds to even
    assert_eq!(shown(&p, &[60, 0]), ["0.04", "1.60"]); // 0.045
    assert_eq!(shown(&p, &[20, 0]), ["0.02", "1.20"]); // 0.015
    assert_eq!(Kind::Decimal(2).number(-5), "-0.05");
    assert_eq!(Kind::Decimal(2).scaled("0.30000000000000004"), None);
    assert_eq!(Kind::Decimal(2).scaled("1.5000"), Some(150));
    assert_eq!(Kind::Int.scaled("1e3"), Some(1000));
    assert_eq!(Kind::Int.scaled("1e-3"), None);
}

#[test]
fn an_expected_error_stops_before_any_result() {
    let p = plan(
        "flow debit\nin balance 0..3\nin amount 0..3\nfails amount == 0 \"ValueError\"\n\
         fails amount > balance \"Overdrawn\"\nout left = 6 / (balance - amount + 1)\n",
    );
    assert!(p.fails());
    assert_eq!(p.outputs().next().unwrap().name, "error");
    assert_eq!(shown(&p, &[3, 1]), ["null", "2"]);
    assert_eq!(shown(&p, &[3, 0]), ["\"ValueError\"", "0"]);
    // The division by zero after the failure is never evaluated.
    assert_eq!(shown(&p, &[1, 2]), ["\"Overdrawn\"", "0"]);
    let mut eval = p.evaluator();
    for (row, compared) in [([3, 1], 2), ([3, 0], 1), ([1, 2], 1), ([3, 1], 2)] {
        eval.evaluate(&row).unwrap();
        assert_eq!(eval.compared(), compared, "{row:?}");
    }
}

#[test]
fn cases_use_the_notation_of_each_input() {
    let p = plan(
        "flow x\nin s \"a b\" \"c\"\nin d 0.0..1.5\nin b bool\ncase \"c\" 1.5 true\nout y = d\n",
    );
    assert_eq!(p.pins(), [vec![1, 15, 1]]);
    refused(
        "flow x\nin s \"a\"\ncase \"z\"\nout y = 1\n",
        "does not list",
    );
}

#[test]
fn mixed_kinds_are_refused() {
    let head = "flow x\nin s \"a\" \"b\"\nin n 0..2\nin d 0.0..1.0\nin b bool\n";
    for rule in [
        "out y = s + 1",
        "out y = s < s",
        "out y = if(b, s, n)",
        "out y = s == n",
        "out y = if(s, 1, 2)",
        "out y = n / d",
    ] {
        assert!(Plan::compile(&format!("{head}{rule}\n")).is_err(), "{rule}");
    }
    refused(&format!("{head}out y = n\nfails b \"E\"\n"), "before");
}

#[test]
fn enumeration_can_start_anywhere() {
    let p = plan("flow x\nin a -1..2\nin b 3..5\nin c 0..1\nout y = a\n");
    let mut all = p.enumerate().unwrap();
    for start in 0..24 {
        let row = all.next_row().unwrap().to_vec();
        let mut some = p.enumerate_from(start).unwrap();
        assert_eq!(some.next_row().unwrap(), row);
        for _ in start + 1..24 {
            some.next_row().unwrap();
        }
        assert!(some.next_row().is_none());
    }
    assert!(p.enumerate_from(24).unwrap().next_row().is_none());
}

#[test]
fn structured_numbers_are_compared_exactly() {
    let same = |a: &str, b: &str| {
        proof_harness_rules::canonical(a).unwrap() == proof_harness_rules::canonical(b).unwrap()
    };
    for (a, b) in [
        ("[1.50, -0.0, 1e2]", "[1.5,0,100.0]"),
        ("[0.05, 12e-4]", "[5e-2,0.00120]"),
        (
            r#"{"b": 1, "a": {"$decimal": "2.50"}}"#,
            r#"{"a":2.5,"b":1}"#,
        ),
        ("[1e500]", "[10e499]"),
    ] {
        assert!(same(a, b), "{a} {b}");
    }
    for (a, b) in [
        ("[0.1]", "[0.1000000000000000055]"),
        ("[36893488147419103232]", "[36893488147419103233]"),
        ("[1]", "[true]"),
        ("[1]", r#"["1"]"#),
        ("[1]", "[-1]"),
        ("[0.01]", "[0.1]"),
        (r#"{"$decimal":"x"}"#, r#""x""#),
    ] {
        assert!(!same(a, b), "{a} {b}");
    }
}

#[test]
fn a_bare_flag_is_true_or_false_and_a_comparison_stays_a_number() {
    let p = plan(
        "flow f\nin n 0..1\nout a = true\nout b = false\nout c = n == 1\nout d bool = n == 1\n",
    );
    assert_eq!(
        p.output_kinds().collect::<Vec<_>>(),
        [Kind::Bool, Kind::Bool, Kind::Int, Kind::Bool]
    );
    assert!(p.typed());
}
