use crate::{
    cells::{inputs, shown, Order as Listed, Reader, Unlisted},
    json::Replies,
    kept::Kept,
    lanes,
    repeat::{every, owed, repeated, Order},
    CommandSpec, Process, Request, Result,
};
use proof_harness_rules::{Evaluator, Judge, Plan, Schedules, Value};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value as Json};
use sha2::{Digest, Sha256};
use std::{
    mem,
    ops::Range,
    sync::mpsc::sync_channel,
    thread,
    time::{Duration, Instant},
};

#[derive(Debug, Serialize, Deserialize, Clone, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Failure {
    pub index: u64,
    pub input: Vec<i64>,
    pub field: String,
    pub expected: Vec<i64>,
    pub actual: Vec<i64>,
    /// The same row in the application's own values, for contracts that name text or decimals.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub values: Option<Json>,
    /// The step that went wrong in a sequence, counted from one, and what it did.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub step: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub action: Option<String>,
    /// The caller whose step it was, when two run at once.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thread: Option<String>,
    /// The order of concurrent calls that went wrong.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub order: Option<String>,
}

#[derive(Debug, Serialize, Deserialize, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Pairs {
    Every,
    Sampled,
}

impl Pairs {
    /// What a passing run covers. A run without a repeat covers none.
    pub fn of(req: &Request) -> Option<Self> {
        match repeated(req) {
            0 => None,
            _ if every(req) => Some(Self::Every),
            _ => Some(Self::Sampled),
        }
    }
}

fn none(count: &u64) -> bool {
    *count == 0
}

#[derive(Debug, Serialize, Deserialize, Clone, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Report {
    pub status: String,
    pub flow: String,
    pub contract: String,
    pub worker: String,
    pub pid: u32,
    pub request: Request,
    pub executed: u64,
    pub checks: u64,
    pub failed: u64,
    pub first: Option<Failure>,
    pub inputs: String,
    pub observations: String,
    /// Rows sent again in another order. They are not in `executed` or `checks`.
    #[serde(default, skip_serializing_if = "none")]
    pub repeated: u64,
    /// Whether the repeat ran every ordered pair of rows or a sample of them.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pairs: Option<Pairs>,
    /// Named orders the application reported over all rows.
    #[serde(default, skip_serializing_if = "none")]
    pub orders: u64,
    /// The schedules two callers ran in over all rows.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub schedules: Option<Schedules>,
    /// What the worker says about the application's global data, once it has closed.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub kept: Option<Kept>,
}

#[derive(Default)]
pub(super) struct Buffers {
    pub frame: Vec<u8>,
    pub reply: Vec<u8>,
    rows: Vec<i64>,
    replies: Replies,
    /// Canonical observations of a contract over exact values.
    observed: Vec<u8>,
}

const HEADER: usize = 24;
// Fit the entire write into the request pipe even if the worker is flushing a reply.
const WINDOW: usize = if cfg!(any(target_os = "linux", target_os = "macos")) {
    4096
} else {
    512
};

pub fn pipeline_capacity(plan: &Plan, req: &Request) -> usize {
    if !req.exhaustive || req.count > req.batch as u64 || req.count > WINDOW as u64 {
        return 1;
    }
    let width = plan.inputs().len().max(plan.outputs().len());
    // The rows, their repeat and the barrier each have a header.
    let rows = (req.count + repeated(req)) as usize;
    (WINDOW / (3 * HEADER + rows * (width + 1) * 8)).max(1)
}
const MAX_SPARE_BYTES: usize = 1 << 20;
// Amortise clock reads without letting one slow frame run to completion.
const CHECK_ROWS: usize = 16;

fn check_deadline(deadline: Instant) -> Result<()> {
    if Instant::now() >= deadline {
        return Err("worker timeout".into());
    }
    Ok(())
}

// At the protocol limits a single payload can exceed 128 MiB.
pub(super) fn hash_frame(trace: &mut Sha256, frame: &[u8], deadline: Instant) -> Result<()> {
    for chunk in frame[HEADER..].chunks(1 << 20) {
        check_deadline(deadline)?;
        trace.update(chunk);
    }
    check_deadline(deadline)
}

