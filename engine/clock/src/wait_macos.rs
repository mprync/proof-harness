//! Every way to wait for a time on macOS ends in one of these calls, also from within the system's own libraries.
use super::Replace;
use crate::{
    files,
    wait::{self, *},
};
use libc::{c_int, c_uint, c_void, sockaddr, socklen_t, timespec, timeval};
use proof_harness_time::{
    page::{Doubt, Page},
    system::{self as kernel, nanos, ticks, SIGNAL},
    waits::{self, Slot},
    SECOND,
};
use std::{
    ptr,
    sync::atomic::{AtomicU64, Ordering::*},
};

pub const INTERRUPTED: c_int = libc::EINTR;

type Set = *mut libc::fd_set;
type Mask = *const libc::sigset_t;

unsafe extern "C" {
    fn __pthread_kill(thread: c_uint, signal: c_int) -> c_int;
}

/// Hear the runner's signal in every thread.
pub unsafe fn listen(heard: extern "C" fn(c_int)) {
    let mut action: libc::sigaction = std::mem::zeroed();
    action.sa_sigaction = heard as *const c_void as usize;
    action.sa_flags = libc::SA_RESTART | libc::SA_ONSTACK;
    libc::sigfillset(&mut action.sa_mask);
    libc::sigaction(SIGNAL, &action, ptr::null_mut());
    let mut own = std::mem::zeroed();
    libc::sigemptyset(&mut own);
    libc::sigaddset(&mut own, SIGNAL);
    libc::pthread_sigmask(libc::SIG_UNBLOCK, &own, ptr::null_mut());
}

/// Interrupt one thread's wait. False if there is no such thread.
pub fn wake(thread: u32) -> bool {
    // SAFETY: the kernel refuses a name that is no thread of this process.
    thread == kernel::thread() || unsafe { __pthread_kill(thread, SIGNAL) } == 0
}

const ALARM: u32 = 1;
const EVENT: u32 = 2;
const EVENT_64: u32 = 3;
const EVENT_QOS: u32 = 4;
const PORT: u32 = 5;

/// One of the kernel's three records for an event. Each starts with a number, a filter and flags.
trait Event: Copy {
    const KIND: u32;
    fn ident(&self) -> u64;
    fn filter(&self) -> i16;
    fn flags(&self) -> u16;
    fn units(&mut self) -> &mut u32;
    fn data(&mut self) -> &mut i64;
}

macro_rules! event {
    ($name:ident, $kind:ident, { $($field:ident: $type:ty),* }) => {
        #[repr(C)]
        #[derive(Clone, Copy)]
        pub struct $name { $($field: $type),* }

        impl Event for $name {
            const KIND: u32 = $kind;
            fn ident(&self) -> u64 { self.ident }
            fn filter(&self) -> i16 { self.filter }
            fn flags(&self) -> u16 { self.flags }
            fn units(&mut self) -> &mut u32 { &mut self.units }
            fn data(&mut self) -> &mut i64 { &mut self.data }
        }
    };
}
event!(Plain, EVENT, { ident: u64, filter: i16, flags: u16, units: u32, data: i64, user: u64 });
event!(Wide, EVENT_64, { ident: u64, filter: i16, flags: u16, units: u32, data: i64, user: u64, rest: [u64; 2] });
event!(Qos, EVENT_QOS, { ident: u64, filter: i16, flags: u16, qos: i32, user: u64, units: u32, more: u32, data: i64, rest: [u64; 4] });

/// Which of the kernel's queues an event belongs to.
const WORK_QUEUE: c_uint = 0x20;
const WORK_LOOP: c_uint = 0x400;

const SECONDS: u32 = 1;
const MICROS: u32 = 2;
const NANOS: u32 = 4;
const ABSOLUTE: u32 = 8;
const TICKS: u32 = 0x100;

/// True if these changes are empty, or only post to the queue itself, as a loop does to run once more.
///
/// If another thread waited for that, it would run now, and that shows.
unsafe fn stays<E: Event>(changes: *const E, count: c_int) -> bool {
    changes.is_null()
        || std::slice::from_raw_parts(changes, count.max(0) as usize)
            .iter()
            .all(|event| event.filter() == libc::EVFILT_USER)
}

/// Wait for events, and note the kernel's own timers among the changes.
unsafe fn events<E: Event>(
    queue: i64,
    changes: *const E,
    count: c_int,
    left: Option<i64>,
    flags: c_uint,
    mut call: impl FnMut(*const E, c_int, Option<i64>) -> c_int,
) -> c_int {
    with_timers(queue, changes, count, flags, |changes| {
        let mut first = true;
        let run = |left| {
            // An interrupted call has made its changes.
            let count = if std::mem::take(&mut first) { count } else { 0 };
            call(changes, count, left)
        };
        if stays(changes, count) {
            wait::wait_only(left, run, stopped)
        } else {
            wait::wait(left, run, stopped)
        }
    })
}

