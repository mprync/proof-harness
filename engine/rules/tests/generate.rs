use proof_harness_rules::Plan;

#[test]
fn full_span_non_example_samples_reach_every_low_bit_pair() {
    let plan = Plan::compile(
        "flow samples
         in n -9223372036854775808..9223372036854775807 -4 0 8
         out copy = n",
    )
    .unwrap();
    let domain = &plan.inputs()[0];
    let mut seen = [false; 4];
    let mut row = [0];
    // Skip the two endpoint rows and exclude all explicit examples.
    for index in 2..1026 {
        plan.fill(index, 42, &mut row);
        let n = row[0];
        if n != domain.lo && n != domain.hi && !domain.examples.contains(&n) {
            seen[(n & 3) as usize] = true;
        }
    }
    assert_eq!(seen, [true; 4]);
}
