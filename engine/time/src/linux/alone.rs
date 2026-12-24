//! A thread that wakes alone and only waits again need not wait in the kernel.
//!
//! See `alone.rs` for macOS: it is the same thought. Here the thread stops at each of its calls, so the first one that
//! is not a wait ends this.
use super::{
    calls::{self, Limit},
    clock,
    process::{follow, resume, Call, Registers},
    stops::Stop,
    tracer::Tracer,
    REAL,
};
use crate::advance::World;
use libc::{c_int, cpu_set_t, pid_t};
use std::mem;

/// A call that this thread makes now.
#[derive(Clone, Copy)]
enum Now {
    /// It only looks at the time, whether something has come, or whether somebody waits for it. Nothing did if it returns this.
    Looks(i64),
    /// This wait, without its time. It lasts until then if it returns the number.
    Waits(Call, i64, i64),
}

pub struct Alone {
    pub tid: pid_t,
    /// Something else happens then.
    pub until: i64,
    /// The waits that may still end this way, and those that have.
    pub left: u32,
    pub times: u32,
    now: Option<Now>,
    /// It only waits again, but something else happens before its time.
    rests: bool,
}

/// One processor for the runner and the threads that did nothing but wait since it woke them.
///
/// They take turns. To hand over to another processor each time takes many times longer.
pub struct Shared {
    one: cpu_set_t,
    /// Where each may run otherwise, first the runner.
    old: Vec<(pid_t, cpu_set_t)>,
}

fn allow(tid: pid_t, cpus: &cpu_set_t) {
    // SAFETY: reads a set. If the system refuses, this only takes longer.
    unsafe { libc::sched_setaffinity(tid, mem::size_of::<cpu_set_t>(), cpus) };
}

/// Where a thread may run. Zero is this one.
fn allowed(tid: pid_t) -> Option<cpu_set_t> {
    // SAFETY: fills a set.
    unsafe {
        let mut cpus = mem::zeroed();
        let done = libc::sched_getaffinity(tid, mem::size_of::<cpu_set_t>(), &mut cpus);
        (done == 0).then_some(cpus)
    }
}

impl Shared {
    fn new() -> Option<Self> {
        let old = vec![(0, allowed(0)?)];
        // SAFETY: the number has room in a set.
        let one = unsafe {
            let here = usize::try_from(libc::sched_getcpu()).ok()?;
            let mut one = mem::zeroed();
            (here < libc::CPU_SETSIZE as usize).then(|| libc::CPU_SET(here, &mut one))?;
            one
        };
        allow(0, &one);
        Some(Self { one, old })
    }

    pub fn place(&self, tid: pid_t) -> Option<&cpu_set_t> {
        let mut all = self.old.iter();
        all.find(|(other, _)| *other == tid).map(|(_, cpus)| cpus)
    }

    /// The system refuses if the thread may not run there, and then this only takes longer.
    fn add(&mut self, tid: pid_t) {
        if self.place(tid).is_none() {
            if let Some(cpus) = allowed(tid) {
                self.old.push((tid, cpus));
                allow(tid, &self.one);
            }
        }
    }
}

impl Alone {
    pub fn new(tid: pid_t, until: i64, left: u32) -> Self {
        Self {
            tid,
            until,
            left,
            times: 0,
            now: None,
            rests: false,
        }
    }
}

impl Tracer {
    /// Whether every call of this thread stops, because it woke alone and has done nothing yet.
    pub fn goes_alone(&self, tid: pid_t) -> bool {
        self.alone.as_ref().is_some_and(|alone| alone.tid == tid)
    }

    /// Whether it is in a call now, which always ends at once.
    pub fn calls_alone(&self) -> bool {
        self.alone.as_ref().is_some_and(|alone| alone.now.is_some())
    }

    /// It does something else now, or the runner goes on by itself. The waits that ended here still count.
    pub fn joins(&mut self) {
        if let Some(alone) = self.alone.take() {
            self.times += alone.times;
            if !alone.rests {
                self.parts();
            }
        }
    }

