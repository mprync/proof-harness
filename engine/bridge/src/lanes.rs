//! Share one exhaustive proof between copies of a worker.
//!
//! Lanes claim batches from one counter and check them. A single collator hashes both
//! sides in row order, so a shared proof has exactly the receipt of a serial one.
use crate::{
    kept::Kept,
    repeat::{owed, Order},
    verify::{hash_frame, Again, Buffers, Checker, Trace},
    CommandSpec, Process, Request, Result,
};
use proof_harness_rules::Plan;
use std::{
    collections::BTreeMap,
    ops::Range,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc::{channel, Receiver, Sender},
        Mutex,
    },
    thread,
    time::{Duration, Instant},
};

const WORTHWHILE: Duration = Duration::from_millis(200);
const MEASURED: Duration = Duration::from_millis(100);
/// Finished batches may wait for an earlier one, but only this many for each lane.
const BUFFERS: usize = 4;

pub(super) struct Layout {
    lanes: usize,
    batch: usize,
}

type Done = (u64, Result<Buffers>);

struct Shared<'a> {
    plan: &'a Plan,
    req: &'a Request,
    spec: &'a CommandSpec,
    rows: Range<u64>,
    batch: usize,
    digest: String,
    next: AtomicU64,
    stop: AtomicBool,
    pool: Mutex<Receiver<Buffers>>,
}

/// How many workers to share this much work between. Another one must clearly save more than its start-up.
fn useful(jobs: usize, work: Duration, startup: Duration) -> usize {
    let startup = startup.max(Duration::from_millis(10));
    if work <= WORTHWHILE.max(startup * 4) {
        return 1;
    }
    jobs.min(1 + (work.as_nanos() / (startup.as_nanos() * 2)) as usize)
}

impl Layout {
    /// Start another worker only when the time saved clearly exceeds its start-up.
    pub fn choose(
        jobs: usize,
        row: Duration,
        startup: Duration,
        left: u64,
        req: &Request,
    ) -> Option<Self> {
        let work = row.checked_mul(left as u32)?;
        let lanes = useful(jobs, work, startup).min(left as usize);
        let batch = (left as usize / (lanes * 16)).clamp(1, req.batch);
        (lanes > 1).then_some(Self { lanes, batch })
    }

    pub fn run<'a>(
        self,
        host: &mut Process,
        plan: &'a Plan,
        (req, spec): (&'a Request, &'a CommandSpec),
        rows: Range<u64>,
        checker: &mut Checker<'a>,
        trace: &mut Trace,
    ) -> Result<()> {
        let (recycle, pool) = channel();
        for _ in 0..self.lanes * BUFFERS {
            recycle.send(Buffers::default()).unwrap();
        }
        let shared = Shared {
            plan,
            req,
            spec,
            rows,
            batch: self.batch,
            digest: host.digest.clone(),
            next: AtomicU64::new(0),
            stop: AtomicBool::new(false),
            pool: Mutex::new(pool),
        };
        let copies = thread::scope(|scope| {
            let (submit, finished) = channel::<Done>();
            let mut lanes = Vec::with_capacity(self.lanes);
            let mut primary = Some(&mut *host);
            for _ in 0..self.lanes {
                let (host, submit, shared) = (primary.take(), submit.clone(), &shared);
                let lane = thread::Builder::new().spawn_scoped(scope, move || match host {
                    Some(host) => Ok((shared.lane(&mut Worker::Primary(host), submit)?, None)),
                    None => {
                        let mut worker = Worker::Extra(None);
                        let checked = shared.lane(&mut worker, submit)?;
                        Ok((checked, worker.finish(shared.spec)?))
                    }
                });
                match lane {
                    Ok(lane) => lanes.push(lane),
                    Err(e) => {
                        shared.stop.store(true, Ordering::Relaxed);
                        return Err(format!("could not start a lane: {e}"));
                    }
                }
            }
            drop(submit);
            let collated = shared.collate(finished, recycle, trace);
            if collated.is_err() {
                shared.stop.store(true, Ordering::Relaxed);
            }
            let mut result = collated;
            let mut copies = Vec::new();
            for lane in lanes {
                match lane.join().map_err(|_| "lane panicked")? {
                    Ok((checked, copy)) => {
                        checker.merge(checked);
                        copies.extend(copy);
                    }
                    Err(e) => result = result.and(Err(e)),
                }
            }
            result.map(|()| copies)
        })?;
        host.copies.extend(copies);
        Ok(())
    }
}

enum Worker<'a> {
    Primary(&'a mut Process),
    Extra(Option<Box<Process>>),
}

