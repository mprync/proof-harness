//! Threads that wait for a time, and timers that the kernel keeps.
use crate::{
    page::{Doubt, Page},
    system, NEVER,
};
use libc::pid_t;
use std::{
    hint::spin_loop,
    sync::atomic::{AtomicI32, AtomicI64, AtomicU32, AtomicU64, AtomicUsize, Ordering::*},
};

pub const SLOTS: usize = 1792;
const PROCESSES: usize = 256;
/// A slot that is being filled. Zero is a free one.
const TAKEN: i64 = i64::MIN;

/// The place of this process in the list of them.
static OWN: AtomicUsize = AtomicUsize::new(PROCESSES);

const HELD: u32 = 0;
const WAITING: u32 = 1;
/// The runner wants this thread to wake, or this timer to fire.
pub const POKED: u32 = 2;
/// Somebody is sending the signal that wakes it.
const SENDING: u32 = 3;
pub const SENT: u32 = 4;

/// The kind of a slot that a thread waits in. Any other kind is a timer of the kernel.
pub const THREAD: u32 = 0;

#[repr(C, align(128))]
pub struct Slot {
    pub state: AtomicU32,
    pub kind: AtomicU32,
    pub pid: AtomicI32,
    /// What the system calls the thread.
    pub thread: AtomicU32,
    /// A real time that the C library passes to the kernel each time it waits again.
    pub at: [AtomicI64; 2],
    /// When the kernel fires this timer by itself.
    pub real: AtomicI64,
    /// How often this timer repeats, or zero.
    pub every: AtomicI64,
    /// What it takes to set this timer again.
    pub data: [AtomicU64; 9],
}

#[repr(C)]
pub struct Waits {
    /// No slot from here on was ever used.
    pub top: AtomicU32,
    /// How many timers of the kernel there are.
    pub timers: AtomicU32,
    /// When each wait ends, by the application's own monotonic clock.
    pub due: [AtomicI64; SLOTS],
    pub slots: [Slot; SLOTS],
}

/// The application's own monotonic clock.
pub fn now(page: &Page) -> i64 {
    system::monotonic() + page.skew.load(Acquire)
}

impl Page {
    /// Note that this thread waits until `due`, or that a timer fires then.
    pub fn claim(&self, due: i64, kind: u32, fill: impl FnOnce(&Slot)) -> Option<usize> {
        let waits = &self.waits;
        let free = |at: &usize| {
            waits.due[*at].load(Relaxed) == 0
                && waits.due[*at]
                    .compare_exchange(0, TAKEN, AcqRel, Relaxed)
                    .is_ok()
        };
        let Some(at) = (0..SLOTS).find(free) else {
            self.doubt(Doubt::Full);
            return None;
        };
        let slot = &waits.slots[at];
        slot.kind.store(kind, Relaxed);
        slot.pid.store(system::pid(), Relaxed);
        slot.thread.store(system::thread(), Relaxed);
        fill(slot);
        slot.state.store(WAITING, Release);
        if waits.top.load(Relaxed) <= at as u32 {
            waits.top.fetch_max(at as u32 + 1, AcqRel);
        }
        if kind != THREAD {
            waits.timers.fetch_add(1, AcqRel);
        }
        waits.due[at].store(due.clamp(1, NEVER), Release);
        Some(at)
    }

    /// End a wait.
    pub fn release(&self, at: usize) {
        let state = &self.waits.slots[at].state;
        while state
            .compare_exchange(WAITING, HELD, AcqRel, Acquire)
            .is_err()
        {
            self.settle(at);
        }
        self.free(at);
    }

    /// Take the signal that the runner has sent, if any, and wait on.
    pub fn settle(&self, at: usize) {
        let state = &self.waits.slots[at].state;
        if state.load(Acquire) == WAITING {
            return;
        }
        // The signal must arrive here, not in a later call that the application would see interrupted.
        let mut turns = 0;
        while state.load(Acquire) != SENT && turns < 1_000_000 {
            turns += 1;
            if turns % 64 == 0 {
                std::thread::yield_now();
            }
            spin_loop();
        }
        system::deliver();
        state.store(WAITING, Release);
    }

    pub fn free(&self, at: usize) {
        if self.waits.slots[at].kind.swap(THREAD, AcqRel) != THREAD {
            self.waits.timers.fetch_sub(1, AcqRel);
        }
        self.waits.due[at].store(0, Release);
    }