fn should_overlap(count: u64, batch: usize, ni: usize, no: usize) -> bool {
    // One spare holds both wire payloads (including IDs) and the decoded inputs.
    let bytes = 2 * HEADER + batch * (2 * ni + no + 2) * 8;
    count >= 2_048 && batch >= 256 && count >= 2 * batch as u64 && bytes <= MAX_SPARE_BYTES
}

/// A contract over exact values has no 64-bit observations.
fn columns(plan: &Plan) -> usize {
    if plan.rich() {
        0
    } else {
        plan.outputs().len()
    }
}

fn int(bytes: &[u8]) -> i64 {
    i64::from_le_bytes(bytes[..8].try_into().unwrap())
}

impl Buffers {
    pub fn send_ahead(
        &mut self,
        host: &mut Process,
        trials: &[(Plan, String, Request)],
        deadline: Instant,
    ) -> Result<()> {
        let mut frames = Vec::with_capacity(WINDOW);
        let sequence = host.seq;
        for (plan, hash, req) in trials {
            let (ni, no) = (plan.inputs().len(), columns(plan));
            self.prepare(host, req.count as usize, ni, no);
            frames.extend_from_slice(&self.frame);
            let mut rows = plan.enumerate()?;
            for i in 0..req.count {
                if i.is_multiple_of(CHECK_ROWS as u64) {
                    check_deadline(deadline)?;
                }
                frames.extend_from_slice(&i.to_le_bytes());
                for value in rows.next_row().ok_or("exhaustive domain ended early")? {
                    frames.extend_from_slice(&value.to_le_bytes());
                }
            }
            let ids: Vec<_> = Order::new(hash, req).take(repeated(req) as usize).collect();
            for ids in ids.chunks(req.batch) {
                self.repeat(host, plan, ids);
                frames.extend_from_slice(&self.frame);
            }
            self.prepare(host, 0, ni, no);
            frames.extend_from_slice(&self.frame);
        }
        // The usual verifier advances this counter as it checks the queued bytes.
        host.seq = sequence;
        check_deadline(deadline)?;
        host.send_ahead(frames)
    }

    fn prepare(&mut self, host: &mut Process, n: usize, ni: usize, no: usize) {
        host.seq = host.seq.wrapping_add(1);
        self.frame.clear();
        self.frame.reserve(HEADER + n * (ni + 1) * 8);
        self.frame.extend_from_slice(b"RFI1");
        for field in [n, ni, no] {
            self.frame.extend_from_slice(&(field as u32).to_le_bytes());
        }
        self.frame.extend_from_slice(&host.seq.to_le_bytes());
        self.reply.resize(HEADER + n * (no + 1) * 8, 0);
    }

    /// Build a frame from chosen rows of the domain.
    fn repeat(&mut self, host: &mut Process, plan: &Plan, ids: &[u64]) {
        let ni = plan.inputs().len();
        self.prepare(host, ids.len(), ni, columns(plan));
        self.rows.resize(ids.len() * ni, 0);
        for (id, row) in ids.iter().zip(self.rows.chunks_exact_mut(ni)) {
            plan.row_at(*id, row);
            self.frame.extend_from_slice(&id.to_le_bytes());
            for v in row {
                self.frame.extend_from_slice(&v.to_le_bytes());
            }
        }
    }

    /// Nothing may arrive that no request asked for.
    pub(super) fn barrier(&mut self, host: &mut Process, plan: &Plan) -> Result<()> {
        self.prepare(host, 0, plan.inputs().len(), columns(plan));
        self.exchange(host, plan, |_| {})
    }

