use proof_harness_rules::Plan;

#[test]
fn selections_and_logical_tests_normalise_only_booleans() {
    let plan = Plan::compile(
        "flow flags
         in x -9223372036854775808..9223372036854775807
         in y -9223372036854775808..9223372036854775807
         let low = -9223372036854775808
         out left = if(x,y,9223372036854775807)
         out right = if(y,low,x)
         out both = x && y
         out either = x || y
         out test = x && y < 0
         out other = x || y == 2
         out not_y = x && !y
         out mask = x & y
         out bits = x | y
         out prior = if(both,left,right)",
    )
    .unwrap();
    let mut eval = plan.evaluator();
    let values = [i64::MIN, -3, 0, 2, i64::MAX];
    for x in values {
        for y in values {
            let left = if x != 0 { y } else { i64::MAX };
            let right = if y != 0 { i64::MIN } else { x };
            let both = x != 0 && y != 0;
            let expected = [
                left,
                right,
                both as i64,
                (x != 0 || y != 0) as i64,
                (x != 0 && y < 0) as i64,
                (x != 0 || y == 2) as i64,
                (x != 0 && y == 0) as i64,
                x & y,
                x | y,
                if both { left } else { right },
            ];
            assert_eq!(eval.evaluate(&[x, y]).unwrap(), expected, "{x}, {y}");
        }
    }
}

#[test]
fn alternating_lazy_paths_recover_after_errors_on_the_original_lines() {
    let plan = Plan::compile(
        "flow guarded
         in arm 0..4
         in x -9223372036854775808..9223372036854775807
         out choice = if(arm == 1, x + 1, if(arm == 2, -x, 17))
         out both = arm == 3 && 42 / x > 0
         out either = arm != 4 || x % -1
         out reused = if(arm, 17, 42)",
    )
    .unwrap();
    let mut eval = plan.evaluator();
    for (arm, x, line, op) in [
        (1, i64::MAX, 4, "Add"),
        (2, i64::MIN, 4, "Neg"),
        (3, 0, 5, "Div"),
        (4, i64::MIN, 6, "Rem"),
    ] {
        assert_eq!(eval.evaluate(&[0, x]).unwrap(), [17, 0, 1, 42]);
        let err = eval.evaluate(&[arm, x]).unwrap_err();
        assert!(
            err.starts_with(&format!("line {line}: invalid or overflowing {op} (")),
            "{err}"
        );
        assert_eq!(eval.evaluate(&[3, 2]).unwrap(), [17, 1, 1, 17]);
        assert_eq!(eval.evaluate(&[4, 2]).unwrap(), [17, 0, 0, 17]);
        assert_eq!(eval.evaluate(&[2, -5]).unwrap(), [5, 0, 1, 17]);
        assert_eq!(eval.evaluate(&[1, 8]).unwrap(), [9, 0, 1, 17]);
    }
}

#[test]
fn unselected_arms_still_require_valid_names_but_skip_arithmetic() {
    for expr in ["if(0,bad,x)", "if(1,x,bad)", "0 && bad", "1 || bad"] {
        let source = format!("flow check\nin x 0..1\nout value = {expr}");
        assert_eq!(
            Plan::compile(&source).unwrap_err(),
            "line 3: unknown value \"bad\""
        );
    }
    let plan = Plan::compile(
        "flow lazy
         in x 0..1
         out a = if(0, 1/0, x)
         out b = if(1, x, 9223372036854775807 * 2)
         out c = 0 && even(x, 0)
         out d = 1 || (-9223372036854775808 / -1)",
    )
    .unwrap();
    assert_eq!(plan.evaluate(&[1]).unwrap(), [1, 1, 0, 1]);
}

#[test]
fn nearest_even_handles_extreme_remainders_and_signed_ties() {
    let plan = Plan::compile(
        "flow round
         in n -9223372036854775808..9223372036854775807
         in d -9223372036854775808..9223372036854775807
         out rounded = even(n,d)",
    )
    .unwrap();
    let mut eval = plan.evaluator();
    for (n, d, expected) in [
        (i64::MIN, 1, i64::MIN),
        (i64::MAX, 1, i64::MAX),
        (i64::MAX - 1, i64::MAX, 1),
        (i64::MIN + 2, i64::MAX, -1),
        (i64::MAX, 2, 1_i64 << 62),
        (i64::MIN + 1, 2, -(1_i64 << 62)),
        (5, 2, 2),
        (-5, 2, -2),
    ] {
        assert_eq!(eval.evaluate(&[n, d]).unwrap(), [expected]);
    }
    for d in [0, -1, i64::MIN] {
        let err = eval.evaluate(&[i64::MIN, d]).unwrap_err();
        assert_eq!(
            err,
            format!("line 4: invalid or overflowing Even ({}, {d})", i64::MIN)
        );
    }
}

#[test]
fn output_order_includes_aliases_across_interleaved_definitions() {
    let plan = Plan::compile(
        "flow aliases
         in x -1..1
         let doubled = x * 2
         out first = doubled
         let changed = first + 1
         out copy = first
         out input = x
         out last = changed",
    )
    .unwrap();
    let names = plan.outputs().map(|f| f.name.as_str()).collect::<Vec<_>>();
    assert_eq!(names, ["first", "copy", "input", "last"]);
    let mut eval = plan.evaluator();
    assert_eq!(eval.evaluate(&[-1]).unwrap(), [-2, -2, -1, -1]);
    assert_eq!(eval.evaluate(&[1]).unwrap(), [2, 2, 1, 3]);
}
