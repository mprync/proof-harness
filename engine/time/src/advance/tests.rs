//! A simulated application. What it does takes no time, so each move is exact.
use super::*;

struct Timer {
    due: i64,
    every: i64,
    work: fn(&mut App),
}

#[derive(Default)]
struct App {
    now: i64,
    turns: u64,
    timers: Vec<Timer>,
    beat: i64,
    beats: u32,
    ended: bool,
    log: Vec<(i64, &'static str)>,
    /// So many times a thread still moves time itself, and is slow.
    slow: u32,
}

impl App {
    /// Start a timer that fires after this many seconds, once or again and again.
    fn start(&mut self, seconds: i64, repeats: bool, work: fn(&mut App)) {
        let every = seconds * SECOND;
        self.timers.push(Timer {
            due: self.now + every,
            every: if repeats { every } else { NEVER },
            work,
        });
    }

    fn note(&mut self, word: &'static str) {
        self.log.push((self.now / SECOND, word));
    }

    fn advance(&mut self, seconds: i64) -> Report {
        self.move_on(seconds, true, 100_000)
    }

    fn move_on(&mut self, seconds: i64, whole: bool, most: u32) -> Report {
        let mut report = Report {
            steps: 0,
            left: 0,
            trips: 0,
            moved: 0,
            silent: [0; NAME],
        };
        let end = advance(self, seconds * SECOND, whole, most, &mut report);
        assert!(end == if self.ended { End::Gone } else { End::Done });
        report
    }
}

impl World for App {
    fn alive(&self) -> bool {
        !self.ended
    }
    fn now(&self) -> i64 {
        self.now
    }
    fn starts(&mut self, _: i64) {}
    fn reach(&mut self, due: i64) {
        self.now = self.now.max(due);
    }
    fn doubt(&self, _: Doubt) {}
    fn doubts(&self) -> bool {
        false
    }
    fn look(&mut self) -> Option<u64> {
        if self.slow > 0 {
            self.slow -= 1;
            self.now += SECOND;
            std::thread::sleep(WORK / 4);
            return None;
        }
        Some(self.turns)
    }
    fn stores(&self) -> bool {
        false
    }
    fn follows(&mut self) -> bool {
        true
    }
    fn pause(&mut self, _: u32) {}
    fn asked(&self) -> bool {
        false
    }
    fn trips(&self) -> u32 {
        0
    }
    fn heard(&self) -> u32 {
        0
    }
    fn give_up(&mut self) -> [u8; NAME] {
        [0; NAME]
    }
    fn waiting(&mut self) -> Vec<(usize, i64)> {
        let timers = self.timers.iter().enumerate();
        timers.map(|(at, timer)| (at, timer.due)).collect()
    }
    fn who(&self, at: usize) -> u64 {
        at as u64
    }
    fn fire(&mut self, due: &[(usize, i64)]) -> bool {
        self.turns += 1;
        for &(at, _) in due {
            if self.timers[at].due <= self.now {
                let every = self.timers[at].every;
                self.timers[at].due = self.now.saturating_add(every);
                (self.timers[at].work)(self);
            }
        }
        true
    }
}

/// Like many services: a worker reports every second, and a guard ends the program when the reports stop.
fn guarded(limit: i64) -> App {
    let mut app = App::default();
    // The guard comes first in every list.
    app.start(10, true, if limit == 30 { guard::<30> } else { guard::<2> });
    app.start(1, true, |app| {
        app.beat = app.now;
        app.beats += 1;
    });
    app
}

fn guard<const LIMIT: i64>(app: &mut App) {
    app.ended |= app.now - app.beat > LIMIT * SECOND;
}

#[test]
fn every_timer_fires() {
    let mut app = guarded(2);
    let report = app.advance(3600);
    assert!(!app.ended && app.now == 3600 * SECOND && report.left == 0);
    assert_eq!((app.beats, report.steps), (3600, 3960));
}

#[test]
fn work_after_many_short_waits_is_reached() {
    fn poll(app: &mut App) {
        app.beats += 1;
        if app.beats == 1800 {
            app.note("late");
        } else {
            app.start(1, false, poll);
        }
    }
    let mut app = App::default();
    app.start(1, false, poll);
    app.move_on(3600, false, 100_000);
    assert_eq!(app.log, [(1800, "late")]);
}

#[test]
fn a_move_that_may_not_fire_every_timer_says_so_and_stops() {
    let mut app = guarded(2);
    let report = app.move_on(3600, false, 1000);
    assert!(report.left == SHORT && !app.ended && app.now == 910 * SECOND);
    // Exactly as many as there are.
    assert_eq!(guarded(2).move_on(3600, false, 3960).left, 0);
}

#[test]
fn a_clock_that_must_get_there_leaps_and_a_guard_sees_the_heartbeat_that_was_due_before_it() {
    for limit in [30, 2] {
        let mut app = guarded(limit);
        let report = app.move_on(86_400, true, 1000);
        assert!(!app.ended, "limit {limit}, {} s", app.now / SECOND);
        assert!(app.now == 86_400 * SECOND && report.left == SHORT && report.steps < 1080);
    }
}

#[test]
fn a_guard_still_notices_a_worker_that_hangs() {
    let mut app = guarded(30);
    app.timers[1].due = NEVER;
    app.advance(3600);
    assert!(app.ended && app.now < 60 * SECOND);
}

#[test]
fn timers_fire_in_order_at_their_own_time() {
    let mut app = App::default();
    app.start(1800, false, |app| app.note("half an hour"));
    app.start(30, false, |app| {
        app.note("retry");
        app.start(60, false, |app| app.note("again"));
    });
    app.advance(3600);
    assert_eq!(
        app.log,
        [(30, "retry"), (90, "again"), (1800, "half an hour")]
    );
}

#[test]
fn a_step_includes_a_timer_that_its_program_rounds_up() {
    const MILLI: i64 = 1_000_000;
    // Node reads a clock that is a moment behind, finds its timer not quite due, and waits a millisecond more.
    let mut app = App::default();
    app.start(1800, false, |app| {
        let again = |due, work| Timer {
            due,
            every: NEVER,
            work,
        };
        app.timers = vec![
            again(app.now + MILLI, |app: &mut App| app.note("rounded")),
            again(app.now + 5 * MILLI, |app: &mut App| app.note("later")),
        ];
    });
    app.advance(1800);
    assert_eq!(app.log, [(1800, "rounded")]);
}

#[test]
fn a_step_does_not_grow_with_the_work_of_its_timers() {
    let mut app = App::default();
    app.start(1, true, |app| app.now += SECOND / 100);
    app.start(1800, false, |app| app.note("half an hour"));
    app.move_on(1799, true, 100_000);
    assert!(app.log.is_empty() && app.now - 1799 * SECOND < SECOND / 10);
    app.move_on(2, true, 100_000);
    assert_eq!(app.log, [(1800, "half an hour")]);
}

#[test]
fn a_thread_that_moves_time_itself_may_take_long() {
    let mut app = App {
        slow: 6,
        ..Default::default()
    };
    app.advance(60);
}

#[test]
fn a_timer_that_is_always_due_does_not_stop_the_move() {
    let start = || {
        let mut app = App::default();
        app.start(0, true, |app| app.now += 1000);
        app.start(1800, false, |app| app.note("late"));
        app
    };
    let mut app = start();
    let report = app.advance(3600);
    assert!(app.log.len() == 1 && app.log[0].0 >= 1800 && report.left == SHORT);
    assert_eq!(start().move_on(3600, false, 1000).left, SHORT);
}
