//! Compile one portable scenario and evaluate outcomes independently of a worker.
mod compile;
mod domain;
mod eval;
mod expr;
mod generate;
mod judge;
mod kind;
pub mod reply;
mod rich;
mod shape;
mod syntax;
mod value;
mod vm;

pub use domain::{Enumeration, MAX_ROWS};
pub use judge::Judge;
pub use kind::Kind;
pub use rich::{Mismatch, Schedules, Tried, Verdict};
use serde::Serialize;
use std::collections::{BTreeMap, HashMap};
pub use value::{canonical, Value};
pub use vm::Evaluator;
use vm::Instruction;

#[derive(Clone, Debug, Serialize)]
pub struct Domain {
    pub name: String,
    pub lo: i64,
    pub hi: i64,
    pub examples: Vec<i64>,
    #[serde(skip_serializing_if = "Kind::is_int")]
    pub kind: Kind,
    /// Symbols for a finite list of JSON values. The input itself is a position in this list.
    #[serde(skip)]
    codes: Vec<i64>,
    /// The domain as the rule wrote it, when its cells are only positions.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    /// True when the values cannot be listed, so a run only samples them.
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub any: bool,
}

#[derive(Clone, Debug, Serialize)]
pub struct Field {
    pub name: String,
    pub line: usize,
    pub expression: String,
    pub description: String,
    pub output: bool,
}

#[derive(Clone, Debug)]
struct Output {
    field: usize,
    slot: usize,
    kind: Kind,
}

/// Immutable, dependency-ordered instructions and their original source locations.
#[derive(Clone, Debug, Serialize)]
pub struct Plan {
    name: String,
    inputs: Vec<Domain>,
    fields: Vec<Field>,
    pinned: Vec<Vec<i64>>,
    #[serde(skip)]
    outputs: Vec<Output>,
    #[serde(skip)]
    code: Vec<Instruction>,
    #[serde(skip)]
    literals: BTreeMap<(Kind, i64), usize>,
    #[serde(skip)]
    registers: usize,
    /// The value kind held by each register.
    #[serde(skip)]
    kinds: Vec<Kind>,
    /// Canonical JSON for every text, null or structured value the contract mentions.
    #[serde(skip)]
    symbols: Vec<String>,
    #[serde(skip)]
    lookup: HashMap<String, i64>,
    #[serde(skip)]
    fails: bool,
    /// Present when the rule needs values that no 64-bit cell can hold.
    #[serde(skip)]
    rich: Option<rich::Rich>,
}

impl Plan {
    pub fn name(&self) -> &str {
        &self.name
    }
    pub fn inputs(&self) -> &[Domain] {
        &self.inputs
    }
    pub fn outputs(&self) -> impl ExactSizeIterator<Item = &Field> {
        self.outputs.iter().map(|out| &self.fields[out.field])
    }
    pub fn output_kinds(&self) -> impl ExactSizeIterator<Item = Kind> + '_ {
        self.outputs.iter().map(|out| out.kind)
    }
    /// True when the first observation names the expected failure.
    pub fn fails(&self) -> bool {
        self.fails
    }
    /// Typed contracts carry JSON values. Plain integer contracts can use binary frames.
    pub fn typed(&self) -> bool {
        self.fails
            || self.rich.is_some()
            || self.inputs.iter().any(|d| d.kind != Kind::Int)
            || self.outputs.iter().any(|o| o.kind != Kind::Int)
    }
    pub fn symbol(&self, code: i64) -> Option<&str> {
        self.symbols
            .get(usize::try_from(code).ok()?)
            .map(String::as_str)
    }
    pub fn code(&self, text: &str) -> Option<i64> {
        self.lookup.get(text).copied()
    }
    /// Canonical JSON for one position in a listed domain.
    pub fn choice(&self, input: usize, position: i64) -> Option<&str> {
        let codes = &self.inputs.get(input)?.codes;
        self.symbol(*codes.get(usize::try_from(position).ok()?)?)
    }
    pub fn fields(&self) -> &[Field] {
        &self.fields
    }
    pub fn pins(&self) -> &[Vec<i64>] {
        &self.pinned
    }
    /// Evaluate cells. A rule over values needs `Judge` instead.
    pub fn evaluator(&self) -> Evaluator<'_> {
        assert!(self.rich.is_none(), "a rule over values has no cells");
        Evaluator::new(self)
    }
    pub fn evaluate(&self, input: &[i64]) -> Result<Vec<i64>, String> {
        self.evaluator().evaluate(input).map(<[i64]>::to_vec)
    }
    pub fn validate(&self, input: &[i64]) -> Result<(), String> {
        if input.len() != self.inputs.len() {
            return Err(format!(
                "expected {} inputs, got {}",
                self.inputs.len(),
                input.len()
            ));
        }
        for (d, v) in self.inputs.iter().zip(input) {
            if !(d.lo..=d.hi).contains(v) {
                return Err(format!("{} value {v} outside {}..{}", d.name, d.lo, d.hi));
            }
        }
        Ok(())
    }
}
