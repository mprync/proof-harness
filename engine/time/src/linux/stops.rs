//! What happens when a thread stops before or after a call.
use super::{
    calls::{self, Limit},
    clock,
    detour::Detour,
    filter,
    process::{follow, resume, Call, Registers},
    timers::{self, Kind, Timer},
    tracer::{After, Peer, Tracer, Wait, ROOM},
};
use crate::{
    address::{self, ANSWERS},
    page::Doubt,
    SECOND,
};
use libc::{c_int, pid_t, sockaddr_storage, socklen_t};
use std::{cell::RefCell, mem, ptr, rc::Rc};

/// So many open files get a filter each. After that, one filter stops for all files.
const FILTERS: usize = 32;

/// A thread that is about to make a call.
pub struct Stop {
    tid: pid_t,
    pid: pid_t,
    registers: Registers,
    call: Call,
    /// The call was prepared, and is now made again.
    ready: bool,
}

impl Stop {
    pub fn new(tid: pid_t, pid: pid_t, registers: Registers) -> Self {
        Self {
            tid,
            pid,
            registers,
            call: registers.call(),
            ready: false,
        }
    }

    /// The open file that most calls take first.
    fn file(&self) -> i32 {
        self.call.args[0] as i32
    }

    fn go(&self) {
        resume(self.tid, 0);
    }
}

impl Tracer {
    /// A thread is about to make a call that a filter stops for.
    pub fn enters(&mut self, tid: pid_t) {
        let (Some(registers), Some(thread)) = (Registers::read(tid), self.threads.get_mut(&tid))
        else {
            return resume(tid, 0);
        };
        let mut stop = Stop::new(tid, thread.pid, registers);
        stop.ready = mem::take(&mut thread.ready);
        let Some(process) = self.processes.get_mut(&stop.pid) else {
            return stop.go();
        };
        if let Some(result) = clock::answer(self.page, &stop.call, &process.memory) {
            stop.registers.answer(tid, result);
            return stop.go();
        }
        let (pid, file, args) = (stop.pid, stop.file(), stop.call.args);
        let known = self.peers.contains_key(&(pid, file));
        match stop.call.number {
            libc::SYS_connect if known && stop.ready => {
                return self.then(tid, After::Connects(file));
            }
            libc::SYS_connect if !stop.ready => return self.connects(stop, args[1], args[2]),
            libc::SYS_sendto if args[4] != 0 && !known && !stop.ready => {
                return self.connects(stop, args[4], args[5]);
            }
            number if calls::SENDS.contains(&number) => self.sends(&stop),
            number if calls::READS.contains(&number) => return self.reads(&stop),
            libc::SYS_close => {
                self.peers.remove(&(pid, file));
                process.limits.remove(&file);
            }
            libc::SYS_fcntl
                if ![libc::F_DUPFD, libc::F_DUPFD_CLOEXEC].contains(&(args[1] as c_int)) => {}
            number if calls::FILES.contains(&number) => {
                if known {
                    return self.then(tid, After::Copies(file));
                }
            }
            libc::SYS_setsockopt => return self.limits(stop),
            libc::SYS_timerfd_create => process.opens_timers = true,
            libc::SYS_timer_create => {
                let (clock, id) = (args[0], args[2]);
                return self.then(tid, After::Makes { clock, id });
            }
            libc::SYS_timer_delete => self.keep(pid, Kind::Made(file), 0, 0),
            libc::SYS_setitimer if args[0] == libc::ITIMER_REAL as u64 => {
                if let Some([every, rest, left, part]) = process.memory.words(args[1]) {
                    let (left, every) = (calls::micros(left, part), calls::micros(every, rest));
                    self.keep(pid, Kind::Alarm, left, every);
                }
            }
            #[cfg(target_arch = "x86_64")]
            libc::SYS_alarm => self.keep(pid, Kind::Alarm, args[0] as i64 * SECOND, 0),
            libc::SYS_timerfd_settime | libc::SYS_timer_settime => return self.sets(stop),
            _ => return self.waits(stop),
        }
        stop.go();
    }

    /// Stop again when the call has ended.
    fn then(&mut self, tid: pid_t, after: After) {
        if let Some(thread) = self.threads.get_mut(&tid) {
            thread.after = Some(after);
        }
        follow(tid, 0);
    }

