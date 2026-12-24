//! Rules over text, lists, records, unpredictable values and sequences of calls.
use crate::{
    compile::ident,
    eval::{truth, Memory},
    kind::{self, MAX_PLACES},
    reply::{self, Reply},
    shape::{self, Shape, Texts},
    syntax::{self, condition, type_of, Expr, Scope, Type},
    Domain, Field, Judge, Kind, Output, Plan, Value,
};
use serde_json::{json, Map, Value as Json};
use std::collections::BTreeSet;

mod threads;
use threads::Threads;
pub use threads::{Schedules, Tried};

type Result<T> = std::result::Result<T, String>;

#[derive(Clone, Debug)]
pub(super) struct Rich {
    shapes: Vec<Shape>,
    slots: usize,
    /// Lines before the first action, or the whole of an ordinary flow.
    body: Body,
    steps: Option<Steps>,
    /// Two sequences run at once.
    threads: Option<Threads>,
}

#[derive(Clone, Debug)]
struct Steps {
    min: u32,
    max: u32,
    actions: Vec<Action>,
}

#[derive(Clone, Debug)]
struct Action {
    name: String,
    params: Vec<Shape>,
    slots: Vec<usize>,
    body: Body,
    /// Whether an observation depends on the state.
    shows: bool,
}

/// One step: an action and the values of its parameters.
type Call<'a> = (&'a Action, Vec<Value>);

#[derive(Clone, Debug, Default)]
struct Body {
    lines: Vec<(usize, Line)>,
    names: Vec<String>,
    /// The names the application returns: neither the failure nor the checks.
    returned: Vec<String>,
    /// Position of the body's first observation among all outputs of the plan.
    first: usize,
    fails: bool,
}

#[derive(Clone, Debug)]
enum Line {
    Fails(Expr, String),
    Let {
        slot: usize,
        expr: Expr,
        seen: bool,
    },
    /// Every new value is read before any state changes.
    Set(Vec<(usize, Expr)>),
    Out {
        slot: usize,
        expr: Expr,
        flag: bool,
        /// Whether a boolean here can come from the data, rather than from a test in the rule.
        given: bool,
        seen: bool,
    },
    See {
        slot: usize,
        kind: See,
    },
    Check(Expr),
}

#[derive(Clone, Copy, Debug)]
enum See {
    Int,
    Decimal(u8),
    Bool,
    Text,
    Json,
}

/// The verdict on one row, with everything the application returned for it.
pub struct Verdict {
    /// Canonical text of every observation, for the trace.
    pub trace: String,
    pub mismatch: Option<Mismatch>,
    /// How many named orders the row reported.
    pub orders: u64,
    /// How many schedules two callers ran in.
    pub schedules: Option<Schedules>,
}

pub struct Mismatch {
    pub output: usize,
    pub step: Option<u32>,
    pub action: Option<String>,
    /// The caller whose step it was, A or B, when two run at once.
    pub thread: Option<String>,
    pub order: Option<String>,
    pub values: Json,
}

impl See {
    fn parse(text: &str) -> Result<(Self, Type)> {
        let places = text
            .strip_prefix("decimal(")
            .and_then(|rest| rest.strip_suffix(')'))
            .and_then(|n| n.trim().parse().ok())
            .filter(|&n| n <= MAX_PLACES);
        Ok(match text {
            "int" => (See::Int, Type::Number),
            "bool" => (See::Bool, Type::Bool),
            "text" => (See::Text, Type::Text),
            "json" => (See::Json, Type::Any),
            _ => (
                See::Decimal(places.ok_or("expected int, decimal(N), bool, text or json")?),
                Type::Number,
            ),
        })
    }
    fn accepts(self, value: &Value) -> bool {
        match (self, value) {
            (See::Int, Value::Number(n)) => n.integer().is_some(),
            (See::Decimal(places), Value::Number(n)) => n.fits(places.into()),
            (See::Bool, Value::Bool(_)) | (See::Text, Value::Text(_)) => true,
            (See::Json, value) => !value.unsupported(),
            _ => false,
        }
    }
    fn name(self) -> String {
        match self {
            See::Int => "int".into(),
            See::Decimal(n) => format!("decimal({n})"),
            See::Bool => "bool".into(),
            See::Text => "text".into(),
            See::Json => "json".into(),
        }
    }
}

/// Compiler state for one body. Later lines may not go back to an earlier phase.
#[derive(Clone, Copy, PartialEq, PartialOrd)]
enum Phase {
    Fails,
    Set,
    Observe,
}

struct Compiler {
    scope: Scope,
    /// Names before the current action, restored when the next one starts.
    outer: Scope,
    state: BTreeSet<String>,
    /// For each slot, the unpredictable values it depends on.
    seen: Vec<BTreeSet<usize>>,
    sees: Vec<(usize, usize, String)>,
    verified: BTreeSet<usize>,
    range: Option<(u32, u32)>,
    /// How many forced switches two callers at once may have.
    switches: Option<u32>,
    /// Slots whose value depends on the state.
    stateful: BTreeSet<usize>,
    actions: Vec<Action>,
    shapes: Vec<Shape>,
    /// Lines before the first action.
    start: Body,
    body: Body,
    phase: Phase,
    pins: Vec<(usize, bool, bool, String)>,
}

impl Plan {
    /// Compile a rule that the integer engine does not cover.
    pub(super) fn over_values(src: &str) -> Result<Self> {
        let mut plan = Plan::empty();
        let mut c = Compiler {
            scope: Scope::default(),
            outer: Scope::default(),
            state: BTreeSet::new(),
            seen: vec![],
            sees: vec![],
            verified: BTreeSet::new(),
            range: None,
            switches: None,
            stateful: BTreeSet::new(),
            actions: vec![],
            shapes: vec![],
            start: Body::default(),
            body: Body::default(),
            phase: Phase::Fails,
            pins: vec![],
        };
        let mut notes = Vec::new();
        for (at, line) in src.lines().enumerate() {
            let (body, comment) = kind::comment(line);
            if !comment.trim().is_empty() {
                notes.push(comment.trim());
            }
            let text = body.trim();
            if text.is_empty() {
                continue;
            }
            let n = at + 1;
            c.statement(&mut plan, text, n, notes.join(" "))
                .map_err(|e| format!("line {n}: {e}"))?;
            notes.clear();
        }
        let plan = c.finish(plan)?;
        // Report a rule that cannot work on its first row before the application starts.
        let row: Vec<i64> = plan.inputs.iter().map(|d| d.lo).collect();
        Judge::default().expect(&plan, &row)?;
        Ok(plan)
    }
}

