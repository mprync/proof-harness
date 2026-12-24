//! Move the time of the traced application when the runner asks.
use super::{
    alone::Alone,
    calls, clock,
    detour::{asked_for, Detour},
    process::{change, follow, look, resume, trace, waits, Blocked, Registers},
    timers::{self, Kind, Timer},
    tracer::{After, Target, Tracer, Wait, OPTIONS},
    vdso,
};
use crate::{
    address,
    advance::{advance, Report, World},
    page::{Doubt, Page},
    NAME,
};
use libc::{c_int, pid_t};
use std::{
    hash::{DefaultHasher, Hasher},
    io::{self, Read, Write},
    mem,
    os::fd::AsRawFd,
    ptr,
    sync::atomic::Ordering::*,
    thread,
    time::Duration,
};

/// Two readings of the time that is left on an open timer differ by less than this.
const NEAR: i64 = 5_000_000;

/// A number for how often a thread has run.
fn mark(turns: &[u8]) -> u64 {
    let mut hash = DefaultHasher::new();
    hash.write(turns);
    hash.finish()
}

impl Tracer {
    /// Where a thread waits, unless it runs.
    fn blocked(&self, tid: pid_t) -> Option<Blocked> {
        let (thread, mut room) = (self.threads.get(&tid)?, [0; 256]);
        loop {
            let call = look(&thread.call, &mut room)?;
            if !call.starts_with(b"running") {
                return Blocked::parse(call);
            }
            // A thread that has just fallen asleep is still called so for a moment.
            if !look(&thread.state, &mut room).is_some_and(|stat| waits(stat, b"")) {
                return None;
            }
            thread::yield_now();
        }
    }

    /// The same, if it still waits for this time.
    fn still(&self, tid: pid_t, wait: &Wait) -> Option<Blocked> {
        self.blocked(tid).filter(|blocked| {
            let number = blocked.call.number;
            blocked.call.args == wait.call.args
                && (number == wait.call.number || number == libc::SYS_restart_syscall)
        })
    }

    /// Whether a thread waits for a time that nobody noted. Without this it would seem to wait for ever.
    fn unknown(&self, tid: pid_t) -> bool {
        let process = self.processes.get(&self.threads[&tid].pid);
        self.blocked(tid).zip(process).is_some_and(|(at, process)| {
            at.call.number == libc::SYS_restart_syscall
                || calls::timed(&at.call, &process.memory).is_some()
        })
    }

    /// Take a thread out of its call. Its own arguments follow if others were put in their place.
    ///
    /// Nothing if it has ended the call by itself, and then it runs on.
    fn take(&mut self, tid: pid_t, blocked: &Blocked) -> Option<(Registers, Option<[u64; 6]>)> {
        trace(libc::PTRACE_INTERRUPT, tid, 0, 0).ok()?;
        // Whatever comes first is all that this request does.
        let (_, status) = change(tid, 0)?;
        let ended = libc::WIFSTOPPED(status) && status >> 8 == libc::SIGTRAP | 0x80;
        let taken = libc::WIFSTOPPED(status) && (ended || asked_for(status));
        let registers = if taken { Registers::read(tid) } else { None };
        let Some(mut registers) = registers.filter(|registers| registers.interrupted(blocked))
        else {
            self.event(tid, status);
            return None;
        };
        let after = self.threads.get_mut(&tid)?.after.take();
        let args = match after {
            Some(After::Args(args)) if ended => Some(args),
            _ => None,
        };
        if let Some(args) = &args {
            registers.restore(args);
        }
        Some((registers, args))
    }

    /// The time of this thread has come.
    fn wake(&mut self, tid: pid_t) {
        // It goes alone from the moment that it is woken here. If it has woken by itself, it already does something.
        let alone = self.alone.take_if(|alone| alone.tid == tid);
        let Some(wait) = self.threads.get_mut(&tid).and_then(|t| t.wait.take()) else {
            return;
        };
        let Some(blocked) = self.still(tid, &wait) else {
            return;
        };
        let Some((mut registers, _)) = self.take(tid, &blocked) else {
            return;
        };
        if let Some(process) = self.processes.get(&self.threads[&tid].pid) {
            calls::clear_lists(&wait.call, &process.memory);
        }
        registers.finish(wait.late, blocked.pc);
        registers.write(tid);
        if alone.is_some() {
            self.alone = alone;
            self.shares(tid);
            follow(tid, 0);
        } else {
            resume(tid, 0);
        }
    }