    /// Hash everything the application returned, one row after another.
    pub fn hash_observed(&self, trace: &mut Sha256, deadline: Instant) -> Result<()> {
        let orders = &self.replies.unlisted.orders;
        if orders.is_empty() {
            let rich = !self.replies.rows.is_empty();
            return hash_frame(
                trace,
                if rich { &self.observed } else { &self.reply },
                deadline,
            );
        }
        let n = u32::from_le_bytes(self.reply[4..8].try_into().unwrap()) as usize;
        let width = (self.reply.len() - HEADER) / n;
        for (row, bytes) in self.reply[HEADER..].chunks_exact(width).enumerate() {
            trace.update(bytes);
            let Some(orders) = orders.get(&row) else {
                continue;
            };
            trace.update((orders.len() as u64).to_le_bytes());
            for order in orders {
                trace.update((order.name.len() as u64).to_le_bytes());
                trace.update(&order.name);
                order
                    .cells
                    .iter()
                    .for_each(|cell| trace.update(cell.to_le_bytes()));
            }
        }
        check_deadline(deadline)
    }

    fn exchange(
        &mut self,
        host: &mut Process,
        plan: &Plan,
        after_write: impl FnOnce(&[u8]),
    ) -> Result<()> {
        if host.reads_values(plan) {
            host.values(plan, (&self.frame, &mut self.reply), &mut self.replies)?;
            after_write(&self.frame);
        } else {
            self.replies.clear();
            host.exchange(&self.frame, &mut self.reply, after_write)?;
        }
        host.served += u64::from(u32::from_le_bytes(self.frame[4..8].try_into().unwrap()));
        if self.reply[..4] != *b"RFO1" || self.frame[4..HEADER] != self.reply[4..HEADER] {
            return Err("worker reply shape, sequence or magic mismatch".into());
        }
        Ok(())
    }

