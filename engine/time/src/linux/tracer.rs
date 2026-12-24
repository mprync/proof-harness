//! Follow every thread of the application, and move its time when the runner asks.
use super::{
    alone::{Alone, Shared},
    calls::Clock,
    detour::asked_for,
    filter,
    process::{
        change, follow, message, resume, status, trace, Call, Memory, Registers, EVENT_STOP,
    },
    timers::{Kind, Timer},
    vdso,
    world::sleep,
};
use crate::{
    page::{Doubt, Page, LOADED, TEXT},
    NAME,
};
use libc::{c_int, pid_t};
use std::{
    cell::RefCell,
    collections::{BTreeMap, HashMap, HashSet},
    fs::{self, File},
    os::unix::ffi::OsStrExt,
    rc::Rc,
    sync::atomic::Ordering::*,
    time::Duration,
};

pub const OPTIONS: c_int = libc::PTRACE_O_TRACESYSGOOD
    | libc::PTRACE_O_TRACECLONE
    | libc::PTRACE_O_TRACEFORK
    | libc::PTRACE_O_TRACEVFORK
    | libc::PTRACE_O_TRACEEXEC
    | libc::PTRACE_O_TRACESECCOMP
    | libc::PTRACE_O_EXITKILL;

/// The memory that calls made here need in a process: a common part, and a place for each thread.
pub const ROOM: u64 = 1 << 20;
const COMMON: u64 = 4096;
const PLACE: u64 = 64;
const SOON: Duration = Duration::from_millis(1);
/// What a program is told when it starts, but does not look at.
const IGNORED: u64 = 1;

pub struct Process {
    pub memory: Memory,
    /// Where it keeps how far its clock was moved, or zero if each reading stops.
    pub moved: u64,
    /// It has made a timer that is an open file.
    pub opens_timers: bool,
    /// The clock of each timer made with `timer_create`.
    pub clocks: HashMap<i32, Option<Clock>>,
    pub scratch: u64,
    /// The open files whose use stops.
    pub watched: Vec<i32>,
    /// How long a read of an open file may take.
    pub limits: HashMap<i32, i64>,
}

/// A thread that waits for a time.
#[derive(Clone, Copy)]
pub struct Wait {
    pub call: Call,
    pub due: i64,
    /// When the kernel ends it.
    pub real: i64,
    /// What the call returns then.
    pub late: i64,
}

/// What to do when a call has ended.
#[derive(Clone, Copy)]
pub enum After {
    /// Put these arguments back.
    Args([u64; 6]),
    Reads(i32),
    Connects(i32),
    Makes {
        clock: u64,
        id: u64,
    },
    Copies(i32),
}

pub struct Thread {
    pub pid: pid_t,
    pub call: File,
    pub turns: File,
    pub state: File,
    /// Where in the kernel it waits.
    pub wchan: File,
    /// A mark of `turns` when it was looked at last, and when this thread was seen to wait without a time.
    pub ran: u64,
    pub untimed: u64,
    pub place: u64,
    pub wait: Option<Wait>,
    /// It makes a call again that had been waiting until this time.
    pub again: Option<Wait>,
    pub after: Option<After>,
    /// What had to be prepared for its next call is done.
    pub ready: bool,
}

/// A connection that the application opened.
pub struct Peer {
    pub name: [u8; NAME],
    pub size: u64,
    pub asked: bool,
}

#[derive(Clone, Copy)]
pub enum Target {
    Thread(pid_t),
    Timer(Timer),
}

pub struct Tracer {
    pub page: &'static Page,
    pub root: pid_t,
    pub processes: HashMap<pid_t, Process>,
    pub threads: BTreeMap<pid_t, Thread>,
    pub timers: Vec<Timer>,
    pub peers: HashMap<(pid_t, i32), Rc<RefCell<Peer>>>,
    /// Messages that got no answer for a long time. Nobody waits for them again.
    pub silent: HashSet<u64>,
    /// How many answers have come, and how many questions were sent.
    pub heard: u32,
    pub trips: u32,
    /// What waits since the application rested last.
    pub targets: Vec<Target>,
    pub places: u64,
    /// The thread that need not wait in the kernel.
    pub alone: Option<Alone>,
    pub shared: Option<Shared>,
    /// How many waits have ended that way since the runner asked.
    pub times: u32,
}

impl Tracer {
    pub fn new(page: &'static Page) -> Self {
        Self {
            page,
            root: 0,
            processes: HashMap::new(),
            threads: BTreeMap::new(),
            timers: Vec::new(),
            peers: HashMap::new(),
            silent: HashSet::new(),
            heard: 0,
            trips: 0,
            targets: Vec::new(),
            places: 0,
            alone: None,
            shared: None,
            times: 0,
        }
    }

    /// Handle all that has happened.
    pub fn pump(&mut self) {
        loop {
            while let Some((tid, status)) = change(-1, libc::WNOHANG) {
                self.event(tid, status);
            }
            // It stops again soon, unless it works.
            if self.alone.is_none() || !sleep(Some(SOON)) {
                return;
            }
        }
    }