    /// Let the kernel fire a timer now.
    fn ring(&mut self, timer: &Timer) {
        let threads = self.threads.iter().filter(|(_, t)| t.pid == timer.pid);
        let tids: Vec<_> = threads.map(|(&tid, _)| tid).collect();
        let done = tids.into_iter().any(|tid| self.ring_in(tid, timer));
        if !done && self.processes.contains_key(&timer.pid) {
            self.page.doubt(Doubt::Deaf);
        }
        let same = |old: &Timer| (old.pid, old.kind) == (timer.pid, timer.kind);
        self.timers.retain(|old| !same(old) || timer.every != 0);
        for old in self.timers.iter_mut().filter(|old| same(old)) {
            old.due = clock::now(self.page) + timer.every;
            old.real = clock::steady() + timer.every;
        }
    }

    fn ring_in(&mut self, tid: pid_t, timer: &Timer) -> bool {
        let Some(blocked) = self.blocked(tid) else {
            return false;
        };
        let Some((registers, args)) = self.take(tid, &blocked) else {
            return false;
        };
        let mut call = blocked.call;
        let thread = self.threads.get_mut(&tid);
        let wait = thread.and_then(|thread| {
            thread.again = thread.wait.filter(|wait| wait.call.args == call.args);
            thread.again
        });
        if let Some(wait) = wait {
            call = wait.call;
        }
        call.args = args.unwrap_or(call.args);
        let mut detour = Detour::after(tid, registers, blocked.pc);
        let mut ring = || {
            let scratch = self.scratch(timer.pid, &mut detour)?;
            let (call, words) = timers::fire(timer, scratch);
            let memory = &self.processes.get(&timer.pid)?.memory;
            memory.put_words(scratch, &words);
            detour.call(call.number, call.args)
        };
        let done = ring() == Some(0);
        match detour.lost {
            Some(status) => self.event(tid, status),
            None => detour.again(&call),
        }
        done
    }

    /// Bring the list of timers up to date.
    fn read_timers(&mut self) {
        self.timers.retain_mut(Timer::expire);
        let (now, steady) = (clock::now(self.page), clock::steady());
        for (&pid, _) in self.processes.iter().filter(|(_, p)| p.opens_timers) {
            let open = timers::open(pid);
            self.timers.retain(|timer| match timer.kind {
                Kind::File(file) if timer.pid == pid => open.iter().any(|&(number, left, _)| {
                    number == file && (steady + left - timer.real).abs() < NEAR
                }),
                _ => true,
            });
            for (number, left, every) in open {
                let kind = Kind::File(number);
                let known = |timer: &Timer| (timer.pid, timer.kind) == (pid, kind);
                if !self.timers.iter().any(known) {
                    self.timers.push(Timer {
                        pid,
                        kind,
                        due: now + left,
                        real: steady + left,
                        every,
                    });
                }
            }
        }
    }

    /// End what is due before the kernel would end it, because the time was moved. How long until the next one.
    fn alarms(&mut self) -> Option<Duration> {
        let skew = self.page.skew.load(Acquire);
        if skew == 0 {
            return None;
        }
        let steady = clock::steady();
        let early = |due: i64, real: i64| (due - skew < real).then_some(due - skew);
        let mut next: Option<i64> = None;
        let mut later = |at: i64| next = Some(next.map_or(at, |next| next.min(at)));
        let mut due = Vec::new();
        for (&tid, thread) in &self.threads {
            let at = thread.wait.and_then(|wait| early(wait.due, wait.real));
            match at {
                Some(at) if at <= steady => due.push(tid),
                Some(at) => later(at),
                None => {}
            }
        }
        if self
            .timers
            .iter()
            .any(|t| early(t.due, t.real).is_some_and(|at| at <= steady))
        {
            self.read_timers();
        }
        let (now, all): (Vec<_>, Vec<_>) = self
            .timers
            .iter()
            .filter_map(|timer| Some((early(timer.due, timer.real)?, *timer)))
            .partition(|(at, _)| *at <= steady);
        all.iter().for_each(|(at, _)| later(*at));
        due.into_iter().for_each(|tid| self.wake(tid));
        now.iter().for_each(|(_, timer)| self.ring(timer));
        next.map(|at| Duration::from_nanos((at - steady).max(0) as u64))
    }

    /// Follow a program that asks for it.
    fn join(&mut self) {
        let pid = self.page.join.load(Acquire);
        if pid <= 0 {
            return;
        }
        let done = trace(libc::PTRACE_SEIZE, pid, 0, OPTIONS as usize);
        if done.is_ok() {
            self.adopt(pid);
        }
        self.page
            .join
            .store(if done.is_ok() { 0 } else { -1 }, Release);
    }
}