impl Worker<'_> {
    /// Launch on the first claimed batch, so a lane without work starts nothing.
    fn host(&mut self, shared: &Shared) -> Result<&mut Process> {
        match self {
            Worker::Primary(host) => Ok(host),
            Worker::Extra(Some(host)) => Ok(host),
            Worker::Extra(empty) => {
                let run = (shared.plan, shared.req);
                Ok(empty.insert(Box::new(copy(shared.spec, &shared.digest, run)?)))
            }
        }
    }
    /// What a copy kept, unless it never started.
    fn finish(self, spec: &CommandSpec) -> Result<Option<Option<Kept>>> {
        match self {
            Worker::Extra(Some(host)) => end(*host, spec).map(Some),
            _ => Ok(None),
        }
    }
}

fn copy(spec: &CommandSpec, digest: &str, (plan, req): (&Plan, &Request)) -> Result<Process> {
    let mut host = Process::launch(spec)?;
    if host.digest != digest {
        return Err("worker changed during run".into());
    }
    host.announce(plan, req)?;
    Ok(host)
}

fn end(mut host: Process, spec: &CommandSpec) -> Result<Option<Kept>> {
    let kept = host.finish(spec)?;
    host.check_unchanged(spec)?;
    Ok(kept)
}

/// Send the order that covers every pair, and hand parts of it to copies if the function is slow.
/// Returns how many of its rows are left.
pub(super) fn share(
    again: &mut Again,
    batch: &mut Buffers,
    host: &mut Process,
    (req, spec, contract): (&Request, &CommandSpec, &str),
    rows: u64,
    deadline: &mut Instant,
) -> Result<u64> {
    // An application that starts for every row repeats none of them.
    if rows == 0 {
        return Ok(0);
    }
    let owed = owed(req, host.served);
    // Measure calls that this process makes anyway, enough of them to outweigh a short pause.
    let most = owed.max(rows.div_ceil(4)).min(rows);
    let (mut done, started) = (0, Instant::now());
    while done < most && started.elapsed() < MEASURED {
        let next = most.div_ceil(8).max(done).min(most - done);
        again.run(batch, host, (req, spec), next, deadline)?;
        done += next;
    }
    let pace = (started.elapsed() / done as u32, host.startup());
    let (row, Some(startup)) = pace else {
        return Ok(rows - done);
    };
    let Some(parts) = Parts::choose(spec.jobs, (row, startup), rows, owed.max(done)) else {
        return Ok(rows - done);
    };
    parts.run(again, batch, host, (req, spec, contract), done, deadline)?;
    Ok(0)
}

/// Parts of the order that covers every pair, for a function too slow to run it in one process.
/// Each part starts with the last row of the part before it, so no pair is lost between two.
#[derive(Debug, PartialEq)]
pub(super) struct Parts {
    /// Rows for the first process.
    own: u64,
    /// The rows after them that each copy adds, the last one perhaps fewer.
    each: u64,
    rows: u64,
}

impl Parts {
    /// The first process runs at least `owed` rows. More copies than keep pace with it save nothing.
    pub fn choose(
        jobs: usize,
        (row, startup): (Duration, Duration),
        rows: u64,
        owed: u64,
    ) -> Option<Self> {
        let owed = owed.max(1);
        let left = rows.checked_sub(owed)?;
        let most = useful(jobs, row.checked_mul(left as u32)?, startup) as u64;
        let copies = left.div_ceil(owed).min(most - 1);
        if copies == 0 {
            return None;
        }
        let own = owed.max(rows.div_ceil(copies + 1));
        let each = (rows - own).div_ceil(copies);
        Some(Self { own, each, rows })
    }

    /// Where each part starts and how many rows it sends.
    fn spans(&self) -> impl Iterator<Item = (u64, u64)> + '_ {
        let copies = (self.own..self.rows).step_by(self.each as usize);
        let copies = copies.map(|at| (at - 1, 1 + self.each.min(self.rows - at)));
        [(0, self.own)].into_iter().chain(copies)
    }

    /// Run the first part here, of which `done` rows ran before, and every other one in its own copy.
    pub fn run<'a>(
        &self,
        again: &mut Again<'a>,
        batch: &mut Buffers,
        host: &mut Process,
        (req, spec, contract): (&Request, &CommandSpec, &str),
        done: u64,
        deadline: &mut Instant,
    ) -> Result<()> {
        let (plan, digest) = (again.checker.plan, &host.digest.clone());
        let part = |(at, rows): (u64, u64)| {
            let mut order = Order::new(contract, req);
            order.by_ref().take(at as usize).for_each(drop);
            let mut host = copy(spec, digest, (plan, req))?;
            let mut deadline = host.arm(spec.timeout)?;
            let (mut again, mut batch) = (Again::new(plan, order, true), Buffers::default());
            again.run(&mut batch, &mut host, (req, spec), rows, &mut deadline)?;
            batch.barrier(&mut host, plan)?;
            end(host, spec)
        };
        let copies = thread::scope(|scope| {
            let start = |span| thread::Builder::new().spawn_scoped(scope, move || part(span));
            let copies: Vec<_> = self.spans().skip(1).map(start).collect();
            let own = again.run(batch, host, (req, spec), self.own - done, deadline);
            // The first process waits for the copies without a time limit of its own.
            let own = own.and_then(|()| host.idle(*deadline));
            let ended = copies.into_iter().map(|copy| {
                let copy = copy.map_err(|e| format!("could not start a copy: {e}"))?;
                copy.join().map_err(|_| "copy panicked")?
            });
            // Whatever ends first, the error is that of the earliest part.
            let ended: Vec<_> = ended.collect();
            own.and_then(|()| ended.into_iter().collect::<Result<Vec<_>>>())
        })?;
        host.copies.extend(copies);
        *deadline = host.arm(spec.timeout)?;
        Ok(())
    }
}

