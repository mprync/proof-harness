//! What macOS tells about time, threads and processes.
use crate::page::Page;
use libc::{c_int, c_void, pid_t};
use std::sync::OnceLock;

unsafe extern "C" {
    fn mach_absolute_time() -> u64;
    fn mach_timebase_info(info: *mut [u32; 2]) -> c_int;
    fn pthread_mach_thread_np(thread: libc::pthread_t) -> u32;
    fn proc_listchildpids(pid: pid_t, pids: *mut c_void, size: c_int) -> c_int;
}

/// The signal that ends a wait. No program uses it.
pub const SIGNAL: c_int = libc::SIGEMT;

/// How many nanoseconds one tick takes, as a fraction.
fn base() -> (u64, u64) {
    static BASE: OnceLock<(u64, u64)> = OnceLock::new();
    *BASE.get_or_init(|| {
        let mut info = [1, 1];
        // SAFETY: writes two numbers.
        unsafe { mach_timebase_info(&mut info) };
        (u64::from(info[0]), u64::from(info[1]))
    })
}

pub fn nanos(ticks: u64) -> i64 {
    let (up, down) = base();
    i64::try_from(u128::from(ticks) * u128::from(up) / u128::from(down)).unwrap_or(i64::MAX)
}

pub fn ticks(nanos: i64) -> u64 {
    let (up, down) = base();
    (nanos.max(0) as u128 * u128::from(down)).div_ceil(u128::from(up)) as u64
}

pub fn monotonic() -> i64 {
    // SAFETY: reads a clock.
    nanos(unsafe { mach_absolute_time() })
}

pub fn pid() -> pid_t {
    // SAFETY: no preconditions.
    unsafe { libc::getpid() }
}

pub fn thread() -> u32 {
    // SAFETY: the calling thread exists.
    unsafe { pthread_mach_thread_np(libc::pthread_self()) }
}

/// Take a signal that was sent to this thread. Any call to the kernel does.
pub fn deliver() {
    // SAFETY: no preconditions.
    unsafe { libc::getppid() };
}

pub fn streams(file: c_int) -> bool {
    kind(file) == libc::SOCK_STREAM
}

fn kind(file: c_int) -> c_int {
    let (mut kind, mut size) = (0, size_of::<c_int>() as libc::socklen_t);
    // SAFETY: writes one number. A file that is no socket leaves zero.
    unsafe {
        let kept = *libc::__error();
        libc::getsockopt(
            file,
            libc::SOL_SOCKET,
            libc::SO_TYPE,
            (&raw mut kind).cast(),
            &mut size,
        );
        *libc::__error() = kept;
    }
    kind
}

/// Tell a process that some of its threads must wake. Its own handler wakes each of them.
pub fn wake(_: &Page, pid: pid_t) {
    // SAFETY: the process has loaded the library, which handles this signal.
    unsafe { libc::kill(pid, SIGNAL) };
}

pub fn alive(pid: pid_t) -> bool {
    !matches!(look(pid), Seen::Gone)
}

/// Whether a process runs.
pub enum Seen {
    Gone,
    Runs,
    /// How often its threads have, and how many it has.
    Waits(u64, i32),
}

unsafe fn ask<T>(pid: pid_t, what: c_int, about: u64) -> Option<T> {
    let mut out: T = std::mem::zeroed();
    let size = size_of::<T>() as c_int;
    let found = libc::proc_pidinfo(pid, what, about, (&raw mut out).cast(), size);
    (found == size).then_some(out)
}

pub fn look(pid: pid_t) -> Seen {
    // SAFETY: asks for the matching structure.
    match unsafe { ask::<libc::proc_taskinfo>(pid, libc::PROC_PIDTASKINFO, 0) } {
        // One that is ending wakes its parent only at the very end.
        None if lives(pid) => Seen::Runs,
        None => Seen::Gone,
        Some(task) if task.pti_numrunning > 0 => Seen::Runs,
        Some(task) => Seen::Waits(task.pti_csw as u64, task.pti_threadnum),
    }
}

/// How many threads the system keeps for this process until there is work for them.
pub fn parked(pid: pid_t) -> i32 {
    const QUEUE: c_int = 12;
    // SAFETY: four numbers: all threads, those that run, those that wait in their work, and flags.
    let queue = unsafe { ask::<[i32; 4]>(pid, QUEUE, 0) };
    queue.map_or(0, |[all, run, wait, _]| all - run - wait)
}

/// How many calls to the kernel this process has made, this one included, and how many threads it has. Nothing while
/// another thread runs.
pub fn calls() -> Option<(u64, i32)> {
    // SAFETY: asks for the matching structure.
    let task = unsafe { ask::<libc::proc_taskinfo>(pid(), libc::PROC_PIDTASKINFO, 0) }?;
    let (unix, mach) = (task.pti_syscalls_unix as u32, task.pti_syscalls_mach as u32);
    let calls = u64::from(unix) << 32 | u64::from(mach);
    (task.pti_numrunning <= 1).then_some((calls, task.pti_threadnum))
}

fn about(pid: pid_t) -> Option<libc::proc_bsdinfo> {
    // SAFETY: asks for the matching structure. The last argument includes those that have ended.
    unsafe { ask(pid, libc::PROC_PIDTBSDINFO, 1) }
}

fn ending(pid: pid_t) -> bool {
    const IN_EXIT: u32 = 4;
    about(pid).is_none_or(|info| info.pbi_flags & IN_EXIT != 0)
}

/// True also while a process ends or becomes another program, when it has no other information.
fn lives(pid: pid_t) -> bool {
    const ENDED: u32 = 5;
    about(pid).is_some_and(|info| info.pbi_status != ENDED)
}

/// True if a thread waits for a disk, or if the process is on its way out and lists none.
pub fn stores(pid: pid_t) -> bool {
    const LIST: c_int = 6;
    const UNINTERRUPTIBLE: i32 = 4;
    let mut threads = [0_u64; 1024];
    // SAFETY: the size is that of the buffer.
    let size = unsafe {
        libc::proc_pidinfo(
            pid,
            LIST,
            0,
            threads.as_mut_ptr().cast(),
            size_of_val(&threads) as c_int,
        )
    };
    let count = size.max(0) as usize / size_of::<u64>();
    count == 0
        || ending(pid)
        || threads[..count].iter().any(|&thread| {
            // SAFETY: asks for the matching structure.
            let info =
                unsafe { ask::<libc::proc_threadinfo>(pid, libc::PROC_PIDTHREADINFO, thread) };
            info.is_some_and(|info| info.pth_run_state == UNINTERRUPTIBLE)
        })
}

/// The processes that this one started and that still run.
pub fn children(pid: pid_t, mut visit: impl FnMut(pid_t)) {
    let mut pids = [0; 512];
    let size = size_of_val(&pids) as c_int;
    // SAFETY: the size is that of the buffer.
    let count = unsafe { proc_listchildpids(pid, pids.as_mut_ptr().cast(), size) };
    let count = count.clamp(0, 512) as usize;
    pids[..count]
        .iter()
        .copied()
        .filter(|&child| lives(child))
        .for_each(&mut visit);
}