/// Note the timers among these changes, and give the kernel the real time for each.
unsafe fn with_timers<E: Event>(
    queue: i64,
    changes: *const E,
    count: c_int,
    flags: c_uint,
    call: impl FnOnce(*const E) -> c_int,
) -> c_int {
    const ROOM: usize = 32;
    let timed = |event: &E| event.filter() == libc::EVFILT_TIMER;
    let (Some(page), false) = (page(), changes.is_null() || count <= 0) else {
        return call(changes);
    };
    let all = std::slice::from_raw_parts(changes, count as usize);
    if !all.iter().any(timed) {
        return call(changes);
    }
    if all.len() > ROOM {
        page.doubt(Doubt::Timer);
        return call(changes);
    }
    let mut copy = [const { std::mem::MaybeUninit::<E>::uninit() }; ROOM];
    for (to, event) in copy.iter_mut().zip(all) {
        to.write(if timed(event) {
            timer(page, queue, *event, flags)
        } else {
            *event
        });
    }
    call(copy.as_ptr().cast())
}

/// Note a timer, and give what the kernel must be told.
unsafe fn timer<E: Event>(page: &Page, queue: i64, mut event: E, flags: c_uint) -> E {
    let ident = event.ident();
    let same =
        move |slot: &Slot| slot.data[0].load(Relaxed) == ident && slot.at[0].load(Relaxed) == queue;
    if event.flags() & (libc::EV_DELETE | libc::EV_DISABLE) != 0 {
        drop_timers(page, |slot| {
            slot.kind.load(Relaxed) == E::KIND && same(slot)
        });
        return event;
    }
    if event.flags() & libc::EV_ADD == 0 {
        page.doubt(Doubt::Timer);
        return event;
    }
    let (units, data) = (*event.units(), *event.data());
    let one = match units & (SECONDS | MICROS | NANOS | TICKS) {
        SECONDS => SECOND,
        MICROS => 1000,
        NANOS => 1,
        TICKS => 0,
        _ => 1_000_000,
    };
    let value = if one == 0 {
        nanos(data.max(0) as u64)
    } else {
        data.max(0).saturating_mul(one)
    };
    let (mut left, mut every) = (value, value);
    if units & ABSOLUTE != 0 {
        every = 0;
        if units & TICKS != 0 {
            left = value.saturating_sub(waits::now(page)).max(0);
            *event.data() = ticks(value.saturating_sub(page.skew.load(Acquire)).max(1)) as i64;
        } else {
            left = value.saturating_sub(crate::now()).max(0);
            let real = crate::nanos(&super::real(libc::CLOCK_REALTIME)).saturating_add(left);
            *event.data() = if one == 0 {
                ticks(real) as i64
            } else {
                real / one
            };
        }
    }
    if event.flags() & (libc::EV_ONESHOT | libc::EV_DISPATCH) != 0 {
        every = 0;
    }
    if every > 0 {
        // The kernel would repeat the first, shortened time.
        page.doubt(Doubt::Timer);
        return event;
    }
    let bytes = (&raw const event).cast::<u64>();
    keep_timer(page, E::KIND, left, 0, same, |slot| {
        slot.at[0].store(queue, Relaxed);
        slot.at[1].store(flags.into(), Relaxed);
        for (index, word) in slot.data.iter().enumerate().take(size_of::<E>() / 8) {
            word.store(*bytes.add(index), Relaxed);
        }
    });
    event
}

/// Give the kernel a new time for its timer. Nothing left means now. Runs in a signal handler.
pub unsafe fn set_timer(slot: &Slot, left: i64) {
    unsafe fn event<E: Event>(slot: &Slot, left: i64) -> E {
        let words: [u64; 9] = std::array::from_fn(|at| slot.data[at].load(Relaxed));
        let mut event = words.as_ptr().cast::<E>().read();
        // The kernel does not change a timer from a span to a time.
        let units = *event.units() & !(SECONDS | MICROS | NANOS | TICKS);
        (*event.units(), *event.data()) = if units & ABSOLUTE == 0 {
            (units | NANOS, left)
        } else {
            (units | TICKS, ticks(kernel::monotonic() + left) as i64)
        };
        event
    }
    let queue = slot.at[0].load(Relaxed) as c_int;
    let none = ptr::null_mut::<c_void>();
    let result = match slot.kind.load(Relaxed) {
        ALARM => {
            let every = slot.every.load(Relaxed);
            let next = libc::itimerval {
                it_interval: micros(every),
                it_value: micros(if left == 0 { every } else { left }),
            };
            libc::setitimer(libc::ITIMER_REAL, &next, ptr::null_mut());
            if left == 0 {
                libc::kill(kernel::pid(), libc::SIGALRM);
            }
            0
        }
        EVENT => {
            let event: Plain = event(slot, left);
            theirs::kevent(queue, &event, 1, none.cast(), 0, ptr::null()) as c_int
        }
        EVENT_64 => {
            let event: Wide = event(slot, left);
            theirs::kevent64(queue, &event, 1, none.cast(), 0, 0, ptr::null())
        }
        EVENT_QOS => {
            let event: Qos = event(slot, left);
            let (flags, size) = (slot.at[1].load(Relaxed) as c_uint, ptr::null_mut());
            if flags == WORK_LOOP {
                let queue = slot.at[0].load(Relaxed) as u64;
                theirs::kevent_id(queue, &event, 1, none.cast(), 0, none, size, flags)
            } else {
                theirs::kevent_qos(queue, &event, 1, none.cast(), 0, none, size, flags)
            }
        }
        PORT => {
            let at = ticks(kernel::monotonic() + left).max(1);
            theirs::mk_timer_arm(queue as c_uint, at)
        }
        _ => 0,
    };
    if let (Some(page), true) = (page(), result != 0) {
        page.doubt(Doubt::Timer);
    }
}

