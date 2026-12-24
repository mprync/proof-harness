//! Timed waits and connections, as the runner needs them to move the application's time. See proof-harness-time.
use crate::{
    shared, system,
    system::{errno, INTERRUPTED},
};
use libc::{c_int, c_void, timespec, timeval};
use proof_harness_time::{
    address::needs_no_answer,
    advance::{self, End, Report},
    page::{Doubt, Page},
    system as kernel,
    waits::{self, Slot, THREAD},
    world::Shared,
    SECOND,
};
use std::sync::atomic::{AtomicU32, AtomicU64, Ordering::*};

/// How often this process was asked to wake a thread.
static NUDGES: AtomicU32 = AtomicU32::new(0);
/// The open files with a time limit.
static LIMITED: [AtomicU64; 128] = [const { AtomicU64::new(0) }; 128];

pub fn page() -> Option<&'static Page> {
    shared::load();
    shared::page()
}

/// Follow this process. Its other threads have not started yet.
pub unsafe fn enter() {
    unsafe extern "C" fn forked() {
        if let Some(page) = page() {
            system::owes_nothing();
            page.enter(kernel::pid());
            page.forked();
        }
    }
    if let Some(page) = page() {
        system::listen(nudged);
        count_waits();
        page.enter(kernel::pid());
        libc::pthread_atfork(None, None, Some(forked));
    }
}

/// Another program takes this one's place. It has to load the library itself.
pub fn leave() {
    if let Some(page) = page() {
        page.forget(kernel::pid());
    }
}

pub fn stay() {
    if let Some(page) = page() {
        page.enter(kernel::pid());
        page.owes(system::owed());
    }
}

/// The runner has moved the time.
extern "C" fn nudged(_: c_int) {
    // SAFETY: only calls the kernel and shared memory.
    unsafe {
        let kept = *errno();
        NUDGES.fetch_add(1, AcqRel);
        if let Some(page) = page() {
            page.answer(kernel::pid(), system::wake, |slot, left| {
                system::set_timer(slot, left)
            });
            page.looks(|| system::answered(page));
        }
        *errno() = kept;
    }
}

/// Set in a thread while it only waits, so that one that ends in the middle of it still counts back.
static WAITS: AtomicU64 = AtomicU64::new(0);

unsafe fn count_waits() {
    extern "C" fn ended(_: *mut c_void) {
        if let Some(page) = page() {
            page.stirs();
        }
    }
    let mut key = 0;
    if WAITS.load(Acquire) == 0 && libc::pthread_key_create(&mut key, Some(ended)) == 0 {
        WAITS.store(key, Release);
    }
}

/// Make a call that does nothing until something comes, such as a wait for another thread or for a message.
///
/// The application rests only while each of its threads is in one of these. So a thread that waits in any other way,
/// for example for the answer of a service of the system, counts as one that works.
pub unsafe fn idly<R>(call: impl FnOnce() -> R) -> R {
    let key = WAITS.load(Acquire);
    let Some(page) = page() else { return call() };
    // A signal's handler can run in the middle of another wait.
    if key == 0 || !libc::pthread_getspecific(key).is_null() {
        return call();
    }
    libc::pthread_setspecific(key, (&raw const WAITS).cast());
    page.pauses();
    let result = call();
    page.stirs();
    libc::pthread_setspecific(key, std::ptr::null());
    result
}

/// Make a call again after the runner's signal, which the application never sees.
pub unsafe fn unseen<R>(mut call: impl FnMut() -> R, stopped: impl Fn(&R) -> bool) -> R {
    loop {
        let before = NUDGES.load(Acquire);
        let result = idly(&mut call);
        if !stopped(&result) || before == NUDGES.load(Acquire) {
            return result;
        }
    }
}

/// Wait in the kernel for the time that is left, or without a limit. `call` gets none for no limit and must not
/// wait at all when nothing is left. It is called again after the runner's signal, which the application never sees.
pub unsafe fn wait<R>(
    left: Option<i64>,
    mut call: impl FnMut(Option<i64>) -> R,
    stopped: impl Fn(&R) -> bool,
) -> R {
    let (Some(page), false) = (page(), left == Some(0)) else {
        return call(left);
    };
    let Some(left) = left else {
        return unseen(|| call(None), stopped);
    };
    let due = waits::now(page).saturating_add(left);
    if page.moves_alone(due) {
        // Its time has come. The call still sees whether something else has.
        let result = call(Some(0));
        page.moved_alone();
        return result;
    }
    let slot = page.claim(due, THREAD, |_| ());
    page.turns(system::wake);
    loop {
        let before = NUDGES.load(Acquire);
        let left = due.saturating_sub(waits::now(page)).max(0);
        let result = idly(|| call(Some(left)));
        if left > 0 && stopped(&result) && before != NUDGES.load(Acquire) {
            if let Some(at) = slot {
                page.settle(at);
            }
            continue;
        }
        if let Some(at) = slot {
            let kept = *errno();
            page.release(at);
            page.woke();
            *errno() = kept;
        }
        return result;
    }
}

/// The same for a call that changes nothing while it waits.
pub unsafe fn wait_only<R>(
    left: Option<i64>,
    mut call: impl FnMut(Option<i64>) -> R,
    stopped: impl Fn(&R) -> bool,
) -> R {
    match page() {
        Some(page) if left == Some(0) => page.glance(|| call(left)),
        _ => wait(left, call, stopped),
    }
}

