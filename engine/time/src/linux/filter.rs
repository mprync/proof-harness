//! The programs that the kernel runs before each call, to stop only in those that matter.
use super::{calls, REAL};
use libc::{sock_filter, sock_fprog};
use std::io;

#[cfg(target_arch = "x86_64")]
pub const MACHINE: u32 = 0xc000_003e;
#[cfg(target_arch = "aarch64")]
pub const MACHINE: u32 = 0xc000_00b7;

const STOP: u32 = libc::SECCOMP_RET_TRACE;
const PASS: u32 = libc::SECCOMP_RET_ALLOW;
/// What the tracer is told about a call of another kind of processor.
pub const FOREIGN: u32 = 1;

const JUMP: u16 = 0x05;
const LOAD: u16 = 0x20;
const AND: u16 = 0x54;
const EQUAL: u16 = 0x15;
const GREATER: u16 = 0x25;
const RETURN: u16 = 0x06;

const NUMBER: u32 = 0;
const ARCH: u32 = 4;
/// The lower half of an argument, on a processor that keeps it first.
const fn low(arg: u32) -> u32 {
    16 + 8 * arg
}

fn step(code: u16, value: u32, yes: u8, no: u8) -> sock_filter {
    sock_filter {
        code,
        jt: yes,
        jf: no,
        k: value,
    }
}

/// When a call must stop.
enum When {
    Always,
    /// This argument points to something.
    Given(u32),
    /// This argument is a number above zero.
    Positive(u32),
    /// This argument has one of these bits.
    Bits(u32, u32),
    /// The program asks for a time, and not Proof Harness's library.
    Time,
    /// A wait with a limit.
    Futex,
    /// This option of a socket limits how long a read takes.
    Limit,
    /// Refuse it as an older kernel does.
    Never,
}

fn body(when: When) -> Vec<sock_filter> {
    let end = |stop: bool| step(RETURN, if stop { STOP } else { PASS }, 0, 0);
    let given = |arg: u32| {
        [
            step(LOAD, low(arg), 0, 0),
            step(EQUAL, 0, 0, 2),
            step(LOAD, low(arg) + 4, 0, 0),
            step(EQUAL, 0, 1, 0),
        ]
    };
    match when {
        When::Always => vec![end(true)],
        When::Given(arg) => {
            let mut all = given(arg).to_vec();
            all.extend([end(true), end(false)]);
            all
        }
        When::Positive(arg) => vec![
            step(LOAD, low(arg), 0, 0),
            step(EQUAL, 0, 2, 0),
            step(GREATER, i32::MAX as u32, 1, 0),
            end(true),
            end(false),
        ],
        When::Bits(arg, bits) => vec![
            step(LOAD, low(arg), 0, 0),
            step(AND, bits, 0, 0),
            step(EQUAL, 0, 1, 0),
            end(true),
            end(false),
        ],
        When::Time => vec![
            step(LOAD, low(2), 0, 0),
            step(EQUAL, REAL as u32, 5, 0),
            step(LOAD, low(0), 0, 0),
            step(GREATER, libc::CLOCK_TAI as u32, 3, 0),
            step(EQUAL, libc::CLOCK_PROCESS_CPUTIME_ID as u32, 2, 0),
            step(EQUAL, libc::CLOCK_THREAD_CPUTIME_ID as u32, 1, 0),
            end(true),
            end(false),
        ],
        When::Futex => {
            let mut all = given(3).to_vec();
            // `given` goes on here with a limit, and one further without.
            all.extend([
                step(JUMP, 1, 0, 0),
                end(false),
                step(LOAD, low(1), 0, 0),
                step(AND, 0x7f, 0, 0),
                step(EQUAL, libc::FUTEX_WAIT as u32, 5, 0),
                step(EQUAL, libc::FUTEX_LOCK_PI as u32, 4, 0),
                step(EQUAL, libc::FUTEX_WAIT_BITSET as u32, 3, 0),
                step(EQUAL, libc::FUTEX_WAIT_REQUEUE_PI as u32, 2, 0),
                step(EQUAL, 13, 1, 0),
                end(false),
                end(true),
            ]);
            all
        }
        When::Limit => vec![
            step(LOAD, low(1), 0, 0),
            step(EQUAL, libc::SOL_SOCKET as u32, 0, 4),
            step(LOAD, low(2), 0, 0),
            step(EQUAL, RECEIVE_LIMIT[0], 1, 0),
            step(EQUAL, RECEIVE_LIMIT[1], 0, 1),
            end(true),
            end(false),
        ],
        When::Never => {
            let error = libc::SECCOMP_RET_ERRNO | libc::ENOSYS as u32;
            vec![step(RETURN, error, 0, 0)]
        }
    }
}

