//! A thread that wakes alone and only waits again moves time by itself.
//!
//! Every program with a heartbeat does little else, and to wake a thread from outside costs far more than its work.
//! A thread that has not called the kernel since it woke cannot have sent, stored or started anything or woken
//! another thread. So the application still rests as it did when the runner woke this one.
use crate::{page::Page, system, waits};
use libc::pid_t;
use std::sync::atomic::{AtomicI32, AtomicI64, AtomicU32, AtomicU64, Ordering::*};

const NOBODY: u32 = 0;
/// The thread may move time once it has woken.
const LENT: u32 = 1;
/// It moves time now.
const MOVES: u32 = 2;
/// It is about to wait, and then it is the turn of another.
const TURNS: u32 = 3;

/// What one question about them adds to the calls to the kernel.
const ONE: u64 = 1 << 32;
/// How often a thread that has just woken looks whether all others rest.
const TRIES: u32 = 256;

/// Who may move time, how far and how often.
#[repr(C)]
pub struct Alone {
    state: AtomicU32,
    pid: AtomicI32,
    thread: AtomicU32,
    /// The waits that may still end this way, and those that have.
    left: AtomicU32,
    times: AtomicU32,
    /// Something else happens then.
    until: AtomicI64,
    /// Nobody may move time any further.
    end: AtomicI64,
    /// The calls to the kernel when the thread woke, or zero before that.
    calls: AtomicU64,
    /// How often a thread of its process had stopped doing nothing by then.
    stirs: AtomicU32,
    /// How many threads the system kept for later by then.
    parked: AtomicI32,
}

impl Page {
    /// Let this thread move time from its next wait on, for `most` waits.
    pub fn lend(&self, pid: pid_t, thread: u32, [until, end]: [i64; 2], most: u32) {
        let alone = &self.alone;
        alone.pid.store(pid, Relaxed);
        alone.thread.store(thread, Relaxed);
        alone.left.store(most, Relaxed);
        alone.times.store(0, Relaxed);
        alone.until.store(until, Relaxed);
        alone.end.store(end, Relaxed);
        alone.calls.store(0, Relaxed);
        alone.state.store(LENT, Release);
    }

    /// Only the runner moves time from now on. The application rests, so nobody moves it now.
    ///
    /// How many waits have ended without the runner.
    pub fn reclaim(&self) -> u32 {
        self.alone.state.store(NOBODY, Release);
        self.alone.times.swap(0, AcqRel)
    }

    fn mine(&self, state: u32) -> bool {
        let alone = &self.alone;
        alone.state.load(Acquire) == state
            && alone.thread.load(Relaxed) == system::thread()
            && alone.pid.load(Relaxed) == system::pid()
    }

    /// The calls to the kernel, this one included, if every other thread of this process waits and did so ever since.
    ///
    /// The calls alone would not show one that ran while this thread asked the kernel for something itself.
    fn calls(&self) -> Option<u64> {
        let (calls, threads) = system::calls()?;
        let (idle, stirs) = self.idle()?;
        let still = threads - 1 - idle <= self.alone.parked.load(Relaxed)
            && stirs == self.alone.stirs.load(Relaxed);
        still.then_some(calls)
    }

    /// This thread's wait is over.
    pub fn woke(&self) {
        if !self.mine(LENT) {
            return;
        }
        let (alone, parked) = (&self.alone, system::parked(system::pid()));
        alone.parked.store(parked, Relaxed);
        // The runner's signal can still occupy another thread for a moment.
        let mut last = None;
        for _ in 0..TRIES {
            alone
                .stirs
                .store(self.idle().map_or(0, |(_, stirs)| stirs), Relaxed);
            let calls = self.calls();
            if calls.is_some() && calls == last.map(|last| last + ONE) {
                return alone.calls.store(calls.unwrap_or(0), Relaxed);
            }
            last = calls;
        }
    }

    /// True while a thread moves time, even if it seems to wait.
    pub fn moving(&self) -> bool {
        [MOVES, TURNS].contains(&self.alone.state.load(Acquire))
    }