    /// Let the thread make other calls first, and then its own again.
    fn prepare(&mut self, stop: &Stop, work: impl FnOnce(&mut Self, &mut Detour) -> Option<()>) {
        let mut detour = Detour::before(stop.tid, stop.registers);
        let done = work(self, &mut detour);
        if let Some(status) = detour.lost {
            return self.event(stop.tid, status);
        }
        if done.is_none() {
            self.page.doubt(Doubt::Full);
        }
        if let Some(thread) = self.threads.get_mut(&stop.tid) {
            thread.ready = true;
        }
        detour.again(&stop.call);
    }

    /// Memory in this process that the program does not know.
    pub fn scratch(&mut self, pid: pid_t, detour: &mut Detour) -> Option<u64> {
        let process = self.processes.get_mut(&pid)?;
        if process.scratch == 0 {
            let access = (libc::PROT_READ | libc::PROT_WRITE) as u64;
            let kind = (libc::MAP_PRIVATE | libc::MAP_ANONYMOUS | libc::MAP_NORESERVE) as u64;
            let args = [0, ROOM, access, kind, u64::MAX, 0];
            let map = detour.call(libc::SYS_mmap, args)?;
            process.scratch = u64::try_from(map).ok()?;
        }
        Some(process.scratch)
    }

    /// The place in that memory for one thread. Without any, the thread is let go, and stops here again.
    pub fn place(&mut self, stop: &Stop) -> Option<u64> {
        let scratch = self.processes[&stop.pid].scratch;
        if scratch != 0 {
            return Some(scratch + self.threads[&stop.tid].place);
        }
        if stop.ready {
            stop.go();
        } else {
            self.prepare(stop, |tracer, detour| {
                tracer.scratch(stop.pid, detour).map(|_| ())
            });
        }
        None
    }

    fn watches(&self, pid: pid_t, file: i32) -> bool {
        self.processes.get(&pid).is_some_and(|process| {
            process.watched.len() > FILTERS || process.watched.contains(&file)
        })
    }

    /// Stop from now on in every use of this open file.
    fn watch(&mut self, pid: pid_t, file: i32, detour: &mut Detour) -> Option<()> {
        if self.watches(pid, file) {
            return Some(());
        }
        let scratch = self.scratch(pid, detour)?;
        let process = self.processes.get_mut(&pid)?;
        process.watched.push(file);
        let program = filter::file((process.watched.len() <= FILTERS).then_some(file));
        let steps = program.iter().map(|step| {
            // SAFETY: an instruction is eight bytes without a gap.
            unsafe { ptr::from_ref(step).cast::<u64>().read_unaligned() }
        });
        let words: Vec<_> = [program.len() as u64, scratch + 16]
            .into_iter()
            .chain(steps)
            .collect();
        if !process.memory.put_words(scratch, &words) {
            return None;
        }
        let mode = libc::SECCOMP_SET_MODE_FILTER.into();
        let every_thread = libc::SECCOMP_FILTER_FLAG_TSYNC;
        let args = [mode, every_thread, scratch, 0, 0, 0];
        (detour.call(libc::SYS_seccomp, args)? == 0).then_some(())
    }

    /// A thread opens a connection, or asks a name server without one.
    fn connects(&mut self, stop: Stop, address: u64, size: u64) {
        let (pid, file) = (stop.pid, stop.file());
        let size = (size as usize).min(size_of::<sockaddr_storage>());
        // SAFETY: all zero is an address of no kind. The size is at most that of the address.
        let (name, port) = unsafe {
            let mut room: sockaddr_storage = mem::zeroed();
            let bytes = std::slice::from_raw_parts_mut((&raw mut room).cast(), size);
            self.processes[&pid].memory.fill(address, bytes);
            let at = (&raw const room).cast();
            (address::name(at, size as socklen_t), address::port(at))
        };
        let connects = stop.call.number == libc::SYS_connect;
        if !port.is_some_and(|port| port == ANSWERS || connects) {
            return stop.go();
        }
        self.prepare(&stop, |tracer, detour| {
            let scratch = tracer.scratch(pid, detour)?;
            tracer.processes[&pid].memory.put_words(scratch, &[0, 4]);
            let (level, option) = (libc::SOL_SOCKET as u64, libc::SO_TYPE as u64);
            let args = [file as u64, level, option, scratch, scratch + 8, 0];
            detour.call(libc::SYS_getsockopt, args)?;
            let [kind] = tracer.processes[&pid].memory.words(scratch)?;
            if port != Some(ANSWERS) && kind as c_int != libc::SOCK_STREAM {
                return Some(());
            }
            // The other side may speak first.
            let peer = Peer {
                name,
                size: 0,
                asked: !tracer.silent.contains(&address::mark(&name, 0)),
            };
            tracer.trips += u32::from(peer.asked);
            let peer = Rc::new(RefCell::new(peer));
            tracer.peers.insert((pid, file), peer);
            tracer.watch(pid, file, detour)
        });
    }

