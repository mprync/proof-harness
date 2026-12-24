//! Compare complete replies with a rule over exact values.
use crate::{eval::Memory, Plan, Value, Verdict};

/// Working memory for one thread. The plan itself is shared.
#[derive(Default)]
pub struct Judge(Memory);

impl Plan {
    /// True when replies are compared as whole values rather than 64-bit cells.
    pub fn rich(&self) -> bool {
        self.rich.is_some()
    }
    /// True when each row is a sequence of calls.
    pub fn sequence(&self) -> bool {
        self.rich.as_ref().is_some_and(|rich| rich.sequence())
    }
    /// True when some observation has no expected value, so a trace cannot be recomputed.
    pub fn unpredictable(&self) -> bool {
        self.rich.as_ref().is_some_and(|rich| rich.unpredictable())
    }
    /// True when each row runs two sequences of calls at once.
    pub fn threads(&self) -> bool {
        self.rich.as_ref().is_some_and(|rich| rich.threads())
    }
    /// Input values for one row, or none for a rule whose cells are its values.
    pub fn values(&self, row: &[i64]) -> Option<Vec<Value>> {
        self.rich.as_ref().map(|rich| rich.values(row))
    }
    /// Cells for simpler values of one input, or none when the cell itself is the value.
    pub fn simpler(&self, input: usize, cell: i64) -> Option<Vec<i64>> {
        self.rich.as_ref().map(|rich| rich.simpler(input, cell))
    }
}

impl Judge {
    /// How many observations the last row compares. An expected failure leaves only itself,
    /// and an empty sequence still compares the empty reply.
    pub fn compared(&self) -> u64 {
        self.0.compared.max(1)
    }
    pub fn check(&mut self, plan: &Plan, row: &[i64], reply: &Value) -> Result<Verdict, String> {
        let rich = plan.rich.as_ref().ok_or("expected a rule over values")?;
        plan.validate(row)?;
        rich.judge(plan, &mut self.0, row, reply)
    }
    /// The expected observations by name, and their trace.
    pub fn expect(
        &mut self,
        plan: &Plan,
        row: &[i64],
    ) -> Result<(serde_json::Value, String), String> {
        let rich = plan.rich.as_ref().ok_or("expected a rule over values")?;
        plan.validate(row)?;
        let mut trace = String::new();
        let named = rich.expect(&mut self.0, row, &mut trace)?;
        Ok((named, trace))
    }
}
