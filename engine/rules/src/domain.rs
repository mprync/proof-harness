//! Enumerate the Cartesian product without allocating a table of cases.
use crate::{Domain, Plan};

pub const MAX_ROWS: u64 = 100_000_000;

impl Plan {
    pub fn domain_size(&self) -> Result<u64, String> {
        let mut size = 1_u128;
        for d in &self.inputs {
            if d.any {
                let domain = d.text.as_deref().unwrap_or("any");
                return Err(format!(
                    "input {} is {domain}, which cannot be listed. Use check to sample it",
                    d.name
                ));
            }
            // Even the full signed range has width 2^64. The previous product is bounded.
            size *= d.hi.abs_diff(d.lo) as u128 + 1;
            if size > MAX_ROWS as u128 {
                return Err(format!("exhaustive domain exceeds {MAX_ROWS} rows"));
            }
        }
        Ok(size as u64)
    }

    /// Start at any position, so several workers can share one domain.
    pub fn enumerate_from(&self, rank: u64) -> Result<Enumeration<'_>, String> {
        let done = rank >= self.domain_size()?;
        let mut rows = self.enumerate()?;
        self.row_at(rank, &mut rows.row);
        rows.done = done;
        Ok(rows)
    }

    /// Fill in the row at one position of a domain that can be listed.
    pub fn row_at(&self, mut rank: u64, row: &mut [i64]) {
        for (cell, d) in row.iter_mut().zip(&self.inputs).rev() {
            let width = d.hi.abs_diff(d.lo) + 1;
            *cell = d.lo + (rank % width) as i64;
            rank /= width;
        }
    }

    pub fn enumerate(&self) -> Result<Enumeration<'_>, String> {
        self.domain_size()?;
        Ok(Enumeration {
            dimensions: &self.inputs,
            row: self.inputs.iter().map(|d| d.lo).collect(),
            first: true,
            done: false,
        })
    }
}

pub struct Enumeration<'a> {
    dimensions: &'a [Domain],
    row: Vec<i64>,
    first: bool,
    done: bool,
}

impl Enumeration<'_> {
    /// Last input varies fastest. Carry before incrementing a signed upper bound.
    pub fn next_row(&mut self) -> Option<&[i64]> {
        if self.done {
            return None;
        }
        if self.first {
            self.first = false;
            return Some(&self.row);
        }
        for (cell, d) in self.row.iter_mut().zip(self.dimensions).rev() {
            if *cell < d.hi {
                *cell += 1;
                return Some(&self.row);
            }
            *cell = d.lo;
        }
        self.done = true;
        None
    }
}
