use proof_harness_rules::Plan;

#[test]
fn anchor_then_sorted_single_input_changes_in_declaration_order() {
    let src = "flow order
in z -3..5 4 0 -1 4
in a 10..12
sweep 1 11
out value = z";
    let plan = Plan::compile(src).unwrap();
    let expected = [
        [1, 11],
        [-3, 11],
        [-2, 11],
        [-1, 11],
        [0, 11],
        [2, 11],
        [4, 11],
        [5, 11],
        [1, 10],
        [1, 12],
    ];
    assert_eq!(plan.pins(), expected);
    assert_eq!(plan.pins(), Plan::compile(src).unwrap().pins());
    for (index, row) in expected.iter().enumerate() {
        assert_eq!(plan.case(index as u64, 99), *row);
    }
}

#[test]
fn only_sweeps_skip_earlier_rows_and_the_seeded_tail_is_unchanged() {
    let base = "flow overlap\nin x 0..2\nin y 0..1\nout result = x\n";
    let pins = "case 1 0
sweep 0 0
case 0 1
case 1 1
sweep 1 1
sweep 1 0
sweep 0 0
case 0 0";
    let plan = Plan::compile(&format!("{base}{pins}")).unwrap();
    assert_eq!(
        plan.pins(),
        [
            [1, 0],
            [0, 0],
            [2, 0],
            [0, 1],
            [0, 1],
            [1, 1],
            [2, 1],
            [0, 0]
        ]
    );
    let plain = Plan::compile(base).unwrap();
    for index in 0..32 {
        assert_eq!(
            plan.case(plan.pins().len() as u64 + index, 31),
            plain.case(index, 31)
        );
    }
}

#[test]
fn integer_limits_never_wrap_or_escape_the_domain() {
    let (lo, hi) = (i64::MIN, i64::MAX);
    let src = format!(
        "flow limits
in x {lo}..{hi}
in y {hi}..{hi}
in z {lo}..{lo}
sweep {lo} {hi} {lo}
sweep {hi} {hi} {lo}
out value = x"
    );
    assert_eq!(
        Plan::compile(&src).unwrap().pins(),
        [
            [lo, hi, lo],
            [lo + 1, hi, lo],
            [hi - 1, hi, lo],
            [hi, hi, lo]
        ]
    );
}

#[test]
fn invalid_sweeps_report_the_source_line() {
    for bad in [
        "sweep",
        "sweep 1",
        "sweep 1 2 3",
        "sweep 1 two",
        "sweep 3 0",
        "sweep 1 -1",
        "sweep 9223372036854775808 1",
        "sweep 0 -9223372036854775809",
    ] {
        let src = format!("flow bad\nin x 0..2\nin y 0..2\n{bad}\nout value = x");
        let error = Plan::compile(&src).unwrap_err();
        assert!(error.starts_with("line 4:"), "{bad}: {error}");
    }
    for src in [
        "flow bad\nsweep 1\nin x 0..2\nout value = x",
        "flow bad\nin x 0..2\nsweep 1\nin y 0..2\nout value = x",
    ] {
        assert!(Plan::compile(src).is_err());
    }
}

#[test]
fn repeated_sweeps_and_duplicate_examples_consume_the_budget() {
    let repeated = "sweep 0\n".repeat(10_000);
    let examples = " 0".repeat(65_536);
    for src in [
        format!("flow repeated\nin x 0..0\n{repeated}out value = x"),
        format!("flow examples\nin x 0..0{examples}\nsweep 0\nout value = x"),
    ] {
        assert!(Plan::compile(&src).unwrap_err().contains("sweep budget"));
    }
}

#[test]
fn wide_rows_also_have_a_cell_budget() {
    let mut src = String::from("flow wide\n");
    for i in 0..256 {
        src.push_str(&format!("in x{i} 0..0\n"));
    }
    src.push_str("out value = x0\n");
    let sweep = format!("sweep{}\n", " 0".repeat(256));
    src.push_str(&sweep.repeat(2));
    assert_eq!(Plan::compile(&src).unwrap().pins().len(), 1);
    src.push_str(&sweep);
    assert!(Plan::compile(&src).unwrap_err().contains("sweep budget"));
}