impl Compiler {
    fn statement(&mut self, plan: &mut Plan, s: &str, line: usize, note: String) -> Result<()> {
        let end = s.find(char::is_whitespace).unwrap_or(s.len());
        let (keyword, rest) = (&s[..end], s[end..].trim());
        if plan.name.is_empty() {
            return plan.title(s);
        }
        match keyword {
            "in" => self.input(plan, rest),
            "steps" => self.steps(plan, rest),
            "threads" => self.threads(plan, rest),
            "state" => self.state(rest, line),
            "do" => self.action(rest),
            "set" => self.set(rest, line),
            "fails" => self.failure(plan, rest, line, note),
            "let" | "out" | "see" | "check" => self.value(plan, keyword, rest, line, note),
            "case" | "sweep" | "cross" => {
                if plan.inputs.is_empty() && self.range.is_none() {
                    return Err("declare inputs before cases".into());
                }
                self.pins
                    .push((line, keyword != "case", keyword == "cross", rest.into()));
                Ok(())
            }
            _ => Err(format!("unknown statement {keyword:?}")),
        }
    }

    /// Split the name from a line and refuse one already in use.
    fn name<'a>(&self, rest: &'a str) -> Result<(&'a str, &'a str)> {
        let name = rest.split([' ', '\t', '=']).next().unwrap_or("");
        if !ident(name) || self.scope.names.contains_key(name) {
            return Err(format!("invalid or duplicate name {name:?}"));
        }
        Ok((name, rest[name.len()..].trim_start()))
    }

    fn slot(&mut self, name: &str, kind: Type, seen: BTreeSet<usize>) -> usize {
        let slot = self.scope.slot(kind);
        self.seen.resize(slot, BTreeSet::new());
        self.seen.push(seen);
        self.scope.names.insert(name.into(), slot);
        slot
    }

    fn expression(&mut self, text: &str) -> Result<(Expr, Type, BTreeSet<usize>)> {
        let parsed = syntax::parse(&mut self.scope, text)?;
        Ok((parsed.expr, parsed.kind, self.sources(&parsed.used)))
    }

    fn sources(&self, used: &[usize]) -> BTreeSet<usize> {
        let found = used.iter().filter_map(|&slot| self.seen.get(slot));
        found.flatten().copied().collect()
    }

    /// Note that an observation of this action depends on the state, if it does.
    fn shown(&mut self, used: &[usize]) -> bool {
        let shows = used.iter().any(|slot| self.stateful.contains(slot));
        if let Some(action) = self.actions.last_mut() {
            action.shows |= shows;
        }
        shows
    }

    fn ready(&self, plan: &Plan) -> Result<()> {
        if plan.inputs.is_empty() && self.range.is_none() {
            return Err("declare at least one input".into());
        }
        Ok(())
    }

    fn enter(&mut self, phase: Phase) -> Result<()> {
        if phase < self.phase {
            return Err("use the order fails, set, then out, see and check".into());
        }
        self.phase = phase;
        Ok(())
    }

    fn input(&mut self, plan: &mut Plan, rest: &str) -> Result<()> {
        if self.range.is_some() || !self.body.lines.is_empty() || !self.pins.is_empty() {
            return Err("declare inputs before steps, expressions and cases".into());
        }
        if plan.inputs.len() >= 256 {
            return Err("maximum 256 inputs".into());
        }
        let (name, tail) = self.name(rest)?;
        let mut examples = Vec::new();
        let shape = if tail == "any" || tail.starts_with("any ") {
            match See::parse(tail[3..].trim()) {
                Ok((See::Int, _)) => Shape::AnyNumber {
                    places: 0,
                    most: i64::MAX,
                },
                Ok((See::Decimal(places), _)) => Shape::AnyNumber {
                    places,
                    most: i64::MAX,
                },
                Ok((See::Text, _)) => Shape::AnyText(Texts::new()),
                _ => return Err("expected any int, any decimal(N) or any text".into()),
            }
        } else {
            let (shape, mut rest) = shape::parse(tail, 0)?;
            while !rest.is_empty() {
                let (value, next) = kind::json(rest)?;
                let example = shape.find(&value);
                examples.push(example.ok_or("invalid range or out-of-domain example")?);
                rest = next;
            }
            shape
        };
        let kind = match &shape {
            Shape::Int { .. } => Type::Number,
            Shape::Decimal { .. } | Shape::AnyNumber { .. } => Type::Number,
            Shape::Bool => Type::Bool,
            Shape::Text { .. } | Shape::AnyText(_) => Type::Text,
            Shape::List { .. } => Type::List,
            Shape::Listed(values) => listed(values),
        };
        let slot = self.slot(name, kind, BTreeSet::new());
        self.scope.places[slot] = match &shape {
            Shape::Int { .. } | Shape::Bool => Some(0),
            Shape::Decimal { places, .. } | Shape::AnyNumber { places, .. } => {
                Some((*places).into())
            }
            _ => None,
        };
        plan.inputs.push(domain(name, &shape, examples, tail));
        self.shapes.push(shape);
        Ok(())
    }

    fn steps(&mut self, plan: &Plan, rest: &str) -> Result<()> {
        if self.range.is_some() || !self.body.names.is_empty() {
            return Err("declare steps once, before state and actions".into());
        }
        if plan.inputs.iter().any(|d| d.name == "steps") {
            return Err("an input cannot be named steps in a sequence".into());
        }
        let read = |s: &str| s.trim().parse::<u32>().ok().filter(|&n| n <= 1000);
        let bounds = rest
            .split_once("..")
            .and_then(|(lo, hi)| Some((read(lo)?, read(hi)?)))
            .filter(|&(lo, hi)| lo <= hi && hi > 0);
        self.range = Some(bounds.ok_or("expected steps MIN..MAX, such as 0..4")?);
        Ok(())
    }

    fn threads(&mut self, plan: &Plan, rest: &str) -> Result<()> {
        if self.range.is_none() || self.switches.is_some() || !self.actions.is_empty() {
            return Err("declare threads once, after steps and before actions".into());
        }
        if plan.inputs.len() > 254 {
            return Err("maximum 256 inputs".into());
        }
        self.switches = Some(Threads::parse(rest)?);
        Ok(())
    }

    fn state(&mut self, rest: &str, line: usize) -> Result<()> {
        if self.range.is_none() || !self.actions.is_empty() {
            return Err("declare state after steps and before actions".into());
        }
        let (name, tail) = self.name(rest)?;
        let text = tail.strip_prefix('=').ok_or("expected = expression")?;
        let (expr, _, _) = self.expression(text.trim())?;
        // An action may set any type, so only the first value is known here.
        let slot = self.slot(name, Type::Any, BTreeSet::new());
        self.stateful.insert(slot);
        self.state.insert(name.into());
        self.body.lines.push((
            line,
            Line::Let {
                slot,
                expr,
                seen: false,
            },
        ));
        Ok(())
    }

    fn close(&mut self) -> Result<()> {
        if let Some(action) = self.actions.last_mut() {
            let body = std::mem::take(&mut self.body);
            if body.names.is_empty() || !body.lines.iter().any(|(_, l)| l.observes()) {
                return Err(format!("action {} needs an out or a see", action.name));
            }
            action.body = body;
        }
        Ok(())
    }

    fn action(&mut self, rest: &str) -> Result<()> {
        if self.range.is_none() {
            return Err("declare steps MIN..MAX before actions".into());
        }
        if !self.pins.is_empty() {
            return Err("declare actions before cases".into());
        }
        let end = rest.find(char::is_whitespace).unwrap_or(rest.len());
        let (name, mut rest) = (&rest[..end], rest[end..].trim_start());
        if !ident(name) || self.actions.iter().any(|a| a.name == name) {
            return Err(format!("invalid or duplicate action {name:?}"));
        }
        let start = if self.actions.is_empty() {
            self.outer = self.scope.clone();
            Some(std::mem::take(&mut self.body))
        } else {
            self.close()?;
            None
        };
        // Slots stay unique, so only the names go back to the start.
        self.scope.names = self.outer.names.clone();
        let (mut params, mut slots) = (Vec::new(), Vec::new());
        while !rest.is_empty() {
            let (param, tail) = self.name(rest)?;
            if tail == "any" || tail.starts_with("any ") {
                return Err("any belongs on an in line, actions need a finite domain".into());
            }
            let (shape, next) = shape::parse(tail, 0)?;
            slots.push(self.slot(param, Type::Any, BTreeSet::new()));
            params.push(shape);
            rest = next;
        }
        self.actions.push(Action {
            name: name.into(),
            params,
            slots,
            body: Body::default(),
            shows: false,
        });
        if let Some(start) = start {
            self.start = start;
        }
        self.phase = Phase::Fails;
        Ok(())
    }

    fn set(&mut self, rest: &str, line: usize) -> Result<()> {
        if self.actions.is_empty() {
            return Err("set belongs to an action".into());
        }
        let name = rest.split([' ', '\t', '=']).next().unwrap_or("");
        if !self.state.contains(name) {
            return Err(format!("unknown state {name:?}"));
        }
        let text = rest[name.len()..].trim_start();
        let text = text.strip_prefix('=').ok_or("expected = expression")?;
        self.enter(Phase::Set)?;
        let slot = self.scope.names[name];
        let (expr, _, _) = self.expression(text.trim())?;
        match self.body.lines.last_mut() {
            Some((_, Line::Set(changes))) => {
                if changes.iter().any(|(s, _)| *s == slot) {
                    return Err(format!("{name} is already set"));
                }
                changes.push((slot, expr));
            }
            _ => self.body.lines.push((line, Line::Set(vec![(slot, expr)]))),
        }
        Ok(())
    }

    fn observation(
        &mut self,
        plan: &mut Plan,
        name: &str,
        line: usize,
        expression: String,
        description: String,
    ) -> Result<()> {
        if plan.outputs.len() >= 256 {
            return Err("maximum 256 outputs".into());
        }
        if self.body.names.is_empty() {
            self.body.first = plan.outputs.len();
        }
        self.body.names.push(name.into());
        let name = match self.actions.last() {
            Some(action) => format!("{}.{name}", action.name),
            None => name.into(),
        };
        plan.outputs.push(Output {
            field: plan.fields.len(),
            slot: 0,
            kind: Kind::Value,
        });
        plan.fields.push(Field {
            name,
            line,
            expression,
            description,
            output: true,
        });
        Ok(())
    }

    fn failure(&mut self, plan: &mut Plan, rest: &str, line: usize, note: String) -> Result<()> {
        self.ready(plan)?;
        if self.range.is_some() && self.actions.is_empty() {
            return Err("declare failures inside an action".into());
        }
        if self.phase != Phase::Fails {
            return Err("declare failures after inputs and before observations".into());
        }
        let parsed = syntax::prefix(&mut self.scope, rest)?;
        condition(parsed.kind)?;
        self.shown(&parsed.used);
        let (expr, tail) = (parsed.expr, parsed.rest);
        let Ok((Value::Text(name), "")) = kind::json(tail) else {
            return Err("expected fails CONDITION \"ErrorName\"".into());
        };
        if name.is_empty() {
            return Err("expected fails CONDITION \"ErrorName\"".into());
        }
        if !self.body.fails {
            if self.scope.names.contains_key("error") {
                return Err("failures already define an observation named error".into());
            }
            self.observation(plan, "error", line, rest.into(), note)?;
            self.body.fails = true;
        } else {
            let field = plan.outputs[self.body.first].field;
            plan.fields[field].expression += &format!("; {rest}");
        }
        self.body
            .lines
            .push((line, Line::Fails(expr, name.to_string())));
        Ok(())
    }

    fn value(
        &mut self,
        plan: &mut Plan,
        keyword: &str,
        rest: &str,
        line: usize,
        note: String,
    ) -> Result<()> {
        self.ready(plan)?;
        let shared = self.range.is_some() && self.actions.is_empty();
        if keyword != "let" {
            if shared {
                return Err("observations belong to an action in a sequence".into());
            }
            self.enter(Phase::Observe)?;
        } else if self.phase == Phase::Set {
            self.phase = Phase::Observe;
        }
        let word = rest.split([' ', '\t', '=']).next().unwrap_or("");
        if self.body.names.iter().any(|n| n == word) || word == "error" && self.body.fails {
            return Err(format!("invalid or duplicate name {word:?}"));
        }
        // An observation may share the name of the state it shows, and then replaces it.
        let shows = keyword != "let" && !self.actions.is_empty() && self.state.contains(word);
        let (name, tail) = if shows {
            (word, rest[word.len()..].trim_start())
        } else {
            self.name(rest)?
        };
        if keyword == "see" {
            let (kind, known) = See::parse(tail)?;
            let slot = self.slot(name, known, BTreeSet::new());
            self.seen[slot].insert(slot);
            self.sees.push((slot, line, name.into()));
            self.body.lines.push((line, Line::See { slot, kind }));
            self.body.returned.push(name.into());
            return self.observation(plan, name, line, format!("see {tail}"), note);
        }
        let (flag, tail) = match tail.strip_prefix("bool") {
            Some(rest) if keyword == "out" && rest.trim_start().starts_with('=') => {
                (true, rest.trim_start())
            }
            _ => (false, tail),
        };
        let text = tail
            .strip_prefix('=')
            .ok_or("expected = expression")?
            .trim();
        let parsed = syntax::parse(&mut self.scope, text)?;
        let (expr, kind, sources) = (parsed.expr, parsed.kind, self.sources(&parsed.used));
        let seen = !sources.is_empty();
        let stateful = match keyword {
            "let" => parsed.used.iter().any(|slot| self.stateful.contains(slot)),
            _ => self.shown(&parsed.used),
        };
        match keyword {
            "let" => {
                let places = self.scope.places(&expr);
                let slot = self.slot(name, kind, sources);
                if stateful {
                    self.stateful.insert(slot);
                }
                self.scope.places[slot] = places;
                self.body.lines.push((line, Line::Let { slot, expr, seen }));
                plan.fields.push(Field {
                    name: name.into(),
                    line,
                    expression: text.into(),
                    description: note,
                    output: false,
                });
                Ok(())
            }
            "out" => {
                let flag = flag || matches!(expr, Expr::Literal(Value::Bool(_)));
                if flag {
                    condition(kind).map_err(|_| "expected a true or false expression")?;
                }
                self.verified.extend(&sources);
                let kind = if flag || kind != Type::Bool {
                    kind
                } else {
                    Type::Number
                };
                let places = self.scope.places(&expr);
                let slot = self.slot(name, kind, sources);
                self.scope.places[slot] = if flag { Some(0) } else { places };
                self.body.lines.push((
                    line,
                    Line::Out {
                        slot,
                        expr,
                        flag,
                        given: false,
                        seen,
                    },
                ));
                self.body.returned.push(name.into());
                self.observation(plan, name, line, text.into(), note)
            }
            _ => {
                condition(kind)?;
                self.verified.extend(&sources);
                self.body.lines.push((line, Line::Check(expr)));
                self.observation(plan, name, line, text.into(), note)
            }
        }
    }

    fn finish(mut self, mut plan: Plan) -> Result<Plan> {
        if let Some((_, line, name)) = self.sees.iter().find(|(s, ..)| !self.verified.contains(s)) {
            return Err(format!(
                "line {line}: no check or out uses the value seen as {name}"
            ));
        }
        self.close()?;
        let body = match self.range {
            Some(_) if self.actions.is_empty() => return Err("sequence has no actions".into()),
            Some(_) => std::mem::take(&mut self.start),
            None if !self
                .body
                .lines
                .iter()
                .any(|(_, l)| l.observes() || matches!(l, Line::Fails(..))) =>
            {
                return Err("contract has no observations".into())
            }
            None => self.body,
        };
        let steps = self.range.map(|(min, max)| Steps {
            min,
            max,
            actions: self.actions,
        });
        let threads = match (self.switches, &steps) {
            (Some(switches), Some(steps)) => {
                let state = self.state.iter().map(|name| self.outer.names[name]);
                Some(Threads::new(switches, steps, state.collect())?)
            }
            _ => None,
        };
        let sequences: &[&str] = match &threads {
            Some(_) => &["thread A", "thread B"],
            None => &["steps"],
        };
        for (steps, name) in steps
            .iter()
            .flat_map(|s| sequences.iter().map(move |n| (s, n)))
        {
            let size = steps.size();
            let domain = Domain {
                name: (*name).into(),
                lo: 0,
                hi: (size.min(i64::MAX as u128) - 1) as i64,
                examples: vec![],
                kind: Kind::Value,
                codes: vec![],
                text: Some(format!("{}..{}", steps.min, steps.max)),
                any: false,
            };
            plan.inputs.push(domain);
        }
        let mut rich = Rich {
            shapes: self.shapes,
            slots: self.scope.types.len(),
            body,
            steps,
            threads,
        };
        rich.trace_booleans();
        let mut pins = vec![];
        for (line, sweep, cross, text) in self.pins {
            let row = written(&text).map_err(|e| format!("line {line}: {e}"))?;
            pins.push((line, sweep, cross, row));
        }
        rich.learn(pins.iter().map(|(.., row)| &row[..]));
        plan.rich = Some(rich);
        let mut sweeps = crate::compile::sweep::Sweeps::default();
        for (line, sweep, cross, row) in pins {
            let at = |e| format!("line {line}: {e}");
            let row = plan.place(&row).map_err(at)?;
            if sweep {
                sweeps.expand(&mut plan, row, cross).map_err(at)?;
            } else {
                plan.pinned.push(row);
            }
        }
        plan.pinned.extend(plan.awkward());
        Ok(plan)
    }
}

