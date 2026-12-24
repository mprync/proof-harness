//! Values keep one checked 64-bit cell inside the engine, whatever JSON the application uses.
use crate::{value, Plan, Value};
use serde::Serialize;

/// Decimals are scaled integers, so money never passes through floating point.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    Int,
    Bool,
    Decimal(u8),
    /// Text, null, or a structured JSON value named by the contract.
    Value,
}

pub(super) const MAX_PLACES: u8 = 18;

impl Kind {
    pub(super) fn is_int(&self) -> bool {
        *self == Kind::Int
    }
    pub(super) fn places(self) -> Option<u8> {
        match self {
            Kind::Int | Kind::Bool => Some(0),
            Kind::Decimal(n) => Some(n),
            Kind::Value => None,
        }
    }
    pub(super) fn decimal(places: u8) -> Self {
        if places == 0 {
            Kind::Int
        } else {
            Kind::Decimal(places)
        }
    }
    /// Read a number exactly, with or without an exponent. Excess precision is not representable.
    pub fn scaled(self, text: &str) -> Option<i64> {
        value::scaled(text, self.places()?)
    }
    /// Write the exact decimal, including trailing zeros.
    pub fn number(self, value: i64) -> String {
        let places = usize::from(self.places().unwrap_or(0));
        if places == 0 {
            return value.to_string();
        }
        let sign = if value < 0 { "-" } else { "" };
        let digits = format!("{:0>width$}", value.unsigned_abs(), width = places + 1);
        let (whole, fraction) = digits.split_at(digits.len() - places);
        format!("{sign}{whole}.{fraction}")
    }
}

/// Read one JSON value the rule mentions from the start of the text.
pub(super) fn json(text: &str) -> Result<(Value, &str), String> {
    let (value, rest) = Value::prefix(text)?;
    if value.unsupported() {
        return Err("a rule cannot name an unsupported value".into());
    }
    Ok((value, rest))
}

/// Remove a trailing comment. A quoted `#` belongs to its value.
pub(super) fn comment(line: &str) -> (&str, &str) {
    let (mut quoted, mut escaped) = (false, false);
    for (at, c) in line.bytes().enumerate() {
        match c {
            _ if escaped => escaped = false,
            b'\\' if quoted => escaped = true,
            b'"' => quoted = !quoted,
            b'#' if !quoted => return (&line[..at], &line[at + 1..]),
            _ => {}
        }
    }
    (line, "")
}

impl Plan {
    pub(super) fn intern(&mut self, text: String) -> i64 {
        let next = self.symbols.len() as i64;
        *self.lookup.entry(text).or_insert_with_key(|key| {
            self.symbols.push(key.clone());
            next
        })
    }
    /// Read a complete input row using each input's own notation.
    pub(super) fn cells(&self, mut rest: &str) -> Result<Vec<i64>, String> {
        let mut row = Vec::with_capacity(self.inputs.len());
        for d in &self.inputs {
            if rest.is_empty() {
                break; // Validation reports the missing width.
            }
            if d.kind == Kind::Value {
                let (value, tail) = json(rest)?;
                let text = value.canonical();
                let position = self
                    .code(&text)
                    .and_then(|code| d.codes.iter().position(|&c| c == code))
                    .ok_or_else(|| format!("{} does not list {text}", d.name))?;
                row.push(position as i64);
                rest = tail;
                continue;
            }
            let end = rest.find(char::is_whitespace).unwrap_or(rest.len());
            let word = &rest[..end];
            row.push(match (d.kind, word) {
                (Kind::Bool, "true") => 1,
                (Kind::Bool, "false") => 0,
                (kind, _) => kind
                    .scaled(word)
                    .ok_or_else(|| format!("invalid value {word:?} for {}", d.name))?,
            });
            rest = rest[end..].trim_start();
        }
        if !rest.is_empty() {
            return Err(format!("unexpected value {rest:?}"));
        }
        Ok(row)
    }
}
