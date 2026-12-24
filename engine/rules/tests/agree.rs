//! A rule means the same whichever evaluator runs it. An input that only exact values
//! support moves every other line to the second evaluator, and nothing else may change.
use proof_harness_rules::{Judge, Kind, Plan, Value};

const HEAD: &str = "flow a\nin n -3..3\nin d -1.5..1.5\nin p 0.00..0.99\nin b bool\nin v true null {\"k\":1}\nin t null \"a\" \"\"\n";

/// The expected reply from both evaluators, or none when the first does not cover the rule.
fn both(lines: &str, row: &[i64]) -> Option<[Result<String, ()>; 2]> {
    let fast = Plan::compile(&format!("{HEAD}{lines}")).ok()?;
    if fast.rich() {
        return None;
    }
    let source = format!("{HEAD}in unused list(0..0, 1..1)\n{lines}");
    let exact = Plan::compile(&source);
    let one = fast.evaluate(row).map_err(|_| ()).map(|cells| {
        let shown = fast
            .output_kinds()
            .zip(&cells)
            .map(|(kind, &cell)| match kind {
                Kind::Value => fast.symbol(cell).unwrap().to_owned(),
                Kind::Bool => ["false", "true"][usize::try_from(cell).unwrap()].to_owned(),
                kind => Value::read(&kind.number(cell)).unwrap().canonical(),
            });
        format!("[{}]", shown.collect::<Vec<_>>().join(","))
    });
    let mut wide = row.to_vec();
    wide.push(0);
    let two = match &exact {
        Ok(plan) => Judge::default()
            .expect(plan, &wide)
            .map(|(_, trace)| trace)
            .map_err(|_| ()),
        // Exact values keep text and records apart, and say so.
        Err(reason) if reason.contains("both branches need the same type") => return None,
        // A rule that fails on its first row is refused before the application starts.
        Err(reason) => {
            let first: Vec<i64> = fast.inputs().iter().map(|d| d.lo).collect();
            assert!(fast.evaluate(&first).is_err(), "{reason}\n{source}");
            return None;
        }
    };
    Some([one, two])
}

struct Random(u64);

impl Random {
    fn next(&mut self, n: usize) -> usize {
        self.0 = self
            .0
            .wrapping_mul(6_364_136_223_846_793_005)
            .wrapping_add(1_442_695_040_888_963_407);
        ((self.0 >> 33) % n as u64) as usize
    }
    fn of<'a>(&mut self, items: &[&'a str]) -> &'a str {
        items[self.next(items.len())]
    }
    fn number(&mut self, depth: usize) -> String {
        if depth == 0 {
            return self
                .of(&["n", "d", "p", "0", "1", "2", "7", "0.00", "2.5", "1.25"])
                .into();
        }
        let d = depth - 1;
        match self.next(10) {
            0..=2 => format!(
                "({} {} {})",
                self.number(d),
                self.of(&["+", "-", "*"]),
                self.number(d)
            ),
            3 | 4 => format!(
                "({} {} {})",
                self.number(d),
                self.of(&["/", "%"]),
                self.of(&["2", "3", "7", "n", "-2"])
            ),
            5 | 6 => format!(
                "if({}, {}, {})",
                self.flag(d),
                self.number(d),
                self.number(d)
            ),
            7 => format!(
                "{}({}, {})",
                self.of(&["min", "max"]),
                self.number(d),
                self.number(d)
            ),
            8 => format!("round({}, {})", self.number(d), self.next(3)),
            _ => format!("even({}, {})", self.number(d), self.of(&["1", "2", "3"])),
        }
    }
    fn flag(&mut self, depth: usize) -> String {
        if depth == 0 {
            return self
                .of(&["b", "true", "false", "n", "v == null", "t != \"a\""])
                .into();
        }
        let d = depth - 1;
        match self.next(6) {
            0 | 1 => format!(
                "({} {} {})",
                self.number(d),
                self.of(&["==", "!=", "<", "<=", ">", ">="]),
                self.number(d)
            ),
            2 => format!("({} && {})", self.flag(d), self.flag(d)),
            3 => format!("({} || {})", self.flag(d), self.flag(d)),
            4 => format!("(!{})", self.flag(d)),
            _ => format!("(n {} {})", self.of(&["&", "|"]), self.next(4)),
        }
    }
    fn value(&mut self, depth: usize) -> String {
        if depth == 0 {
            return self.of(&["v", "t", "\"a\"", "null", "{\"k\": 1}"]).into();
        }
        format!(
            "if({}, {}, {})",
            self.flag(depth - 1),
            self.value(depth - 1),
            self.value(depth - 1)
        )
    }
}

#[test]
fn both_evaluators_expect_the_same_reply() {
    let mut random = Random(20_261_222);
    let (mut compared, mut errors) = (0, 0);
    for _ in 0..12_000 {
        let depth = 1 + random.next(3);
        let lines = format!(
            "let x = {}\nout a = x\nout q = x / 3\nout c = {}\nout e bool = {}\nout f = {}\nout g = e\n",
            random.number(depth),
            random.flag(depth),
            random.flag(depth),
            random.value(depth),
        );
        for _ in 0..4 {
            let row = [
                random.next(7) as i64 - 3,
                random.next(31) as i64 - 15,
                random.next(100) as i64,
                random.next(2) as i64,
                random.next(3) as i64,
                random.next(3) as i64,
            ];
            let Some([one, two]) = both(&lines, &row) else {
                break;
            };
            assert_eq!(one, two, "{row:?}\n{HEAD}{lines}");
            compared += 1;
            errors += usize::from(one.is_err());
        }
    }
    assert!(
        compared > 5_000 && errors < compared / 2,
        "{compared} {errors}"
    );
}

#[test]
fn an_unrelated_line_never_changes_an_expected_value() {
    for (line, expected) in [
        // `v` is JSON true. The number 1 is a different answer.
        ("out y = v", "[true]"),
        ("out y = if(b, v, null)", "[true]"),
        ("out y = v == null", "[0]"),
        ("out y = b", "[1]"),
        ("out y = if(b, 1, 0.00) / 3", "[0.33]"),
        ("out y = min(1, 2.50) / 3", "[0.33]"),
        ("out y = max(1, 0.50) / 3", "[0.33]"),
        // The remainder of 1.2 by 1 is 0.2, whatever unit the engine counts in.
        ("out y = d % 1", "[0.2]"),
        ("out y = -5.50 % 2", "[-1.5]"),
        ("out y bool = 7 & 2", "[true]"),
    ] {
        let found = both(&format!("{line}\n"), &[1, 12, 5, 1, 0, 0]).expect(line);
        assert_eq!(
            found,
            [Ok(expected.to_owned()), Ok(expected.to_owned())],
            "{line}"
        );
    }
}