    pub fn event(&mut self, tid: pid_t, status: c_int) {
        if !libc::WIFSTOPPED(status) {
            return self.ended(tid);
        }
        let signal = libc::WSTOPSIG(status);
        match status >> 16 {
            libc::PTRACE_EVENT_SECCOMP if message(tid) == u64::from(filter::FOREIGN) => {
                // A program for an older kind of processor.
                self.page.doubt(Doubt::Program);
                resume(tid, 0);
            }
            libc::PTRACE_EVENT_SECCOMP if self.goes_alone(tid) && self.calls_alone() => {
                follow(tid, 0)
            }
            libc::PTRACE_EVENT_SECCOMP => {
                if self.goes_alone(tid) {
                    self.joins();
                }
                self.enters(tid);
            }
            libc::PTRACE_EVENT_EXEC => self.started(tid),
            libc::PTRACE_EVENT_CLONE | libc::PTRACE_EVENT_FORK | libc::PTRACE_EVENT_VFORK => {
                let new = message(tid) as pid_t;
                self.frees(tid, new);
                self.adopt(new);
                resume(tid, 0);
            }
            EVENT_STOP if !asked_for(status) => {
                self.adopt(tid);
                let _ = trace(libc::PTRACE_LISTEN, tid, 0, 0);
            }
            // The request to stop came after it had stopped by itself.
            EVENT_STOP if self.goes_alone(tid) => follow(tid, 0),
            EVENT_STOP => {
                self.adopt(tid);
                resume(tid, 0);
            }
            0 if signal == libc::SIGTRAP | 0x80 && self.goes_alone(tid) => self.goes(tid),
            0 if signal == libc::SIGTRAP | 0x80 => self.returns(tid),
            0 => {
                if self.goes_alone(tid) {
                    self.joins();
                }
                resume(tid, signal);
            }
            _ => resume(tid, 0),
        }
    }

    fn ended(&mut self, tid: pid_t) {
        let Some(thread) = self.threads.remove(&tid) else {
            return;
        };
        if !self.threads.values().any(|other| other.pid == thread.pid) {
            self.processes.remove(&thread.pid);
            self.timers.retain(|timer| timer.pid != thread.pid);
            self.peers.retain(|(pid, _), _| *pid != thread.pid);
        }
    }

    /// Follow a new thread, and its process if that is new too.
    pub fn adopt(&mut self, tid: pid_t) {
        if self.threads.contains_key(&tid) {
            return;
        }
        let open = || -> Option<(pid_t, pid_t, [File; 4])> {
            let text = fs::read_to_string(format!("/proc/{tid}/status")).ok()?;
            let file = |name| File::open(format!("/proc/{tid}/{name}"));
            // Either changes each time that the thread has run.
            let turns = file("schedstat").or_else(|_| file("status")).ok()?;
            let pid = status(&text, "Tgid:")?;
            let files = [
                file("syscall").ok()?,
                turns,
                file("stat").ok()?,
                file("wchan").ok()?,
            ];
            Some((pid, status(&text, "PPid:")?, files))
        };
        let Some((pid, parent, [call, turns, state, wchan])) = open() else {
            // It has ended meanwhile, or may not be looked at.
            if fs::exists(format!("/proc/{tid}")).unwrap_or(false) {
                self.page.doubt(Doubt::Program);
            }
            return;
        };
        if !self.processes.contains_key(&pid) {
            let Ok(memory) = Memory::open(pid) else {
                self.page.doubt(Doubt::Program);
                return;
            };
            let old = self.processes.get(&parent);
            let process = Process {
                memory,
                moved: old.map_or(0, |old| old.moved),
                opens_timers: old.is_some_and(|old| old.opens_timers),
                clocks: HashMap::new(),
                scratch: old.map_or(0, |old| old.scratch),
                watched: old.map_or(Vec::new(), |old| old.watched.clone()),
                limits: old.map_or(HashMap::new(), |old| old.limits.clone()),
            };
            self.processes.insert(pid, process);
            // A forked process shares its parent's connections. Each notes what it asks itself.
            let copies: Vec<_> = self
                .peers
                .iter()
                .filter(|((owner, _), _)| *owner == parent)
                .map(|((_, file), peer)| {
                    let old = peer.borrow();
                    let new = Peer {
                        asked: false,
                        ..*old
                    };
                    ((pid, *file), Rc::new(RefCell::new(new)))
                })
                .collect();
            self.peers.extend(copies);
        }
        self.places += 1;
        let place = COMMON + self.places * PLACE % (ROOM - COMMON);
        let thread = Thread {
            pid,
            call,
            turns,
            state,
            wchan,
            ran: 0,
            untimed: 0,
            place,
            wait: None,
            again: None,
            after: None,
            ready: false,
        };
        self.threads.insert(tid, thread);
    }

    /// A process has become another program. All its other threads are gone.
    fn started(&mut self, tid: pid_t) {
        self.threads.retain(|_, thread| thread.pid != tid);
        self.peers.retain(|(pid, _), _| *pid != tid);
        self.timers
            .retain(|timer| timer.pid != tid || timer.kind == Kind::Alarm);
        let old = self.processes.remove(&tid);
        self.adopt(tid);
        if let Some(process) = self.processes.get_mut(&tid) {
            if let Some(old) = old {
                // The filters stay with the process.
                (process.opens_timers, process.watched) = (old.opens_timers, old.watched);
            }
            process.scratch = 0;
            process.limits.clear();
            let registers = Registers::read(tid);
            let page = registers.and_then(|all| process.memory.clock_page(all.sp()));
            process.moved = 0;
            if let Some((entry, page)) = page {
                match vdso::replace(&process.memory, page) {
                    Some(moved) => {
                        process.moved = moved;
                        vdso::shift(&process.memory, moved, self.page.skew.load(Acquire));
                    }
                    // Without the page a program asks the kernel, and that stops.
                    None => _ = process.memory.put_words(entry, &[IGNORED]),
                }
            }
        }
        let program = fs::read_link(format!("/proc/{tid}/exe")).unwrap_or_default();
        let program = program.as_os_str().as_bytes();
        let since = self.page.next.load(Acquire);
        let text = &program[..program.len().min(TEXT - 1)];
        self.page.append(LOADED, tid, since, text);
        resume(tid, 0);
    }
}