    fn sends(&mut self, stop: &Stop) {
        let Some(peer) = self.peers.get(&(stop.pid, stop.file())) else {
            return;
        };
        let memory = &self.processes[&stop.pid].memory;
        let (at, size) = (stop.call.args[1], stop.call.args[2]);
        let parts = |list: u64, count: u64| -> u64 {
            let part = |index| memory.words(list + 16 * index);
            let sizes = (0..count.min(1024)).filter_map(part);
            sizes.map(|[_, size]| size).sum()
        };
        let size = match stop.call.number {
            libc::SYS_write | libc::SYS_sendto => {
                let mut room = [0; 28];
                if let Some(message) = room.get_mut(..size as usize) {
                    if memory.fill(at, message) && address::needs_no_answer(message) {
                        return;
                    }
                }
                size
            }
            libc::SYS_writev => parts(at, size),
            // Two words for the address, then the parts and their number.
            libc::SYS_sendmsg | libc::SYS_sendmmsg => memory
                .words(at)
                .map_or(0, |[_, _, list, count]| parts(list, count)),
            _ => size,
        };
        let mut peer = peer.borrow_mut();
        let asked = !self.silent.contains(&address::mark(&peer.name, size));
        self.trips += u32::from(asked && !peer.asked);
        (peer.size, peer.asked) = (size, asked);
    }

    fn reads(&mut self, stop: &Stop) {
        let (pid, file) = (stop.pid, stop.file());
        let limit = self.processes[&pid].limits.get(&file).copied();
        if let Some(limit) = limit.filter(|_| blocks(stop)) {
            let late = -i64::from(libc::EAGAIN);
            self.wait(stop, stop.call, limit, late);
        }
        if self.peers.contains_key(&(pid, file)) {
            return self.then(stop.tid, After::Reads(file));
        }
        stop.go();
    }

    /// A read of this file ends after a time.
    fn limits(&mut self, stop: Stop) {
        let (pid, file) = (stop.pid, stop.file());
        let Some(process) = self.processes.get_mut(&pid) else {
            return stop.go();
        };
        let time = process.memory.words(stop.call.args[3]);
        let limit = time.map_or(0, |[seconds, micros]| calls::micros(seconds, micros));
        if limit <= 0 {
            process.limits.remove(&file);
            return stop.go();
        }
        process.limits.insert(file, limit);
        if stop.ready || self.watches(pid, file) {
            return stop.go();
        }
        self.prepare(&stop, |tracer, detour| tracer.watch(pid, file, detour));
    }

    /// Note that this thread waits. If it waited for the same before, its time stays.
    fn wait(&mut self, stop: &Stop, call: Call, left: i64, late: i64) {
        let mut wait = Wait {
            call,
            due: clock::now(self.page).saturating_add(left),
            real: clock::steady().saturating_add(left),
            late,
        };
        if let Some(thread) = self.threads.get_mut(&stop.tid) {
            if let Some(old) = thread.again.take().filter(|old| old.call == call) {
                wait.due = old.due;
            }
            thread.wait = Some(wait);
        }
    }

    fn waits(&mut self, mut stop: Stop) {
        let Some(timed) = calls::timed(&stop.call, &self.processes[&stop.pid].memory) else {
            return stop.go();
        };
        let (left, moved) = match timed.limit {
            Limit::After(span) => (span, None),
            Limit::At(clock, at) => {
                let moved = !clock::same(self.page, clock);
                (clock::left(self.page, clock, at), moved.then_some(clock))
            }
        };
        let Some(clock) = moved else {
            self.wait(&stop, stop.call, left, timed.late);
            return stop.go();
        };
        // The kernel waits by its own clock.
        let Some(place) = self.place(&stop) else {
            return;
        };
        let real = clock::real(clock, left);
        self.processes[&stop.pid]
            .memory
            .put_words(place, &[(real / SECOND) as u64, (real % SECOND) as u64]);
        let mut call = stop.call;
        call.args[timed.at] = place;
        stop.registers.set_args(&call.args);
        stop.registers.write(stop.tid);
        self.wait(&stop, call, left, timed.late);
        self.then(stop.tid, After::Args(stop.call.args));
    }