/// The timers of a closed queue are gone.
pub fn closes(page: &Page, file: c_int) {
    drop_timers(page, |slot| {
        (EVENT..=EVENT_QOS).contains(&slot.kind.load(Relaxed))
            && slot.at[0].load(Relaxed) == i64::from(file)
    });
}

/// Note a timer that sends a message to a port.
fn port(name: c_uint, at: u64) -> u64 {
    let Some(page) = page() else { return at };
    let skew = page.skew.load(Acquire);
    let left = nanos(at).saturating_sub(waits::now(page)).max(0);
    let same = |slot: &Slot| slot.at[0].load(Relaxed) == i64::from(name);
    keep_timer(page, PORT, left, 0, same, |slot| {
        slot.at[0].store(name.into(), Relaxed)
    });
    if nanos(at) == i64::MAX {
        return at;
    }
    ticks(nanos(at).saturating_sub(skew).max(1))
}

fn forget_port(name: c_uint) {
    if let Some(page) = page() {
        drop_timers(page, |slot| {
            slot.kind.load(Relaxed) == PORT && slot.at[0].load(Relaxed) == i64::from(name)
        });
    }
}

/// Let nobody block the runner's signal.
unsafe fn without(mask: Mask, room: &mut libc::sigset_t) -> Mask {
    if mask.is_null() || page().is_none() || libc::sigismember(mask, SIGNAL) != 1 {
        return mask;
    }
    *room = *mask;
    libc::sigdelset(room, SIGNAL);
    room
}

unsafe fn wait_select(limit: *const timeval, call: impl Fn(*mut timeval) -> c_int) -> c_int {
    let run = |left: Option<i64>| match left {
        Some(left) => call(&mut micros(left)),
        None => call(ptr::null_mut()),
    };
    wait::wait_only(limit.as_ref().map(span_micros), run, stopped)
}

unsafe fn wait_spec(limit: *const timespec, call: impl Fn(*const timespec) -> c_int) -> c_int {
    let run = |left: Option<i64>| match left {
        Some(left) => call(&crate::spec(left)),
        None => call(ptr::null()),
    };
    wait::wait_only(limit.as_ref().map(span), run, stopped)
}

/// How a call that waits for a number in memory reports that its time is up.
unsafe fn too_late(kind: u32) -> c_int {
    const NO_ERRNO: u32 = 0x0100_0000;
    if kind & NO_ERRNO != 0 {
        return -libc::ETIMEDOUT;
    }
    *libc::__error() = libc::ETIMEDOUT;
    -1
}

fn stopped_or_negative(result: &c_int) -> bool {
    *result == -libc::EINTR || stopped(result)
}

const ABORTED: c_int = 14;

unsafe fn wait_port(limit: MachTime, call: impl Fn(MachTime) -> c_int) -> c_int {
    let left = i64::from(limit.0) * SECOND + i64::from(limit.1);
    let run = |left: Option<i64>| {
        let left = crate::spec(left.unwrap_or(0));
        call(MachTime(left.tv_sec as u32, left.tv_nsec as i32))
    };
    wait::wait(Some(left), run, |&result| result == ABORTED)
}

/// Seconds and nanoseconds as Mach has them.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct MachTime(u32, i32);

const SEND: c_int = 1;
const RECEIVE: c_int = 2;

/// True if a call that sends `bits` and `local` also waits for the answer at the same port.
fn asks(option: c_int, bits: u32, local: c_uint, port: c_uint) -> bool {
    option & (SEND | RECEIVE) == SEND | RECEIVE && bits >> 8 & 0x1f != 0 && local == port
}

