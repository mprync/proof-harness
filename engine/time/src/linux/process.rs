//! A traced thread: its registers, its memory and what the kernel says about it.
use libc::{c_int, c_long, c_void, iovec, pid_t};
use std::{fs::File, io, os::unix::fs::FileExt, ptr};

/// Where the kernel's own order of the registers keeps each one.
#[cfg(target_arch = "x86_64")]
mod at {
    pub const COUNT: usize = 27;
    pub const ARGS: [usize; 6] = [14, 13, 12, 7, 9, 8];
    pub const NUMBER: usize = 15;
    pub const RESULT: usize = 10;
    pub const PC: usize = 16;
    pub const SP: usize = 19;
    /// The size of the instruction that makes a call.
    pub const CALL: u64 = 2;
}
#[cfg(target_arch = "aarch64")]
mod at {
    pub const COUNT: usize = 34;
    pub const ARGS: [usize; 6] = [0, 1, 2, 3, 4, 5];
    pub const NUMBER: usize = 8;
    pub const RESULT: usize = 0;
    pub const PC: usize = 32;
    pub const SP: usize = 31;
    pub const CALL: u64 = 4;
}

pub const EVENT_STOP: c_int = 128;
const GENERAL: c_int = 1;
#[cfg(target_arch = "aarch64")]
const CALL_NUMBER: c_int = 0x404;
const GETSIGMASK: Request = 0x420a;
const SETSIGMASK: Request = 0x420b;

/// A call that was interrupted ends with one of these, and the kernel would make it again.
const AGAIN: [i64; 5] = [-(libc::EINTR as i64), -512, -513, -514, -516];

/// The C libraries differ in its type.
#[cfg(target_env = "musl")]
type Request = libc::c_int;
#[cfg(not(target_env = "musl"))]
type Request = libc::c_uint;

/// A request to the kernel about a thread. One that has ended meanwhile fails, and its end is reported anyway.
pub fn trace(request: Request, tid: pid_t, address: usize, data: usize) -> io::Result<c_long> {
    // SAFETY: the callers pass what the request needs.
    let result = unsafe {
        libc::ptrace(
            request as _,
            tid,
            address as *mut c_void,
            data as *mut c_void,
        )
    };
    if result < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(result)
}

/// Let a thread run on, and give it this signal.
pub fn resume(tid: pid_t, signal: c_int) {
    let _ = trace(libc::PTRACE_CONT, tid, 0, signal as usize);
}

/// The same, but stop where the call ends or the next one starts.
pub fn follow(tid: pid_t, signal: c_int) {
    let _ = trace(libc::PTRACE_SYSCALL, tid, 0, signal as usize);
}

/// What the last event of this thread is about.
pub fn message(tid: pid_t) -> u64 {
    let mut value = 0_u64;
    let _ = trace(libc::PTRACE_GETEVENTMSG, tid, 0, &raw mut value as usize);
    value
}

/// Block these signals for a thread. The ones that it blocked before.
pub fn mask(tid: pid_t, signals: u64) -> u64 {
    let mut old = 0_u64;
    let _ = trace(GETSIGMASK, tid, 8, &raw mut old as usize);
    let _ = trace(SETSIGMASK, tid, 8, &raw const signals as usize);
    old
}

/// A call as the kernel shows it while a thread waits in it.
#[derive(Clone, Copy, PartialEq, Debug)]
pub struct Call {
    pub number: i64,
    pub args: [u64; 6],
}

#[derive(Clone, Copy)]
pub struct Registers([u64; at::COUNT]);

impl Registers {
    pub fn read(tid: pid_t) -> Option<Self> {
        let mut all = [0; at::COUNT];
        let mut part = iovec {
            iov_base: all.as_mut_ptr().cast(),
            iov_len: size_of_val(&all),
        };
        let done = trace(
            libc::PTRACE_GETREGSET,
            tid,
            GENERAL as usize,
            &raw mut part as usize,
        );
        done.ok().map(|_| Self(all))
    }

    pub fn write(&self, tid: pid_t) {
        let mut all = self.0;
        let part = iovec {
            iov_base: all.as_mut_ptr().cast(),
            iov_len: size_of_val(&all),
        };
        let _ = trace(
            libc::PTRACE_SETREGSET,
            tid,
            GENERAL as usize,
            &raw const part as usize,
        );
    }