impl Plan {
    /// Every awkward value of an unlisted input, which is always tried, whatever the sample size.
    fn awkward(&self) -> Vec<Vec<i64>> {
        let rich = self.rich.as_ref().expect("a rule over values");
        let plainest = |(i, d): (usize, &Domain)| match rich.shapes.get(i) {
            Some(shape) if d.any => shape.awkward()[1],
            _ => d.examples.first().copied().unwrap_or(d.lo),
        };
        let plainest: Vec<i64> = self.inputs.iter().enumerate().map(plainest).collect();
        let mut rows = vec![];
        for (i, shape) in rich.shapes.iter().enumerate() {
            for cell in shape.awkward() {
                let mut row = plainest.clone();
                row[i] = cell;
                rows.push(row);
            }
        }
        rows
    }
    /// The same rule with more rows that every run covers. Each cell is JSON text, as `case` writes it.
    /// `most` is the largest number that the worker's language holds exactly.
    pub fn with_rows(&self, rows: &[Vec<String>], most: Option<i64>) -> Result<Plan> {
        let mut plan = self.clone();
        let known = self.inputs.iter().any(|d| d.any);
        let rich = plan.rich.as_mut().filter(|_| known);
        let rich =
            rich.ok_or("only a rule with an any input takes more rows or a largest number")?;
        let read = |(at, row): (usize, &Vec<String>)| {
            let cells = row.iter().map(|text| match kind::json(text)? {
                (value, "") => Ok(value),
                (_, rest) => Err(format!("unexpected value {rest:?}")),
            });
            let cells: Result<Vec<_>> = cells.collect();
            cells.map_err(|e| format!("more row {at}: {e}"))
        };
        let rows = rows.iter().enumerate().map(read);
        let rows = rows.collect::<Result<Vec<_>>>()?;
        rich.learn(rows.iter().map(|row| &row[..]));
        for (shape, domain) in rich.shapes.iter_mut().zip(&mut plan.inputs) {
            shape.limit(most.unwrap_or(i64::MAX));
            (domain.lo, domain.hi) = shape.cells();
        }
        // A new letter moves the cells of short text.
        let named = &self.pinned[..self.pinned.len() - self.awkward().len()];
        plan.pinned.clear();
        for pin in named {
            let values = self.values(pin).unwrap_or_default();
            plan.pinned.push(plan.place(&values)?);
        }
        plan.pinned.extend(plan.awkward());
        for (at, row) in rows.iter().enumerate() {
            let row = plan.place(row).map_err(|e| format!("more row {at}: {e}"))?;
            plan.pinned.push(row);
        }
        Ok(plan)
    }
    /// Find the cell of every value.
    fn place(&self, row: &[Value]) -> Result<Vec<i64>> {
        let rich = self.rich.as_ref().expect("a rule over values");
        if let Some(value) = row.get(self.inputs.len()) {
            return Err(format!("unexpected value {:?}", value.canonical()));
        }
        let cell = |(i, value): (usize, &Value)| {
            let found = rich.find(i, value);
            found.ok_or_else(|| {
                format!(
                    "{} does not list {}",
                    self.inputs[i].name,
                    value.canonical()
                )
            })
        };
        let row = row
            .iter()
            .enumerate()
            .map(cell)
            .collect::<Result<Vec<_>>>()?;
        self.validate(&row)?;
        Ok(row)
    }
}

