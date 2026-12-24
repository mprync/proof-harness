use super::{
    calls::{timed, Clock, Limit},
    filter,
    process::{waits, Call, Memory},
    vdso, REAL,
};
use libc::{c_int, sock_filter, timespec};
use std::process::Command;

fn call(number: i64, args: [u64; 4]) -> Call {
    let [a, b, c, d] = args;
    Call {
        number,
        args: [a, b, c, d, 0, 0],
    }
}

/// What the kernel would answer for this call.
fn run(program: &[sock_filter], call: &Call) -> u32 {
    run_on(program, call, filter::MACHINE)
}

fn run_on(program: &[sock_filter], call: &Call, machine: u32) -> u32 {
    let mut data = vec![call.number as u32, machine, 0, 0];
    data.extend(
        call.args
            .map(|arg| [arg as u32, (arg >> 32) as u32])
            .concat(),
    );
    let (mut at, mut value) = (0, 0);
    loop {
        let step = program[at];
        at += 1;
        let choice = |yes| usize::from(if yes { step.jt } else { step.jf });
        match step.code {
            0x20 => value = data[step.k as usize / 4],
            0x54 => value &= step.k,
            0x05 => at += step.k as usize,
            0x15 => at += choice(value == step.k),
            0x25 => at += choice(value > step.k),
            0x06 => return step.k,
            code => panic!("unknown step {code:#x}"),
        }
    }
}

#[test]
fn only_calls_that_matter_stop() {
    let (given, high) = (0x1000, 1 << 32);
    let stops = [
        (libc::SYS_clock_gettime, [0, given, 0, 0]),
        (libc::SYS_clock_gettime, [1, given, 0, 0]),
        (libc::SYS_futex, [given, 128, 0, given]),
        (libc::SYS_futex, [given, 128, 0, high]),
        (libc::SYS_futex, [given, 137, 0, given]),
        (libc::SYS_epoll_pwait, [3, given, 8, 1]),
        (libc::SYS_ppoll, [given, 1, given, 0]),
        (libc::SYS_nanosleep, [given, 0, 0, 0]),
        (libc::SYS_timerfd_settime, [3, 1, given, 0]),
        (libc::SYS_setsockopt, [3, 1, 20, given]),
        (libc::SYS_connect, [3, given, 16, 0]),
    ];
    let passes = [
        // Proof Harness's own library, a clock that counts work, and one that is an open file.
        (libc::SYS_clock_gettime, [1, given, REAL, 0]),
        (libc::SYS_clock_gettime, [2, given, 0, 0]),
        (libc::SYS_clock_gettime, [0xffff_ffe3, given, 0, 0]),
        // No limit, and a call that wakes others.
        (libc::SYS_futex, [given, 128, 0, 0]),
        (libc::SYS_futex, [given, 129, 1, given]),
        (libc::SYS_epoll_pwait, [3, given, 8, 0]),
        (libc::SYS_epoll_pwait, [3, given, 8, 0xffff_ffff]),
        (libc::SYS_ppoll, [given, 1, 0, 0]),
        (libc::SYS_timerfd_settime, [3, 0, given, 0]),
        (libc::SYS_setsockopt, [3, 6, 20, given]),
        (libc::SYS_setsockopt, [3, 1, 9, given]),
        (libc::SYS_read, [3, given, 8, 0]),
    ];
    let base = filter::base();
    for (number, args) in stops {
        let result = run(&base, &call(number, args));
        assert_eq!(result, libc::SECCOMP_RET_TRACE, "{number} {args:x?}");
    }
    for (number, args) in passes {
        let result = run(&base, &call(number, args));
        assert_eq!(result, libc::SECCOMP_RET_ALLOW, "{number} {args:x?}");
    }
    let ring = run(&base, &call(libc::SYS_io_uring_setup, [8, given, 0, 0]));
    assert_eq!(ring, libc::SECCOMP_RET_ERRNO | libc::ENOSYS as u32);
}

#[test]
fn a_call_for_another_processor_is_told_apart() {
    let base = filter::base();
    let result = run_on(&base, &call(libc::SYS_read, [0; 4]), filter::MACHINE ^ 1);
    assert_eq!(result, libc::SECCOMP_RET_TRACE | filter::FOREIGN);
}

#[test]
fn a_filter_for_one_file_leaves_the_others() {
    let given = 0x1000;
    let stops = |file, number, first| {
        run(&filter::file(file), &call(number, [first, given, 1, 0])) == libc::SECCOMP_RET_TRACE
    };
    for number in [libc::SYS_write, libc::SYS_recvmmsg, libc::SYS_close] {
        assert!(stops(Some(7), number, 7));
        assert!(!stops(Some(7), number, 8));
        assert!(stops(None, number, 8));
    }
    assert!(!stops(None, libc::SYS_openat, 7));
}