/// The old and the new number of the option that limits how long a read takes.
pub const RECEIVE_LIMIT: [u32; 2] = [20, 66];

fn rules() -> Vec<(i64, When)> {
    use When::*;
    vec![
        (libc::SYS_clock_gettime, Time),
        (libc::SYS_gettimeofday, Always),
        (libc::SYS_futex, Futex),
        (calls::FUTEX_WAITV, Given(3)),
        (calls::FUTEX_WAIT, Given(4)),
        (libc::SYS_epoll_pwait, Positive(3)),
        (libc::SYS_epoll_pwait2, Given(3)),
        (libc::SYS_ppoll, Given(2)),
        (libc::SYS_pselect6, Given(4)),
        (libc::SYS_io_getevents, Given(4)),
        (calls::IO_PGETEVENTS, Given(4)),
        (libc::SYS_nanosleep, Always),
        (libc::SYS_clock_nanosleep, Always),
        (libc::SYS_rt_sigtimedwait, Given(2)),
        (libc::SYS_semtimedop, Given(3)),
        (libc::SYS_mq_timedsend, Given(4)),
        (libc::SYS_mq_timedreceive, Given(4)),
        (libc::SYS_timerfd_create, Always),
        // The time that a timer ends at, and not after.
        (libc::SYS_timerfd_settime, Bits(1, 1)),
        (libc::SYS_setitimer, Always),
        (libc::SYS_timer_create, Always),
        (libc::SYS_timer_settime, Always),
        (libc::SYS_timer_delete, Always),
        (libc::SYS_connect, Always),
        (libc::SYS_sendto, Given(4)),
        (libc::SYS_setsockopt, Limit),
        // Without this ring a program falls back to calls that can be followed.
        (libc::SYS_io_uring_setup, Never),
        #[cfg(target_arch = "x86_64")]
        (libc::SYS_time, Always),
        #[cfg(target_arch = "x86_64")]
        (libc::SYS_alarm, Always),
        #[cfg(target_arch = "x86_64")]
        (libc::SYS_epoll_wait, Positive(3)),
        #[cfg(target_arch = "x86_64")]
        (libc::SYS_poll, Positive(2)),
        #[cfg(target_arch = "x86_64")]
        (libc::SYS_select, Given(4)),
    ]
}

/// The program for every call.
pub fn base() -> Vec<sock_filter> {
    let mut all = vec![
        step(LOAD, ARCH, 0, 0),
        step(EQUAL, MACHINE, 1, 0),
        step(RETURN, STOP | FOREIGN, 0, 0),
        step(LOAD, NUMBER, 0, 0),
    ];
    for (number, when) in rules() {
        let body = body(when);
        all.push(step(EQUAL, number as u32, 0, body.len() as u8));
        all.extend(body);
    }
    all.push(step(RETURN, PASS, 0, 0));
    all
}

/// The program that also stops in what is done with one open file, or with every file.
pub fn file(number: Option<i32>) -> Vec<sock_filter> {
    let numbers = [&calls::SENDS[..], &calls::READS, calls::FILES].concat();
    let count = numbers.len() as u8;
    let mut all = vec![step(LOAD, NUMBER, 0, 0)];
    for (index, call) in numbers.into_iter().enumerate() {
        all.push(step(EQUAL, call as u32, count - index as u8, 0));
    }
    all.push(step(RETURN, PASS, 0, 0));
    if let Some(number) = number {
        all.push(step(LOAD, low(0), 0, 0));
        all.push(step(EQUAL, number as u32, 1, 0));
        all.push(step(RETURN, PASS, 0, 0));
    }
    all.push(step(RETURN, STOP, 0, 0));
    all
}

/// Follow this process, and all that it starts.
pub fn install() -> io::Result<()> {
    let mut all = base();
    let program = sock_fprog {
        len: all.len() as u16,
        filter: all.as_mut_ptr(),
    };
    // SAFETY: the kernel copies the program.
    unsafe {
        if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0
            || libc::syscall(
                libc::SYS_seccomp,
                libc::SECCOMP_SET_MODE_FILTER,
                0,
                &raw const program,
            ) != 0
        {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(())
}
