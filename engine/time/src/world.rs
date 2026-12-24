//! The application as the shared file and macOS show it.
use crate::{
    advance::World,
    page::{Doubt, Page},
    system::{self, Seen},
    waits::{self, THREAD},
    NAME, NEVER,
};
use libc::pid_t;
use std::{
    sync::atomic::Ordering::*,
    thread,
    time::{Duration, Instant},
};

/// How long a thread may take to notice that its time has come.
const NOTICE: Duration = Duration::from_secs(2);

/// Every process of the application has loaded the library, which keeps the shared file up to date.
pub struct Shared<'a> {
    pub page: &'a Page,
    pub root: pid_t,
    /// How much of the log of programs was read.
    pub read: u64,
    /// What kept the application from resting last.
    pub keeps: Doubt,
    /// When a process was asked last which of its questions are answered.
    pub nudged: Option<Instant>,
}

impl Shared<'_> {
    fn pids(&self) -> impl Iterator<Item = pid_t> + '_ {
        let pids = self.page.processes.pids.iter();
        pids.map(|pid| pid.load(Acquire)).filter(|&pid| pid != 0)
    }

    /// Forget a timer that the kernel has fired by itself.
    fn expire(&self) {
        for (at, due) in self.page.waiting() {
            let slot = &self.page.waits.slots[at];
            if slot.kind.load(Acquire) == THREAD || due == NEVER {
                continue;
            }
            let (real, every) = (slot.real.load(Acquire), slot.every.load(Acquire));
            let late = system::monotonic() - real;
            if late < 0 {
                continue;
            }
            if every == 0 {
                self.page.free(at);
            } else {
                let left = every - late % every;
                slot.real.store(system::monotonic() + left, Release);
                self.page.waits.due[at].store(waits::now(self.page) + left, Release);
            }
        }
    }
}

impl World for Shared<'_> {
    fn alive(&self) -> bool {
        system::alive(self.root)
    }

    fn now(&self) -> i64 {
        waits::now(self.page)
    }

    fn starts(&mut self, now: i64) {
        self.page.starts(now);
    }

    fn reach(&mut self, due: i64) {
        self.page.reach(self.now(), due);
    }

    fn doubt(&self, doubt: Doubt) {
        self.page.doubt(doubt);
    }

    fn doubts(&self) -> bool {
        self.page.doubts.load(Acquire) != 0
    }

    fn look(&mut self) -> Option<u64> {
        if self.page.moving() {
            return None;
        }
        let mut sum = 0_u64;
        self.keeps = Doubt::Busy;
        let all = &self.page.processes;
        for (at, (pid, idle)) in all.pids.iter().zip(&all.idle).enumerate() {
            let pid = pid.load(Acquire);
            if pid == 0 {
                continue;
            }
            match system::look(pid) {
                Seen::Gone => {
                    self.page.forget(pid);
                    // Its parent wakes next.
                    return None;
                }
                Seen::Runs => return None,
                Seen::Waits(turns, threads) => {
                    let other = threads - idle.load(Acquire);
                    if other > 0 && other > system::parked(pid) {
                        self.keeps = Doubt::Strange;
                        return None;
                    }
                    if all.owed[at].load(Acquire) > 0 {
                        self.keeps = Doubt::Unanswered;
                        // The signal can be lost while the process becomes another program.
                        let late = |nudged: Instant| nudged.elapsed() > Duration::from_millis(5);
                        if self.page.wants(at) || self.nudged.is_none_or(late) {
                            self.nudged = Some(Instant::now());
                            system::wake(self.page, pid);
                        }
                        return None;
                    }
                    sum = sum
                        .wrapping_mul(31)
                        .wrapping_add(turns ^ (pid as u64) << 40)
                }
            }
        }
        Some(sum)
    }

    fn keeps(&self) -> Doubt {
        self.keeps
    }

    fn stores(&self) -> bool {
        self.pids().any(system::stores)
    }

    fn follows(&mut self) -> bool {
        let next = self.page.next.load(Acquire);
        if next == self.read {
            return true;
        }
        let mut other = !self.pids().any(|pid| pid == self.root) && system::alive(self.root);
        for pid in self.pids() {
            system::children(pid, |child| {
                other |= !self.pids().any(|known| known == child);
            });
        }
        if !other {
            self.read = next;
        }
        !other
    }

    fn pause(&mut self, turn: u32) {
        match turn {
            0..19 => thread::yield_now(),
            19..99 => thread::sleep(Duration::from_micros(20)),
            _ => thread::sleep(Duration::from_micros(200)),
        }
    }

    fn asked(&self) -> bool {
        self.page.peers.asked.load(Acquire) > 0
    }

    fn trips(&self) -> u32 {
        self.page.peers.trips.load(Acquire)
    }

    fn heard(&self) -> u32 {
        self.page.peers.heard.load(Acquire)
    }

    fn give_up(&mut self) -> [u8; NAME] {
        self.page.give_up()
    }

    fn waiting(&mut self) -> Vec<(usize, i64)> {
        self.expire();
        self.page.waiting().collect()
    }

    fn who(&self, at: usize) -> u64 {
        let slot = &self.page.waits.slots[at];
        let (kind, thread) = (slot.kind.load(Relaxed), slot.thread.load(Relaxed));
        let own = if kind == THREAD {
            thread
        } else {
            0x8000_0000 | at as u32
        };
        u64::from(own) << 32 | slot.pid.load(Relaxed) as u64 & 0xffff_ffff
    }

    /// Wake these threads and see that each has noticed.
    fn fire(&mut self, due: &[(usize, i64)]) -> bool {
        let page = self.page;
        let slots = &page.waits.slots;
        let mut left: Vec<_> = due
            .iter()
            .filter(|(at, _)| page.poke(*at))
            .copied()
            .collect();
        let (start, mut sent, mut turn) = (Instant::now(), None::<Instant>, 0);
        while !left.is_empty() {
            if sent.is_none_or(|at| at.elapsed() > Duration::from_millis(5)) {
                let mut pids: Vec<_> = Vec::new();
                for &(at, _) in &left {
                    let pid = slots[at].pid.load(Acquire);
                    page.poke_again(at);
                    if !pids.contains(&pid) {
                        pids.push(pid);
                    }
                }
                pids.iter().for_each(|&pid| system::wake(page, pid));
                sent = Some(Instant::now());
            }
            self.pause(turn);
            turn += 1;
            left.retain(|&(at, due)| {
                page.poked(at)
                    && page.waits.due[at].load(Acquire) == due
                    && system::alive(slots[at].pid.load(Acquire))
            });
            if start.elapsed() > NOTICE {
                page.doubt(Doubt::Deaf);
                return false;
            }
        }
        true
    }

    fn lend(&mut self, at: usize, until: i64, end: i64, most: u32) {
        let slot = &self.page.waits.slots[at];
        if slot.kind.load(Acquire) == THREAD {
            self.page.lend(
                slot.pid.load(Relaxed),
                slot.thread.load(Relaxed),
                [until, end],
                most,
            );
        }
    }

    fn reclaim(&mut self) -> u32 {
        self.page.reclaim()
    }
}
