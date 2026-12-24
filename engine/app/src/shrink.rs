//! Bounded, coordinate-wise search over a replayed failure.
use super::{check_save, emit, load, read_record, sampled, save_record, Worker, ATTEMPTS};
use proof_harness_bridge::{Failure, Report, Request, Result};
use proof_harness_rules::{Domain, Plan};
use serde_json::json;
use std::{collections::BTreeSet, path::PathBuf};

#[derive(clap::Args)]
pub(super) struct Options {
    contract: PathBuf,
    record: PathBuf,
    /// Maximum distinct candidate inputs, from 1 to 4096.
    #[arg(long, default_value_t = 64)]
    budget: usize,
    /// Write the confirmed single-input report to a new file.
    #[arg(long)]
    save: Option<PathBuf>,
    #[command(flatten)]
    worker: Worker,
}

impl Options {
    pub(super) fn run(self) -> Result<u8> {
        if !(1..=4096).contains(&self.budget) {
            return Err("budget must be 1..4096".into());
        }
        check_save(self.save.as_deref())?;
        let record = read_record(self.record)?;
        if record.status != "fail" || record.failed == 0 {
            return Err("shrink requires a failing record".into());
        }
        let mut cached = None;
        let source = load(&mut cached, &self.contract)?;
        let original = self.worker.clone().replay(source, record)?;
        let plan = &*original.request.widen(&source.plan)?;
        let mut target = original.first.clone().ok_or("missing recorded failure")?;
        target.index = 0; // An explicit input always has row ID zero.

        let mut session = self.worker.clone().session()?;
        let threads = source.plan.threads();
        let attempts = if sampled(&original) { ATTEMPTS } else { 1 };
        let mut probe = |input: &[i64]| -> Result<Report> {
            let request = Request {
                seed: original.request.seed,
                count: 1,
                batch: 1,
                input: Some(input.to_vec()),
                // Cells of text are positions among the texts that these rows name.
                rows: original.request.rows.clone(),
                most: original.request.most,
                ..Request::default()
            };
            let mut attempt = 0;
            loop {
                let report = session.run(&source.plan, &source.hash, &request)?;
                if report.worker != original.worker {
                    return Err("worker changed during shrinking".into());
                }
                attempt += 1;
                if report.failed != 0 || attempt == attempts {
                    return Ok(report);
                }
            }
        };
        let mut best = probe(&target.input)?;
        // Compare only what the contract predicts. A generated ID differs every time.
        let same = |found: &Failure| {
            let (mut found, mut target) = (found.clone(), target.clone());
            // One race shows in many replies and schedules.
            if threads {
                return true;
            }
            if source.plan.unpredictable() {
                (found.values, target.values) = (None, None);
            }
            found == target
        };
        if !best.first.as_ref().is_some_and(same) {
            return Err("original failure changed in isolation".into());
        }
        let reproduces = |input: &[i64]| {
            let candidate = probe(input)?;
            let first = candidate.first.as_ref();
            let like = |f: &Failure| f.field == target.field && f.order == target.order;
            if first.is_some_and(|found| threads || like(found)) {
                best = candidate;
                return Ok(true);
            }
            Ok(false)
        };
        let initial = target.input.clone();
        let (attempted, reason) = if plan.rich() {
            simplify(plan, initial, self.budget, reproduces)?
        } else {
            reduce(source.plan.inputs(), initial, self.budget, reproduces)?
        };
        source.finish(&mut session)?;

        // Reproduce every observation, including the other fields, in a fresh worker.
        let report = self.worker.replay(source, best)?;
        let failure = report.first.as_ref().ok_or("missing final failure")?;
        if let Some(path) = self.save {
            save_record(path, &report)?;
        }
        let mut summary = json!({
            "status": report.status, "field": failure.field, "reason": reason,
            "initial": target.input, "shrunk": failure.input, "attempted": attempted,
            "expected": failure.expected, "actual": failure.actual,
        });
        for (name, value) in [
            ("values", failure.values.clone()),
            ("step", failure.step.map(Into::into)),
            ("action", failure.action.clone().map(Into::into)),
            ("thread", failure.thread.clone().map(Into::into)),
            ("order", failure.order.clone().map(Into::into)),
        ] {
            if let Some(value) = value {
                summary[name] = value;
            }
        }
        emit(summary)?;
        Ok(1)
    }
}

/// Try shorter lists, text and sequences, then simpler members, as long as the failure stays.
fn simplify(
    plan: &Plan,
    mut input: Vec<i64>,
    budget: usize,
    mut reproduces: impl FnMut(&[i64]) -> Result<bool>,
) -> Result<(usize, &'static str)> {
    let mut tried = BTreeSet::from([input.clone()]);
    loop {
        let mut progress = false;
        for i in 0..input.len() {
            let mut cells = plan.simpler(i, input[i]).unwrap_or_default().into_iter();
            while let Some(cell) = cells.next() {
                let current = std::mem::replace(&mut input[i], cell);
                if tried.insert(input.clone()) && reproduces(&input)? {
                    progress = true;
                    cells = plan.simpler(i, cell).unwrap_or_default().into_iter();
                } else {
                    input[i] = current;
                }
                if tried.len() > budget {
                    return Ok((budget, "budget"));
                }
            }
        }
        if !progress {
            return Ok((tried.len() - 1, "no_progress"));
        }
    }
}

fn reduce(
    domains: &[Domain],
    mut input: Vec<i64>,
    budget: usize,
    mut reproduces: impl FnMut(&[i64]) -> Result<bool>,
) -> Result<(usize, &'static str)> {
    let mut tried = BTreeSet::new();
    loop {
        let mut progress = false;
        for (i, domain) in domains.iter().enumerate() {
            let closest = 0_i64.clamp(domain.lo, domain.hi);
            let mut rejected = closest;
            let mut anchors = [closest, domain.lo, domain.hi]
                .into_iter()
                .chain(domain.examples.iter().copied().take(budget));
            while input[i] != closest {
                let current = input[i];
                let anchor = anchors.next();
                let value = match anchor {
                    Some(v) => v,
                    None if current.abs_diff(rejected) > 1 => current.midpoint(rejected),
                    None => break,
                };
                if value.unsigned_abs() >= current.unsigned_abs() {
                    continue;
                }
                input[i] = value;
                if tried.insert(input.clone()) && reproduces(&input)? {
                    progress = true;
                } else {
                    input[i] = current;
                    if anchor.is_none() {
                        rejected = value;
                    }
                }
                if tried.len() == budget {
                    return Ok((budget, "budget"));
                }
            }
        }
        if !progress {
            return Ok((tried.len(), "no_progress"));
        }
    }
}