/// Read a complete row of values as `case` writes it.
fn written(mut rest: &str) -> Result<Vec<Value>> {
    let mut row = vec![];
    while !rest.is_empty() {
        let (value, tail) = kind::json(rest)?;
        row.push(value);
        rest = tail;
    }
    Ok(row)
}

fn listed(values: &[Value]) -> Type {
    let first = type_of(&values[0]);
    if values.iter().all(|v| type_of(v) == first) {
        first
    } else {
        Type::Any
    }
}

fn domain(name: &str, shape: &Shape, examples: Vec<i64>, text: &str) -> Domain {
    let (lo, hi) = shape.cells();
    Domain {
        name: name.into(),
        lo,
        hi,
        examples,
        kind: match shape {
            Shape::Int { .. } | Shape::AnyNumber { places: 0, .. } => Kind::Int,
            Shape::Decimal { places, .. } | Shape::AnyNumber { places, .. } => {
                Kind::Decimal(*places)
            }
            Shape::Bool => Kind::Bool,
            _ => Kind::Value,
        },
        codes: vec![],
        text: Some(text.into()),
        any: matches!(shape, Shape::AnyNumber { .. } | Shape::AnyText(_)),
    }
}

/// Whether a boolean this expression yields can come from the data. The rule's own tests
/// count as 1 or 0 on a line without `bool`, but JSON true is never the number 1.
fn given(expr: &Expr, slots: &[bool]) -> bool {
    match expr {
        Expr::Slot(slot) => slots[*slot],
        Expr::If(parts) => parts[1..].iter().any(|x| given(x, slots)),
        Expr::Field(..) | Expr::Index(..) => true,
        _ => false,
    }
}

