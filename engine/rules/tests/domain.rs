use proof_harness_rules::Plan;

#[test]
fn exact_domain_boundaries_never_wrap() {
    for (range, rows) in [
        ("0..19999999", Some(100_000_000)),
        ("0..20000000", None),
        ("-9223372036854775808..9223372036854775807", None),
        ("9223372036854775807..9223372036854775807", Some(5)),
    ] {
        let rule = format!("flow size\nin a {range}\nin b -2..2\nout copy = a");
        let plan = Plan::compile(&rule).unwrap();
        assert_eq!(plan.domain_size().ok(), rows);
    }
}

#[test]
fn enumeration_and_rank_agree_at_both_signed_extremes() {
    let plan = Plan::compile(
        "flow endpoints
         in x -9223372036854775808..-9223372036854775806
         in y 7..7
         in z 9223372036854775806..9223372036854775807
         out copy = x",
    )
    .unwrap();
    assert_eq!(plan.domain_size(), Ok(6));
    let mut domain = plan.enumerate().unwrap();
    for i in 0..6 {
        let row = domain.next_row().unwrap();
        assert_eq!(row, [i64::MIN + i / 2, 7, i64::MAX - 1 + i % 2]);
        assert_eq!(domain_index(&plan, row), i as u64);
    }
    assert!(domain.next_row().is_none());
    assert!(domain.next_row().is_none());
}

fn domain_index(plan: &Plan, row: &[i64]) -> u64 {
    plan.inputs().iter().zip(row).fold(0, |n, (d, v)| {
        n * (d.hi - d.lo + 1) as u64 + (v - d.lo) as u64
    })
}