    /// Note a timer that the kernel keeps, or its end if no time is left.
    fn keep(&mut self, pid: pid_t, kind: Kind, left: i64, every: i64) {
        self.timers.retain(|old| (old.pid, old.kind) != (pid, kind));
        if left > 0 {
            self.timers.push(Timer {
                pid,
                kind,
                due: clock::now(self.page).saturating_add(left),
                real: clock::steady().saturating_add(left),
                every,
            });
        }
    }

    /// A thread sets a timer. The kernel must get the time that is left if it was given that of a moved clock.
    fn sets(&mut self, mut stop: Stop) {
        let (args, id) = (stop.call.args, stop.file());
        let process = &self.processes[&stop.pid];
        let made = stop.call.number == libc::SYS_timer_settime;
        let clock = if made {
            process.clocks.get(&id).copied().flatten()
        } else {
            timers::clock_of(stop.pid, id)
        };
        let (Some(clock), Some([every, rest, seconds, part])) =
            (clock, process.memory.words(args[2]))
        else {
            return stop.go();
        };
        let time = |seconds: u64, nanos: u64| {
            let seconds = (seconds as i64).saturating_mul(SECOND);
            seconds.saturating_add(nanos as i64)
        };
        let (mut left, every_nanos) = (time(seconds, part), time(every, rest));
        if args[1] & 1 != 0 && left != 0 {
            left = clock::left(self.page, clock, left).max(1);
            let Some(place) = self.place(&stop) else {
                return;
            };
            let words = [every, rest, (left / SECOND) as u64, (left % SECOND) as u64];
            self.processes[&stop.pid].memory.put_words(place, &words);
            let mut changed = args;
            (changed[1], changed[2]) = (0, place);
            stop.registers.set_args(&changed);
            stop.registers.write(stop.tid);
            self.then(stop.tid, After::Args(args));
        } else {
            stop.go();
        }
        if made {
            self.keep(stop.pid, Kind::Made(id), left, every_nanos);
        }
    }

    /// The call that was followed has ended.
    pub fn returns(&mut self, tid: pid_t) {
        let (Some(mut registers), Some(thread)) =
            (Registers::read(tid), self.threads.get_mut(&tid))
        else {
            return resume(tid, 0);
        };
        let (pid, result) = (thread.pid, registers.result());
        let Some(after) = thread.after.take() else {
            return resume(tid, 0);
        };
        // The kernel makes an interrupted call again.
        let ended = result >= 0
            || result > -512 && ![libc::EAGAIN, libc::EINTR].contains(&(-result as c_int));
        match after {
            After::Args(args) => {
                registers.restore(&args);
                registers.write(tid);
            }
            After::Reads(file) if ended => {
                if let Some(peer) = self.peers.get(&(pid, file)) {
                    peer.borrow_mut().asked = false;
                    self.heard += 1;
                }
            }
            After::Connects(file) if ended && result < 0 => {
                if result != -i64::from(libc::EINPROGRESS) {
                    self.peers.remove(&(pid, file));
                }
            }
            After::Makes { clock, id } if result == 0 => {
                if let Some(process) = self.processes.get_mut(&pid) {
                    let mut number = [0; 4];
                    process.memory.fill(id, &mut number);
                    let clock = calls::clock(clock);
                    process.clocks.insert(i32::from_ne_bytes(number), clock);
                }
            }
            After::Copies(old) if result >= 0 => {
                let new = result as i32;
                if let Some(peer) = self.peers.get(&(pid, old)).cloned() {
                    self.peers.insert((pid, new), peer);
                }
                let mut detour = Detour::after(tid, registers, registers.pc());
                if self.watch(pid, new, &mut detour).is_none() {
                    self.page.doubt(Doubt::Full);
                }
                return match detour.lost {
                    Some(status) => self.event(tid, status),
                    None => detour.done(),
                };
            }
            _ => {}
        }
        resume(tid, 0);
    }
}

/// Whether this read waits for something to come.
fn blocks(stop: &Stop) -> bool {
    let args = &stop.call.args;
    let flags = match stop.call.number {
        libc::SYS_recvfrom | libc::SYS_recvmmsg => args[3],
        libc::SYS_recvmsg => args[2],
        _ => 0,
    };
    flags as c_int & libc::MSG_DONTWAIT == 0 && !timers::flows(stop.pid, stop.file())
}
