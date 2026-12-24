//! Timers that the kernel keeps for a process.
use super::{
    calls::{self, Clock},
    clock, process,
};
use crate::SECOND;
use libc::pid_t;
use std::fs;

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Kind {
    /// An open file that can be read once the time has come.
    File(i32),
    /// The one behind `alarm`, which sends a signal.
    Alarm,
    /// One made with `timer_create`.
    Made(i32),
}

#[derive(Clone, Copy, Debug)]
pub struct Timer {
    pub pid: pid_t,
    pub kind: Kind,
    /// When it fires by the application's own monotonic clock.
    pub due: i64,
    /// When the kernel fires it.
    pub real: i64,
    /// How often it repeats, or zero.
    pub every: i64,
}

impl Timer {
    /// Count the times that the kernel has fired it by itself. False once it is over.
    pub fn expire(&mut self) -> bool {
        let late = clock::steady() - self.real;
        if late < 0 {
            return true;
        }
        if self.every == 0 {
            return false;
        }
        let left = self.every - late % self.every;
        self.due += late + left;
        self.real += late + left;
        true
    }
}

/// What the kernel tells about an open file.
struct About(String);

impl About {
    fn read(pid: pid_t, file: i32) -> Option<Self> {
        let text = fs::read_to_string(format!("/proc/{pid}/fdinfo/{file}"));
        text.ok().map(Self)
    }

    fn line(&self, name: &str) -> Option<&str> {
        let mut lines = self.0.lines();
        lines.find_map(|line| Some(line.strip_prefix(name)?.trim()))
    }

    /// Read `(SECONDS, NANOSECONDS)`.
    fn time(&self, name: &str) -> Option<i64> {
        let text = self.line(name)?.trim_matches(['(', ')']);
        let (seconds, nanos) = text.split_once(',')?;
        let seconds: i64 = seconds.trim().parse().ok()?;
        Some(seconds.saturating_mul(SECOND) + nanos.trim().parse::<i64>().ok()?)
    }
}

/// The open timers of a process that run, with the time that is left and how often each repeats.
pub fn open(pid: pid_t) -> Vec<(i32, i64, i64)> {
    let Ok(files) = fs::read_dir(format!("/proc/{pid}/fd")) else {
        return Vec::new();
    };
    let timers = files.filter_map(|file| {
        let file = file.ok()?;
        let target = fs::read_link(file.path()).ok()?;
        if target.as_os_str() != "anon_inode:[timerfd]" {
            return None;
        }
        let number = file.file_name().to_str()?.parse().ok()?;
        let about = About::read(pid, number)?;
        let left = about.time("it_value:")?;
        (left > 0).then_some((number, left, about.time("it_interval:")?))
    });
    timers.collect()
}

/// The clock of an open timer.
pub fn clock_of(pid: pid_t, file: i32) -> Option<Clock> {
    let about = About::read(pid, file)?;
    calls::clock(about.line("clockid:")?.parse().ok()?)
}

/// True for a file whose reads never wait.
pub fn flows(pid: pid_t, file: i32) -> bool {
    let flags = || {
        let about = About::read(pid, file)?;
        i32::from_str_radix(about.line("flags:")?, 8).ok()
    };
    flags().is_some_and(|flags| flags & libc::O_NONBLOCK != 0)
}

/// The call that fires this timer now, with the memory it needs.
pub fn fire(timer: &Timer, scratch: u64) -> (process::Call, [u64; 4]) {
    let every = [timer.every / SECOND, timer.every % SECOND].map(|part| part as u64);
    let (number, args, soon) = match timer.kind {
        Kind::File(file) => (libc::SYS_timerfd_settime, [file as u64, 0, scratch, 0], 1),
        Kind::Made(id) => (libc::SYS_timer_settime, [id as u64, 0, scratch, 0], 1),
        Kind::Alarm => {
            let which = libc::ITIMER_REAL as u64;
            let call = process::Call {
                number: libc::SYS_setitimer,
                args: [which, scratch, 0, 0, 0, 0],
            };
            return (call, [every[0], every[1] / 1000, 0, 1]);
        }
    };
    let call = process::Call {
        number,
        args: [args[0], args[1], args[2], args[3], 0, 0],
    };
    (call, [every[0], every[1], 0, soon])
}
