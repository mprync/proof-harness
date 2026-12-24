//! Two callers at once. Their replies must match the rule's own calls in some order that
//! keeps each caller's steps, and every call that ended before another began, in place.
use super::{reply, trace, Call, Difference, Line, Memory, Mismatch, Result, Rich, Steps, Verdict};
use crate::{reply::Reply, Value};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value as Json};
use std::collections::HashSet;

const CALLERS: [&str; 2] = ["A", "B"];
const MAX_SWITCHES: u32 = 4;

#[derive(Clone, Debug)]
pub(super) struct Threads {
    switches: u32,
    /// Actions without inputs that change no state. Each runs once after both callers end.
    after: Vec<usize>,
    /// Slots that hold the state.
    state: Vec<usize>,
}

/// How many of the possible schedules of one kind a sample tried.
#[derive(Debug, Serialize, Deserialize, Clone, Copy, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Tried {
    pub tried: u64,
    pub of: u64,
}

impl Tried {
    fn join(one: Option<Self>, two: Option<Self>) -> Option<Self> {
        match (one, two) {
            (Some(one), Some(two)) => Some(Self {
                tried: one.tried.saturating_add(two.tried),
                of: one.of.saturating_add(two.of),
            }),
            (one, two) => one.or(two),
        }
    }
}

/// How many schedules ran, and how many forced switches they cover completely.
#[derive(Debug, Serialize, Deserialize, Clone, Copy, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Schedules {
    pub count: u64,
    /// None when the schedules are only a sample.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub switches: Option<u32>,
    /// Steps at which one caller stopped.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stops: Option<Tried>,
    /// A stop of one caller and then one of the other.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pairs: Option<Tried>,
    /// Stops in an application that nobody had called.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub starts: Option<Tried>,
}

impl Schedules {
    /// The schedules of two groups of rows. One sample makes the whole a sample.
    pub fn join(one: Option<Self>, two: Option<Self>) -> Option<Self> {
        match (one, two) {
            (Some(one), Some(two)) => Some(Self {
                count: one.count + two.count,
                switches: one.switches.filter(|_| one.switches == two.switches),
                stops: Tried::join(one.stops, two.stops),
                pairs: Tried::join(one.pairs, two.pairs),
                starts: Tried::join(one.starts, two.starts),
            }),
            (one, two) => one.or(two),
        }
    }
}

/// Every schedule with one outcome, under the name of the first.
struct Schedule<'a> {
    name: &'a str,
    times: u64,
    end: End<'a>,
}

/// An end that no order of the calls explains.
struct Broken {
    field: &'static str,
    name: &'static str,
    expected: &'static str,
}

const BROKEN: [Broken; 2] = [
    Broken {
        field: "deadlock",
        name: "deadlock",
        expected: "both callers finish",
    },
    Broken {
        field: "race",
        name: "data race",
        expected: "no data race",
    },
];

enum End<'a> {
    /// The callers could not go on, or read and wrote the same memory at once.
    Broken(&'static Broken, &'a str),
    Finished {
        history: &'a str,
        calls: [Vec<Span>; 2],
        replies: [&'a [Value]; 2],
        after: &'a [Value],
    },
}

/// When one call began and ended, as positions in the history.
#[derive(Clone, Copy)]
struct Span {
    start: usize,
    end: usize,
}

impl Threads {
    pub fn parse(rest: &str) -> Result<u32> {
        let words: Vec<_> = rest.split_whitespace().collect();
        let switches = match words[..] {
            ["2"] => Some(2),
            ["2", "switches", n] => n.parse().ok().filter(|n| *n <= MAX_SWITCHES),
            _ => None,
        };
        switches.ok_or_else(|| {
            format!("expected threads 2, or threads 2 switches N with N up to {MAX_SWITCHES}")
        })
    }

    pub fn new(switches: u32, steps: &Steps, state: Vec<usize>) -> Result<Self> {
        let reads = |action: &super::Action| {
            let sets = |line: &Line| matches!(line, Line::Set(_));
            action.params.is_empty() && !action.body.lines.iter().any(|(_, line)| sets(line))
        };
        let actions = || steps.actions.iter().enumerate().filter(|(_, a)| reads(a));
        if !actions().any(|(_, action)| action.shows) {
            return Err(
                "threads needs an action that has no inputs, changes no state and shows it, \
                 so that a lost change is seen"
                    .into(),
            );
        }
        let after = actions().map(|(i, _)| i).collect();
        Ok(Self {
            switches,
            after,
            state,
        })
    }

