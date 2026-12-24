//! A preload library that shows a program the clocks its case declares, or logs the files it asks about.
//! The monotonic clock and every timed wait follow the runner when it moves the time.
//!
//! The runner shares one file for the clock and one for the files with every process of the application. Each has an
//! append-only log. A process that loads this library writes a record. A process about to start another
//! program writes one too, so a program that ran without the library is always found.
#![cfg(any(target_os = "macos", target_os = "linux"))]
// The libc crate warns there that its time_t will grow. It already has 64 bits on every processor supported here.
#![cfg_attr(target_env = "musl", allow(deprecated))]

#[cfg(target_os = "macos")]
mod direct;
mod files;
#[macro_use]
mod hook;
mod shared;
#[cfg(target_os = "macos")]
#[path = "macos.rs"]
mod system;
#[cfg(target_os = "linux")]
#[path = "linux.rs"]
mod system;
#[cfg(target_os = "macos")]
mod wait;

use libc::{c_int, time_t, timespec, timeval};
use proof_harness_time::SECOND;
use shared::Shown;

fn spec(nanos: i64) -> timespec {
    timespec {
        tv_sec: nanos.div_euclid(SECOND) as _,
        tv_nsec: nanos.rem_euclid(SECOND) as _,
    }
}

fn nanos(at: &timespec) -> i64 {
    at.tv_sec.saturating_mul(SECOND).saturating_add(at.tv_nsec)
}

/// The declared time, or the real time in a program that was started without a clock.
fn now() -> i64 {
    match shared::time() {
        Some(Shown::Fixed(at)) => at,
        Some(Shown::Moved(by)) => wall() + by,
        None => wall(),
    }
}

/// The same for a program that asks. What it gets decides what it answers, so the real time is noted once.
fn shown() -> i64 {
    let at = now();
    if shared::page().is_none() {
        files::timed();
    }
    at
}

/// The real time of day.
fn wall() -> i64 {
    nanos(&system::real(libc::CLOCK_REALTIME))
}

unsafe fn show_time(out: *mut time_t) -> time_t {
    let seconds = spec(shown()).tv_sec;
    if !out.is_null() {
        *out = seconds;
    }
    seconds
}

unsafe fn show_timeval(out: *mut timeval) -> c_int {
    if !out.is_null() {
        let at = spec(shown());
        (*out).tv_sec = at.tv_sec;
        (*out).tv_usec = (at.tv_nsec / 1000) as _;
    }
    0
}

/// Move a deadline from the declared clock to the real one, which is the only clock the kernel waits on.
unsafe fn deadline(at: *const timespec) -> Option<timespec> {
    let at = nanos(at.as_ref()?);
    let real = match shared::peek()? {
        Shown::Fixed(shown) => wall().saturating_add(at.saturating_sub(shown)),
        Shown::Moved(by) => at.saturating_sub(by),
    };
    Some(spec(real.max(0)))
}