    /// Exchange one contiguous range of rows.
    #[allow(clippy::too_many_arguments)]
    pub fn batches(
        &mut self,
        host: &mut Process,
        plan: &Plan,
        (req, spec): (&Request, &CommandSpec),
        (rows, size): (Range<u64>, usize),
        deadline: &mut Instant,
        mut sent: impl FnMut(&[u8], Instant) -> Result<()>,
        mut consume: impl FnMut(u64, Instant, &mut Self) -> Result<()>,
    ) -> Result<()> {
        let (ni, no) = (plan.inputs().len(), columns(plan));
        let mut domain = req
            .exhaustive
            .then(|| plan.enumerate_from(rows.start))
            .transpose()?;
        let end = rows.end;
        for base in rows.step_by(size) {
            // A long exhaustive proof may outlast one timeout, but no single batch may.
            if req.exhaustive && base != 0 {
                renew(host, spec, 1, deadline)?;
            }
            let deadline = *deadline;
            check_deadline(deadline)?;
            let n = (end - base).min(size as u64) as usize;
            self.prepare(host, n, ni, no);
            check_deadline(deadline)?;
            self.rows.resize(n * ni, 0);
            for (j, row) in self.rows.chunks_exact_mut(ni).enumerate() {
                if j.is_multiple_of(CHECK_ROWS) {
                    check_deadline(deadline)?;
                }
                let id = base + j as u64;
                if let Some(cursor) = &mut domain {
                    row.copy_from_slice(cursor.next_row().ok_or("exhaustive domain ended early")?);
                } else if let Some(values) = &req.input {
                    row.copy_from_slice(values)
                } else {
                    plan.fill(id, req.seed, row)
                }
                self.frame.extend_from_slice(&id.to_le_bytes());
                for v in row {
                    self.frame.extend_from_slice(&v.to_le_bytes());
                }
            }
            check_deadline(deadline)?;
            // Preserve a timeout in the post-write hook ahead of a subsequent read error.
            let mut hashed = Ok(());
            let exchanged = self.exchange(host, plan, |frame| {
                hashed = sent(frame, deadline);
            });
            hashed.and(exchanged)?;
            consume(base, deadline, self)?;
        }
        if end == req.offset + req.count && domain.is_some_and(|mut d| d.next_row().is_some()) {
            return Err("exhaustive domain has unchecked rows".into());
        }
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn overlap(
        &mut self,
        host: &mut Process,
        plan: &Plan,
        run: (&Request, &CommandSpec),
        span: (Range<u64>, usize),
        deadline: &mut Instant,
        sent: impl FnMut(&[u8], Instant) -> Result<()>,
        mut check: impl FnMut(u64, Instant, &mut Self) -> Result<()> + Send,
    ) -> Result<()> {
        thread::scope(|scope| {
            let (submit, jobs) = sync_channel::<(u64, Instant, Self)>(1);
            let (recycle, returned) = sync_channel(1);
            let verifier = thread::Builder::new()
                .spawn_scoped(scope, move || -> Result<()> {
                    for (base, deadline, mut batch) in jobs {
                        check(base, deadline, &mut batch)?;
                        if recycle.send(batch).is_err() {
                            break;
                        }
                    }
                    Ok(())
                })
                .map_err(|e| format!("could not start verifier: {e}"))?;

            // Acquire the previous buffer only after exchanging the next frame.
            // Moving both endpoints into the callback closes them on every exit.
            let mut spare = Some(Self::default());
            let exchanges = self.batches(
                host,
                plan,
                run,
                span,
                deadline,
                sent,
                move |base, deadline, full| {
                    let next = match spare.take() {
                        Some(buffer) => buffer,
                        None => returned.recv().map_err(|_| "verifier stopped")?,
                    };
                    submit
                        .send((base, deadline, mem::replace(full, next)))
                        .map_err(|_| "verifier stopped".into())
                },
            );

            // Finish the last check before the barrier. Its error precedes any later I/O error.
            verifier
                .join()
                .map_err(|_| "verifier panicked")?
                .and(exchanges)
        })
    }

    pub fn verify(
        &mut self,
        host: &mut Process,
        spec: &CommandSpec,
        plan: &Plan,
        source_hash: &str,
        req: &Request,
        deadline: &mut Instant,
    ) -> Result<Report> {
        let (ni, no) = (plan.inputs().len(), columns(plan));
        host.announce(plan, req)?;
        let mut checker = Checker::new(plan, req.exhaustive);
        let mut trace = Trace::default();
        // The row this process answered last. Copies of it may take the final rows.
        let mut before = req.count.checked_sub(1);
        let spread = req.exhaustive && spec.jobs > 1 && host.sent_all_verified();
        let end = req.offset + req.count;
        let mut next = req.offset;
        // Measure a growing prefix. Only work worth more than another start-up is shared.
        let mut segment = if spread { 1 } else { req.count };
        while next < end {
            let rows = next..end.min(next.saturating_add(segment));
            let size = req.batch.min(segment as usize);
            let count = rows.end - rows.start;
            let started = Instant::now();
            next = rows.end;
            let Trace {
                inputs,
                observations,
            } = &mut trace;
            let sent = |frame: &[u8], deadline| hash_frame(inputs, frame, deadline);
            let check = |base, deadline, batch: &mut Self| {
                checker.check(|j| base + j as u64, deadline, batch)?;
                batch.hash_observed(observations, deadline)
            };
            let span = (rows, size);
            if should_overlap(count, size, ni, no) {
                self.overlap(host, plan, (req, spec), span, deadline, sent, check)?;
            } else {
                self.batches(host, plan, (req, spec), span, deadline, sent, check)?;
            }
            if spread && next < end {
                let (elapsed, startup) = (started.elapsed(), host.startup());
                let row = elapsed / count as u32;
                let left = end - next;
                // The first reply includes start-up, and a brief one is mostly overhead.
                let startup = startup.filter(|_| elapsed >= MEASURABLE);
                let layout =
                    startup.and_then(|s| lanes::Layout::choose(spec.jobs, row, s, left, req));
                if let Some(layout) = layout {
                    layout.run(host, plan, (req, spec), next..end, &mut checker, &mut trace)?;
                    before = None;
                    *deadline = host.arm(spec.timeout)?;
                    break;
                }
                segment = segment.saturating_mul(4);
            }
        }
        check_deadline(*deadline)?;
        // Rows sent ahead must be read back even when the first pass failed.
        let passed = checker.failed == 0;
        let mut repeats = 0;
        if passed || !host.sent_all_verified() {
            repeats = repeated(req);
            let mut again = Again::new(plan, Order::new(source_hash, req), passed);
            again.previous = before;
            let mut left = repeats;
            if spread && passed && every(req) && !plan.threads() {
                let run = (req, spec, source_hash);
                left = lanes::share(&mut again, self, host, run, repeats, deadline)?;
            }
            again.run(self, host, (req, spec), left, deadline)?;
            if passed && again.checker.failed != 0 {
                // A race need not show the first time.
                (checker.failed, checker.first) = (again.checker.failed, again.checker.first);
            }
        }
        self.barrier(host, plan)?;
        Ok(Report {
            status: if checker.failed == 0 { "pass" } else { "fail" }.into(),
            flow: plan.name().into(),
            contract: source_hash.into(),
            worker: host.digest.clone(),
            pid: host.pid,
            request: req.clone(),
            executed: req.count,
            checks: checker.checks,
            failed: checker.failed,
            first: checker.first,
            inputs: hex::encode(trace.inputs.finalize()),
            observations: hex::encode(trace.observations.finalize()),
            repeated: if checker.failed == 0 { repeats } else { 0 },
            pairs: Pairs::of(req).filter(|_| checker.failed == 0),
            orders: checker.orders,
            schedules: checker.schedules,
            kept: None,
        })
    }
}

/// Rows that all matched once, sent again in another order.
pub(super) struct Again<'a> {
    order: Order,
    pub checker: Checker<'a>,
    /// Whether the first pass matched. Otherwise the replies are only read back.
    passed: bool,
    previous: Option<u64>,
}