const STATUS: c_int = 2;

/// What the system knows about a port that this process receives from, or why it knows nothing.
unsafe fn about(port: c_uint) -> Result<[u32; 10], c_int> {
    unsafe extern "C" {
        static mach_task_self_: c_uint;
        fn mach_port_get_attributes(
            task: c_uint,
            name: c_uint,
            what: c_int,
            out: *mut u32,
            size: *mut u32,
        ) -> c_int;
    }
    let (mut status, mut size) = ([0; 10], 10);
    let out = status.as_mut_ptr();
    match mach_port_get_attributes(mach_task_self_, port, STATUS, out, &mut size) {
        0 => Ok(status),
        why => Err(why),
    }
}

/// How many rights there are to send this port one message. Whoever is asked holds one until its answer is received.
fn rights(status: [u32; 10]) -> u32 {
    status[5]
}

/// True if this port waits for whoever has something to say: a set of ports, as an event loop has, or one that others can
/// send to at any time. Nobody holds a right to answer there. Any other wait may be for an answer.
unsafe fn listens(port: c_uint) -> bool {
    const NOT_ONE: c_int = 17;
    match about(port) {
        // The next is whether there are any rights to send more than one.
        Ok(status) => rights(status) == 0 && status[6] != 0,
        Err(why) => why == NOT_ONE,
    }
}

/// The ports where an answer is to come while no thread waits for it alone. It can come to a queue or a set of ports,
/// where nothing else shows that somebody still works.
static OWED: [AtomicU64; 256] = [const { AtomicU64::new(0) }; 256];
/// Added to a port that had its answer when the runner asked first.
const ANSWERED: u64 = 1 << 32;

/// This process is about to send a question whose answer comes to this port, or did not wait until it came.
fn owes(page: &Page, port: c_uint) {
    let port = u64::from(port);
    // A port that seems to have its answer may still wait for the one to this question.
    let known = |slot: &AtomicU64| {
        let seen = slot.load(Acquire);
        seen & !ANSWERED == port && slot.compare_exchange(seen, port, AcqRel, Relaxed).is_ok()
    };
    if OWED.iter().any(known) {
        return;
    }
    page.owes(1);
    let taken = |slot: &AtomicU64| slot.compare_exchange(0, port, AcqRel, Relaxed).is_ok();
    if !OWED.iter().any(taken) {
        page.owes(-1);
        page.doubt(Doubt::Full);
    }
}

/// Forget the ports whose answer has come. The runner asks while every thread waits, so a question that was noted but
/// not sent when it asked first has been sent when it asks again.
pub unsafe fn answered(page: &Page) {
    for slot in &OWED {
        let known = slot.load(Acquire);
        if known == 0 || about(known as c_uint).is_ok_and(|status| rights(status) > 0) {
            continue;
        }
        let next = if known & ANSWERED == 0 {
            known | ANSWERED
        } else {
            0
        };
        if slot.compare_exchange(known, next, AcqRel, Relaxed).is_ok() && next == 0 {
            page.owes(-1);
        }
    }
}

/// The questions of the process that this one was copied from are not its own.
pub fn owes_nothing() {
    OWED.iter().for_each(|slot| slot.store(0, Release));
}

/// How many questions may not be answered.
pub fn owed() -> i32 {
    OWED.iter().filter(|slot| slot.load(Acquire) != 0).count() as i32
}

/// Send a message, receive one or both. `asks` is true if that includes the wait for the answer.
unsafe fn sends_message(
    option: c_int,
    bits: u32,
    local: c_uint,
    asks: bool,
    call: impl FnOnce() -> c_int,
) -> c_int {
    const ONCE: u32 = 21;
    let question = option & SEND != 0 && bits >> 8 & 0x1f == ONCE;
    let Some(page) = page().filter(|_| question) else {
        return call();
    };
    if !asks {
        owes(page, local);
    }
    let result = call();
    if asks && result != 0 {
        owes(page, local);
    }
    result
}

/// Send or receive a message of the system. Nobody knows how long one of its services takes to answer, so a thread that
/// waits for that still works, and its time does not run out.
unsafe fn message(
    head: *const c_void,
    option: c_int,
    port: c_uint,
    limit: c_uint,
    call: impl Fn(c_int, c_uint) -> c_int,
) -> c_int {
    const TIMED: c_int = 0x100;
    const STOP: c_int = 0x400;
    const STOPPED: c_int = 0x1000_4005;
    let words = head.cast::<u32>();
    let (bits, local) = if option & SEND == 0 {
        (0, 0)
    } else {
        (*words, *words.add(3))
    };
    let asks = asks(option, bits, local, port);
    sends_message(option, bits, local, asks, || {
        if page().is_none() || option & RECEIVE == 0 || asks || !listens(port) {
            return call(option, limit);
        }
        if option & TIMED == 0 || option & STOP != 0 {
            return idly(|| call(option, limit));
        }
        let first = std::cell::Cell::new(true);
        let run = |left: Option<i64>| {
            // The message was sent before the wait for the answer began.
            let option = if first.replace(false) {
                option
            } else {
                option & !SEND
            };
            call(option | STOP, left.map_or(0, millis) as c_uint)
        };
        let left = i64::from(limit) * 1_000_000;
        wait::wait(Some(left), run, |&result| result == STOPPED)
    })
}

