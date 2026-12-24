//! Move the application's time forward, one timer after the other, while nothing in it works.
use crate::{page::Doubt, NAME, NEVER, SECOND};
use std::{
    cmp::Reverse,
    collections::HashMap,
    time::{Duration, Instant},
};

/// A thread moves time by itself for this many waits at most, so the runner still sees that all is well.
const ALONE: u32 = 4096;
/// How long an answer from outside may take before it counts as none.
const PATIENCE: Duration = Duration::from_secs(5);
/// How long the application may work after an answer or a timer.
const WORK: Duration = Duration::from_secs(if cfg!(test) { 1 } else { 10 });
/// How long a started program may take to load the library.
const START: Duration = Duration::from_secs(2);
/// How long nothing may run before the application rests. An answer can still be on its way through the kernel.
const REST: Duration = Duration::from_micros(20);
/// The same after an answer, whose rest can follow.
const HEARD: Duration = Duration::from_millis(1);

/// How a move ended.
#[derive(Clone, Copy, PartialEq)]
#[repr(i32)]
pub enum End {
    Done = 0,
    /// The application ended by itself.
    Gone = 1,
    /// Not every timer could be moved. The page says why.
    Unsure = 2,
}

/// A program that counts in milliseconds, such as Node, can end a wait this much after its time. A clock step fires
/// what comes so soon after its end too, or that would race with the next request.
const ROUND: i64 = 2_000_000;

/// There were more timers than may be fired.
pub const SHORT: u32 = 1;

#[repr(C)]
pub struct Report {
    pub steps: u32,
    /// `SHORT` if not every timer was fired, or zero.
    pub left: u32,
    /// How many questions to a database or service were on their way.
    pub trips: u32,
    pub moved: i64,
    /// What gave no answer.
    pub silent: [u8; NAME],
}

/// The application, as the system lets it be followed.
pub trait World {
    /// False once the program itself has ended.
    fn alive(&self) -> bool;
    /// The application's own monotonic clock.
    fn now(&self) -> i64;
    /// The clocks move on from here.
    fn starts(&mut self, now: i64);
    /// Move every clock on to this time, unless it has passed.
    fn reach(&mut self, due: i64);
    fn doubt(&self, doubt: Doubt);
    fn doubts(&self) -> bool;

    /// Nothing if a thread runs. Otherwise a number that changes when one has run.
    fn look(&mut self) -> Option<u64>;
    /// What kept the application from resting when `look` found nothing.
    fn keeps(&self) -> Doubt {
        Doubt::Busy
    }
    /// True if a thread waits for a disk.
    fn stores(&self) -> bool;
    /// True once every program that was started is followed or has ended.
    fn follows(&mut self) -> bool;
    /// Wait a little, and longer in later turns.
    fn pause(&mut self, turn: u32);

    /// Whether a connection waits for an answer.
    fn asked(&self) -> bool;
    /// How many questions were sent.
    fn trips(&self) -> u32;
    /// How many answers have come.
    fn heard(&self) -> u32;
    /// Stop waiting for these answers, now and later. The name of one of them.
    fn give_up(&mut self) -> [u8; NAME];

    /// Every wait and timer, with its time.
    fn waiting(&mut self) -> Vec<(usize, i64)>;
    /// The same for every wait of a thread, and for every firing of a timer.
    fn who(&self, at: usize) -> u64;
    /// End these waits if their time has come, and shorten the others. False if one did not notice.
    fn fire(&mut self, due: &[(usize, i64)]) -> bool;

    /// This thread is about to wake alone. If all it does is to wait again, it may move time itself, for so many
    /// waits, while nothing else happens before `until`. Up to `end` it may then wake the thread whose turn it is and
    /// lend the time on.
    fn lend(&mut self, _at: usize, _until: i64, _end: i64, _most: u32) {}
    /// Nobody but the runner moves time from now on. How many waits have ended without it.
    fn reclaim(&mut self) -> u32 {
        0
    }
}

struct Mover<'a, W> {
    world: &'a mut W,
    report: &'a mut Report,
    /// So many timers are fired one by one.
    most: u32,
    /// How often each thread or timer woke.
    wakes: HashMap<u64, u32>,
    /// What has fired since the last leap, or nothing before the first.
    leapt: Option<Vec<u64>>,
    /// The thread that may move time itself.
    alone: Option<u64>,
    /// How many answers had come when the application rested last.
    heard: u32,
}