#[test]
fn a_waiting_call_tells_its_time() {
    let memory = Memory::open(std::process::id() as c_int).unwrap();
    let time = [2_u64, 5];
    let wrong = [2_u64, 1_000_000_000];
    let (at, wrong) = (time.as_ptr() as u64, wrong.as_ptr() as u64);
    let limit = |number, args| timed(&call(number, args), &memory).map(|found| found.limit);
    let (after, steady) = (Limit::After(2_000_000_005), Clock::Steady);
    let until = |clock| Some(Limit::At(clock, 2_000_000_005));
    let futex = libc::SYS_futex;
    assert_eq!(limit(futex, [8, 128, 0, at]), Some(after));
    assert_eq!(limit(futex, [8, 137, 0, at]), until(steady));
    assert_eq!(limit(futex, [8, 137 | 256, 0, at]), until(Clock::Wall));
    assert_eq!(limit(libc::SYS_nanosleep, [at, 0, 0, 0]), Some(after));
    let sleep = libc::SYS_clock_nanosleep;
    assert_eq!(limit(sleep, [1, 1, at, 0]), until(steady));
    assert_eq!(limit(sleep, [1, 0, at, 0]), Some(after));
    // The kernel refuses these two itself, and the last one counts work.
    assert_eq!(limit(sleep, [1, 0, wrong, 0]), None);
    assert_eq!(limit(libc::SYS_nanosleep, [0, 0, 0, 0]), None);
    assert_eq!(limit(sleep, [2, 0, at, 0]), None);
    let poll = libc::SYS_epoll_pwait;
    assert_eq!(limit(poll, [3, 8, 8, 30]), Some(Limit::After(30_000_000)));
    assert_eq!(limit(poll, [3, 8, 8, 0xffff_ffff]), None);
}

#[test]
fn the_replaced_clock_is_moved_and_the_time_of_day_is_not() {
    // The clock belongs to the whole process, and other tests here measure time.
    let alone = "PROOF_HARNESS_TEST_ALONE";
    if std::env::var_os(alone).is_none() {
        let name = "linux::tests::the_replaced_clock_is_moved_and_the_time_of_day_is_not";
        let mut test = Command::new(std::env::current_exe().unwrap());
        let done = test.args(["--exact", name]).env(alone, "1").status();
        return assert!(done.unwrap().success());
    }
    let read = |id: c_int, own: u64| {
        let mut time = timespec {
            tv_sec: 0,
            tv_nsec: 0,
        };
        // SAFETY: the kernel writes to `time`.
        let result = unsafe {
            if own == 0 {
                libc::clock_gettime(id, &mut time)
            } else {
                libc::syscall(libc::SYS_clock_gettime, id, &mut time, own) as c_int
            }
        };
        assert_eq!(result, 0);
        assert!((0..1_000_000_000).contains(&time.tv_nsec));
        time.tv_sec * 1_000_000_000 + time.tv_nsec
    };
    let ahead = |id| read(id, 0) - read(id, REAL);
    let near = |found: i64, expected: i64| (found - expected).abs() < 900_000_000;
    // Some kernels let only a tracer write to code, so this makes its own page writable first.
    // SAFETY: the page stays in place and can still be read and run.
    let page = unsafe {
        let page = libc::getauxval(libc::AT_SYSINFO_EHDR);
        let access = libc::PROT_READ | libc::PROT_WRITE | libc::PROT_EXEC;
        assert_eq!(libc::mprotect(page as *mut _, 8192, access), 0);
        page
    };
    let memory = Memory::open(std::process::id() as c_int).unwrap();
    let moved = vdso::replace(&memory, page).expect("the page can be changed");
    assert!(near(ahead(libc::CLOCK_MONOTONIC), 0));
    for skew in [7_999_999_999, 3_600_000_000_001] {
        vdso::shift(&memory, moved, skew);
        for id in [libc::CLOCK_MONOTONIC, libc::CLOCK_BOOTTIME] {
            assert!(near(ahead(id), skew));
        }
        assert!(near(ahead(libc::CLOCK_REALTIME), 0));
    }
    assert!(near(ahead(libc::CLOCK_PROCESS_CPUTIME_ID), 0));
}

#[test]
fn only_a_thread_that_sleeps_waits() {
    assert!(waits(b"7 (a S) b) S 1 7 7", b"futex_do_wait"));
    assert!(waits(b"7 (a) Z 1 7 7", b"0"));
    // Not asleep yet, and for a file of a shared folder.
    assert!(!waits(b"7 (a) S 1 7 7", b"0"));
    assert!(!waits(b"7 (a) S 1 7 7", b"request_wait_answer"));
    // Ready to run, waiting for a disk, and stopped for the tracer.
    for state in ["R", "D", "t"] {
        assert!(!waits(
            format!("7 (a) S) {state} 1 7 7").as_bytes(),
            b"futex_do_wait"
        ));
    }
}