    /// This thread is about to wake, and will probably only wait again.
    pub fn shares(&mut self, tid: pid_t) {
        self.shared = self.shared.take().or_else(Shared::new);
        if let Some(shared) = &mut self.shared {
            shared.add(tid);
        }
    }

    /// Every thread may run where it could before. None has made another call than to wait since, so it cannot tell.
    pub fn parts(&mut self) {
        for (tid, cpus) in self.shared.take().map_or(Vec::new(), |shared| shared.old) {
            allow(tid, &cpus);
        }
    }

    /// A new thread or process may run where the one that made it could.
    pub fn frees(&self, by: pid_t, tid: pid_t) {
        if let Some(cpus) = self.shared.as_ref().and_then(|shared| shared.place(by)) {
            allow(tid, cpus);
        }
    }

    /// The thread that goes alone starts or ends a call.
    pub fn goes(&mut self, tid: pid_t) {
        let done =
            Registers::read(tid).and_then(|registers| match self.alone.as_mut()?.now.take() {
                None => self.asks(tid, registers),
                Some(now) => self.told(tid, registers, now),
            });
        if done.is_some() {
            follow(tid, 0);
        } else if self.goes_alone(tid) {
            self.joins();
            resume(tid, 0);
        }
    }

    /// It is about to make a call. Nothing if that is more than a wait.
    fn asks(&mut self, tid: pid_t, mut registers: Registers) -> Option<()> {
        let call = registers.call();
        let pid = self.threads.get(&tid)?.pid;
        let process = self.processes.get(&pid)?;
        let wakes =
            [libc::FUTEX_WAKE, libc::FUTEX_WAKE_BITSET].contains(&(call.args[1] as c_int & 0x7f));
        let reads = call.number == libc::SYS_clock_gettime && call.args[2] == REAL;
        let now = if reads || call.number == libc::SYS_futex && wakes {
            Now::Looks(0)
        } else if let Some(result) = clock::answer(self.page, &call, &process.memory) {
            registers.answer(tid, result);
            Now::Looks(result)
        } else {
            let timed = calls::timed(&call, &process.memory)?;
            let left = match timed.limit {
                Limit::After(span) => span,
                Limit::At(clock, at) => clock::left(self.page, clock, at),
            };
            // The kernel's own clock is behind, so it would still wait for a moment that has passed on the moved one.
            if left <= 0 && matches!(timed.limit, Limit::After(_)) {
                Now::Looks(timed.late)
            } else {
                let due = clock::now(self.page).saturating_add(left.max(0));
                if !self.may(due) {
                    self.alone.as_mut()?.rests = true;
                    return None;
                }
                let mut args = call.args;
                args[timed.at] = 0;
                if !timed.counts {
                    if process.scratch == 0 {
                        // This makes room, and then the thread makes its call again.
                        self.joins();
                        self.place(&Stop::new(tid, pid, registers));
                        return None;
                    }
                    args[timed.at] = process.scratch + self.threads[&tid].place;
                    process.memory.put_words(args[timed.at], &[0, 0]);
                }
                registers.set_args(&args);
                registers.write(tid);
                Now::Waits(call, due, timed.late)
            }
        };
        self.alone.as_mut()?.now = Some(now);
        Some(())
    }

    fn may(&self, due: i64) -> bool {
        let alone = self.alone.as_ref();
        alone.is_some_and(|alone| alone.left > 0 && due < alone.until)
    }

    /// Its call has ended. Nothing if something had come.
    fn told(&mut self, tid: pid_t, mut registers: Registers, now: Now) -> Option<()> {
        let (call, due, late) = match now {
            Now::Looks(nothing) => return (registers.result() == nothing).then_some(()),
            Now::Waits(call, due, late) => (call, due, late),
        };
        registers.restore(&call.args);
        registers.write(tid);
        if registers.result() != late {
            return None;
        }
        let pid = self.threads.get(&tid)?.pid;
        calls::clear_lists(&call, &self.processes.get(&pid)?.memory);
        self.reach(due);
        let alone = self.alone.as_mut()?;
        alone.left -= 1;
        alone.times += 1;
        Some(())
    }
}
