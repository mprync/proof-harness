use crate::{Domain, Plan};
use std::collections::HashSet;

const MAX_CANDIDATES: usize = 65_536;
const MAX_CELLS: usize = 1_048_576;

#[derive(Default)]
pub(crate) struct Sweeps {
    candidates: usize,
    seen: HashSet<Vec<i64>>,
    indexed: usize,
}

fn alternatives(domain: &Domain, anchor: i64, inward: bool) -> Vec<i64> {
    let mut values = vec![
        domain.lo,
        domain.hi,
        anchor.saturating_sub(1),
        anchor.saturating_add(1),
    ];
    if inward {
        values.extend([domain.lo.saturating_add(1), domain.hi.saturating_sub(1)]);
    }
    values.extend_from_slice(&domain.examples);
    values.retain(|&v| v != anchor && (domain.lo..=domain.hi).contains(&v));
    values.sort_unstable();
    values.dedup();
    values
}

impl Sweeps {
    fn charge(&mut self, cost: usize, limit: usize) -> Result<(), String> {
        if cost > limit - self.candidates {
            return Err(format!("sweep budget exceeds {limit} candidate rows"));
        }
        self.candidates += cost;
        Ok(())
    }

    pub(crate) fn expand(
        &mut self,
        plan: &mut Plan,
        mut row: Vec<i64>,
        cross: bool,
    ) -> Result<(), String> {
        // Charge raw examples before allocating axes, including duplicates.
        let width = plan.inputs.len();
        let limit = MAX_CANDIDATES.min(MAX_CELLS / width);
        let cost = 1 + 6 * width + plan.inputs.iter().map(|d| d.examples.len()).sum::<usize>();
        self.charge(cost, limit)?;

        let mut axes = Vec::new();
        if cross {
            // Each new axis pairs with every earlier value. Budget all products before pinning.
            let mut earlier = 0usize;
            for (domain, &anchor) in plan.inputs.iter().zip(&row) {
                let values = alternatives(domain, anchor, false);
                self.charge(earlier.saturating_mul(values.len()), limit)?;
                earlier += values.len();
                axes.push(values);
            }
        }

        // Index intervening explicit cases once, preserving their order and duplicates.
        self.seen
            .extend(plan.pinned[self.indexed..].iter().cloned());
        self.pin(&mut plan.pinned, &row);
        for (i, domain) in plan.inputs.iter().enumerate() {
            let anchor = row[i];
            for value in alternatives(domain, anchor, true) {
                row[i] = value;
                self.pin(&mut plan.pinned, &row);
            }
            row[i] = anchor;
        }
        for (i, left) in axes.iter().enumerate() {
            for (j, right) in axes.iter().enumerate().skip(i + 1) {
                let (a, b) = (row[i], row[j]);
                for &x in left {
                    row[i] = x;
                    for &y in right {
                        row[j] = y;
                        self.pin(&mut plan.pinned, &row);
                    }
                }
                row[i] = a;
                row[j] = b;
            }
        }
        self.indexed = plan.pinned.len();
        Ok(())
    }

    fn pin(&mut self, pins: &mut Vec<Vec<i64>>, row: &[i64]) {
        if self.seen.insert(row.to_vec()) {
            pins.push(row.to_vec());
        }
    }
}