    /// Split a reply into its schedules.
    fn read<'a>(
        &self,
        raw: &'a Value,
        lengths: [usize; 2],
    ) -> Result<(Schedules, Vec<Schedule<'a>>)> {
        let shape =
            "two callers at once need a $threads reply with switches or sampled, and schedules";
        let whole = raw.get("$threads").filter(|_| fields(raw) == 1);
        let whole = whole.ok_or(shape)?;
        let switches = match (whole.get("switches"), whole.get("sampled")) {
            (Some(Value::Number(n)), None) => Some(n.integer().ok_or(shape)?),
            (None, Some(Value::Bool(true))) => None,
            _ => return Err(shape.into()),
        };
        if switches.is_some_and(|n| n != self.switches.into()) {
            return Err(format!(
                "the schedules do not cover the {} forced switches the rule asks for",
                self.switches
            ));
        }
        let Some(Value::List(items)) = whole.get("schedules") else {
            return Err(shape.into());
        };
        let [stops, pairs, starts] = match whole.get("tried") {
            Some(tried) if switches.is_none() && fields(whole) == 3 => counted(tried)?,
            None if fields(whole) == 2 => [None; 3],
            _ => return Err(shape.into()),
        };
        let mut names = HashSet::new();
        let mut schedules = Vec::with_capacity(items.len());
        for item in items.iter() {
            let schedule = Schedule::read(item, lengths, self.after.len())?;
            if !names.insert(schedule.name) {
                return Err(format!("schedule {:?} is repeated", schedule.name));
            }
            schedules.push(schedule);
        }
        let count = schedules
            .iter()
            .try_fold(0_u64, |n, s| n.checked_add(s.times));
        let count = count.ok_or("too many schedules")?;
        // Either caller can go first, so an honest search has at least two.
        let least = if switches.is_some() && !lengths.contains(&0) {
            2
        } else {
            1
        };
        if count < least {
            return Err(format!("ran {count} schedules, expected at least {least}"));
        }
        let switches = switches.map(|_| self.switches);
        let count = Schedules {
            count,
            switches,
            stops,
            pairs,
            starts,
        };
        Ok((count, schedules))
    }
}

/// How many of the possible stops, pairs of stops and stops in a new application a sample tried.
fn counted(tried: &Value) -> Result<[Option<Tried>; 3]> {
    let read = |name| {
        let Some(count) = tried.get(name) else {
            return Some(None);
        };
        let Value::List(count) = count else {
            return None;
        };
        let [Value::Number(tried), Value::Number(of)] = &count[..] else {
            return None;
        };
        let whole = |n: &crate::value::Number| u64::try_from(n.integer()?).ok();
        let (tried, of) = (whole(tried)?, whole(of)?);
        (tried <= of).then_some(Some(Tried { tried, of }))
    };
    let all = [read("stops"), read("pairs"), read("starts")];
    let known = all.iter().flatten().flatten().count();
    match all {
        [Some(stops), Some(pairs), Some(starts)] if known > 0 && known == fields(tried) => {
            Ok([stops, pairs, starts])
        }
        _ => Err(
            r#"tried needs stops, pairs or starts, each as [tried, possible], such as {"stops":[4,4]}"#
                .into(),
        ),
    }
}

fn fields(value: &Value) -> usize {
    match value {
        Value::Record(fields) => fields.len(),
        _ => 0,
    }
}

impl<'a> Schedule<'a> {
    fn read(item: &'a Value, lengths: [usize; 2], after: usize) -> Result<Self> {
        let shape = "each schedule needs an order name with a deadlock or a race, or with a history, replies and after";
        let text = |name| match item.get(name) {
            Some(Value::Text(text)) if !text.is_empty() => Ok(&**text),
            _ => Err(shape),
        };
        let name = text("order")?;
        let (times, extra) = match item.get("times") {
            None => (1, 0),
            Some(Value::Number(n)) => match n.integer().and_then(|n| u64::try_from(n).ok()) {
                Some(n) if n > 0 => (n, 1),
                _ => return Err("times needs a positive whole number".into()),
            },
            Some(_) => return Err("times needs a positive whole number".into()),
        };
        let at = |e: String| format!("schedule {name}: {e}");
        if let Some(broken) = BROKEN.iter().find(|b| item.get(b.field).is_some()) {
            if fields(item) != 2 + extra {
                return Err(at(shape.into()));
            }
            let end = End::Broken(broken, text(broken.field)?);
            return Ok(Self { name, times, end });
        }
        let (Some(Value::Text(history)), Some(Value::List(replies)), Some(Value::List(last))) =
            (item.get("history"), item.get("replies"), item.get("after"))
        else {
            return Err(at(shape.into()));
        };
        let [Value::List(a), Value::List(b)] = &replies[..] else {
            return Err(at("replies needs one list for each caller".into()));
        };
        if fields(item) != 4 + extra {
            return Err(at(shape.into()));
        }
        if [a.len(), b.len()] != lengths || last.len() != after {
            return Err(at(format!(
                "returned {} and {} steps and {} after them, expected {} and {} and {after}",
                a.len(),
                b.len(),
                last.len(),
                lengths[0],
                lengths[1]
            )));
        }
        let calls = spans(history, lengths).ok_or_else(|| {
            at(format!(
                "{history:?} is not a history in which each caller's calls begin and end in turn"
            ))
        })?;
        let end = End::Finished {
            history,
            calls,
            replies: [a, b],
            after: last,
        };
        Ok(Self { name, times, end })
    }
}