impl<'a> Again<'a> {
    pub fn new(plan: &'a Plan, order: Order, passed: bool) -> Self {
        let mut checker = Checker::new(plan, true);
        checker.named = true;
        Self {
            order,
            checker,
            passed,
            previous: None,
        }
    }

    pub fn run(
        &mut self,
        batch: &mut Buffers,
        host: &mut Process,
        (req, spec): (&Request, &CommandSpec),
        mut left: u64,
        deadline: &mut Instant,
    ) -> Result<()> {
        let plan = self.checker.plan;
        // The first pass showed that this many rows fit in one timeout.
        let first = req.count.min(req.batch as u64);
        let ahead = !host.sent_all_verified();
        let mut size = if ahead { req.batch as u64 } else { first };
        while left > 0 {
            let ids: Vec<_> = (&mut self.order).take(left.min(size) as usize).collect();
            left -= ids.len() as u64;
            // A repeat that was sent ahead can hold more rows than the first pass.
            let times = if ahead {
                ids.len().div_ceil(first as usize)
            } else {
                1
            };
            renew(host, spec, times as u32, deadline)?;
            batch.repeat(host, plan, &ids);
            let (served, started) = (host.served, Instant::now());
            batch.exchange(host, plan, |_| {})?;
            if started.elapsed() < quick(spec) {
                size = (size * 8).min(req.batch as u64);
            }
            let before = self.checker.rows;
            self.checker.check(|j| ids[j], *deadline, batch)?;
            if self.passed && !plan.threads() {
                self.checker
                    .independent(&ids, before, self.previous, served)?;
            }
            self.previous = ids.last().copied();
        }
        Ok(())
    }
}

impl Buffers {
    /// Keep the process of a passing run answering until it has served enough calls.
    /// `adjacent` says that it answered nothing after that run.
    pub fn top_up(
        &mut self,
        host: &mut Process,
        spec: &CommandSpec,
        plan: &Plan,
        (report, adjacent): (&mut Report, bool),
        deadline: &mut Instant,
    ) -> Result<()> {
        let req = &report.request;
        let more = owed(req, host.served);
        if more == 0 || report.failed != 0 {
            return Ok(());
        }
        let mut order = Order::new(&report.contract, req);
        let previous = order.nth(report.repeated as usize - 1);
        let mut again = Again::new(plan, order, true);
        again.previous = previous.filter(|_| adjacent);
        again.run(self, host, (req, spec), more, deadline)?;
        self.barrier(host, plan)?;
        if again.checker.failed != 0 {
            (report.failed, report.first) = (again.checker.failed, again.checker.first);
            (report.status, report.repeated, report.pairs) = ("fail".into(), 0, None);
        } else {
            report.repeated += more;
        }
        Ok(())
    }
}