impl<'a> Shared<'a> {
    fn lane(&self, worker: &mut Worker, submit: Sender<Done>) -> Result<Checker<'a>> {
        let mut checker = Checker::new(self.plan, true);
        loop {
            // Take a buffer before claiming. The earliest claimed batch can then always finish.
            let Ok(mut batch) = self.pool.lock().map_err(|_| "buffer pool failed")?.recv() else {
                break;
            };
            let claim = self.next.fetch_add(1, Ordering::Relaxed);
            let start = self.rows.start + claim * self.batch as u64;
            if start >= self.rows.end || self.stop.load(Ordering::Relaxed) {
                break;
            }
            let end = self.rows.end.min(start + self.batch as u64);
            let done = worker
                .host(self)
                .and_then(|host| self.exchange(host, start..end, &mut batch, &mut checker));
            let failed = done.is_err();
            let _ = submit.send((claim, done.map(|()| batch)));
            if failed {
                break;
            }
        }
        Ok(checker)
    }

    fn exchange(
        &self,
        host: &mut Process,
        rows: Range<u64>,
        batch: &mut Buffers,
        checker: &mut Checker,
    ) -> Result<()> {
        let mut deadline = host.arm(self.spec.timeout)?;
        batch.batches(
            host,
            self.plan,
            (self.req, self.spec),
            (rows, self.batch),
            &mut deadline,
            |_, _| Ok(()),
            |base, deadline, full| checker.check(|j| base + j as u64, deadline, full),
        )?;
        host.idle(deadline)
    }

    fn collate(
        &self,
        finished: Receiver<Done>,
        recycle: Sender<Buffers>,
        trace: &mut Trace,
    ) -> Result<()> {
        let count = (self.rows.end - self.rows.start).div_ceil(self.batch as u64);
        let mut early = BTreeMap::new();
        for claim in 0..count {
            let done = loop {
                if let Some(done) = early.remove(&claim) {
                    break done;
                }
                let (at, done) = finished.recv().map_err(|_| "a lane stopped early")?;
                early.insert(at, done);
            };
            let batch = done?;
            let deadline = Instant::now() + self.spec.timeout;
            hash_frame(&mut trace.inputs, &batch.frame, deadline)?;
            batch.hash_observed(&mut trace.observations, deadline)?;
            let _ = recycle.send(batch);
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const MS: Duration = Duration::from_millis(1);

    #[test]
    fn the_parts_of_an_order_hold_every_step_once() {
        for (rows, owed, jobs) in [
            (3601, 940, 12),
            (4097, 936, 3),
            (1025, 968, 2),
            (5, 0, 9),
            (101, 0, 7),
        ] {
            let row = MS * if rows < 200 { 200 } else { 9 };
            let parts = Parts::choose(jobs, (row, 30 * MS), rows, owed).unwrap();
            let mut next = 0;
            for (at, sent) in parts.spans() {
                // A step goes from one row to the next, so parts meet in one row.
                assert_eq!(at, if next == 0 { 0 } else { next - 1 });
                assert!(sent > 0);
                next = at + sent;
            }
            assert_eq!(next, rows);
            assert!(parts.own >= owed && parts.spans().count() <= jobs);
        }
    }

    #[test]
    fn copies_start_only_when_they_save_time() {
        let choose = |jobs, row, rows, owed| Parts::choose(jobs, (row, 30 * MS), rows, owed);
        assert_eq!(choose(12, MS / 100, 3601, 940), None);
        assert_eq!(choose(1, MS, 3601, 940), None);
        // Four hundred calls that the first process owes anyway.
        assert_eq!(choose(12, MS, 400, 980), None);
        assert_eq!(choose(12, MS, 3601, 940).unwrap().spans().count(), 4);
    }
}