impl Line {
    /// True for a line with a named observation of its own.
    fn counts(&self) -> bool {
        self.observes() || matches!(self, Line::Check(_))
    }
    fn observes(&self) -> bool {
        matches!(self, Line::Out { .. } | Line::See { .. })
    }
}

impl Action {
    fn size(&self) -> u128 {
        self.params
            .iter()
            .fold(1, |n, p| n.saturating_mul(p.size()))
    }
}

impl Steps {
    fn choices(&self) -> u128 {
        self.actions
            .iter()
            .fold(0, |n, a| n.saturating_add(a.size()))
    }
    fn size(&self) -> u128 {
        shape::count(self.min, self.max, self.choices())
    }
    /// The action and its values for one digit of a sequence position.
    fn choice(&self, mut digit: u128) -> (&Action, Vec<Value>) {
        for action in &self.actions {
            let size = action.size();
            if digit < size {
                let mut values = vec![Value::Null; action.params.len()];
                for (value, shape) in values.iter_mut().zip(&action.params).rev() {
                    *value = shape.at(digit % shape.size());
                    digit /= shape.size();
                }
                return (action, values);
            }
            digit -= size;
        }
        unreachable!("positions are validated before use")
    }
    fn decode(&self, cell: i64) -> Vec<Call<'_>> {
        let base = self.choices();
        let (length, rest) = shape::length(self.min, self.max, base, cell as u128);
        let digits = shape::digits(length, base, rest);
        digits.into_iter().map(|digit| self.choice(digit)).collect()
    }
    fn find(&self, value: &Value) -> Option<i64> {
        let Value::List(steps) = value else {
            return None;
        };
        let mut digits = Vec::new();
        for step in steps.iter() {
            let Value::List(step) = step else { return None };
            let (name, values) = step.split_first()?;
            let mut before = 0;
            let action = self.actions.iter().find(|a| {
                let found = *name == Value::text(&a.name);
                before += if found { 0 } else { a.size() };
                found
            })?;
            if values.len() != action.params.len() {
                return None;
            }
            let mut at = 0;
            for (shape, value) in action.params.iter().zip(values) {
                at = at * shape.size() + shape.position_of(value)?;
            }
            digits.push(before + at);
        }
        if !(self.min as usize..=self.max as usize).contains(&digits.len()) {
            return None;
        }
        shape::position(self.min, self.choices(), &digits)?
            .try_into()
            .ok()
    }
    /// Simpler choices for one step: the same action with simpler values, then earlier actions.
    fn easier(&self, digit: u128) -> Vec<u128> {
        let mut before = 0;
        for action in &self.actions {
            let size = action.size();
            if digit < before + size {
                let at = digit - before;
                let mut out = Vec::new();
                let mut unit = 1;
                for shape in action.params.iter().rev() {
                    let own = at / unit % shape.size();
                    out.extend(shape.easier(own).iter().map(|&d| digit - (own - d) * unit));
                    unit *= shape.size();
                }
                return out;
            }
            before += size;
        }
        vec![]
    }
}

/// What an observation should be, or was, in a report.
#[derive(Debug)]
enum Shown {
    Value(Value),
    See(See),
    Error(String),
    Raised(String),
    Missing,
}

impl Shown {
    fn found(value: Option<&Value>) -> Self {
        value.map_or(Shown::Missing, |v| Shown::Value(v.clone()))
    }
    fn json(&self) -> Json {
        match self {
            Shown::Value(value) => value.shown(),
            Shown::See(kind) => json!({"$see": kind.name()}),
            Shown::Error(reason) => json!({"$error": reason}),
            Shown::Raised(detail) => Json::from(detail.as_str()),
            Shown::Missing => Json::from("(missing)"),
        }
    }
}