    /// Whether this thread may move time and has done nothing since it woke.
    fn idles(&self) -> bool {
        if !self.mine(LENT) {
            return false;
        }
        let before = self.alone.calls.load(Relaxed);
        // The question itself is one call.
        let idles = before != 0 && self.calls() == Some(before + ONE);
        if !idles {
            self.alone.state.store(NOBODY, Release);
        }
        idles
    }

    /// Do what only looks whether something has come. An event loop does so before each wait.
    pub fn glance<R>(&self, look: impl FnOnce() -> R) -> R {
        let idles = self.idles();
        let result = look();
        if idles {
            let calls = self.calls().unwrap_or(0);
            self.alone.calls.store(calls, Relaxed);
        }
        result
    }

    /// The C library is about to ask the kernel for the time before this thread waits.
    pub fn asks_time(&self) {
        if self.idles() {
            self.alone.calls.fetch_add(2 * ONE, Relaxed);
        }
    }

    /// Move time to the end of this thread's wait, if it is the only thing that happens until then.
    pub fn moves_alone(&self, due: i64) -> bool {
        let alone = &self.alone;
        if !self.idles() {
            return false;
        }
        let until = alone.until.load(Relaxed);
        if due >= until || alone.left.load(Relaxed) == 0 {
            let turns = alone.left.load(Relaxed) > 0 && until < alone.end.load(Relaxed);
            let state = if turns { TURNS } else { NOBODY };
            alone.state.store(state, Release);
            return false;
        }
        alone.state.store(MOVES, Release);
        alone.left.fetch_sub(1, Relaxed);
        alone.times.fetch_add(1, Relaxed);
        self.reach(waits::now(self), due);
        true
    }

    /// This thread waits from now on, and has done nothing since it woke. If another thread of this process is next,
    /// wake it, and let it move time from then on.
    pub fn turns(&self, wake: impl Fn(u32) -> bool) {
        if self.alone.state.load(Acquire) == TURNS && self.mine(TURNS) && !self.passes_on(wake) {
            self.alone.state.store(NOBODY, Release);
        }
    }

    fn passes_on(&self, wake: impl Fn(u32) -> bool) -> bool {
        let alone = &self.alone;
        let others = |pid: &AtomicI32| ![0, system::pid()].contains(&pid.load(Acquire));
        if self.processes.pids.iter().any(others) {
            return false;
        }
        let (mut next, mut until) = ((0, i64::MAX), i64::MAX);
        for (at, due) in self.waiting() {
            if due < next.1 {
                (until, next) = (next.1, (at, due));
            } else {
                until = until.min(due);
            }
        }
        // A thread that woke by itself before this is not in the list, or no longer with the right time. The first
        // question was whether this one had done nothing.
        if self.calls() != Some(alone.calls.load(Relaxed) + 2 * ONE) {
            return false;
        }
        let ((at, due), end) = (next, alone.end.load(Relaxed));
        let slot = &self.waits.slots[at];
        // Two that are due at once are the runner's to order.
        let (until, thread) = (until.min(end), slot.thread.load(Acquire));
        if due >= until
            || thread == system::thread()
            || slot.kind.load(Acquire) != waits::THREAD
            || slot.pid.load(Acquire) != system::pid()
        {
            return false;
        }
        self.reach(waits::now(self), due);
        alone.thread.store(thread, Relaxed);
        alone.until.store(until, Relaxed);
        alone.calls.store(0, Relaxed);
        alone.left.fetch_sub(1, Relaxed);
        alone.times.fetch_add(1, Relaxed);
        alone.state.store(LENT, Release);
        // One that has just woken by itself takes its turn all the same.
        self.wakes(at, wake);
        true
    }

    /// The wait that `moves_alone` ended has returned.
    pub fn moved_alone(&self) {
        if self.mine(MOVES) {
            let calls = self.calls().unwrap_or(0);
            self.alone.calls.store(calls, Relaxed);
            self.alone.state.store(LENT, Release);
        }
    }
}
