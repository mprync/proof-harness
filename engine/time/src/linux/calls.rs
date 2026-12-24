//! The calls that end when a time has come.
use super::process::{Call, Memory};
use crate::SECOND;
use libc::c_int;

const MILLI: i64 = 1_000_000;
/// The libc crate does not name it on every processor.
pub const IO_PGETEVENTS: libc::c_long = if cfg!(target_arch = "x86_64") {
    333
} else {
    292
};

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Clock {
    /// Since the machine started.
    Steady,
    /// The time of day.
    Wall,
}

/// None for a clock that counts work.
pub fn clock(id: u64) -> Option<Clock> {
    match id as c_int {
        libc::CLOCK_REALTIME
        | libc::CLOCK_REALTIME_COARSE
        | libc::CLOCK_REALTIME_ALARM
        | libc::CLOCK_TAI => Some(Clock::Wall),
        libc::CLOCK_MONOTONIC
        | libc::CLOCK_MONOTONIC_RAW
        | libc::CLOCK_MONOTONIC_COARSE
        | libc::CLOCK_BOOTTIME
        | libc::CLOCK_BOOTTIME_ALARM => Some(Clock::Steady),
        _ => None,
    }
}

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Limit {
    After(i64),
    At(Clock, i64),
}

pub struct Timed {
    pub limit: Limit,
    /// The argument that points to the time, or is a number of milliseconds.
    pub at: usize,
    pub counts: bool,
    /// What the call returns once the time is up.
    pub late: i64,
}

/// The time that a waiting call may take, if it has one.
pub fn timed(call: &Call, memory: &Memory) -> Option<Timed> {
    const TIMED_OUT: i64 = -(libc::ETIMEDOUT as i64);
    const AGAIN: i64 = -(libc::EAGAIN as i64);
    let args = &call.args;
    let limit = |limit, at, late| {
        Some(Timed {
            limit,
            at,
            counts: false,
            late,
        })
    };
    let after = |at: usize, late| limit(Limit::After(memory.time(args[at])?.max(0)), at, late);
    let until = |clock, at: usize, late| limit(Limit::At(clock?, memory.time(args[at])?), at, late);
    let millis = |at: usize| {
        let count = i64::from(args[at] as i32);
        (count >= 0).then_some(Timed {
            limit: Limit::After(count * MILLI),
            at,
            counts: true,
            late: 0,
        })
    };
    match call.number {
        libc::SYS_futex => {
            let wall = if args[1] & libc::FUTEX_CLOCK_REALTIME as u64 != 0 {
                Clock::Wall
            } else {
                Clock::Steady
            };
            match args[1] as c_int & 0x7f {
                libc::FUTEX_WAIT => after(3, TIMED_OUT),
                libc::FUTEX_LOCK_PI => until(Some(Clock::Wall), 3, TIMED_OUT),
                _ => until(Some(wall), 3, TIMED_OUT),
            }
        }
        FUTEX_WAITV => until(clock(args[4]), 3, TIMED_OUT),
        FUTEX_WAIT => until(clock(args[5]), 4, TIMED_OUT),
        libc::SYS_epoll_pwait => millis(3),
        libc::SYS_epoll_pwait2 => after(3, 0),
        libc::SYS_ppoll => after(2, 0),
        libc::SYS_pselect6 | libc::SYS_io_getevents | IO_PGETEVENTS => after(4, 0),
        libc::SYS_nanosleep => after(0, 0),
        libc::SYS_clock_nanosleep if args[1] & 1 != 0 => until(clock(args[0]), 2, 0),
        libc::SYS_clock_nanosleep => clock(args[0]).and_then(|_| after(2, 0)),
        libc::SYS_rt_sigtimedwait => after(2, AGAIN),
        libc::SYS_semtimedop => after(3, AGAIN),
        libc::SYS_mq_timedsend | libc::SYS_mq_timedreceive => {
            until(Some(Clock::Wall), 4, TIMED_OUT)
        }
        #[cfg(target_arch = "x86_64")]
        libc::SYS_epoll_wait => millis(3),
        #[cfg(target_arch = "x86_64")]
        libc::SYS_poll => millis(2),
        #[cfg(target_arch = "x86_64")]
        libc::SYS_select => {
            let [seconds, micros] = memory.words::<2>(args[4])?;
            let nanos = (micros as i64).saturating_mul(1000);
            let span = (seconds as i64)
                .saturating_mul(SECOND)
                .saturating_add(nanos);
            limit(Limit::After(span.max(0)), 4, 0)
        }
        _ => None,
    }
}

pub const FUTEX_WAITV: i64 = 449;
pub const FUTEX_WAIT: i64 = 455;

/// Leave the lists of `select` as the kernel does when the time is up. An interrupted call has not touched them.
pub fn clear_lists(call: &Call, memory: &Memory) {
    #[cfg(target_arch = "x86_64")]
    let selects = [libc::SYS_select, libc::SYS_pselect6];
    #[cfg(not(target_arch = "x86_64"))]
    let selects = [libc::SYS_pselect6];
    if !selects.contains(&call.number) {
        return;
    }
    let words = (call.args[0] as usize).min(1 << 16).div_ceil(64);
    for list in &call.args[1..4] {
        memory.put_words(*list, &vec![0; words]);
    }
    memory.put_words(call.args[4], &[0, 0]);
}

/// A call that has a time in microseconds, as a timer or a limit of a connection.
pub fn micros(seconds: u64, micros: u64) -> i64 {
    (seconds as i64)
        .saturating_mul(SECOND)
        .saturating_add((micros as i64).saturating_mul(1000))
}

pub const SENDS: [i64; 6] = [
    libc::SYS_write,
    libc::SYS_writev,
    libc::SYS_sendto,
    libc::SYS_sendmsg,
    libc::SYS_sendmmsg,
    libc::SYS_sendfile,
];
pub const READS: [i64; 5] = [
    libc::SYS_read,
    libc::SYS_readv,
    libc::SYS_recvfrom,
    libc::SYS_recvmsg,
    libc::SYS_recvmmsg,
];
/// Calls that end a file or give it another number.
pub const FILES: &[i64] = &[
    libc::SYS_close,
    libc::SYS_dup,
    libc::SYS_dup3,
    libc::SYS_fcntl,
    #[cfg(target_arch = "x86_64")]
    libc::SYS_dup2,
];
