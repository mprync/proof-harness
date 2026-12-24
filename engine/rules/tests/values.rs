//! The exact JSON reader agrees with JSON, and refuses what it cannot represent.
use proof_harness_rules::{canonical, Kind, Value};

#[test]
fn a_repeated_name_is_refused_at_any_depth() {
    for text in [
        r#"{"y":"b","y":"a"}"#,
        r#"[{"a":2,"a":1}]"#,
        r#"{"x":[{"b":{"a":1,"\u0061":1}}]}"#,
    ] {
        assert!(
            canonical(text).unwrap_err().contains("repeats the name"),
            "{text}"
        );
    }
    assert!(canonical(r#"[{"a":2},{"a":1}]"#).is_ok());
}

#[test]
fn exponents_move_the_decimal_point_and_never_round() {
    let money = Kind::Decimal(2);
    for (text, cell) in [
        ("15e-1", Some(150)),
        ("1.5E0", Some(150)),
        ("1.0E7", Some(1_000_000_000)),
        ("-1250e-3", Some(-125)),
        ("0e9", Some(0)),
        ("1e-3", None),
        ("0.1000000000000000055", None),
        ("1e99999999999999999999", None),
        ("1e400", None),
        ("1e", None),
        ("e1", None),
        ("1.e1", None),
        ("", None),
        ("0x1", None),
        ("NaN", None),
    ] {
        assert_eq!(money.scaled(text), cell, "{text}");
    }
    assert_eq!(Kind::Decimal(7).scaled("1e-7"), Some(1));
    assert_eq!(Kind::Int.scaled("9.223372036854775807e18"), Some(i64::MAX));
    assert_eq!(Kind::Int.scaled("-9223372036854775808"), Some(i64::MIN));
    assert_eq!(Kind::Int.scaled("9223372036854775808"), None);
    assert_eq!(Kind::Int.scaled("5e-1"), None);
}

#[test]
fn one_number_has_one_spelling() {
    let numbers = [
        "0",
        "-0",
        "0.0",
        "1",
        "1.0",
        "10e-1",
        "100",
        "1e2",
        "0.01",
        "1e-2",
        "123.4500",
        "1e38",
        "1e39",
        "10e38",
        "1e40",
        "1e-38",
        "1e-39",
        "10e-40",
        "170141183460469231731687303715884105727",
        "170141183460469231731687303715884105728",
        "1.70141183460469231731687303715884105728e38",
        "0.30000000000000004",
        "1e500",
        "10e499",
        "-1e500",
        "1234567890123456789.0123456789",
    ];
    // Compare every pair with arithmetic on whole numbers written out in full.
    let digits = |text: &str| -> (bool, String) {
        let (sign, rest) = text.strip_prefix('-').map_or((false, text), |r| (true, r));
        let (number, power) = rest.split_once('e').unwrap_or((rest, "0"));
        let (whole, part) = number.split_once('.').unwrap_or((number, ""));
        let shift = 600 + power.parse::<i32>().unwrap() - part.len() as i32;
        let all = format!("{whole}{part}{}", "0".repeat(shift as usize));
        let all = all.trim_start_matches('0').to_owned();
        (sign && !all.is_empty(), all)
    };
    for a in numbers {
        for b in numbers {
            let same = digits(a) == digits(b);
            assert_eq!(canonical(a) == canonical(b), same, "{a} {b}");
            assert_eq!(Value::read(a) == Value::read(b), same, "{a} {b}");
        }
        assert_eq!(canonical(&canonical(a).unwrap()), canonical(a));
    }
}

#[test]
fn the_reader_accepts_exactly_json() {
    let pieces = [
        "",
        "null",
        "true",
        "nul",
        "0",
        "-",
        "-0",
        "01",
        "1.",
        ".5",
        "1e+5",
        "1e",
        "+1",
        "1-2",
        "\"a\"",
        "\"\\u00e9\\n\"",
        "\"\\x\"",
        "\"\u{1}\"",
        "\"a",
        "\"\\\"",
        "\"\\",
        "[]",
        "[1,]",
        "[,1]",
        "[1 2]",
        "{}",
        "{\"a\":1}",
        "{\"a\" 1}",
        "{\"a\":}",
        "{a:1}",
        "{\"a\":1,}",
        "[",
        "{",
        "]",
        "\"é👍\"",
        "\"\\ud83d\\udc4d\"",
        " [ 1 , { \"b\" : [ ] } ] ",
        "tru",
        "truex",
        "1x",
        "\u{a0}1",
        "NaN",
    ];
    for piece in pieces {
        for text in [
            piece.to_owned(),
            format!("[{piece}]"),
            format!("{{\"k\":{piece}}}"),
            format!("{piece} {piece}"),
        ] {
            let theirs = serde_json::from_str::<serde_json::Value>(&text);
            assert_eq!(canonical(&text).is_ok(), theirs.is_ok(), "{text:?}");
            if let Ok(theirs) = theirs {
                let ours = serde_json::from_str::<serde_json::Value>(&canonical(&text).unwrap());
                assert_eq!(
                    canonical(&theirs.to_string()),
                    canonical(&ours.unwrap().to_string())
                );
            }
        }
    }
    assert!(canonical(&"[".repeat(100_000)).is_err());
}

#[test]
fn an_unsupported_value_equals_nothing_not_even_itself() {
    let marked = Value::read(r#"[{"$unsupported":"NaN"}]"#).unwrap();
    assert!(marked.unsupported());
    assert_ne!(marked, marked.clone());
    // Half of a surrogate pair is JSON, but no text.
    let half = Value::read(r#""\ud800""#).unwrap();
    assert!(half.unsupported());
    assert_ne!(half, half.clone());
}