    /// The call that a thread is about to make.
    pub fn call(&self) -> Call {
        Call {
            number: self.0[at::NUMBER] as i64,
            args: at::ARGS.map(|index| self.0[index]),
        }
    }

    pub fn set_args(&mut self, args: &[u64; 6]) {
        for (index, value) in at::ARGS.into_iter().zip(args) {
            self.0[index] = *value;
        }
    }

    pub fn sp(&self) -> u64 {
        self.0[at::SP]
    }

    pub fn result(&self) -> i64 {
        self.0[at::RESULT] as i64
    }

    /// Restore the arguments after a call has ended. The first shares its register with the result on ARM.
    pub fn restore(&mut self, args: &[u64; 6]) {
        let shared = usize::from(cfg!(target_arch = "aarch64"));
        for (index, value) in at::ARGS.into_iter().zip(args).skip(shared) {
            self.0[index] = *value;
        }
    }

    /// Make another call in place of the one that is about to start.
    pub fn replace(&mut self, tid: pid_t, call: &Call) {
        self.set_args(&call.args);
        self.number(tid, call.number);
        self.write(tid);
    }

    /// End the call that is about to start with this result.
    pub fn answer(&mut self, tid: pid_t, result: i64) {
        self.number(tid, -1);
        self.0[at::RESULT] = result as u64;
        self.write(tid);
    }

    #[cfg(target_arch = "x86_64")]
    fn number(&mut self, _: pid_t, number: i64) {
        self.0[at::NUMBER] = number as u64;
    }

    #[cfg(target_arch = "aarch64")]
    fn number(&mut self, tid: pid_t, number: i64) {
        let mut number = number as c_int;
        let part = iovec {
            iov_base: (&raw mut number).cast(),
            iov_len: size_of::<c_int>(),
        };
        let _ = trace(
            libc::PTRACE_SETREGSET,
            tid,
            CALL_NUMBER as usize,
            &raw const part as usize,
        );
    }

    /// Make this call next. The instruction that makes one ends at `pc`.
    pub fn again(&mut self, call: &Call, pc: u64) {
        self.set_args(&call.args);
        #[cfg(target_arch = "x86_64")]
        {
            // The kernel must not start the old call again.
            self.0[at::NUMBER] = u64::MAX;
            self.0[at::RESULT] = call.number as u64;
        }
        #[cfg(target_arch = "aarch64")]
        {
            self.0[at::NUMBER] = call.number as u64;
        }
        self.0[at::PC] = pc - at::CALL;
    }

    /// Return this result from the call that ended at `pc`.
    pub fn finish(&mut self, result: i64, pc: u64) {
        #[cfg(target_arch = "x86_64")]
        {
            self.0[at::NUMBER] = u64::MAX;
        }
        self.0[at::RESULT] = result as u64;
        self.0[at::PC] = pc;
    }

    pub fn pc(&self) -> u64 {
        self.0[at::PC]
    }

    /// True if the thread was taken out of the call that it waited in.
    pub fn interrupted(&self, waits: &Blocked) -> bool {
        // ARM has already gone back to the instruction that makes the call.
        let back = cfg!(target_arch = "aarch64") && self.pc() == waits.pc - at::CALL;
        back || self.pc() == waits.pc && AGAIN.contains(&self.result())
    }
}

/// Where a thread waits in the kernel.
#[derive(Clone, Copy)]
pub struct Blocked {
    pub call: Call,
    pub pc: u64,
}

impl Blocked {
    /// Read `NUMBER ARG ARG ARG ARG ARG ARG SP PC`. Nothing for a thread that runs or is in no call.
    pub fn parse(text: &[u8]) -> Option<Self> {
        let mut words = std::str::from_utf8(text).ok()?.split_ascii_whitespace();
        let number = words.next()?.parse().ok().filter(|&number| number >= 0)?;
        let mut next = || u64::from_str_radix(words.next()?.strip_prefix("0x")?, 16).ok();
        let mut args = [0; 6];
        for arg in &mut args {
            *arg = next()?;
        }
        next()?;
        Some(Self {
            call: Call { number, args },
            pc: next()?,
        })
    }
}

/// The memory of a process.
pub struct Memory(File);

