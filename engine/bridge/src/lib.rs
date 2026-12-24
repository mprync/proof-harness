//! Supervised persistent workers and independently verified observations.
pub mod cells;
mod json;
mod kept;
mod lanes;
mod process;
mod repeat;
mod verify;

pub use kept::Kept;
#[cfg(unix)]
pub use process::signals::install_cli_signals;
use process::Process;
pub use process::{CommandSpec, Protocol};
use proof_harness_rules::{Plan, MAX_ROWS};
pub use repeat::{bounds, repeats};
use serde::{Deserialize, Serialize};
use std::{borrow::Cow, time::Instant};
pub use verify::{pipeline_capacity, External, Failure, Pairs, Report};

pub type Result<T> = std::result::Result<T, String>;

#[derive(Debug, Serialize, Deserialize, Clone, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub seed: u64,
    pub offset: u64,
    pub count: u64,
    pub batch: usize,
    pub input: Option<Vec<i64>>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub exhaustive: bool,
    /// Every row starts from fresh state, so no row needs repeating in another order.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub fresh: bool,
    /// How many calls the same process answers at least. It also decides whether every pair of rows fits.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub calls: Option<u64>,
    /// More rows for a rule that cannot list its inputs, each cell as JSON text. They follow the pins.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub rows: Vec<Vec<String>>,
    /// The largest number that the worker's language holds exactly. No `any` input is larger.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub most: Option<i64>,
}

impl Default for Request {
    fn default() -> Self {
        Self {
            seed: 42,
            offset: 0,
            count: 4096,
            batch: 512,
            input: None,
            exhaustive: false,
            fresh: false,
            calls: None,
            rows: vec![],
            most: None,
        }
    }
}

impl Request {
    /// Each row of two callers explores many schedules, so it has the whole timeout and the row
    /// repeats about once unless the request says otherwise.
    pub fn for_plan(mut self, plan: &Plan) -> Self {
        if plan.threads() {
            self.batch = 1;
            if self.exhaustive && !self.fresh {
                self.calls = self.calls.or(Some(1));
            }
        }
        self
    }
    /// The plan with the rows that this request adds.
    pub fn widen<'a>(&self, plan: &'a Plan) -> Result<Cow<'a, Plan>> {
        if self.rows.is_empty() && self.most.is_none() {
            return Ok(Cow::Borrowed(plan));
        }
        if self.exhaustive {
            return Err("an exhaustive run already has every row".into());
        }
        if self.most.is_some_and(|n| n < 1) {
            return Err("most must be 1 or more".into());
        }
        let plan = plan.with_rows(&self.rows, self.most)?;
        if self.input.is_none() && self.count < plan.pins().len() as u64 {
            return Err("count does not cover the pins and the rows that the request adds".into());
        }
        Ok(Cow::Owned(plan))
    }
    pub fn validate(&self, plan: &Plan) -> Result<()> {
        if !(1..=MAX_ROWS).contains(&self.count) || self.offset.checked_add(self.count).is_none() {
            return Err("count must be 1..100000000 and the end offset must fit u64".into());
        }
        if !(1..=65536).contains(&self.batch) {
            return Err("batch must be 1..65536".into());
        }
        if self.fresh && !self.exhaustive {
            return Err("fresh needs an exhaustive run".into());
        }
        if self.calls.is_some() && (!self.exhaustive || self.fresh) {
            return Err("calls needs an exhaustive run that keeps its process".into());
        }
        if !(1..=MAX_ROWS).contains(&self.calls.unwrap_or(1)) {
            return Err("calls must be 1..100000000".into());
        }
        if self.exhaustive {
            let size = plan.domain_size()?;
            if self.count != size || self.offset != 0 || self.seed != 0 || self.input.is_some() {
                return Err(format!(
                    "exhaustive requires {size} rows, zero offset and seed, no input"
                ));
            }
        }
        if let Some(input) = &self.input {
            if self.count != 1 || self.offset != 0 {
                return Err("explicit input requires count 1 and offset 0".into());
            }
            plan.validate(input)?;
        }
        Ok(())
    }
}

