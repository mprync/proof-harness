//! The clock and its log of started programs. Nothing here allocates, because it also runs between fork and exec.
#[cfg(target_os = "macos")]
use crate::wait;
use crate::{files, system};
use libc::{c_char, c_int, c_void};
use proof_harness_time::page::{Page, Record, LOADED, MAGIC, SIZE, TEXT};
use std::{
    ffi::CStr,
    ptr,
    sync::atomic::{AtomicPtr, AtomicU32, Ordering::*},
};

const STARTED: u32 = 2;
const CANCELLED: u32 = 3;

static PAGE: AtomicPtr<Page> = AtomicPtr::new(ptr::null_mut());
static STATE: AtomicU32 = AtomicU32::new(0);

/// The shared file, once it is mapped.
pub fn page() -> Option<&'static Page> {
    // SAFETY: the mapping is never removed and every shared field is atomic or written once.
    unsafe { PAGE.load(Acquire).as_ref() }
}

/// Map the file that a variable names. A wrong or short file is refused.
pub fn map(variable: &CStr, size: usize, magic: u64) -> Option<*mut c_void> {
    // SAFETY: plain calls on a private descriptor. The first word of either file is its magic.
    unsafe {
        let name = libc::getenv(variable.as_ptr());
        if name.is_null() {
            return None;
        }
        let file = system::open(name, libc::O_RDWR | libc::O_CLOEXEC);
        if file < 0 {
            return None;
        }
        let mut found = None;
        if libc::lseek(file, 0, libc::SEEK_END) == size as libc::off_t {
            let map = libc::mmap(
                ptr::null_mut(),
                size,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                file,
                0,
            );
            if map != libc::MAP_FAILED && *map.cast::<u64>() == magic {
                found = Some(map);
            }
        }
        libc::close(file);
        found
    }
}

/// Memory from the system itself, all zero, or null.
pub fn memory(size: usize) -> *mut c_void {
    let (access, kind) = (
        libc::PROT_READ | libc::PROT_WRITE,
        libc::MAP_PRIVATE | libc::MAP_ANON,
    );
    // SAFETY: a new private mapping.
    let map = unsafe { libc::mmap(ptr::null_mut(), size, access, kind, -1, 0) };
    if map == libc::MAP_FAILED {
        return ptr::null_mut();
    }
    map
}

pub fn load() {
    if STATE.load(Acquire) == 0 && STATE.swap(1, AcqRel) == 0 {
        open_log();
    }
}

#[cold]
#[inline(never)]
fn open_log() {
    if let Some(map) = map(c"PROOF_HARNESS_CLOCK", SIZE, MAGIC) {
        PAGE.store(map.cast(), Release);
        let mut program = [0; TEXT];
        system::program(&mut program);
        // SAFETY: getpid has no preconditions.
        append(LOADED, unsafe { libc::getpid() }, next(), &program);
    }
}

/// The time that a program sees instead of the real one.
pub enum Shown {
    Fixed(i64),
    Moved(i64),
}

pub fn peek() -> Option<Shown> {
    load();
    let page = page()?;
    let nanos = page.nanos.load(Relaxed);
    let live = page.live.load(Relaxed) != 0;
    Some(if live {
        Shown::Moved(nanos)
    } else {
        Shown::Fixed(nanos)
    })
}

pub fn time() -> Option<Shown> {
    let shown = peek()?;
    page()?.reads.fetch_add(1, Relaxed);
    Some(shown)
}

/// How far the monotonic clock is moved, if another process of Proof Harness answers the calls of this one.
#[cfg(target_os = "linux")]
pub fn traced() -> Option<i64> {
    load();
    let page = page()?;
    (page.tracer.load(Relaxed) != 0).then(|| page.skew.load(Acquire))
}

pub fn next() -> u64 {
    page().map_or(0, |page| page.next.load(Acquire))
}

fn append(kind: u32, pid: c_int, since: u64, program: &[u8]) -> Option<&'static Record> {
    page()?.append(kind, pid, since, program)
}

unsafe fn text<'a>(program: *const c_char) -> &'a [u8] {
    if program.is_null() {
        return b"";
    }
    std::slice::from_raw_parts(program.cast(), libc::strnlen(program, TEXT - 1))
}

/// Replace this process. If that succeeds nothing here runs again, so the record is written first.
pub unsafe fn replace(program: *const c_char, exec: impl FnOnce() -> c_int) -> c_int {
    load();
    let started = files::Started::new(program);
    let record = append(STARTED, libc::getpid(), next(), text(program));
    let entry = started.log(libc::getpid());
    // A child that shares its parent's memory would never give this back.
    drop(started);
    #[cfg(target_os = "macos")]
    wait::leave();
    let result = exec();
    #[cfg(target_os = "macos")]
    wait::stay();
    files::cancel(entry);
    if let Some(record) = record {
        record.kind.store(CANCELLED, Release);
    }
    result
}

/// Start another process. The child may already have loaded the library when this records it.
pub unsafe fn spawn(
    pid: *mut c_int,
    program: *const c_char,
    start: impl FnOnce(*mut c_int) -> c_int,
) -> c_int {
    load();
    let started = files::Started::new(program);
    let (since, mut child) = (next(), 0);
    let result = start(&mut child);
    if result == 0 {
        started.log(child);
        append(STARTED, child, since, text(program));
        if !pid.is_null() {
            *pid = child;
        }
    }
    result
}