/// The result of running one body.
#[derive(Default)]
struct Outcome {
    /// The error the rule expects instead of a result.
    failure: Option<String>,
    /// The first observation that differs.
    difference: Option<usize>,
    expected: Vec<(usize, Shown)>,
    actual: Vec<(usize, Shown)>,
    /// The returned values that were compared.
    compared: Vec<Option<Value>>,
}

impl Outcome {
    fn differs(&mut self, at: usize) {
        self.difference.get_or_insert(at);
    }
}

struct Difference {
    at: usize,
    expected: Json,
    actual: Json,
}

/// One reply in canonical form, holding only what the rule observes.
fn raised(name: &str, out: &mut String) {
    out.push_str("{\"$raised\":");
    Value::text(name).write(out);
    out.push('}');
}

fn returned<'a>(values: impl Iterator<Item = Option<&'a Value>>, out: &mut String) {
    out.push('[');
    for (i, value) in values.enumerate() {
        if i != 0 {
            out.push(',');
        }
        match value {
            Some(value) => value.write(out),
            None => out.push_str("{\"$missing\":true}"),
        }
    }
    out.push(']');
}

fn trace(reply: &Reply, out: &mut String) {
    match reply {
        Reply::Raised { name, .. } => raised(name, out),
        Reply::Values(values) => returned(values.iter().copied(), out),
        Reply::Either { whole, .. } => returned([Some(*whole)].into_iter(), out),
    }
}

impl Body {
    fn named(&self, cells: &[(usize, Shown)]) -> Json {
        let cells = cells.iter();
        Json::Object(
            cells
                .map(|(i, v)| (self.names[*i].clone(), v.json()))
                .collect(),
        )
    }

    /// Run the lines against one reply, or with none to learn what the rule expects.
    fn run(&self, memory: &mut Memory, reply: Option<&Reply>) -> Result<Outcome> {
        let out = self.follow(memory, reply)?;
        memory.compared += match out.failure {
            Some(_) => 1,
            None => self.names.len() as u64,
        };
        Ok(out)
    }

    fn follow(&self, memory: &mut Memory, reply: Option<&Reply>) -> Result<Outcome> {
        let mut out = Outcome::default();
        let mut next = usize::from(self.fails);
        // Pick the value an observation reads. A lone record may stand for itself.
        let find = |at: usize, record: bool| match reply {
            Some(Reply::Values(values)) => values.get(at).copied(),
            Some(Reply::Either { whole, inner }) => {
                Some(Some(if record { *whole } else { *inner }))
            }
            _ => None,
        };
        for (line, step) in &self.lines {
            let at = |e: String| format!("line {line}: {e}");
            match step {
                Line::Fails(condition, name) => {
                    if memory.eval(condition).and_then(|v| truth(&v)).map_err(at)? {
                        out.failure = Some(name.clone());
                        return Ok(out);
                    }
                    continue;
                }
                Line::Let { slot, expr, seen } => {
                    memory.slots[*slot] = match memory.eval(expr) {
                        Ok(value) => value,
                        // Whatever reads this later cannot hold either.
                        Err(e) if *seen => Value::Unsupported(e.into()),
                        Err(e) => return Err(at(e)),
                    };
                    continue;
                }
                Line::Set(changes) => {
                    let new = changes.iter().map(|(_, expr)| memory.eval(expr));
                    let new = new.collect::<Result<Vec<_>>>().map_err(at)?;
                    for ((slot, _), value) in changes.iter().zip(new) {
                        memory.slots[*slot] = value;
                    }
                    continue;
                }
                Line::See { slot, kind } => {
                    out.expected.push((next, Shown::See(*kind)));
                    let Some(found) = find(out.compared.len(), matches!(kind, See::Json)) else {
                        // Nothing after an unknown value can be worked out.
                        return Ok(out);
                    };
                    let found = found.map(|v| v.settle(matches!(kind, See::Decimal(_))));
                    out.compared.push(found.clone());
                    out.actual.push((next, Shown::found(found.as_ref())));
                    if !found.as_ref().is_some_and(|v| kind.accepts(v)) {
                        out.differs(next);
                    }
                    let missing = || Value::Unsupported("missing".into());
                    memory.slots[*slot] = found.unwrap_or_else(missing);
                }
                Line::Out {
                    slot,
                    expr,
                    flag,
                    given,
                    seen,
                } => {
                    let wanted = memory.eval(expr).and_then(|value| match (&value, flag) {
                        (_, true) => truth(&value).map(Value::Bool),
                        (Value::Bool(b), false) if !given => Ok(Value::integer((*b).into())),
                        _ => Ok(value),
                    });
                    let record = matches!(wanted, Ok(Value::Record(_)));
                    // Marked text can stand for a decimal, but never for an integer.
                    let decimal = matches!(&wanted, Ok(Value::Number(n)) if n.places > 0);
                    let found = find(out.compared.len(), record)
                        .map(|found| found.map(|v| v.settle(decimal)));
                    if let Some(found) = &found {
                        out.compared.push(found.clone());
                        out.actual.push((next, Shown::found(found.as_ref())));
                    }
                    memory.slots[*slot] = match wanted {
                        Ok(wanted) => {
                            if found.is_some_and(|found| found.as_ref() != Some(&wanted)) {
                                out.differs(next);
                            }
                            out.expected.push((next, Shown::Value(wanted.clone())));
                            wanted
                        }
                        Err(e) if *seen => {
                            out.expected.push((next, Shown::Error(e.clone())));
                            out.differs(next);
                            Value::Unsupported(e.into())
                        }
                        Err(e) => return Err(at(e)),
                    };
                }
                Line::Check(expr) => {
                    out.expected.push((next, Shown::Value(Value::Bool(true))));
                    if !matches!(reply, None | Some(Reply::Raised { .. })) {
                        let held = memory.eval(expr).and_then(|v| truth(&v));
                        if held != Ok(true) {
                            out.differs(next);
                        }
                        let held = held.map_or_else(Shown::Error, |b| Shown::Value(Value::Bool(b)));
                        out.actual.push((next, held));
                    }
                }
            }
            next += 1;
        }
        Ok(out)
    }

