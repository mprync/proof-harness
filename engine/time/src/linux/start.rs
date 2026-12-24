//! Start a program that is followed from its first instruction.
use super::{filter, process};
use crate::page::Page;
use libc::{c_int, pid_t};
use std::{
    ffi::OsString,
    io,
    os::unix::process::CommandExt,
    process::Command,
    sync::atomic::Ordering::*,
    thread,
    time::{Duration, Instant},
};

/// Become this program. Returns only if that is not possible.
pub fn start(page: &Page, program: &[OsString]) -> io::Error {
    let failed = |reason: &str| io::Error::other(reason.to_string());
    let Some((name, args)) = program.split_first() else {
        return failed("expected a program");
    };
    // SAFETY: plain calls on this process.
    unsafe {
        let (own, tracer) = (libc::getpid(), page.tracer.load(Acquire));
        // Some systems allow it only for a parent otherwise. Others do not know this call.
        libc::prctl(libc::PR_SET_PTRACER, tracer as libc::c_ulong, 0, 0, 0);
        let start = Instant::now();
        while page
            .join
            .compare_exchange(0, own, AcqRel, Acquire)
            .is_err_and(|other| other > 0)
        {
            thread::sleep(Duration::from_micros(50));
        }
        libc::kill(tracer, libc::SIGIO);
        while page.join.load(Acquire) == own {
            if start.elapsed() > Duration::from_secs(5) {
                return failed("Proof Harness's tracer did not answer");
            }
            thread::sleep(Duration::from_micros(20));
        }
        if page.join.load(Acquire) < 0 {
            return failed("Proof Harness may not trace this program");
        }
        if let Err(error) = filter::install() {
            return error;
        }
    }
    Command::new(name).args(args).exec()
}

/// Try the whole interface on a process of its own. What is missing, if anything.
pub fn missing() -> Option<String> {
    // SAFETY: the child only makes plain calls and ends.
    let child = unsafe { libc::fork() };
    if child == 0 {
        // SAFETY: as before.
        unsafe {
            libc::raise(libc::SIGSTOP);
            if filter::install().is_err() {
                libc::_exit(1);
            }
            libc::syscall(libc::SYS_clock_gettime, libc::CLOCK_MONOTONIC, 0, 0);
            libc::_exit(0);
        }
    }
    if child < 0 {
        return Some("it cannot start a process".into());
    }
    let result = attempt(child);
    // SAFETY: the child is this process's own.
    unsafe {
        libc::kill(child, libc::SIGKILL);
        while libc::waitpid(child, &mut 0, libc::__WALL) > 0 {}
    }
    result.err().map(|what| {
        format!("this system does not let it {what}. A Docker container allows both unless it runs with other rules")
    })
}

fn attempt(child: pid_t) -> Result<(), String> {
    let say = |what: &'static str| move |error: io::Error| format!("{what} ({error})");
    let (options, trace) = (libc::PTRACE_O_TRACESECCOMP, process::trace);
    trace(libc::PTRACE_SEIZE, child, 0, options as usize).map_err(say("trace a program"))?;
    // SAFETY: the child is this process's own.
    unsafe { libc::kill(child, libc::SIGCONT) };
    let _: c_int = loop {
        let Some((_, status)) = process::change(child, 0) else {
            return Err("trace a program".into());
        };
        if !libc::WIFSTOPPED(status) {
            return Err("filter the calls of a program".into());
        }
        if status >> 16 == libc::PTRACE_EVENT_SECCOMP {
            break status;
        }
        process::resume(child, 0);
    };
    Ok(())
}