/// The same with the words as macOS 13 and later pack them.
unsafe fn packed(option: u64, bits: u64, ports: u64, port: u64, call: impl Fn() -> c_int) -> c_int {
    let (option, port) = (option as c_int, (port >> 32) as c_uint);
    let (bits, local) = (bits as u32, (ports >> 32) as c_uint);
    let asks = asks(option, bits, local, port);
    sends_message(option, bits, local, asks, || {
        if option & RECEIVE != 0 && page().is_some() && !asks && listens(port) {
            return idly(call);
        }
        call()
    })
}

/// How far the runner has moved the time.
pub fn skew() -> i64 {
    page().map_or(0, |page| page.skew.load(Acquire))
}

fn skewed(now: u64) -> u64 {
    match skew() {
        0 => now,
        skew => now + ticks(skew),
    }
}

unsafe fn sent(address: *const sockaddr) {
    if files::active() {
        files::quietly(|| files::connect_to(address));
    }
}

unsafe fn connects(file: c_int, at: *const sockaddr, size: socklen_t) {
    sent(at);
    if let Some(page) = page() {
        page.connects(file, at, size);
    }
}

/// Replace each function under all of its names. In the body, `real` is the system's own.
macro_rules! instead {
    ($($($name:ident $($symbol:literal)?),+ => $args:tt -> $ret:ty $body:block)*) => {
        #[allow(unknown_lints, invalid_runtime_symbol_definitions)]
        mod theirs {
            use super::*;
            unsafe extern "C" { $($($(#[link_name = $symbol])? pub fn $name $args -> $ret;)+)* }
        }

        mod ours {
            use super::*;
            $($(pub unsafe extern "C" fn $name $args -> $ret {
                #[allow(unused_imports)]
                use theirs::$name as real;
                $body
            })+)*
        }

        #[used]
        #[link_section = "__DATA,__interpose"]
        static INSTEAD: [Replace; [$($(stringify!($name)),+),*].len()] =
            [$($(Replace(ours::$name as *const c_void, theirs::$name as *const c_void)),+),*];
    };
}

instead! {
    mach_absolute_time, mach_approximate_time, mach_continuous_time, mach_continuous_approximate_time => () -> u64 {
        skewed(real())
    }
    mach_get_times => (up: *mut u64, on: *mut u64, wall: *mut timespec) -> c_int {
        let result = real(up, on, wall);
        for out in [up, on] {
            if let Some(out) = out.as_mut() {
                *out = skewed(*out);
            }
        }
        if !wall.is_null() {
            *wall = crate::spec(crate::now());
        }
        result
    }
    // A whole register, as the system fills it: Go's runtime compares all 64 bits with -1.
    kevent => (queue: c_int, changes: *const Plain, count: c_int, out: *mut Plain, room: c_int, limit: *const timespec) -> isize {
        // Without room for events it does not wait.
        let left = if room == 0 { Some(0) } else { limit.as_ref().map(span) };
        events(queue.into(), changes, count, left, 0, |changes, count, left| {
            let left = left.map(crate::spec);
            real(queue, changes, count, out, room, left.as_ref().map_or(ptr::null(), ptr::from_ref)) as c_int
        }) as isize
    }
    kevent64 => (queue: c_int, changes: *const Wide, count: c_int, out: *mut Wide, room: c_int, flags: c_uint, limit: *const timespec) -> c_int {
        const NOW: c_uint = 1;
        let left = if flags & NOW != 0 || room == 0 { Some(0) } else { limit.as_ref().map(span) };
        events(queue.into(), changes, count, left, 0, |changes, count, left| {
            let left = left.map(crate::spec);
            real(queue, changes, count, out, room, flags, left.as_ref().map_or(ptr::null(), ptr::from_ref))
        })
    }
    kevent_qos => (queue: c_int, changes: *const Qos, count: c_int, out: *mut Qos, room: c_int, data: *mut c_void, size: *mut usize, flags: c_uint) -> c_int {
        // The system's own libraries call this one, and never with a limit.
        events(queue.into(), changes, count, None, flags & WORK_QUEUE, |changes, count, _| {
            real(queue, changes, count, out, room, data, size, flags)
        })
    }
    kevent_id => (queue: u64, changes: *const Qos, count: c_int, out: *mut Qos, room: c_int, data: *mut c_void, size: *mut usize, flags: c_uint) -> c_int {
        events(queue as i64, changes, count, None, flags & WORK_LOOP, |changes, count, _| {
            real(queue, changes, count, out, room, data, size, flags)
        })
    }
    __workq_kernreturn => (kind: c_int, changes: *mut Qos, count: c_int, more: c_int) -> c_int {
        const EVENTS: c_int = 0x40;
        const LOOP: c_int = 0x100;
        match kind {
            EVENTS => with_timers(-1, changes, count, WORK_QUEUE, |changes| real(kind, changes.cast_mut(), count, more)),
            // This one does not say which queue it is.
            LOOP => with_timers(0, changes, count, WORK_LOOP, |changes| real(kind, changes.cast_mut(), count, more)),
            _ => real(kind, changes, count, more),
        }
    }
    select, select_extsn "select$DARWIN_EXTSN", select_nocancel "select$NOCANCEL", select_both "select$DARWIN_EXTSN$NOCANCEL"
        => (count: c_int, read: Set, write: Set, other: Set, limit: *mut timeval) -> c_int {
        wait_select(limit, |left| real(count, read, write, other, left))
    }
    pselect, pselect_extsn "pselect$DARWIN_EXTSN", pselect_nocancel "pselect$NOCANCEL", pselect_both "pselect$DARWIN_EXTSN$NOCANCEL"
        => (count: c_int, read: Set, write: Set, other: Set, limit: *const timespec, mask: Mask) -> c_int {
        let mut room = std::mem::zeroed();
        let mask = without(mask, &mut room);
        wait_spec(limit, |left| real(count, read, write, other, left, mask))
    }
    poll, poll_nocancel "poll$NOCANCEL" => (files: *mut libc::pollfd, count: c_uint, limit: c_int) -> c_int {
        wait::wait_only(from_millis(limit), |left| real(files, count, left_millis(left)), stopped)
    }
    __semwait_signal, __semwait_signal_nocancel
        => (first: c_uint, second: c_uint, timed: c_int, relative: c_int, seconds: i64, more: i32) -> c_int {
        if timed == 0 || relative == 0 {
            return wait::wait(None, |_| real(first, second, timed, relative, seconds, more), stopped);
        }
        let left = seconds.saturating_mul(SECOND).saturating_add(more.into());
        let run = |left: Option<i64>| {
            let left = left.unwrap_or(0);
            if left == 0 {
                *libc::__error() = libc::ETIMEDOUT;
                return -1;
            }
            real(first, second, timed, relative, left / SECOND, (left % SECOND) as i32)
        };
        wait::wait(Some(left), run, stopped)
    }
    __psynch_cvwait => (cond: *mut c_void, a: u64, b: u32, lock: *mut c_void, c: u64, d: u32, seconds: i64, more: u32) -> c_int {
        let left = seconds.saturating_mul(SECOND).saturating_add(more.into());
        let (Some(page), true) = (page(), left > 0) else {
            return idly(|| real(cond, a, b, lock, c, d, seconds, more));
        };
        // The lock is given back by the first call, so there is no second. A wait may end without a reason.
        let due = waits::now(page).saturating_add(left);
        if page.moves_alone(due) {
            // The kernel also has to see this wait, so it is the shortest there is.
            let result = real(cond, a, b, lock, c, d, 0, 1);
            page.moved_alone();
            return result;
        }
        let slot = page.claim(due, waits::THREAD, |_| ());
        page.turns(wake);
        let mut result = idly(|| real(cond, a, b, lock, c, d, seconds, more));
        let mut why = *libc::__error();
        if result == -1 && why & 0xff == libc::EINTR && waits::now(page) >= due {
            (result, why) = (-1, why & !0xff | libc::ETIMEDOUT);
        }
        if let Some(at) = slot {
            page.release(at);
            page.woke();
        }
        *libc::__error() = why;
        result
    }
    __psynch_cvclrprepost => (cond: *mut c_void, a: u32, b: u32, c: u32, d: u32, e: u32, more: u32) -> c_int {
        // Follows a wait that ended in vain, and only clears what that one left in the kernel.
        match page() {
            Some(page) => page.glance(|| real(cond, a, b, c, d, e, more)),
            None => real(cond, a, b, c, d, e, more),
        }
    }
    __ulock_wait => (kind: u32, at: *mut c_void, value: u64, limit: u32) -> c_int {
        let left = (limit > 0).then(|| i64::from(limit) * 1000);
        let run = |left: Option<i64>| match left {
            Some(0) => too_late(kind),
            Some(left) => real(kind, at, value, ((left + 999) / 1000) as u32),
            None => real(kind, at, value, 0),
        };
        wait::wait(left, run, stopped_or_negative)
    }
    __ulock_wait2 => (kind: u32, at: *mut c_void, value: u64, limit: u64, other: u64) -> c_int {
        const DEADLINE: u32 = 0x0400_0000;
        let deadline = kind & DEADLINE != 0;
        let left = (limit > 0).then(|| {
            if deadline {
                page().map_or(0, |page| nanos(limit).saturating_sub(waits::now(page)).max(0))
            } else {
                limit.min(i64::MAX as u64) as i64
            }
        });
        if page().is_none() {
            return real(kind, at, value, limit, other);
        }
        let run = |left: Option<i64>| match left {
            Some(0) => too_late(kind),
            Some(left) => real(kind & !DEADLINE, at, value, left as u64, other),
            None => real(kind, at, value, 0, other),
        };
        wait::wait(left, run, stopped_or_negative)
    }
    semaphore_timedwait => (port: c_uint, limit: MachTime) -> c_int {
        wait_port(limit, |left| real(port, left))
    }
    semaphore_timedwait_signal => (port: c_uint, other: c_uint, limit: MachTime) -> c_int {
        let first = std::cell::Cell::new(true);
        wait_port(limit, |left| if first.replace(false) {
            real(port, other, left)
        } else {
            theirs::semaphore_timedwait(port, left)
        })
    }
    mach_wait_until => (at: u64) -> c_int {
        let Some(page) = page() else { return real(at) };
        let left = nanos(at).saturating_sub(waits::now(page)).max(0);
        wait::wait(Some(left), |left| real(ticks(kernel::monotonic() + left.unwrap_or(0))), |&result| result == ABORTED)
    }
    mach_msg, mach_msg_trap => (head: *mut c_void, option: c_int, size: c_uint, room: c_uint, port: c_uint, limit: c_uint, notify: c_uint) -> c_int {
        message(head, option, port, limit, |option, limit| real(head, option, size, room, port, limit, notify))
    }
    mach_msg_overwrite => (head: *mut c_void, option: c_int, size: c_uint, room: c_uint, port: c_uint, limit: c_uint, notify: c_uint, out: *mut c_void, most: c_uint) -> c_int {
        message(head, option, port, limit, |option, limit| real(head, option, size, room, port, limit, notify, out, most))
    }
    mach_msg2_internal, mach_msg2_trap => (head: *mut c_void, option: u64, bits: u64, ports: u64, id: u64, port: u64, room: u64, limit: u64) -> c_int {
        packed(option, bits, ports, port, || real(head, option, bits, ports, id, port, room, limit))
    }
    __psynch_mutexwait => (lock: *mut c_void, a: u32, b: u32, owner: u64, flags: u32) -> u32 {
        idly(|| real(lock, a, b, owner, flags))
    }
    __psynch_rw_rdlock, __psynch_rw_longrdlock, __psynch_rw_wrlock, __psynch_rw_yieldwrlock
        => (lock: *mut c_void, a: u32, b: u32, c: u32, flags: c_int) -> u32 {
        idly(|| real(lock, a, b, c, flags))
    }
    __sigwait => (set: Mask, out: *mut c_int) -> c_int {
        idly(|| real(set, out))
    }
    sigsuspend, sigsuspend_nocancel "sigsuspend$NOCANCEL" => (mask: Mask) -> c_int {
        let mut room = std::mem::zeroed();
        let mask = without(mask, &mut room);
        wait::wait(None, |_| real(mask), stopped)
    }
    wait4, __wait4, __wait4_nocancel => (pid: c_int, out: *mut c_int, options: c_int, usage: *mut c_void) -> c_int {
        idly(|| real(pid, out, options, usage))
    }
    waitid, waitid_nocancel "waitid$NOCANCEL" => (kind: c_int, id: c_uint, out: *mut c_void, options: c_int) -> c_int {
        idly(|| real(kind, id, out, options))
    }
    flock => (file: c_int, how: c_int) -> c_int {
        idly(|| real(file, how))
    }
    mk_timer_arm => (name: c_uint, at: u64) -> c_int {
        real(name, port(name, at))
    }
    mk_timer_arm_leeway => (name: c_uint, flags: u64, at: u64, leeway: u64) -> c_int {
        real(name, flags, port(name, at), leeway)
    }
    mk_timer_cancel => (name: c_uint, out: *mut u64) -> c_int {
        forget_port(name);
        real(name, out)
    }
    mk_timer_destroy => (name: c_uint) -> c_int {
        forget_port(name);
        real(name)
    }
    setitimer => (which: c_int, new: *const libc::itimerval, old: *mut libc::itimerval) -> c_int {
        if let (Some(page), libc::ITIMER_REAL, Some(new)) = (page(), which, new.as_ref()) {
            let left = span_micros(&new.it_value);
            if left == 0 {
                drop_timers(page, |slot| slot.kind.load(Relaxed) == ALARM);
            } else {
                keep_timer(page, ALARM, left, span_micros(&new.it_interval), |_| true, |_| ());
            }
        }
        real(which, new, old)
    }
    sem_wait, sem_wait_nocancel "sem_wait$NOCANCEL" => (at: *mut c_void) -> c_int {
        wait::wait(None, |_| real(at), stopped)
    }
    semaphore_wait_signal => (port: c_uint, other: c_uint) -> c_int {
        idly(|| real(port, other))
    }
    semaphore_wait => (port: c_uint) -> c_int {
        wait::wait(None, |_| real(port), |&result| result == ABORTED)
    }
    sigaction => (signal: c_int, new: *const libc::sigaction, old: *mut libc::sigaction) -> c_int {
        if signal != SIGNAL || page().is_none() {
            return real(signal, new, old);
        }
        // Node resets every signal when it starts.
        if !old.is_null() {
            *old = std::mem::zeroed();
        }
        0
    }
    pthread_sigmask, sigprocmask => (how: c_int, new: Mask, old: *mut libc::sigset_t) -> c_int {
        let mut room = std::mem::zeroed();
        let new = if how == libc::SIG_UNBLOCK { new } else { without(new, &mut room) };
        real(how, new, old)
    }
    setsockopt => (file: c_int, level: c_int, option: c_int, value: *const c_void, size: socklen_t) -> c_int {
        limits(file, level, option);
        real(file, level, option, value, size)
    }

    accept_nocancel "accept$NOCANCEL" => (file: c_int, at: *mut sockaddr, size: *mut socklen_t) -> c_int {
        idly(|| real(file, at, size))
    }
    connect, connect_nocancel "connect$NOCANCEL" => (file: c_int, at: *const sockaddr, size: socklen_t) -> c_int {
        connects(file, at, size);
        idly(|| real(file, at, size))
    }
    connectx => (file: c_int, ends: *const Ends, id: c_uint, flags: c_uint, data: *const libc::iovec, count: c_uint, size: *mut usize, out: *mut c_uint) -> c_int {
        if let Some(ends) = ends.as_ref() {
            connects(file, ends.to, ends.to_size);
        }
        idly(|| real(file, ends, id, flags, data, count, size, out))
    }
    write, write_nocancel "write$NOCANCEL" => (file: c_int, data: *const c_void, size: usize) -> isize {
        sends(file, data, size);
        idly(|| real(file, data, size))
    }
    writev, writev_nocancel "writev$NOCANCEL" => (file: c_int, parts: *const libc::iovec, count: c_int) -> isize {
        sends_parts(file, parts, count);
        idly(|| real(file, parts, count))
    }
    sendto, sendto_nocancel "sendto$NOCANCEL"
        => (file: c_int, data: *const c_void, size: usize, flags: c_int, at: *const sockaddr, room: socklen_t) -> isize {
        sent(at);
        sends(file, data, size);
        idly(|| real(file, data, size, flags, at, room))
    }
    sendmsg, sendmsg_nocancel "sendmsg$NOCANCEL" => (file: c_int, message: *const libc::msghdr, flags: c_int) -> isize {
        if let Some(message) = message.as_ref() {
            sent(message.msg_name.cast());
            sends_parts(file, message.msg_iov, message.msg_iovlen);
        }
        idly(|| real(file, message, flags))
    }
    read, read_nocancel "read$NOCANCEL" => (file: c_int, out: *mut c_void, size: usize) -> isize {
        reads(file, 0, || real(file, out, size))
    }
    readv, readv_nocancel "readv$NOCANCEL" => (file: c_int, parts: *const libc::iovec, count: c_int) -> isize {
        reads(file, 0, || real(file, parts, count))
    }
    recvfrom, recvfrom_nocancel "recvfrom$NOCANCEL"
        => (file: c_int, out: *mut c_void, size: usize, flags: c_int, at: *mut sockaddr, room: *mut socklen_t) -> isize {
        reads(file, flags, || real(file, out, size, flags, at, room))
    }
    recvmsg, recvmsg_nocancel "recvmsg$NOCANCEL" => (file: c_int, message: *mut libc::msghdr, flags: c_int) -> isize {
        reads(file, flags, || real(file, message, flags))
    }
    close, close_nocancel "close$NOCANCEL" => (file: c_int) -> c_int {
        wait::closes(file);
        real(file)
    }
    dup2 => (from: c_int, to: c_int) -> c_int {
        if from != to {
            wait::closes(to);
        }
        real(from, to)
    }
}

/// The two ends of a connection.
#[repr(C)]
pub struct Ends {
    interface: c_uint,
    from: *const sockaddr,
    from_size: socklen_t,
    to: *const sockaddr,
    to_size: socklen_t,
}