impl Memory {
    pub fn open(pid: pid_t) -> io::Result<Self> {
        let options = File::options()
            .read(true)
            .write(true)
            .open(format!("/proc/{pid}/mem"))?;
        Ok(Self(options))
    }

    pub fn fill(&self, address: u64, bytes: &mut [u8]) -> bool {
        address != 0 && self.0.read_exact_at(bytes, address).is_ok()
    }

    /// Plain numbers only.
    pub fn words<const N: usize>(&self, address: u64) -> Option<[u64; N]> {
        let mut words = [0_u64; N];
        // SAFETY: any bytes are numbers.
        let bytes = unsafe {
            std::slice::from_raw_parts_mut(words.as_mut_ptr().cast(), size_of::<[u64; N]>())
        };
        self.fill(address, bytes).then_some(words)
    }

    pub fn put(&self, address: u64, bytes: &[u8]) -> bool {
        address != 0 && self.0.write_all_at(bytes, address).is_ok()
    }

    pub fn put_words(&self, address: u64, words: &[u64]) -> bool {
        // SAFETY: numbers are bytes.
        let bytes =
            unsafe { std::slice::from_raw_parts(words.as_ptr().cast(), size_of_val(words)) };
        self.put(address, bytes)
    }

    /// A time as seconds and nanoseconds.
    pub fn time(&self, address: u64) -> Option<i64> {
        let [seconds, nanos] = self.words::<2>(address)?;
        (nanos < 1_000_000_000).then(|| {
            (seconds as i64)
                .saturating_mul(crate::SECOND)
                .saturating_add(nanos as i64)
        })
    }

    /// Where a program that starts is told about the kernel's clock page, and the address of that.
    pub fn clock_page(&self, sp: u64) -> Option<(u64, u64)> {
        const CLOCK_PAGE: u64 = 33;
        let [count] = self.words(sp)?;
        let mut at = sp + 8 * (count + 2);
        while self.words(at)? != [0] {
            at += 8;
        }
        at += 8;
        loop {
            match self.words(at)? {
                [CLOCK_PAGE, page] => return Some((at, page)),
                [0, _] => return None,
                _ => at += 16,
            }
        }
    }
}

/// Wait for a change of this thread, or of any with -1. Nothing if there is none and `flags` forbids to wait.
pub fn change(tid: pid_t, flags: c_int) -> Option<(pid_t, c_int)> {
    let mut status = 0;
    // SAFETY: writes one number.
    let found = unsafe { libc::waitpid(tid, &mut status, libc::__WALL | flags) };
    (found > 0).then_some((found, status))
}

/// Read a small file of the kernel again from its start.
pub fn look<'a>(file: &File, room: &'a mut [u8]) -> Option<&'a [u8]> {
    let size = file.read_at(room, 0).ok()?;
    Some(&room[..size])
}

/// A number in `/proc/PID/status`.
pub fn status(text: &str, name: &str) -> Option<pid_t> {
    let line = text.lines().find_map(|line| line.strip_prefix(name))?;
    line.split_ascii_whitespace().next()?.parse().ok()
}

pub fn clock(id: libc::clockid_t) -> i64 {
    let mut at = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: writes one time.
    unsafe { libc::clock_gettime(id, ptr::from_mut(&mut at)) };
    at.tv_sec * crate::SECOND + at.tv_nsec
}

/// Where the kernel waits for a folder that another system or program shares, as Docker does on macOS.
///
/// A thread sleeps there like one that waits for a time. For a disk or NFS it has a state of its own.
const FOLDERS: [&[u8]; 3] = [b"request_wait_answer", b"fuse_", b"p9_"];

/// True if a thread has nothing to do until something happens, by its `/proc/TID/stat` and `/proc/TID/wchan`.
///
/// `/proc/TID/syscall` cannot tell: it still shows the call of a thread that was woken but has not run yet.
pub fn waits(stat: &[u8], place: &[u8]) -> bool {
    // The name before the state can hold any character.
    let end = stat.iter().rposition(|&c| c == b')');
    match end.and_then(|end| stat.get(end + 2)) {
        // One that is about to sleep, but is still in the queue of a processor, has no place yet.
        Some(b'S') => place != b"0" && !FOLDERS.iter().any(|name| place.starts_with(name)),
        // A first thread that has ended stays until the others have.
        Some(b'Z') => true,
        _ => false,
    }
}
