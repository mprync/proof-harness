use crate::Plan;

#[derive(Clone, Copy, Debug)]
pub(super) enum Op {
    Select(usize),
    Neg,
    Not,
    All,
    Any,
    Add,
    Sub,
    Mul,
    Div,
    Rem,
    And,
    Or,
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
    Min,
    Max,
    Even,
    Skip(bool, usize),
    /// Stop here and expect the named failure.
    Fail,
}

#[derive(Clone, Debug)]
pub(super) struct Instruction {
    pub op: Op,
    pub a: usize,
    pub b: usize,
    pub dest: usize,
    pub line: usize,
}

/// Registers belong to a single evaluator, never to the shared plan.
pub struct Evaluator<'a> {
    plan: &'a Plan,
    regs: Vec<i64>,
    observations: Vec<i64>,
    /// How many observations the last row compares. An expected failure leaves only itself.
    compared: u64,
}

fn nearest(n: i64, d: i64) -> Option<i64> {
    if d <= 0 {
        return None;
    }
    let q = n / d;
    let twice = (n % d).unsigned_abs() * 2;
    if twice > d as u64 || (twice == d as u64 && q & 1 != 0) {
        q.checked_add(n.signum())
    } else {
        Some(q)
    }
}

impl<'a> Evaluator<'a> {
    pub(super) fn new(plan: &'a Plan) -> Self {
        // A literal can first appear in a branch that never runs.
        let mut regs = vec![0; plan.registers];
        for (&(_, value), &slot) in &plan.literals {
            regs[slot] = value;
        }
        Self {
            plan,
            regs,
            observations: vec![0; plan.outputs.len()],
            compared: 0,
        }
    }
    pub fn compared(&self) -> u64 {
        self.compared
    }
    pub fn evaluate(&mut self, input: &[i64]) -> Result<&[i64], String> {
        self.plan.validate(input)?;
        self.regs[..input.len()].copy_from_slice(input);
        for (cell, d) in self.regs.iter_mut().zip(&self.plan.inputs) {
            if !d.codes.is_empty() {
                *cell = d.codes[*cell as usize];
            }
        }
        let mut pc = 0;
        while let Some(ins) = self.plan.code.get(pc) {
            use Op::*;
            pc += 1;
            let a = self.regs[ins.a];
            let b = self.regs[ins.b];
            let result = match ins.op {
                Select(other) => {
                    // The same condition guarded both arms. Only the chosen value is live.
                    let fallback = self.regs[other];
                    Some(if a != 0 { b } else { fallback })
                }
                Neg => a.checked_neg(),
                Not => Some((a == 0) as i64),
                // A skipped right operand cannot affect the result.
                All => Some(((a != 0) & (b != 0)) as i64),
                Any => Some(((a != 0) | (b != 0)) as i64),
                Add => a.checked_add(b),
                Sub => a.checked_sub(b),
                Mul => a.checked_mul(b),
                Div => a.checked_div(b),
                Rem => a.checked_rem(b),
                Even => nearest(a, b),
                And => Some(a & b),
                Or => Some(a | b),
                Lt => Some((a < b) as i64),
                Le => Some((a <= b) as i64),
                Gt => Some((a > b) as i64),
                Ge => Some((a >= b) as i64),
                Eq => Some((a == b) as i64),
                Ne => Some((a != b) as i64),
                Min => Some(a.min(b)),
                Max => Some(a.max(b)),
                Skip(truth, target) => {
                    if (a != 0) == truth {
                        pc = target;
                    }
                    continue;
                }
                Fail => {
                    if a != 0 {
                        self.observations.fill(0);
                        self.observations[0] = b;
                        self.compared = 1;
                        return Ok(&self.observations);
                    }
                    continue;
                }
            };
            self.regs[ins.dest] = result.ok_or_else(|| {
                format!(
                    "line {}: invalid or overflowing {:?} ({a}, {b})",
                    ins.line, ins.op
                )
            })?;
        }
        for (dest, out) in self.observations.iter_mut().zip(&self.plan.outputs) {
            *dest = self.regs[out.slot];
        }
        self.compared = self.observations.len() as u64;
        Ok(&self.observations)
    }
}