impl World for Tracer {
    fn alive(&self) -> bool {
        self.processes.contains_key(&self.root)
    }

    fn now(&self) -> i64 {
        clock::now(self.page)
    }

    fn starts(&mut self, now: i64) {
        self.page.starts(now);
    }

    fn reach(&mut self, due: i64) {
        self.page.reach(self.now(), due);
        let skew = self.page.skew.load(Acquire);
        for process in self.processes.values().filter(|process| process.moved != 0) {
            vdso::shift(&process.memory, process.moved, skew);
        }
    }

    fn doubt(&self, doubt: Doubt) {
        self.page.doubt(doubt);
    }

    fn doubts(&self) -> bool {
        self.page.doubts.load(Acquire) != 0
    }

    fn look(&mut self) -> Option<u64> {
        self.pump();
        // On a busy machine the thread can seem to rest in such a call for a while.
        if self.calls_alone() {
            return None;
        }
        let mut hash = DefaultHasher::new();
        let (mut room, mut place) = ([0; 4096], [0; 256]);
        for (tid, thread) in &mut self.threads {
            let stat = look(&thread.state, &mut room)?;
            if !waits(stat, look(&thread.wchan, &mut place)?) {
                return None;
            }
            hash.write_i32(*tid);
            thread.ran = mark(look(&thread.turns, &mut room)?);
            hash.write_u64(thread.ran);
        }
        Some(hash.finish())
    }

    fn stores(&self) -> bool {
        // `look` tells a thread that waits for a disk from the others.
        false
    }

    fn follows(&mut self) -> bool {
        true
    }

    fn pause(&mut self, turn: u32) {
        // To sleep and wake costs several times what a thread needs that only waits again.
        let micros = match turn {
            0..20 => 0,
            20..99 => 20,
            _ => 200,
        };
        sleep(Some(Duration::from_micros(micros)));
    }

    fn asked(&self) -> bool {
        self.peers.values().any(|peer| peer.borrow().asked)
    }

    fn trips(&self) -> u32 {
        self.trips
    }

    fn heard(&self) -> u32 {
        self.heard
    }

    fn give_up(&mut self) -> [u8; NAME] {
        let mut name = [0; NAME];
        for peer in self.peers.values() {
            let mut peer = peer.borrow_mut();
            if mem::take(&mut peer.asked) {
                name = peer.name;
                self.silent.insert(address::mark(&peer.name, peer.size));
            }
        }
        name
    }

    fn waiting(&mut self) -> Vec<(usize, i64)> {
        self.read_timers();
        self.targets.clear();
        let (mut all, mut others) = (Vec::new(), Vec::new());
        for (&tid, thread) in &self.threads {
            if let Some(wait) = thread.wait.filter(|wait| self.still(tid, wait).is_some()) {
                all.push(wait.due);
                self.targets.push(Target::Thread(tid));
            } else if thread.untimed != thread.ran {
                others.push(tid);
            }
        }
        for tid in others {
            let unknown = self.unknown(tid);
            let Some(thread) = self.threads.get_mut(&tid) else {
                continue;
            };
            // The kernel can end a wait meanwhile, and then the thread is on its way to one that is not noted yet.
            if look(&thread.turns, &mut [0; 4096]).map(mark) == Some(thread.ran) {
                thread.untimed = thread.ran;
                if unknown {
                    self.page.doubt(Doubt::Timer);
                }
            }
        }
        for timer in &self.timers {
            all.push(timer.due);
            self.targets.push(Target::Timer(*timer));
        }
        all.into_iter().enumerate().collect()
    }

    fn who(&self, at: usize) -> u64 {
        match self.targets[at] {
            Target::Thread(tid) => tid as u64,
            Target::Timer(timer) => {
                let (kind, id) = match timer.kind {
                    Kind::Alarm => (1, 0),
                    Kind::File(file) => (2, file),
                    Kind::Made(id) => (3, id),
                };
                kind << 62 | (timer.pid as u64) << 31 | id as u64
            }
        }
    }

    fn fire(&mut self, due: &[(usize, i64)]) -> bool {
        // The others are woken in time by `alarms`.
        let now = self.now();
        for &(at, _) in due.iter().filter(|(_, due)| *due <= now) {
            let target = self.targets[at];
            if !matches!(target, Target::Thread(tid) if self.goes_alone(tid)) {
                self.parts();
            }
            match target {
                Target::Thread(tid) => self.wake(tid),
                Target::Timer(timer) => self.ring(&timer),
            }
        }
        !self.doubts()
    }