    /// Compare one reply with the rule and add what was observed to the trace.
    fn judge(
        &self,
        memory: &mut Memory,
        raw: &Value,
        text: &mut String,
    ) -> Result<Option<Difference>> {
        let reply = Reply::read(raw, &self.returned)?;
        let mut found = self.run(memory, Some(&reply))?;
        if found.compared.len() == self.returned.len() {
            returned(found.compared.iter().map(Option::as_ref), text);
        } else {
            trace(&reply, text);
        }
        let error = |name: &str| (0, Shown::Value(Value::text(name)));
        let success = || (0, Shown::Value(Value::Null));
        let at = match (&reply, &found.failure) {
            (Reply::Raised { name, .. }, Some(wanted)) if name == wanted => return Ok(None),
            (Reply::Raised { name, message }, wanted) => {
                let detail = format!("raised {name}: {}", reply::stable(message));
                found.actual = vec![(0, Shown::Raised(detail))];
                match wanted {
                    Some(wanted) => found.expected = vec![error(wanted)],
                    None if self.fails => found.expected.insert(0, success()),
                    None => {}
                }
                0
            }
            (_, Some(wanted)) => {
                found.expected = vec![error(wanted)];
                found.actual = vec![success()];
                if let Reply::Values(values) = &reply {
                    let lines = self.lines.iter().map(|(_, l)| l).filter(|l| l.counts());
                    let places = lines.enumerate().filter(|(_, l)| l.observes());
                    let named = places.map(|(i, _)| i + usize::from(self.fails)).zip(values);
                    found
                        .actual
                        .extend(named.map(|(i, v)| (i, Shown::found(*v))));
                }
                0
            }
            (_, None) => {
                if self.fails {
                    found.expected.insert(0, success());
                    found.actual.insert(0, success());
                }
                match found.difference {
                    Some(at) => at,
                    None => return Ok(None),
                }
            }
        };
        let (expected, actual) = (self.named(&found.expected), self.named(&found.actual));
        Ok(Some(Difference {
            at: self.first + at,
            expected,
            actual,
        }))
    }

    /// What a correct application returns, when nothing it returns is unpredictable.
    fn expect(&self, memory: &mut Memory, text: &mut String) -> Result<Json> {
        let outcome = self.run(memory, None)?;
        if let Some(name) = outcome.failure {
            raised(&name, text);
            return Ok(json!({"error": name}));
        }
        let values = outcome.expected.iter().filter(|(i, _)| self.returns(*i));
        let values = values.map(|(_, shown)| match shown {
            Shown::Value(value) => Some(value),
            _ => None,
        });
        returned(values, text);
        let mut named = self.named(&outcome.expected);
        if self.fails {
            named["error"] = Json::Null;
        }
        Ok(named)
    }

    fn returns(&self, at: usize) -> bool {
        self.returned.contains(&self.names[at])
    }
}

