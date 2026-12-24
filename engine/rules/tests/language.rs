use proof_harness_rules::Plan;

fn unit(expr: &str, value: i64) -> Result<i64, String> {
    let plan = Plan::compile(&format!("flow calc\nin x -100..100\nout y = {expr}"))?;
    Ok(plan.evaluate(&[value])?[0])
}

#[test]
fn exact_rounding() {
    for n in -100..=100 {
        for d in 1..=16 {
            let exact = (n as f64 / d as f64).round_ties_even() as i64;
            assert_eq!(unit(&format!("even(x,{d})"), n).unwrap(), exact)
        }
    }
    assert!(unit("even(1,0)", 0).is_err());
    assert!(unit("even(1,-1)", 0).is_err());
    assert_eq!(unit("even(9007199254740995,2)", 0), Ok(4503599627370498));
}

#[test]
fn precedence_and_lazy_branches() {
    assert_eq!(unit("x+2*3-5%2", 7), Ok(12));
    assert_eq!(unit("if(x == 0, 9, 99/x)", 0), Ok(9));
    assert_eq!(unit("x != 0 && 1 / x", 0), Ok(0));
    assert_eq!(unit("x || 1 / (x-5)", 5), Ok(1));
    assert_eq!(unit("if(!x, min(-9,-3), max(-x, 0))", 0), Ok(-9));
    assert_eq!(unit("((x & 4) != 0 && 1) || 0", 4), Ok(1));
    assert_eq!(unit("(-7 / 2) * 10 + (-7 % 2)", 0), Ok(-31));
    assert!(unit("9223372036854775807 + x", 1).is_err());
    assert!(unit("1 / x", 0).is_err());
}

#[test]
fn generation_is_bounded_reproducible_and_honours_pins() {
    let p =
        Plan::compile("flow a\nin a 0..5 1 3 5\nin b -2..7\nout diff = a-b\ncase 3 -2").unwrap();
    assert_eq!(p.case(0, 55), vec![3, -2]);
    assert_eq!(p.evaluate(&[3, -2]), Ok(vec![5]));
    assert!(p.evaluate(&[6, 0]).is_err());
    assert!(p.evaluate(&[0]).is_err());
    let mut changed = 0;
    for i in 0..500 {
        let a = p.case(i, 123);
        assert_eq!(a, p.case(i, 123));
        assert!(p.evaluate(&a).is_ok());
        if a != p.case(i, 321) {
            changed += 1;
        }
    }
    assert!(changed > 200);
}

#[test]
fn reject_vacuous_invalid_and_ambiguous_sources() {
    for bad in [
        "",
        "flow a",
        "in x 0..1\nout y = x",
        "flow t\nout a = 1",
        "flow t\nin x 0..1\nlet no = x",
        "flow t\nin x 3..1\nout a = x",
        "flow t\nin x 0..1\nout x = x",
        "flow t\nin x 0..1\nout y = y",
        "flow t\nin x 0..1\nout y = x\ncase 3",
        "flow t\nin x 0..1\nout y = x\ncase",
        "flow t\nin x 0..1\nout y = x\ncase 1 0",
        "flow t\nin x 0..1 3\nout y = x",
    ] {
        assert!(Plan::compile(bad).is_err(), "{bad}");
    }
    for bad in [
        "",
        "1 trailing",
        "if(x,0)",
        "foo(x)",
        "y",
        "x = 1",
        "(((x))",
        "x +",
        "@",
        "z≥1",
    ] {
        assert!(unit(bad, 1).is_err(), "{bad}");
    }
}

#[test]
fn multi_output_uses_prior_expectations() {
    let p=Plan::compile("# hi\nflow a\nin number -99..99\nlet a = number*3\nout first = if(a==3,7,a)\nout next = first - a # ref").unwrap();
    assert_eq!(p.evaluate(&[1]), Ok(vec![7, 4]));
    assert_eq!(p.evaluate(&[3]), Ok(vec![9, 0]));
}

#[test]
fn consecutive_seeds_do_not_shift_the_same_stream() {
    let p =
        Plan::compile("flow sample\nin n -9223372036854775808..9223372036854775807\nout copy=n")
            .unwrap();
    assert_eq!(p.case(0, 1), [i64::MIN]);
    assert_eq!(p.case(1, 1), [i64::MAX]);
    for i in 2..100 {
        assert_ne!(p.case(i, 1), p.case(i + 1, 0));
    }
}

#[test]
fn reuse_does_not_leak_between_branches() {
    let p = Plan::compile(
        "flow nested\nin x -10..10\nout y=if(x && (100/x>1), if(x==5,7,8), if(x==0,9,-1))",
    )
    .unwrap();
    let mut e = p.evaluator();
    for (n, answer) in [(5, 7), (0, 9), (-2, -1), (4, 8), (5, 7), (-1, -1)] {
        assert_eq!(e.evaluate(&[n]).unwrap(), [answer]);
    }
}