    fn lend(&mut self, at: usize, until: i64, _end: i64, most: u32) {
        if let Target::Thread(tid) = self.targets[at] {
            self.alone = Some(Alone::new(tid, until, most));
        }
    }

    fn reclaim(&mut self) -> u32 {
        self.joins();
        mem::take(&mut self.times)
    }
}

/// The signals that something has happened: to a thread, or to what the runner writes.
fn signals() -> libc::sigset_t {
    // SAFETY: fills a set.
    unsafe {
        let mut set = mem::zeroed();
        libc::sigemptyset(&mut set);
        libc::sigaddset(&mut set, libc::SIGCHLD);
        libc::sigaddset(&mut set, libc::SIGIO);
        set
    }
}

/// Wait until something happens, or for this long.
///
/// False if nothing did.
pub fn sleep(limit: Option<Duration>) -> bool {
    let limit = limit.map(|limit| libc::timespec {
        tv_sec: limit.as_secs() as _,
        tv_nsec: limit.subsec_nanos() as _,
    });
    let limit = limit.as_ref().map_or(ptr::null(), ptr::from_ref);
    // SAFETY: the signals are blocked, so none is lost.
    unsafe { libc::sigtimedwait(&signals(), ptr::null_mut(), limit) > 0 }
}

/// Follow the application behind this page until the runner closes the input.
///
/// Each line `PID NANOSECONDS WHOLE MOST` moves its time. The answer is how that ended, how many timers fired,
/// whether that was too few, how many questions were sent, how far time moved and who was silent.
pub fn serve(page: &'static Page) -> io::Result<()> {
    // SAFETY: plain calls on this process and its own input.
    unsafe {
        libc::sigprocmask(libc::SIG_BLOCK, &signals(), ptr::null_mut());
        let input = io::stdin().as_raw_fd();
        libc::fcntl(input, libc::F_SETOWN, libc::getpid());
        let flags = libc::fcntl(input, libc::F_GETFL);
        libc::fcntl(
            input,
            libc::F_SETFL,
            flags | libc::O_ASYNC | libc::O_NONBLOCK,
        );
        // Short waits end on time.
        libc::prctl(libc::PR_SET_TIMERSLACK, 1, 0, 0, 0);
        // Each thread of the application needs four open files here.
        let mut files = mem::zeroed();
        libc::getrlimit(libc::RLIMIT_NOFILE, &mut files);
        files.rlim_cur = files.rlim_max;
        libc::setrlimit(libc::RLIMIT_NOFILE, &files);
        page.tracer.store(libc::getpid(), Release);
    }
    let mut tracer = Tracer::new(page);
    let (mut line, mut room) = (Vec::new(), [0; 256]);
    println!("ready");
    loop {
        tracer.pump();
        tracer.join();
        match io::stdin().lock().read(&mut room) {
            Ok(0) => return Ok(()),
            Ok(size) => line.extend_from_slice(&room[..size]),
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {}
            Err(error) => return Err(error),
        }
        if line.last() == Some(&b'\n') {
            let (end, report) = tracer.asked_to_move(&mem::take(&mut line))?;
            let silent = report.silent.split(|&c| c == 0).next().unwrap_or_default();
            let silent = String::from_utf8_lossy(silent);
            let Report {
                steps,
                left,
                trips,
                moved,
                ..
            } = report;
            println!("{end} {steps} {left} {trips} {moved} {silent}");
            io::stdout().flush()?;
        }
        let limit = tracer.alarms();
        sleep(limit);
    }
}

impl Tracer {
    fn asked_to_move(&mut self, line: &[u8]) -> io::Result<(c_int, Report)> {
        let bad = || {
            io::Error::new(
                io::ErrorKind::InvalidData,
                "expected PID NANOSECONDS WHOLE MOST",
            )
        };
        let text = std::str::from_utf8(line).map_err(|_| bad())?;
        let words: Vec<i64> = text
            .split_whitespace()
            .filter_map(|w| w.parse().ok())
            .collect();
        let &[root, span, whole, most] = &words[..] else {
            return Err(bad());
        };
        self.root = root as pid_t;
        let mut report = Report {
            steps: 0,
            left: 0,
            trips: 0,
            moved: 0,
            silent: [0; NAME],
        };
        let end = advance(self, span, whole != 0, most as u32, &mut report);
        self.parts();
        Ok((end as c_int, report))
    }
}