impl Rich {
    /// Follow booleans of the data through every line. State can carry them between actions.
    fn trace_booleans(&mut self) {
        let mut slots = vec![false; self.slots];
        let actions = || self.steps.iter().flat_map(|s| &s.actions);
        let params = actions().flat_map(|a| a.slots.iter().copied().zip(&a.params));
        for (slot, shape) in self.shapes.iter().enumerate().chain(params) {
            slots[slot] = !matches!(shape, Shape::Bool);
        }
        loop {
            let before = slots.clone();
            for (_, line) in actions()
                .map(|a| &a.body)
                .chain([&self.body])
                .flat_map(|b| &b.lines)
            {
                match line {
                    Line::See { slot, .. } => slots[*slot] = true,
                    Line::Let { slot, expr, .. } => slots[*slot] |= given(expr, &slots),
                    Line::Out {
                        slot, expr, flag, ..
                    } => slots[*slot] |= !flag && given(expr, &slots),
                    Line::Set(changes) => {
                        for (slot, expr) in changes {
                            slots[*slot] |= given(expr, &slots);
                        }
                    }
                    _ => {}
                }
            }
            if slots == before {
                break;
            }
        }
        let bodies = self.steps.iter_mut().flat_map(|s| &mut s.actions);
        for (_, line) in bodies
            .map(|a| &mut a.body)
            .chain([&mut self.body])
            .flat_map(|b| &mut b.lines)
        {
            if let Line::Out {
                expr, given: found, ..
            } = line
            {
                *found = given(expr, &slots);
            }
        }
    }
    fn start(&self, memory: &mut Memory, row: &[i64]) {
        memory.reset(self.slots);
        // Inputs take the first slots, in order.
        for (slot, (shape, &cell)) in memory.slots.iter_mut().zip(self.shapes.iter().zip(row)) {
            *slot = shape.value(cell);
        }
    }
    /// The steps of the only caller, or of the first.
    fn plan<'a>(&'a self, row: &[i64]) -> Option<Vec<Call<'a>>> {
        let steps = self.steps.as_ref()?;
        Some(steps.decode(row[self.shapes.len()]))
    }
    fn enter(memory: &mut Memory, action: &Action, values: &[Value]) {
        for (slot, value) in action.slots.iter().zip(values) {
            memory.slots[*slot] = value.clone();
        }
    }
    pub fn sequence(&self) -> bool {
        self.steps.is_some()
    }
    /// True when some observation has no expected value.
    pub fn unpredictable(&self) -> bool {
        let bodies = self
            .steps
            .iter()
            .flat_map(|s| s.actions.iter().map(|a| &a.body));
        let mut lines = bodies.chain([&self.body]).flat_map(|b| &b.lines);
        lines.any(|(_, l)| matches!(l, Line::See { .. }))
    }
    /// The input values, with a sequence as a list of actions and their values.
    pub fn values(&self, row: &[i64]) -> Vec<Value> {
        let mut out: Vec<Value> = self
            .shapes
            .iter()
            .zip(row)
            .map(|(shape, &cell)| shape.value(cell))
            .collect();
        if let Some(steps) = &self.steps {
            let step = |(action, values): Call| {
                let name = Value::text(&action.name);
                Value::List([name].into_iter().chain(values).collect())
            };
            let calls = |&cell| Value::List(steps.decode(cell).into_iter().map(step).collect());
            out.extend(row[self.shapes.len()..].iter().map(calls));
        }
        out
    }
    /// Give every text of these rows a cell.
    fn learn<'a>(&mut self, rows: impl Iterator<Item = &'a [Value]> + Clone) {
        for (i, shape) in self.shapes.iter_mut().enumerate() {
            if let Shape::AnyText(texts) = shape {
                let named = rows.clone().filter_map(|row| match row.get(i) {
                    Some(Value::Text(text)) => Some(&**text),
                    _ => None,
                });
                texts.learn(&named.collect::<Vec<_>>());
            }
        }
    }
    fn find(&self, input: usize, value: &Value) -> Option<i64> {
        match self.shapes.get(input) {
            Some(shape) => shape.find(value),
            None => self.steps.as_ref().and_then(|s| s.find(value)),
        }
    }
    /// Cells for simpler values of one input, most drastic first.
    pub fn simpler(&self, input: usize, cell: i64) -> Vec<i64> {
        if let Some(shape) = self.shapes.get(input) {
            return shape.simpler(cell);
        }
        let Some(steps) = &self.steps else {
            return vec![];
        };
        let base = steps.choices();
        let (length, rest) = shape::length(steps.min, steps.max, base, cell as u128);
        let digits = shape::digits(length, base, rest);
        let found = shape::simpler(steps.min, &digits, |digit| steps.easier(digit));
        let found = found
            .iter()
            .filter_map(|d| shape::position(steps.min, base, d));
        found
            .filter_map(|at| i64::try_from(at).ok())
            .filter(|&at| at < cell)
            .collect()
    }
    pub fn sample(&self, input: usize, z: u64, mix: impl Fn(u64) -> u64) -> i64 {
        match (self.shapes.get(input), &self.steps) {
            (Some(shape), _) => shape.sample(z, mix),
            (None, Some(steps)) => shape::spread(steps.min, steps.max, steps.choices(), z, mix),
            (None, None) => 0,
        }
    }

    pub fn expect(&self, memory: &mut Memory, row: &[i64], text: &mut String) -> Result<Json> {
        self.start(memory, row);
        let Some(steps) = self.plan(row) else {
            return self.body.expect(memory, text);
        };
        self.body.run(memory, None)?;
        if let Some(threads) = &self.threads {
            return self.expect_threads(threads, memory, row, text);
        }
        self.expect_steps(memory, &steps, text)
    }

    fn expect_steps(&self, memory: &mut Memory, steps: &[Call], text: &mut String) -> Result<Json> {
        text.push('[');
        let mut out = Vec::with_capacity(steps.len());
        for (i, (action, values)) in steps.iter().enumerate() {
            if i != 0 {
                text.push(',');
            }
            Self::enter(memory, action, values);
            let step = action.body.expect(memory, text);
            out.push(step.map_err(|e| format!("step {}: {e}", i + 1))?);
        }
        text.push(']');
        Ok(Json::from(out))
    }

    /// The failure of an application that could not even start, so no step has a result.
    fn unstarted(&self, first: Option<&Call>, raw: &Value, text: &mut String) -> Option<Mismatch> {
        let Some(Value::Text(name)) = raw.get("$raised") else {
            return None;
        };
        raised(name, text);
        let action = first.map_or(&self.steps.as_ref()?.actions[0], |s| s.0);
        let message = match raw.get("message") {
            Some(Value::Text(message)) => reply::stable(message),
            _ => String::new(),
        };
        let found = Difference {
            at: action.body.first,
            expected: json!({"start": null}),
            actual: json!({"start": format!("raised {name}: {message}")}),
        };
        Some(Mismatch::new(found, None))
    }

    fn judge_one(
        &self,
        memory: &mut Memory,
        row: &[i64],
        raw: &Value,
        text: &mut String,
    ) -> Result<Option<Mismatch>> {
        self.start(memory, row);
        let Some(steps) = self.plan(row) else {
            let found = self.body.judge(memory, raw, text)?;
            return Ok(found.map(|d| Mismatch::new(d, None)));
        };
        if let Some(found) = self.unstarted(steps.first(), raw, text) {
            return Ok(Some(found));
        }
        let Value::List(replies) = raw else {
            return Err("a sequence reply needs a list with one entry for each step".into());
        };
        if replies.len() != steps.len() {
            return Err(format!(
                "returned {} steps, expected {}",
                replies.len(),
                steps.len()
            ));
        }
        self.body.run(memory, None)?;
        text.push('[');
        let mut first = None;
        for (i, ((action, values), raw)) in steps.iter().zip(replies.iter()).enumerate() {
            let at = |e| format!("step {}, {}: {e}", i + 1, action.name);
            if i != 0 {
                text.push(',');
            }
            if first.is_some() {
                // Later steps start from a state the application no longer shares.
                trace(&Reply::read(raw, &action.body.returned).map_err(at)?, text);
                continue;
            }
            Self::enter(memory, action, values);
            let found = action.body.judge(memory, raw, text).map_err(at)?;
            first = found.map(|d| Mismatch::new(d, Some((i as u32 + 1, &action.name))));
        }
        text.push(']');
        Ok(first)
    }

    /// Compare a whole row, in every order it reports.
    pub fn judge(
        &self,
        plan: &Plan,
        memory: &mut Memory,
        row: &[i64],
        raw: &Value,
    ) -> Result<Verdict> {
        let mut verdict = Verdict {
            trace: String::new(),
            mismatch: None,
            orders: 0,
            schedules: None,
        };
        if let Some(threads) = &self.threads {
            self.judge_threads(threads, memory, row, raw, &mut verdict)?;
            self.name_inputs(plan, row, &mut verdict);
            return Ok(verdict);
        }
        let orders = reply::orders(raw)?;
        for (order, raw) in orders {
            if let Some(order) = order {
                verdict.trace.push_str(if verdict.orders == 0 {
                    "order "
                } else {
                    "\norder "
                });
                Value::text(order).write(&mut verdict.trace);
                verdict.trace.push(' ');
                verdict.orders += 1;
            }
            let found = self.judge_one(memory, row, raw, &mut verdict.trace);
            let found = found.map_err(|e| match order {
                Some(order) => format!("order {order}: {e}"),
                None => e,
            })?;
            if let (None, Some(mut found)) = (&verdict.mismatch, found) {
                found.order = order.map(str::to_owned);
                verdict.mismatch = Some(found);
            }
        }
        self.name_inputs(plan, row, &mut verdict);
        Ok(verdict)
    }

    fn name_inputs(&self, plan: &Plan, row: &[i64], verdict: &mut Verdict) {
        if let Some(found) = &mut verdict.mismatch {
            let names = plan.inputs.iter().map(|d| d.name.clone());
            let values = self.values(row);
            let input = names.zip(values.iter().map(Value::shown));
            found.values["input"] = Json::Object(input.collect::<Map<_, _>>());
        }
    }
}

impl Mismatch {
    fn new(found: Difference, step: Option<(u32, &str)>) -> Self {
        Self {
            output: found.at,
            step: step.map(|s| s.0),
            action: step.map(|s| s.1.to_owned()),
            thread: None,
            order: None,
            values: json!({"input": {}, "expected": found.expected, "actual": found.actual}),
        }
    }
}