/// Read a history. A or B begins that caller's next call, a or b ends it.
fn spans(history: &str, lengths: [usize; 2]) -> Option<[Vec<Span>; 2]> {
    let mut calls = [vec![], vec![]];
    let mut open = [None, None];
    for (at, letter) in history.bytes().enumerate() {
        let who = usize::from(letter.to_ascii_uppercase().checked_sub(b'A')?);
        let open = open.get_mut(who)?;
        if letter.is_ascii_uppercase() {
            if open.replace(at).is_some() {
                return None;
            }
        } else {
            let start = open.take()?;
            calls[who].push(Span { start, end: at });
        }
    }
    let done = open == [None, None] && [calls[0].len(), calls[1].len()] == lengths;
    done.then_some(calls)
}

/// The search for one order of the calls that explains every reply.
struct Search<'a> {
    threads: &'a Threads,
    steps: &'a [Vec<Call<'a>>; 2],
    /// The reads after both callers, and what they returned.
    last: &'a [&'a super::Action],
    calls: &'a [Vec<Span>; 2],
    replies: [&'a [Value]; 2],
    after: &'a [Value],
    /// Positions that already failed, with the state they started from.
    failed: HashSet<(usize, usize, String)>,
    /// The first difference on the order that explained the most replies.
    closest: Option<(usize, Mismatch)>,
}

impl<'a> Search<'a> {
    fn differs(
        &mut self,
        matched: usize,
        found: Difference,
        action: &'a super::Action,
        step: Option<(usize, usize)>,
    ) {
        if self
            .closest
            .as_ref()
            .is_none_or(|(most, _)| matched > *most)
        {
            let mut found = Mismatch::new(found, None);
            found.action = Some(action.name.clone());
            found.step = step.map(|(_, at)| at as u32 + 1);
            found.thread = step.map(|(who, _)| CALLERS[who].into());
            self.closest = Some((matched, found));
        }
    }

    /// Whether some order of the calls from here on explains every reply.
    fn explains(&mut self, memory: &Memory, at: [usize; 2]) -> Result<bool> {
        let steps = self.steps;
        let done = at[0] + at[1];
        if done == steps[0].len() + steps[1].len() {
            return self.settles(memory, done);
        }
        let mut state = String::new();
        for &slot in &self.threads.state {
            memory.slots[slot].write(&mut state);
            state.push(' ');
        }
        let place = (at[0], at[1], state);
        if self.failed.contains(&place) {
            return Ok(false);
        }
        for who in 0..2 {
            let (own, other) = (at[who], 1 - who);
            let Some((action, values)) = steps[who].get(own) else {
                continue;
            };
            // The other caller's next call comes first when it ended before this one began.
            let waiting = self.calls[other].get(at[other]);
            if waiting.is_some_and(|call| call.end < self.calls[who][own].start) {
                continue;
            }
            let mut memory = memory.clone();
            Rich::enter(&mut memory, action, values);
            let raw = &self.replies[who][own];
            if let Some(found) = action.body.judge(&mut memory, raw, &mut String::new())? {
                self.differs(done, found, action, Some((who, own)));
                continue;
            }
            let mut next = at;
            next[who] += 1;
            if self.explains(&memory, next)? {
                return Ok(true);
            }
        }
        self.failed.insert(place);
        Ok(false)
    }

    /// Whether the reads after both callers show the state that this order leaves.
    fn settles(&mut self, memory: &Memory, done: usize) -> Result<bool> {
        let mut memory = memory.clone();
        for (i, (action, raw)) in self.last.iter().zip(self.after).enumerate() {
            if let Some(found) = action.body.judge(&mut memory, raw, &mut String::new())? {
                self.differs(done + i, found, action, None);
                return Ok(false);
            }
        }
        Ok(true)
    }
}