impl<W: World> Mover<'_, W> {
    /// Wait until every thread waits and no answer is on its way. What they then wait for, if that can be known.
    fn rest(&mut self) -> Option<Vec<(usize, i64)>> {
        let (mut start, mut from) = (Instant::now(), self.world.now());
        let (mut since, mut asked, mut last, mut turn) = (start, start, None, 0);
        let (mut told, mut lost) = (self.heard, None);
        loop {
            let seen = self.world.look();
            let heard = self.world.heard();
            let need = if heard == self.heard { REST } else { HEARD };
            if heard != told {
                (told, asked) = (heard, Instant::now());
            }
            if seen.is_none() || seen != last {
                (since, last) = (Instant::now(), seen);
            } else if self.world.asked() {
                if asked.elapsed() > PATIENCE {
                    self.report.silent = self.world.give_up();
                }
            } else if since.elapsed() > need && !self.world.stores() {
                if !self.world.follows() {
                    // Other timers of the application still fire by themselves while this waits.
                    if lost.get_or_insert_with(Instant::now).elapsed() > START {
                        self.world.doubt(Doubt::Program);
                        return None;
                    }
                } else {
                    // A timer can also fire by itself, even while the list of them is made.
                    let all = self.world.waiting();
                    if seen == self.world.look() {
                        self.heard = heard;
                        return Some(all);
                    }
                }
            }
            if start.elapsed() > WORK {
                // A thread that moves time itself wakes each time. That can take long on a busy machine.
                let now = self.world.now();
                let real = start.elapsed() + WORK / 1000;
                if now - from < real.as_nanos() as i64 {
                    self.world.doubt(self.world.keeps());
                    return None;
                }
                (start, from) = (Instant::now(), now);
            }
            self.world.pause(turn);
            turn += 1;
        }
    }

    /// Fire the first timer that is due. None if there is nothing, false if it was not noticed.
    ///
    /// After a leap, what repeats most often goes first, so a guard finds the heartbeat that came before it. Nothing
    /// goes twice.
    fn fire(&mut self, all: &[(usize, i64)], end: i64, whole: bool) -> Option<bool> {
        let now = self.world.now();
        let known = self.leapt.as_deref().unwrap_or_default();
        let due = all.iter().copied().filter(|&(_, due)| due <= now);
        let mut late: Vec<_> = due
            .map(|(at, due)| (at, due, self.world.who(at)))
            .filter(|(_, _, who)| !known.contains(who))
            .collect();
        late.sort_by_key(|(_, due, who)| {
            let often = self.leapt.as_ref().and(self.wakes.get(who));
            (Reverse(often), *due)
        });
        let &(at, due, who) = late.first()?;
        *self.wakes.entry(who).or_default() += 1;
        self.report.steps += 1;
        if let Some(known) = &mut self.leapt {
            known.push(who);
        } else {
            let others = all.iter().filter(|(other, _)| *other != at);
            let until = others.map(|&(_, due)| due).min().unwrap_or(NEVER).min(end);
            let most = self.most.saturating_sub(self.report.steps);
            // Who woke how often matters once a clock leaps.
            let end = if whole { until } else { end };
            self.world.lend(at, until, end, most.min(ALONE));
            self.alone = Some(who);
        }
        Some(self.world.fire(&[(at, due)]))
    }

    /// Count what the thread did that was woken last.
    fn count(&mut self) {
        if let Some(who) = self.alone.take() {
            let times = self.world.reclaim();
            self.report.steps += times;
            *self.wakes.entry(who).or_default() += times;
        }
    }

    /// Fire every timer up to the end of this span. `whole` also moves the clocks when no timer is left.
    ///
    /// The time that the application works counts, so a step ends when it should after any number of timers.
    fn run(&mut self, span: i64, whole: bool) -> End {
        // What the application starts after its last answer belongs to the time before this span.
        if self.rest().is_none() {
            return End::Unsure;
        }
        let start = self.world.now();
        let end = start.saturating_add(span);
        self.world.starts(start);
        let trips = self.world.trips();
        let how = loop {
            let Some(all) = self.rest() else {
                break End::Unsure;
            };
            self.count();
            if !self.world.alive() {
                break End::Gone;
            }
            if self.world.doubts() {
                break End::Unsure;
            }
            let now = self.world.now();
            let more = whole && self.report.steps < self.most;
            let last = end.saturating_add(if more { ROUND } else { 0 });
            let leap = (now - start).max(SECOND).min((last - now).max(0));
            let mut next = all.iter().map(|&(_, due)| due).min().unwrap_or(NEVER);
            let over = self.report.steps >= self.most && next <= last;
            if over && !whole {
                self.report.left = SHORT;
                break End::Done;
            }
            // Several can be due at once.
            if !over || self.leapt.is_some() {
                match self.fire(&all, last, whole) {
                    Some(true) => continue,
                    Some(false) => break End::Unsure,
                    None => {}
                }
            }
            if over {
                // The clocks must get there, so time moves in growing leaps from here.
                self.report.left = SHORT;
                next = next.max(now.saturating_add(leap));
                self.leapt = Some(Vec::new());
            }
            if next > last || next <= now && now >= last {
                if whole {
                    self.world.reach(end);
                    // Their real time to wait has become shorter.
                    if !self.world.fire(&all) {
                        break End::Unsure;
                    }
                }
                break End::Done;
            }
            self.world.reach(next);
            if self.fire(&all, last, whole) == Some(false) {
                break End::Unsure;
            }
        };
        self.report.moved = self.world.now() - start;
        self.report.trips = self.world.trips().wrapping_sub(trips);
        how
    }
}

/// Move the application forward by up to `span` nanoseconds of its own time, and fire up to `most` timers.
pub fn advance(
    world: &mut impl World,
    span: i64,
    whole: bool,
    most: u32,
    report: &mut Report,
) -> End {
    let mut mover = Mover {
        world,
        report,
        most,
        wakes: HashMap::new(),
        leapt: None,
        alone: None,
        heard: 0,
    };
    mover.run(span, whole)
}

#[cfg(test)]
mod tests;
