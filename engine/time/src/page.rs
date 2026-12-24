//! The file that the runner and every process of the application map. The runner in agent/clock.py knows this layout.
#[cfg(target_os = "macos")]
use crate::{
    alone::Alone,
    peers::Peers,
    waits::{Processes, Waits},
};
use libc::c_int;
use std::ptr;
use std::sync::atomic::{AtomicI32, AtomicI64, AtomicU32, AtomicU64, Ordering::*};

pub const MAGIC: u64 = u64::from_le_bytes(*b"RFCLOCK2");
/// A program has started under the clock.
pub const LOADED: u32 = 1;
pub const RECORDS: usize = 1 << 15;
pub const TEXT: usize = 1024 - 16;
/// What follows the log of programs.
const REST: usize = 1 << 19;
pub const SIZE: usize = 1024 * (RECORDS + 1) + REST;

#[repr(C)]
pub struct Record {
    pub kind: AtomicU32,
    pub pid: c_int,
    /// A started program has loaded the library if its process has a LOADED record from here on.
    pub since: u64,
    pub program: [u8; TEXT],
}

#[repr(C)]
pub struct Page {
    pub magic: u64,
    /// The declared wall clock. Without one, how far the real wall clock is moved.
    pub nanos: AtomicI64,
    pub reads: AtomicU64,
    pub next: AtomicU64,
    /// How far the monotonic clock and all timers are moved.
    pub skew: AtomicI64,
    /// Not zero if no wall clock was declared.
    pub live: AtomicU32,
    pub doubts: AtomicU32,
    /// The process that follows the application on Linux, or zero.
    pub tracer: AtomicI32,
    /// A program that wants to be followed. Zero once it is, and -1 if that is refused.
    pub join: AtomicI32,
    /// The time on the monotonic clock that the wall clock was moved to last.
    at: AtomicI64,
    spare: [u64; 120],
    pub records: [Record; RECORDS],
    #[cfg(target_os = "macos")]
    pub waits: Waits,
    #[cfg(target_os = "macos")]
    pub processes: Processes,
    #[cfg(target_os = "macos")]
    pub peers: Peers,
    #[cfg(target_os = "macos")]
    pub alone: Alone,
}

const _: () = assert!(size_of::<Page>() <= SIZE);
const _: () = assert!(std::mem::offset_of!(Page, records) == 1024);

/// Why a process has a timer that cannot be moved, or cannot be followed.
#[derive(Clone, Copy)]
#[repr(u32)]
pub enum Doubt {
    /// More threads, processes or connections than there is room for.
    Full = 1,
    /// A timer that cannot be fired early.
    Timer = 2,
    /// A thread that did not wake when asked to.
    Deaf = 4,
    /// The application never rested.
    Busy = 8,
    /// The application started a program that did not load the library.
    Program = 16,
    /// A thread waits in a way that does not show whether it works.
    Strange = 32,
    /// A service of the system still has to answer.
    Unanswered = 64,
}

impl Page {
    pub fn append(&self, kind: u32, pid: c_int, since: u64, program: &[u8]) -> Option<&Record> {
        // A full log leaves `next` beyond the end, which the runner reports.
        let at = self.next.fetch_add(1, AcqRel) as usize;
        let record = self.records.get(at)?;
        let target = ptr::from_ref(record).cast_mut();
        // SAFETY: fetch_add gave this slot to this call alone, and `kind` publishes it last.
        unsafe {
            (*target).pid = pid;
            (*target).since = since;
            let n = program
                .iter()
                .position(|&c| c == 0)
                .unwrap_or(program.len());
            let n = n.min(TEXT - 1);
            ptr::copy_nonoverlapping(program.as_ptr(), (&raw mut (*target).program).cast(), n);
        }
        record.kind.store(kind, Release);
        Some(record)
    }

    pub fn doubt(&self, doubt: Doubt) {
        self.doubts.fetch_or(doubt as u32, AcqRel);
    }

    /// The runner is about to move the clocks from this time on the monotonic one.
    pub fn starts(&self, now: i64) {
        self.at.store(now, Release);
    }

    /// Move the monotonic clock on to `due`, and the wall clock as far.
    ///
    /// A declared wall clock stands still while the application works, so that time is made up for here. Many timers
    /// would otherwise add up to more than was asked for.
    pub fn reach(&self, now: i64, due: i64) {
        let ahead = (due - now).max(0);
        self.skew.fetch_add(ahead, AcqRel);
        let passed = due - self.at.fetch_max(due, AcqRel);
        let live = self.live.load(Acquire) != 0;
        let nanos = if live { ahead } else { passed.max(0) };
        self.nanos.fetch_add(nanos, AcqRel);
    }
}