/// Add canonical replies to the trace. This also refuses a reply that is not one.
fn traces<'a>(
    calls: impl Iterator<Item = &'a super::Action>,
    replies: &[Value],
    text: &mut String,
) -> Result<()> {
    text.push('[');
    for (i, (action, raw)) in calls.zip(replies).enumerate() {
        if i != 0 {
            text.push(',');
        }
        let reply = Reply::read(raw, &action.body.returned);
        trace(&reply.map_err(|e| format!("{}: {e}", action.name))?, text);
    }
    text.push(']');
    Ok(())
}

impl Rich {
    pub fn threads(&self) -> bool {
        self.threads.is_some()
    }

    fn callers(&self, row: &[i64]) -> [Vec<Call<'_>>; 2] {
        let steps = self.steps.as_ref().unwrap();
        let first = self.shapes.len();
        [steps.decode(row[first]), steps.decode(row[first + 1])]
    }

    fn after<'a>(&'a self, threads: &'a Threads) -> Vec<&'a super::Action> {
        let actions = &self.steps.as_ref().unwrap().actions;
        threads.after.iter().map(|&i| &actions[i]).collect()
    }

    /// One allowed result: all of A, then all of B.
    pub(super) fn expect_threads(
        &self,
        threads: &Threads,
        memory: &mut Memory,
        row: &[i64],
        text: &mut String,
    ) -> Result<Json> {
        let [a, b] = self.callers(row);
        let last = self.after(threads).into_iter().map(|a| (a, vec![]));
        let mut out = json!({});
        for (name, steps) in [("A", a), ("B", b), ("after", last.collect())] {
            out[name] = self.expect_steps(memory, &steps, text)?;
        }
        Ok(out)
    }

    pub(super) fn judge_threads(
        &self,
        threads: &Threads,
        memory: &mut Memory,
        row: &[i64],
        raw: &Value,
        verdict: &mut Verdict,
    ) -> Result<()> {
        self.start(memory, row);
        self.body.run(memory, None)?;
        memory.compared = 0;
        let steps = self.callers(row);
        let first = steps[0].first().or(steps[1].first());
        if let Some(found) = self.unstarted(first, raw, &mut verdict.trace) {
            verdict.mismatch = Some(found);
            return Ok(());
        }
        let last = self.after(threads);
        let lengths = [steps[0].len(), steps[1].len()];
        let (count, schedules) = threads.read(raw, lengths)?;
        verdict.schedules = Some(count);
        for schedule in &schedules {
            let text = &mut verdict.trace;
            text.push_str("schedule ");
            Value::text(schedule.name).write(text);
            text.push_str(&format!(" {} ", schedule.times));
            let found = match &schedule.end {
                End::Broken(broken, detail) => {
                    text.push_str(&format!("{}\n", broken.name));
                    let action = first.map_or(last[0], |call| call.0);
                    let found = Difference {
                        at: action.body.first,
                        expected: json!({"end": broken.expected}),
                        actual: json!({"end": format!("{}: {}", broken.name, reply::stable(detail))}),
                    };
                    Some(Mismatch::new(found, None))
                }
                End::Finished {
                    history,
                    calls,
                    replies,
                    after,
                } => {
                    text.push_str(history);
                    let at = |e| format!("schedule {}: {e}", schedule.name);
                    for (steps, replies) in steps.iter().zip(replies) {
                        traces(steps.iter().map(|c| c.0), replies, text).map_err(at)?;
                    }
                    traces(last.iter().copied(), after, text).map_err(at)?;
                    text.push('\n');
                    memory.compared += (lengths[0] + lengths[1] + last.len()) as u64;
                    let mut search = Search {
                        threads,
                        steps: &steps,
                        last: &last,
                        calls,
                        replies: *replies,
                        after,
                        failed: HashSet::new(),
                        closest: None,
                    };
                    if search.explains(memory, [0, 0]).map_err(at)? {
                        continue;
                    }
                    let shown =
                        |values: &[Value]| values.iter().map(Value::shown).collect::<Json>();
                    let (_, mut found) =
                        search.closest.ok_or("no order of the calls is possible")?;
                    found.values["returned"] = json!({
                        "A": shown(replies[0]), "B": shown(replies[1]), "after": shown(after),
                    });
                    Some(found)
                }
            };
            if let (None, Some(mut found)) = (&verdict.mismatch, found) {
                found.order = Some(schedule.name.into());
                verdict.mismatch = Some(found);
            }
        }
        Ok(())
    }
}