const MEASURABLE: Duration = Duration::from_millis(5);

/// Eight times as many rows would still take a small part of the timeout.
fn quick(spec: &CommandSpec) -> Duration {
    spec.timeout / 64
}

/// Allow this many timeouts from now. Waking the watchdog for every small batch would cost more than the batch.
fn renew(host: &Process, spec: &CommandSpec, times: u32, deadline: &mut Instant) -> Result<()> {
    check_deadline(*deadline)?;
    let left = deadline.saturating_duration_since(Instant::now());
    if spec.timeout.saturating_sub(left) > quick(spec) {
        *deadline = host.arm(spec.timeout * times)?;
    }
    Ok(())
}

/// Both sides of every exchange, in row order and independent of batch boundaries.
#[derive(Default)]
pub(super) struct Trace {
    pub inputs: Sha256,
    pub observations: Sha256,
}

/// Compare observations with a separate evaluation of the contract.
pub(super) struct Checker<'a> {
    pub plan: &'a Plan,
    engine: Engine<'a>,
    exhaustive: bool,
    /// Always name the values of the first failure.
    named: bool,
    pub failed: u64,
    checks: u64,
    orders: u64,
    rows: u64,
    schedules: Option<Schedules>,
    pub first: Option<Failure>,
    /// How many rows this checker had compared before the first failure.
    first_at: u64,
}

enum Engine<'a> {
    Cells(Evaluator<'a>),
    Values(Judge),
}

impl<'a> Checker<'a> {
    pub fn new(plan: &'a Plan, exhaustive: bool) -> Self {
        let engine = if plan.rich() {
            Engine::Values(Judge::default())
        } else {
            Engine::Cells(plan.evaluator())
        };
        Self {
            plan,
            engine,
            exhaustive,
            named: plan.typed(),
            failed: 0,
            checks: 0,
            orders: 0,
            rows: 0,
            schedules: None,
            first: None,
            first_at: 0,
        }
    }

    /// Refuse a repeated row that no longer matches. `ids` were compared after `before` other rows.
    fn independent(
        &self,
        ids: &[u64],
        before: u64,
        previous: Option<u64>,
        served: u64,
    ) -> Result<()> {
        let Some(Failure {
            values: Some(found),
            ..
        }) = &self.first
        else {
            return Ok(());
        };
        let at = (self.first_at - before) as usize;
        let previous = at.checked_sub(1).map(|j| ids[j]).or(previous);
        let previous = previous.map_or(String::new(), |id| {
            let mut row = vec![0; self.plan.inputs().len()];
            self.plan.row_at(id, &mut row);
            format!(", the last with {}", inputs(self.plan, &row))
        });
        Err(format!(
            "the answer depends on earlier inputs: {} matched the first time, but when repeated in \
             another order expected {} and got {} after {} earlier calls{previous}",
            found["input"],
            found["expected"],
            found["actual"],
            served + at as u64
        ))
    }

    pub fn merge(&mut self, other: Self) {
        self.failed += other.failed;
        self.checks += other.checks;
        self.orders += other.orders;
        self.schedules = Schedules::join(self.schedules, other.schedules);
        self.first = [self.first.take(), other.first]
            .into_iter()
            .flatten()
            .min_by_key(|failure| failure.index);
    }

