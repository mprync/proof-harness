//! Sends one prepared HTTP request many times and says how long each answer took. It uses the standard library only
//! and judges nothing: every distinct answer goes back to the caller.
mod answer;
mod client;

use answer::Kept;
use client::{Client, Fault};
use std::{
    collections::BTreeMap,
    sync::{
        atomic::{AtomicU64, AtomicUsize, Ordering::Relaxed},
        Mutex,
    },
    thread,
    time::{Duration, Instant},
};

pub use answer::{Answer, Shown};

/// Bytes with the number of the request between each two pieces.
pub struct Text(pub Vec<Vec<u8>>);

impl Text {
    fn write(&self, number: u64, out: &mut Vec<u8>) {
        for (i, piece) in self.0.iter().enumerate() {
            if i > 0 {
                out.extend_from_slice(number.to_string().as_bytes());
            }
            out.extend_from_slice(piece);
        }
    }
}

pub struct Plan {
    pub port: u16,
    /// The request line and headers, without `Content-Length` and the empty line.
    pub head: Text,
    /// None sends no `Content-Length`.
    pub body: Option<Text>,
    /// Requests that can be open at once, each on a connection of its own.
    pub users: usize,
    pub span: Duration,
    /// Requests per second that are due whether or not earlier ones were answered. None lets every user send the next
    /// request as soon as the last one is answered, and starts the users one after another.
    pub rate: Option<f64>,
    /// How long after it was due a request may take.
    pub within: Duration,
    /// Headers to return, in lower case.
    pub headers: Vec<String>,
    pub bodies: bool,
    /// Return every answer with the number of its request instead of each distinct answer once.
    pub each: bool,
}

#[derive(Default)]
pub struct Outcome {
    pub elapsed: Duration,
    /// Nanoseconds from the moment each answered request was due until its last byte, in ascending order.
    pub times: Vec<u64>,
    /// Requests without a whole answer: how many for each reason, and the first of them.
    pub failed: BTreeMap<String, (u64, u64)>,
    pub answers: Vec<Answer>,
}

/// Request numbers from here on are not sent.
const STOPPED: u64 = u64::MAX / 2;

struct Shared<'a> {
    plan: &'a Plan,
    start: Instant,
    next: AtomicU64,
    kept: AtomicUsize,
    /// Requests that a free user sent long after they were due.
    late: AtomicU64,
    stopped: Mutex<Option<String>>,
}

/// Err means that this machine could not send the load, so nothing was measured.
pub fn run(plan: &Plan) -> Result<Outcome, String> {
    let shared = Shared {
        plan,
        // Every thread is ready before the first request is due.
        start: Instant::now()
            + Duration::from_millis(20)
            + Duration::from_micros(50) * plan.users as u32,
        next: AtomicU64::new(0),
        kept: AtomicUsize::new(0),
        late: AtomicU64::new(0),
        stopped: Mutex::new(None),
    };
    let shared = &shared;
    let mut total = Outcome::default();
    let mut kept = Kept::default();
    thread::scope(|scope| {
        let mut users = Vec::new();
        for index in 0..plan.users as u32 {
            let user = thread::Builder::new()
                .stack_size(256 << 10)
                .spawn_scoped(scope, move || user(shared, index));
            match user {
                Ok(user) => users.push(user),
                Err(e) => {
                    shared.stop(format!(
                        "this machine cannot start {} users: {e}",
                        plan.users
                    ));
                    break;
                }
            }
        }
        for user in users {
            let (one, answers) = user
                .join()
                .map_err(|_| "the load generator failed".to_owned())?;
            total.elapsed = total.elapsed.max(one.elapsed);
            total.times.extend(one.times);
            for (reason, (count, first)) in one.failed {
                add(&mut total.failed, reason, count, first);
            }
            kept.merge(answers);
        }
        Ok::<_, String>(())
    })?;
    if let Some(reason) = shared.stopped.lock().unwrap().take() {
        return Err(reason);
    }
    let sent =
        total.times.len() as u64 + total.failed.values().map(|(count, _)| count).sum::<u64>();
    if shared.late.load(Relaxed) * 100 > sent {
        return Err("this machine is too busy to send the requests at their time".into());
    }
    total.times.sort_unstable();
    total.answers = kept.into_answers();
    Ok(total)
}