/// True if a call failed because of a signal.
pub fn stopped(result: &c_int) -> bool {
    // SAFETY: reads this thread's own number.
    *result == -1 && unsafe { *errno() } == INTERRUPTED
}

pub fn span(at: &timespec) -> i64 {
    crate::nanos(at).max(0)
}

pub fn span_micros(at: &timeval) -> i64 {
    let micros = at.tv_sec.saturating_mul(1_000_000);
    micros
        .saturating_add(at.tv_usec.into())
        .saturating_mul(1000)
        .max(0)
}

pub fn micros(nanos: i64) -> timeval {
    let up = nanos.saturating_add(999) / 1000;
    timeval {
        tv_sec: up / 1_000_000,
        tv_usec: (up % 1_000_000) as _,
    }
}

/// Milliseconds as poll counts them. A long time is waited for in parts, because the caller asks again.
pub fn millis(nanos: i64) -> c_int {
    (nanos.saturating_add(999_999) / 1_000_000).min(c_int::MAX.into()) as c_int
}

/// None for the number that means no limit.
pub fn from_millis(limit: c_int) -> Option<i64> {
    (limit >= 0).then(|| i64::from(limit) * 1_000_000)
}

/// Note a timer that the kernel keeps. It replaces the one that `same` recognises.
pub fn keep_timer(
    page: &Page,
    kind: u32,
    left: i64,
    every: i64,
    same: impl Fn(&Slot) -> bool,
    fill: impl Fn(&Slot),
) {
    drop_timers(page, |slot| slot.kind.load(Relaxed) == kind && same(slot));
    // A program that never wants to be woken often asks for a time in the next centuries.
    if left > 100 * 366 * 86_400 * SECOND {
        return;
    }
    page.claim(waits::now(page).saturating_add(left), kind, |slot| {
        slot.real.store(kernel::monotonic() + left, Relaxed);
        slot.every.store(every, Relaxed);
        fill(slot);
    });
}

pub fn drop_timers(page: &Page, which: impl Fn(&Slot) -> bool) {
    for at in page.timers(kernel::pid()) {
        if which(&page.waits.slots[at]) {
            page.free(at);
        }
    }
}

pub unsafe fn sends(file: c_int, data: *const c_void, size: usize) {
    let Some(page) = page() else { return };
    if data.is_null() || !needs_no_answer(std::slice::from_raw_parts(data.cast(), size)) {
        page.sends(file, size);
    }
}

pub unsafe fn sends_parts(file: c_int, parts: *const libc::iovec, count: c_int) {
    if !parts.is_null() {
        let size = (0..count.max(0) as usize).map(|at| (*parts.add(at)).iov_len);
        sends(file, std::ptr::null(), size.sum());
    }
}

/// Read, and note that an answer came. A time limit of the file is kept here instead of by the kernel.
pub unsafe fn reads(file: c_int, flags: c_int, call: impl FnOnce() -> isize) -> isize {
    let Some(page) = page() else { return call() };
    if limited(file, 0) && flags & libc::MSG_DONTWAIT == 0 && !in_time(file) {
        *errno() = libc::EAGAIN;
        return -1;
    }
    let result = idly(call);
    if result >= 0 || ![libc::EAGAIN, libc::EINTR].contains(&*errno()) {
        page.hears(file);
    }
    result
}

fn limited(file: c_int, set: u64) -> bool {
    let at = file as usize;
    LIMITED.get(at / 64).is_some_and(|word| {
        let bit = 1 << (at % 64);
        if set != 0 {
            word.fetch_or(bit, AcqRel);
        }
        word.load(Relaxed) & bit != 0
    })
}

/// Wait for something to read as long as the file's own limit allows.
unsafe fn in_time(file: c_int) -> bool {
    let mut limit: timeval = std::mem::zeroed();
    let mut size = size_of::<timeval>() as libc::socklen_t;
    let kind = libc::SO_RCVTIMEO;
    let out = (&raw mut limit).cast();
    let known = libc::getsockopt(file, libc::SOL_SOCKET, kind, out, &mut size) == 0;
    let left = span_micros(&limit);
    if !known || left == 0 || libc::fcntl(file, libc::F_GETFL) & libc::O_NONBLOCK != 0 {
        return true;
    }
    let mut ask = libc::pollfd {
        fd: file,
        events: libc::POLLIN,
        revents: 0,
    };
    let look = |left| libc::poll(&mut ask, 1, left_millis(left));
    wait(Some(left), look, stopped) != 0
}

pub fn left_millis(left: Option<i64>) -> c_int {
    left.map_or(-1, millis)
}

pub fn limits(file: c_int, level: c_int, option: c_int) {
    if level == libc::SOL_SOCKET && option == libc::SO_RCVTIMEO && page().is_some() {
        limited(file, 1);
    }
}

pub fn closes(file: c_int) {
    if let Some(page) = page() {
        page.closes(file);
        system::closes(page, file);
    }
}

/// Move the application's time forward. The runner calls this.
///
/// # Safety
/// `page` maps the clock's file, and `report` can be written.
#[no_mangle]
pub unsafe extern "C" fn proof_harness_move(
    page: *const Page,
    root: libc::pid_t,
    span: i64,
    whole: bool,
    most: u32,
    report: *mut Report,
) -> End {
    let mut world = Shared {
        page: &*page,
        root,
        read: u64::MAX,
        keeps: Doubt::Busy,
        nudged: None,
    };
    advance::advance(&mut world, span, whole, most, &mut *report)
}