    /// Compare one batch. `at` gives the index that each of its rows must have.
    pub fn check(
        &mut self,
        at: impl Fn(usize) -> u64,
        deadline: Instant,
        batch: &mut Buffers,
    ) -> Result<()> {
        let plan = self.plan;
        let (ni, no) = (plan.inputs().len(), columns(plan));
        batch.observed.clear();
        batch.observed.resize(HEADER, 0);
        for (j, bytes) in batch.reply[HEADER..].chunks_exact((no + 1) * 8).enumerate() {
            if j.is_multiple_of(CHECK_ROWS) {
                check_deadline(deadline)?;
            }
            let index = at(j);
            if int(bytes) as u64 != index {
                check_deadline(deadline)?;
                return Err(format!("wrong row ID at index {index}"));
            }
            let input = &batch.rows[j * ni..(j + 1) * ni];
            if self.exhaustive {
                // Independently rank each validated tuple. A duplicate or gap must fail
                // even if the worker echoes the right ID and the final row count matches.
                let rank = plan.inputs().iter().zip(input).fold(0, |rank, (d, v)| {
                    rank * (d.hi - d.lo + 1) as u64 + (v - d.lo) as u64
                });
                if rank != index {
                    return Err(format!("wrong exhaustive input at index {index}"));
                }
            }
            let found = match &mut self.engine {
                Engine::Cells(eval) => match eval.evaluate(input) {
                    Ok(want) => {
                        let row = Row {
                            plan,
                            index,
                            input,
                            want,
                            named: self.named,
                        };
                        let cells = bytes[8..].as_chunks::<8>().0;
                        let orders = batch.replies.unlisted.orders.get(&j);
                        self.orders += orders.map_or(0, |orders| orders.len() as u64);
                        Ok(match orders {
                            Some(orders) => orders.iter().find_map(|order| row.order(order)),
                            None => row.compare(j, cells, &batch.replies.unlisted),
                        })
                    }
                    Err(e) => Err(e),
                },
                Engine::Values(judge) => {
                    let reply = batch.replies.rows.get(j).ok_or("missing reply")?;
                    judge.check(plan, input, reply).map(|verdict| {
                        self.orders += verdict.orders;
                        self.schedules = Schedules::join(self.schedules, verdict.schedules);
                        let trace = verdict.trace.as_bytes();
                        batch.observed.extend_from_slice(&index.to_le_bytes());
                        batch
                            .observed
                            .extend_from_slice(&(trace.len() as u64).to_le_bytes());
                        batch.observed.extend_from_slice(trace);
                        verdict.mismatch.map(|found| Failure {
                            index,
                            input: input.to_vec(),
                            field: plan.outputs().nth(found.output).unwrap().name.clone(),
                            expected: vec![],
                            actual: vec![],
                            values: Some(found.values),
                            step: found.step,
                            action: found.action,
                            thread: found.thread,
                            order: found.order,
                        })
                    })
                }
            };
            self.checks += match &self.engine {
                Engine::Cells(eval) => eval.compared(),
                Engine::Values(judge) => judge.compared(),
            };
            let failure = found.map_err(|e| {
                let late = check_deadline(deadline).err();
                late.unwrap_or_else(|| format!("case {index}: {e}"))
            })?;
            if let Some(failure) = failure {
                self.failed += 1;
                if self.first.is_none() {
                    (self.first, self.first_at) = (Some(failure), self.rows);
                }
            }
            self.rows += 1;
        }
        check_deadline(deadline)
    }
}

/// Lay out what another process returned as if a worker had replied.
fn fill(
    batch: &mut Buffers,
    table: &Reader,
    plan: &Plan,
    rows: &[Vec<i64>],
    returned: &[Value],
) -> Result<()> {
    let width = (columns(plan) + 1) * 8;
    batch.replies.clear();
    batch.rows.clear();
    batch.reply.clear();
    batch.reply.resize(HEADER + rows.len() * width, 0);
    batch.reply[4..8].copy_from_slice(&(rows.len() as u32).to_le_bytes());
    for (j, case) in rows.iter().enumerate() {
        batch.rows.extend_from_slice(&case[1..]);
        let reply = &mut batch.reply[HEADER + j * width..][..width];
        reply[..8].copy_from_slice(&case[0].to_le_bytes());
        batch
            .replies
            .store(table, j, &returned[j], &mut reply[8..])?;
    }
    Ok(())
}

/// Checks rows that another process ran, exactly as if a supervised worker had run them.
pub struct External<'a> {
    checker: Checker<'a>,
    /// The comparison of repeated rows and the last row it saw.
    again: Option<(Checker<'a>, Option<u64>)>,
    table: Reader<'a>,
    batch: Buffers,
    observations: Sha256,
}