impl Shared<'_> {
    fn stop(&self, reason: String) {
        self.stopped.lock().unwrap().get_or_insert(reason);
        self.next.store(STOPPED, Relaxed);
    }

    /// The next request and the moment its time starts, or None once the load is over.
    fn due(&self) -> Option<(u64, Instant)> {
        let number = self.next.fetch_add(1, Relaxed);
        let Some(rate) = self.plan.rate else {
            let now = Instant::now();
            return (now < self.start + self.plan.span && number < STOPPED)
                .then_some((number, now));
        };
        let after = Duration::try_from_secs_f64(number as f64 / rate).ok()?;
        if after >= self.plan.span {
            return None;
        }
        let due = self.start + after;
        if due <= Instant::now() {
            // Every user was still waiting for an answer. The application caused this wait, so it counts.
            return Some((number, due));
        }
        // A free user that wakes up late is this machine's fault and not the application's.
        let now = wait(due);
        if now - due > Duration::from_millis(100) {
            self.late.fetch_add(1, Relaxed);
        }
        Some((number, now))
    }
}

fn user(shared: &Shared, index: u32) -> (Outcome, Kept) {
    let plan = shared.plan;
    if plan.rate.is_none() {
        // Many connections in the same instant overflow the system's queue, which no real users would do.
        let apart = Duration::from_millis(1).min(plan.span / (2 * plan.users as u32));
        wait(shared.start + apart * index);
    }
    let (mut found, mut kept) = (Outcome::default(), Kept::default());
    let mut client = Client::new(plan.port);
    let mut request = Vec::new();
    while let Some((number, due)) = shared.due() {
        let limit = due + plan.within;
        request.clear();
        plan.head.write(number, &mut request);
        request.extend_from_slice(b"\r\n");
        if let Some(body) = &plan.body {
            let mut bytes = Vec::new();
            body.write(number, &mut bytes);
            request
                .extend_from_slice(format!("Content-Length: {}\r\n\r\n", bytes.len()).as_bytes());
            request.extend_from_slice(&bytes);
        } else {
            request.extend_from_slice(b"\r\n");
        }
        let reply = client.send(&request, limit);
        let now = Instant::now();
        found.elapsed = found.elapsed.max(now - shared.start);
        match reply {
            Ok(raw) => {
                found.times.push((now - due).as_nanos() as u64);
                let size = kept.add(raw.answer(number, plan), plan.each);
                if shared.kept.fetch_add(size, Relaxed) + size > answer::MOST {
                    shared.stop("the answers to check hold more than 256 MiB. Expect less of them or send fewer".into());
                }
            }
            Err(Fault::App(reason)) => add(&mut found.failed, reason, 1, number),
            Err(Fault::Machine(reason)) => shared.stop(reason),
        }
    }
    (found, kept)
}

fn add(failed: &mut BTreeMap<String, (u64, u64)>, reason: String, count: u64, first: u64) {
    let entry = failed.entry(reason).or_insert((0, first));
    *entry = (entry.0 + count, entry.1.min(first));
}

/// Wait and return the time. A sleep ends late, so the last moment is spent awake.
fn wait(until: Instant) -> Instant {
    loop {
        let now = Instant::now();
        let left = until.saturating_duration_since(now);
        if left.is_zero() {
            return now;
        }
        match left.checked_sub(Duration::from_millis(1)) {
            Some(most) if !most.is_zero() => thread::sleep(most),
            _ => thread::yield_now(),
        }
    }
}