pub struct Session {
    spec: CommandSpec,
    host: Option<Process>,
    buffers: verify::Buffers,
}
impl Session {
    pub fn new(spec: CommandSpec) -> Self {
        Self {
            spec,
            host: None,
            buffers: Default::default(),
        }
    }
    pub fn run(&mut self, plan: &Plan, source_hash: &str, req: &Request) -> Result<Report> {
        let plan = &*req.widen(plan)?;
        req.validate(plan)?;
        self.with_worker(|buffers, host, spec, deadline| {
            let mut report = buffers.verify(host, spec, plan, source_hash, req, deadline)?;
            buffers.top_up(host, spec, plan, (&mut report, true), deadline)?;
            Ok(report)
        })
    }
    /// Send small exhaustive requests together, preserving all barriers.
    pub fn pipeline(
        &mut self,
        trials: &[(Plan, String, Request)],
        start: usize,
    ) -> Result<Vec<Report>> {
        if self.spec.protocol != Protocol::Binary || trials.len() < 2 {
            return Err("pipeline requires multiple binary requests".into());
        }
        for (plan, _, req) in trials {
            req.validate(plan)?;
            if trials.len() > pipeline_capacity(plan, req) {
                return Err("invalid pipeline window".into());
            }
        }
        self.with_worker(|buffers, host, spec, deadline| {
            buffers.send_ahead(host, trials, *deadline)?;
            let mut reports = Vec::with_capacity(trials.len());
            for (i, (plan, hash, req)) in trials.iter().enumerate() {
                if i != 0 {
                    // Only renew after the previous barrier arrived within its own deadline.
                    host.idle(*deadline)?;
                    *deadline = host.arm(spec.timeout)?;
                }
                let report = buffers
                    .verify(host, spec, plan, hash, req, deadline)
                    .map_err(|e| format!("batch item {}: {e}", start + i))?;
                reports.push(report);
            }
            if !host.sent_all_verified() {
                return Err("unverified pipelined requests".into());
            }
            if let Some(i) = reports.iter().rposition(|report| report.failed == 0) {
                buffers
                    .top_up(
                        host,
                        spec,
                        &trials[i].0,
                        (&mut reports[i], i + 1 == trials.len()),
                        deadline,
                    )
                    .map_err(|e| format!("batch item {}: {e}", start + i))?;
            }
            Ok(reports)
        })
    }
    fn with_worker<T>(
        &mut self,
        run: impl FnOnce(&mut verify::Buffers, &mut Process, &CommandSpec, &mut Instant) -> Result<T>,
    ) -> Result<T> {
        // Only put a worker back after the full trial and its file checks succeed.
        let mut host = match self.host.take() {
            Some(host) if host.current(&self.spec)? => host,
            stale => {
                if let Some(mut previous) = stale {
                    previous.finish(&self.spec)?;
                }
                Process::launch(&self.spec)?
            }
        };
        let mut deadline = host.arm(self.spec.timeout)?;
        let report = run(&mut self.buffers, &mut host, &self.spec, &mut deadline)?;
        host.check_unchanged(&self.spec)?;
        host.idle(deadline)?;
        self.host = Some(host);
        Ok(report)
    }
    /// Close the worker, which may say what it kept.
    pub fn finish(&mut self) -> Result<Option<Kept>> {
        let Some(mut host) = self.host.take() else {
            return Ok(None);
        };
        let kept = host.finish(&self.spec)?;
        host.check_unchanged(&self.spec)?;
        Ok(kept)
    }

    /// Close a discarded preview without certifying its possibly superseded files.
    /// Use `finish` before accepting any report as final.
    pub fn retire_preview(&mut self) -> Result<()> {
        if let Some(mut host) = self.host.take() {
            host.finish(&self.spec)?;
        }
        Ok(())
    }
}