impl<'a> External<'a> {
    pub fn new(plan: &'a Plan) -> Self {
        Self {
            checker: Checker::new(plan, true),
            again: None,
            table: Reader::new(plan),
            batch: Buffers::default(),
            observations: Sha256::new(),
        }
    }

    /// Compare one batch. Each input row follows its index, and `returned` has one entry for each.
    pub fn check(
        &mut self,
        rows: &[Vec<i64>],
        returned: &[Value],
        deadline: Instant,
    ) -> Result<()> {
        let batch = &mut self.batch;
        fill(batch, &self.table, self.checker.plan, rows, returned)?;
        self.checker.check(|j| rows[j][0] as u64, deadline, batch)?;
        batch.hash_observed(&mut self.observations, deadline)
    }

    pub fn failed(&self) -> bool {
        self.checker.failed != 0
    }

    /// Compare rows that all matched once, sent again in another order after the first `count` rows.
    pub fn check_again(
        &mut self,
        rows: &[Vec<i64>],
        returned: &[Value],
        (count, deadline): (u64, Instant),
    ) -> Result<()> {
        let plan = self.checker.plan;
        let again = self.again.get_or_insert_with(|| {
            let mut checker = Checker::new(plan, true);
            checker.named = true;
            (checker, count.checked_sub(1))
        });
        fill(&mut self.batch, &self.table, plan, rows, returned)?;
        let ids: Vec<_> = rows.iter().map(|row| row[0] as u64).collect();
        let before = again.0.rows;
        again.0.check(|j| ids[j], deadline, &mut self.batch)?;
        again.0.independent(&ids, before, again.1, count + before)?;
        again.1 = ids.last().copied();
        Ok(())
    }

    /// The verdict in the fields of an ordinary report.
    pub fn finish(self) -> Json {
        let mut verdict = json!({
            "failed": self.checker.failed, "checks": self.checker.checks, "first": self.checker.first,
            "observations": hex::encode(self.observations.finalize()),
        });
        if let Some((again, _)) = &self.again {
            verdict["repeated"] = again.rows.into();
        }
        if self.checker.orders != 0 {
            verdict["orders"] = self.checker.orders.into();
        }
        if let Some(schedules) = self.checker.schedules {
            verdict["schedules"] = json!(schedules);
        }
        verdict
    }
}

/// One row of a contract whose observations are 64-bit cells.
struct Row<'a> {
    plan: &'a Plan,
    index: u64,
    input: &'a [i64],
    want: &'a [i64],
    named: bool,
}

impl Row<'_> {
    fn compare(&self, row: usize, cells: &[[u8; 8]], unlisted: &Unlisted) -> Option<Failure> {
        let differs = |(want, cell): (&i64, &[u8; 8])| i64::from_le_bytes(*cell) != *want;
        let mismatch = self.want.iter().zip(cells).position(differs);
        // A stand-in can never be mistaken for the value it replaced.
        let odd = unlisted.first(row, cells.len());
        let column = [mismatch, odd].into_iter().flatten().min()?;
        let actual: Vec<_> = cells.iter().map(|&a| i64::from_le_bytes(a)).collect();
        Some(self.failure(column, row, actual, unlisted))
    }
    fn order(&self, order: &Listed) -> Option<Failure> {
        let mismatch = self.want.iter().zip(&order.cells).position(|(a, b)| a != b);
        let odd = order.unlisted.first(0, order.cells.len());
        let column = [mismatch, odd].into_iter().flatten().min()?;
        let mut failure = self.failure(column, 0, order.cells.clone(), &order.unlisted);
        failure.order = Some(order.name.clone());
        Some(failure)
    }
    #[cold]
    fn failure(&self, column: usize, row: usize, actual: Vec<i64>, unlisted: &Unlisted) -> Failure {
        let named = self.named || !unlisted.cells.is_empty();
        let values = named.then(|| shown(self.plan, row, self.input, self.want, &actual, unlisted));
        Failure {
            index: self.index,
            input: self.input.to_vec(),
            field: self.plan.outputs().nth(column).unwrap().name.clone(),
            expected: self.want.to_vec(),
            actual,
            values,
            step: None,
            action: None,
            thread: None,
            order: None,
        }
    }
}