    /// Every wait and timer, with its time.
    pub fn waiting(&self) -> impl Iterator<Item = (usize, i64)> + '_ {
        let top = self.waits.top.load(Acquire) as usize;
        self.waits.due[..top.min(SLOTS)]
            .iter()
            .enumerate()
            .map(|(at, due)| (at, due.load(Acquire)))
            .filter(|&(_, due)| due > 0)
    }

    /// The timers of one process.
    pub fn timers(&self, pid: pid_t) -> impl Iterator<Item = usize> + '_ {
        let count = self.waits.timers.load(Acquire);
        (count > 0)
            .then(|| self.waiting())
            .into_iter()
            .flatten()
            .map(|(at, _)| at)
            .filter(move |&at| {
                let slot = &self.waits.slots[at];
                slot.kind.load(Acquire) != THREAD && slot.pid.load(Acquire) == pid
            })
    }

    /// Ask a wait to end. False if it has ended by itself.
    pub fn poke(&self, at: usize) -> bool {
        self.turn_state(at, WAITING, POKED)
    }

    /// The last signal may have come before the thread waited.
    pub fn poke_again(&self, at: usize) {
        self.turn_state(at, SENT, POKED);
    }

    pub fn poked(&self, at: usize) -> bool {
        matches!(
            self.waits.slots[at].state.load(Acquire),
            POKED | SENDING | SENT
        )
    }

    /// Wake a thread of this process whose time has come. False if it does not wait.
    pub fn wakes(&self, at: usize, wake: impl Fn(u32) -> bool) -> bool {
        let slot = &self.waits.slots[at];
        if !self.turn_state(at, WAITING, SENDING) {
            return false;
        }
        let there = wake(slot.thread.load(Acquire));
        slot.state
            .store(if there { SENT } else { WAITING }, Release);
        there
    }

    fn turn_state(&self, at: usize, from: u32, to: u32) -> bool {
        let state = &self.waits.slots[at].state;
        state.compare_exchange(from, to, AcqRel, Acquire).is_ok()
    }

    /// Wake each thread and fire each timer of a process that the runner asked for. Runs in a signal handler.
    pub fn answer(&self, pid: pid_t, wake: impl Fn(u32) -> bool, set: impl Fn(&Slot, i64)) {
        for (at, due) in self.waiting() {
            let slot = &self.waits.slots[at];
            if slot.pid.load(Acquire) != pid || !self.turn_state(at, POKED, SENDING) {
                continue;
            }
            if slot.kind.load(Acquire) == THREAD {
                if wake(slot.thread.load(Acquire)) {
                    slot.state.store(SENT, Release);
                } else {
                    self.free(at);
                }
                continue;
            }
            let left = (due - now(self)).max(0);
            set(slot, left);
            let every = slot.every.load(Acquire);
            if left == 0 && every == 0 {
                self.free(at);
                continue;
            }
            let next = if left == 0 { every } else { left };
            slot.real.store(system::monotonic() + next, Release);
            slot.state.store(WAITING, Release);
            self.waits.due[at].store(now(self) + next, Release);
        }
    }

    /// Follow this process.
    pub fn enter(&self, pid: pid_t) {
        self.forget(pid);
        let free = |at: &AtomicI32| at.compare_exchange(0, pid, AcqRel, Relaxed).is_ok();
        match self.processes.pids.iter().position(free) {
            Some(at) => OWN.store(at, Release),
            None => self.doubt(Doubt::Full),
        }
    }

    /// A thread of this process does nothing from here until something comes.
    pub fn pauses(&self) {
        if let Some(idle) = self.processes.idle.get(OWN.load(Acquire)) {
            idle.fetch_add(1, AcqRel);
        }
    }

    /// Something has come for it, or it has ended.
    pub fn stirs(&self) {
        let own = OWN.load(Acquire);
        if let Some(idle) = self.processes.idle.get(own) {
            self.processes.stirs[own].fetch_add(1, AcqRel);
            idle.fetch_sub(1, AcqRel);
        }
    }

    /// How many threads of this process do nothing until something comes, and how often one of them stopped that.
    pub fn idle(&self) -> Option<(i32, u32)> {
        let own = OWN.load(Acquire);
        let idle = self.processes.idle.get(own)?.load(Acquire);
        Some((idle, self.processes.stirs[own].load(Acquire)))
    }

    /// This process has so many more questions to services of the system that are not answered yet.
    pub fn owes(&self, more: i32) {
        if let Some(owed) = self.processes.owed.get(OWN.load(Acquire)) {
            owed.fetch_add(more, AcqRel);
        }
    }

    /// Look which of them are, if the runner has asked for that. Runs in a signal handler.
    pub fn looks(&self, look: impl FnOnce()) {
        let Some(asked) = self.processes.asked.get(OWN.load(Acquire)) else {
            return;
        };
        if asked
            .compare_exchange(WAITING, SENDING, AcqRel, Relaxed)
            .is_ok()
        {
            look();
            asked.store(HELD, Release);
        }
    }

    /// Ask the process at this place in the list for that. False if it has not looked since the last time.
    pub fn wants(&self, at: usize) -> bool {
        let asked = &self.processes.asked[at];
        asked
            .compare_exchange(HELD, WAITING, AcqRel, Relaxed)
            .is_ok()
    }

    /// Forget a process that has ended or is about to become another program.
    pub fn forget(&self, pid: pid_t) {
        let all = self.processes.pids.iter().zip(&self.processes.idle);
        for (place, (at, idle)) in all.enumerate() {
            if at.load(Acquire) == pid {
                idle.store(0, Release);
                self.processes.owed[place].store(0, Release);
                self.processes.asked[place].store(HELD, Release);
                let _ = at.compare_exchange(pid, 0, AcqRel, Relaxed);
            }
        }
        for (at, _) in self.waiting() {
            if self.waits.slots[at].pid.load(Acquire) == pid {
                self.free(at);
            }
        }
        self.forget_peers(pid);
    }
}

/// The processes that have loaded the library.
#[repr(C)]
pub struct Processes {
    pub pids: [AtomicI32; PROCESSES],
    /// How many threads of each do nothing until something comes. One in any other wait may still work.
    pub idle: [AtomicI32; PROCESSES],
    /// How often a thread of each stopped doing nothing.
    pub stirs: [AtomicU32; PROCESSES],
    /// How many questions of each to services of the system are not known to be answered.
    pub owed: [AtomicI32; PROCESSES],
    /// `WAITING` once the runner has asked about them, and `HELD` once the process has looked.
    pub asked: [AtomicU32; PROCESSES],
}
