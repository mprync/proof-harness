//! What the application sees when it asks for the time.
use super::{
    calls::{clock, Clock},
    process::{self, Call, Memory},
};
use crate::{page::Page, SECOND};
use std::sync::atomic::Ordering::*;

pub fn steady() -> i64 {
    process::clock(libc::CLOCK_MONOTONIC)
}

fn wall() -> i64 {
    process::clock(libc::CLOCK_REALTIME)
}

/// The time of day that the case declares, or the real one and how far it was moved.
fn shown(page: &Page) -> i64 {
    let nanos = page.nanos.load(Acquire);
    if page.live.load(Acquire) == 0 {
        nanos
    } else {
        wall() + nanos
    }
}

/// The application's own monotonic clock.
pub fn now(page: &Page) -> i64 {
    steady() + page.skew.load(Acquire)
}

/// How long it is until this time on the application's clock.
pub fn left(page: &Page, clock: Clock, at: i64) -> i64 {
    at.saturating_sub(match clock {
        Clock::Steady => now(page),
        Clock::Wall => shown(page),
    })
}

/// The kernel's own time for one of its clocks, `left` from now.
pub fn real(clock: Clock, left: i64) -> i64 {
    left.saturating_add(match clock {
        Clock::Steady => steady(),
        Clock::Wall => wall(),
    })
    .max(1)
}

/// True if the kernel's clock and the application's are the same.
pub fn same(page: &Page, clock: Clock) -> bool {
    match clock {
        Clock::Steady => page.skew.load(Acquire) == 0,
        Clock::Wall => page.live.load(Acquire) != 0 && page.nanos.load(Acquire) == 0,
    }
}

/// Answer a call that asks for the time. Nothing for any other call.
pub fn answer(page: &Page, call: &Call, memory: &Memory) -> Option<i64> {
    const FAULT: i64 = -(libc::EFAULT as i64);
    let read = || {
        page.reads.fetch_add(1, Relaxed);
        shown(page)
    };
    let write = |address, words: [i64; 2]| {
        let words = words.map(|word| word as u64);
        address == 0 || memory.put_words(address, &words)
    };
    let done = match call.number {
        libc::SYS_clock_gettime => {
            let id = call.args[0];
            let at = match clock(id)? {
                Clock::Wall if id == libc::CLOCK_TAI as u64 => read() + 37 * SECOND,
                Clock::Wall => read(),
                Clock::Steady => process::clock(id as _) + page.skew.load(Acquire),
            };
            call.args[1] != 0 && write(call.args[1], [at.div_euclid(SECOND), at.rem_euclid(SECOND)])
        }
        libc::SYS_gettimeofday => {
            let at = read();
            let time = [at.div_euclid(SECOND), at.rem_euclid(SECOND) / 1000];
            write(call.args[0], time) && write(call.args[1], [0; 2])
        }
        #[cfg(target_arch = "x86_64")]
        libc::SYS_time => {
            let seconds = read().div_euclid(SECOND);
            let address = call.args[0];
            if address != 0 && !memory.put_words(address, &[seconds as u64]) {
                return Some(FAULT);
            }
            return Some(seconds);
        }
        _ => return None,
    };
    Some(if done { 0 } else { FAULT })
}
