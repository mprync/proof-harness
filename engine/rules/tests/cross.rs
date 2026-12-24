use proof_harness_rules::Plan;

#[test]
fn cross_starts_with_the_sweep_then_visits_pairs_in_declaration_order() {
    let src = "flow order
in z 0..6 2 2
in a -1..1
in m 0..1
cross 0 0 0
out value = z";
    let plan = Plan::compile(src).unwrap();
    let sweep = Plan::compile(&src.replace("cross", "sweep")).unwrap();
    assert!(plan.pins().starts_with(sweep.pins()));
    assert!(sweep.pins().contains(&vec![5, 0, 0]));
    assert_eq!(
        &plan.pins()[sweep.pins().len()..],
        [
            [1, -1, 0],
            [1, 1, 0],
            [2, -1, 0],
            [2, 1, 0],
            [6, -1, 0],
            [6, 1, 0],
            [1, 0, 1],
            [2, 0, 1],
            [6, 0, 1],
            [0, -1, 1],
            [0, 1, 1],
        ]
    );
}

#[test]
fn only_explicit_cases_repeat_earlier_pins() {
    let src = "flow overlap
in x 0..1
in y 0..1
out value = x
case 1 1
cross 0 0
sweep 1 1
cross 1 0
case 1 1";
    assert_eq!(
        Plan::compile(src).unwrap().pins(),
        [[1, 1], [0, 0], [1, 0], [0, 1], [1, 1]]
    );
}

#[test]
fn pair_neighbours_saturate_at_both_integer_limits() {
    let (lo, hi) = (i64::MIN, i64::MAX);
    let src = format!(
        "flow limits
in x {lo}..{hi}
in y {hi}..{hi}
in z {lo}..{hi}
cross {lo} {hi} {hi}
out value = x"
    );
    let plan = Plan::compile(&src).unwrap();
    assert_eq!(
        &plan.pins()[7..],
        [
            [lo + 1, hi, lo],
            [lo + 1, hi, hi - 1],
            [hi, hi, lo],
            [hi, hi, hi - 1]
        ]
    );
}

#[test]
fn repeated_crosses_and_sweeps_share_the_exact_candidate_limit() {
    // 4,670 crosses at 14 candidates and 12 sweeps at 13 exhaust the budget.
    let src = format!(
        "flow budget\nin x 0..1\nin y 0..1\nout value = x\n{}{}",
        "cross 0 0\n".repeat(4670),
        "sweep 0 0\n".repeat(12)
    );
    assert_eq!(Plan::compile(&src).unwrap().pins().len(), 4);
    assert!(Plan::compile(&(src + "cross 0 0"))
        .unwrap_err()
        .contains("sweep budget"));
}

#[test]
fn pair_products_alone_can_exceed_the_cell_limit() {
    let mut src = String::from("flow wide\n");
    for i in 0..256 {
        src.push_str(&format!("in x{i} 0..1\n"));
    }
    src.push_str("out value = x0\ncross");
    src.push_str(&" 0".repeat(256));
    assert!(Plan::compile(&src).unwrap_err().contains("sweep budget"));
}
