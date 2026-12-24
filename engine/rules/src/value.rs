//! Exact JSON values. Numbers never pass through floating point.
use std::{cmp::Ordering, collections::BTreeMap, sync::Arc};

/// Deep enough for real documents and shallow enough for recursion.
const DEPTH: usize = 128;
const MAX_PLACES: u32 = 38;

/// A decimal with the places it was written with. Equality ignores spare zeros.
#[derive(Clone, Copy, Debug)]
pub struct Number {
    pub digits: i128,
    pub places: u32,
}

#[derive(Clone, Debug)]
pub enum Value {
    Null,
    Bool(bool),
    Number(Number),
    /// A number outside the exact range, kept in its one canonical spelling.
    Huge(Arc<str>),
    Text(Arc<str>),
    /// Text that is also a number, from a language with no exact decimal type.
    /// Settle it before any comparison, because it equals nothing.
    Marked(Arc<str>),
    List(Arc<[Value]>),
    Record(Arc<BTreeMap<String, Value>>),
    /// What the application returned but no JSON value can hold. Never equal to anything.
    Unsupported(Arc<str>),
}

impl Number {
    pub fn new(digits: i128, places: u32) -> Self {
        Self { digits, places }
    }
    pub fn integer(self) -> Option<i128> {
        let n = self.short();
        (n.places == 0).then_some(n.digits)
    }
    /// True when the number needs no more than this many places.
    pub fn fits(self, places: u32) -> bool {
        self.short().places <= places
    }
    fn short(mut self) -> Self {
        while self.places > 0 && self.digits % 10 == 0 {
            self.digits /= 10;
            self.places -= 1;
        }
        self
    }
    /// Write the same number with at least this many places.
    pub fn widen(self, places: u32) -> Option<Self> {
        let digits = 10_i128
            .checked_pow(places.checked_sub(self.places)?)?
            .checked_mul(self.digits)?;
        Some(Self { digits, places })
    }
    pub fn align(self, other: Self) -> Option<(i128, i128, u32)> {
        let places = self.places.max(other.places);
        Some((
            self.widen(places)?.digits,
            other.widen(places)?.digits,
            places,
        ))
    }
    pub fn compare(self, other: Self) -> Option<Ordering> {
        let (a, b, _) = self.short().align(other.short())?;
        Some(a.cmp(&b))
    }
    pub fn text(self) -> String {
        let digits = self.digits.unsigned_abs().to_string();
        let sign = if self.digits < 0 { "-" } else { "" };
        let places = self.places as usize;
        if places == 0 {
            return format!("{sign}{digits}");
        }
        let digits = format!("{digits:0>width$}", width = places + 1);
        let (whole, fraction) = digits.split_at(digits.len() - places);
        format!("{sign}{whole}.{fraction}")
    }
}

impl PartialEq for Number {
    fn eq(&self, other: &Self) -> bool {
        let (a, b) = (self.short(), other.short());
        (a.digits, a.places) == (b.digits, b.places)
    }
}

impl PartialEq for Value {
    fn eq(&self, other: &Self) -> bool {
        match (self, other) {
            (Value::Null, Value::Null) => true,
            (Value::Bool(a), Value::Bool(b)) => a == b,
            (Value::Number(a), Value::Number(b)) => a == b,
            (Value::Huge(a), Value::Huge(b)) | (Value::Text(a), Value::Text(b)) => a == b,
            (Value::List(a), Value::List(b)) => a == b,
            (Value::Record(a), Value::Record(b)) => a == b,
            _ => false,
        }
    }
}

/// Move the decimal point on the text. Every number has exactly one result.
struct Plain<'a> {
    sign: &'a str,
    digits: String,
    /// Digits before the decimal point. Negative for leading zeros after it.
    point: i64,
}

fn plain(text: &str) -> Option<Plain<'_>> {
    let (sign, rest) = text
        .strip_prefix('-')
        .map_or(("", text), |rest| ("-", rest));
    let (number, power) = rest.split_once(['e', 'E']).unwrap_or((rest, "0"));
    let (whole, fraction) = match number.split_once('.') {
        Some((_, "")) => return None,
        Some(parts) => parts,
        None => (number, ""),
    };
    let digits = |s: &str| s.bytes().all(|c| c.is_ascii_digit());
    let unsigned = power.strip_prefix(['+', '-']).unwrap_or(power);
    if whole.is_empty() || !digits(whole) || !digits(fraction) {
        return None;
    }
    if unsigned.is_empty() || !digits(unsigned) {
        return None;
    }
    let all = format!("{whole}{fraction}");
    let significant = all.trim_start_matches('0');
    if significant.is_empty() {
        return Some(Plain {
            sign: "",
            digits: String::new(),
            point: 0,
        });
    }
    // An exponent beyond this range cannot be written out. It stays a distinct number.
    let power = power.parse::<i32>().ok()?;
    let point = i64::from(power) + whole.len() as i64 - (all.len() - significant.len()) as i64;
    Some(Plain {
        sign,
        digits: significant.trim_end_matches('0').into(),
        point,
    })
}

/// Read a short plain number without allocating. Anything else takes the general path.
fn short(text: &str) -> Option<Number> {
    let digits = text.strip_prefix('-').unwrap_or(text);
    if !(1..=18).contains(&digits.len()) {
        return None;
    }
    let (mut value, mut point) = (0_i64, None);
    for (i, c) in digits.bytes().enumerate() {
        match c {
            b'0'..=b'9' => value = value * 10 + i64::from(c - b'0'),
            b'.' if point.is_none() && i > 0 && i + 1 < digits.len() => point = Some(i),
            _ => return None,
        }
    }
    let places = point.map_or(0, |at| digits.len() - at - 1) as u32;
    let sign = if digits.len() < text.len() { -1 } else { 1 };
    Some(Number::new(i128::from(value * sign), places))
}

/// Read a JSON number, or none when the text is not one or its exponent is out of range.
fn number(text: &str) -> Option<Value> {
    if let Some(number) = short(text) {
        return Some(Value::Number(number));
    }
    let Plain {
        sign,
        digits,
        point,
    } = plain(text)?;
    let places = (digits.len() as i64 - point).max(0);
    let zeros = (point - digits.len() as i64).max(0);
    if places <= i64::from(MAX_PLACES) && zeros <= 39 {
        let whole = format!("{sign}{digits}{:0<width$}", "", width = zeros as usize);
        let read = if digits.is_empty() {
            Some(0)
        } else {
            whole.parse().ok()
        };
        if let Some(value) = read {
            // Keep the written places, so 2.50 / 2 is exact to the penny.
            let short = Number::new(value, places as u32);
            let plain = !text.contains(['e', 'E']);
            let written = text.split_once('.').map_or(0, |(_, f)| f.len()) as u32;
            let kept = plain
                .then(|| short.widen(written.clamp(short.places, MAX_PLACES)))
                .flatten();
            return Some(Value::Number(kept.unwrap_or(short)));
        }
    }
    Some(Value::Huge(format!("{sign}0.{digits}e{point}").into()))
}

impl Value {
    /// Count a number's smallest declared unit. Excess precision is not representable.
    pub fn scaled(&self, places: u8) -> Option<i64> {
        match self {
            Value::Number(n) => {
                let n = n.short().widen(u32::from(places))?;
                n.digits.try_into().ok()
            }
            _ => None,
        }
    }
}

pub(super) fn scaled(text: &str, places: u8) -> Option<i64> {
    number(text)?.scaled(places)
}

struct Reader<'a> {
    text: &'a str,
    at: usize,
}

type Result<T> = std::result::Result<T, String>;

impl<'a> Reader<'a> {
    fn peek(&self) -> Option<u8> {
        self.text.as_bytes().get(self.at).copied()
    }
    fn space(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.at += 1;
        }
    }
    fn eat(&mut self, c: u8) -> bool {
        self.space();
        let found = self.peek() == Some(c);
        self.at += usize::from(found);
        found
    }
    fn invalid<T>(&self) -> Result<T> {
        Err(format!("invalid JSON value at byte {}", self.at + 1))
    }
    fn value(&mut self, depth: usize) -> Result<Value> {
        if depth > DEPTH {
            return Err("JSON nests too deeply".into());
        }
        self.space();
        match self.peek() {
            Some(b'"') => self.text(),
            Some(b'[') => {
                self.at += 1;
                let mut items = Vec::new();
                if !self.eat(b']') {
                    loop {
                        items.push(self.value(depth + 1)?);
                        if self.eat(b']') {
                            break;
                        }
                        if !self.eat(b',') {
                            return self.invalid();
                        }
                    }
                }
                Ok(Value::List(items.into()))
            }
            Some(b'{') => self.record(depth),
            Some(b'-' | b'0'..=b'9') => self.number(),
            _ => {
                for (word, value) in [
                    ("null", Value::Null),
                    ("true", Value::Bool(true)),
                    ("false", Value::Bool(false)),
                ] {
                    if self.text[self.at..].starts_with(word) {
                        self.at += word.len();
                        return Ok(value);
                    }
                }
                self.invalid()
            }
        }
    }
    fn record(&mut self, depth: usize) -> Result<Value> {
        self.at += 1;
        let (first, mut broken) = (self.at - 1, false);
        let mut fields = BTreeMap::new();
        if !self.eat(b'}') {
            loop {
                self.space();
                if self.peek() != Some(b'"') {
                    return self.invalid();
                }
                let start = self.at;
                let name = match self.text()? {
                    Value::Text(name) => name.to_string(),
                    // A name that no text can hold is not the same as its spelling.
                    _ => {
                        broken = true;
                        self.text[start..self.at].to_string()
                    }
                };
                if !self.eat(b':') {
                    return self.invalid();
                }
                let value = self.value(depth + 1)?;
                if fields.insert(name.clone(), value).is_some() {
                    return Err(format!("JSON object repeats the name {name:?}"));
                }
                if self.eat(b'}') {
                    break;
                }
                if !self.eat(b',') {
                    return self.invalid();
                }
            }
        }
        if broken {
            return Ok(Value::Unsupported(self.text[first..self.at].into()));
        }
        if let (1, Some((name, Value::Text(text)))) = (fields.len(), fields.iter().next()) {
            match name.as_str() {
                "$decimal" => {
                    if let Some(value) = number(text) {
                        return Ok(value);
                    }
                }
                "$text" => return Ok(Value::Marked(text.clone())),
                "$unsupported" => return Ok(Value::Unsupported(text.clone())),
                _ => {}
            }
        }
        Ok(Value::Record(fields.into()))
    }
    fn number(&mut self) -> Result<Value> {
        let start = self.at;
        while matches!(
            self.peek(),
            Some(b'0'..=b'9' | b'+' | b'-' | b'.' | b'e' | b'E')
        ) {
            self.at += 1;
        }
        let text = &self.text[start..self.at];
        let whole = text.trim_start_matches('-');
        // JSON has no leading zeros. `plain` checks everything else.
        if whole.len() > 1 && whole.starts_with('0') && whole.as_bytes()[1].is_ascii_digit() {
            return self.invalid();
        }
        match number(text) {
            Some(value) => Ok(value),
            // Valid JSON whose exponent has more digits than any number needs.
            None if serde_json::from_str::<serde_json::Number>(text).is_ok() => {
                Ok(Value::Unsupported(text.into()))
            }
            None => self.invalid(),
        }
    }
    fn text(&mut self) -> Result<Value> {
        let start = self.at;
        self.at += 1;
        let mut escaped = false;
        loop {
            match self.peek() {
                None | Some(0..=0x1f) => return self.invalid(),
                Some(b'"') => break,
                Some(b'\\') => {
                    escaped = true;
                    self.at += 1;
                    if self.peek().is_none() {
                        return self.invalid();
                    }
                }
                _ => {}
            }
            self.at += 1;
        }
        self.at += 1;
        let raw = &self.text[start..self.at];
        if !escaped {
            return Ok(Value::Text(raw[1..raw.len() - 1].into()));
        }
        if let Ok(text) = serde_json::from_str::<String>(raw) {
            return Ok(Value::Text(text.into()));
        }
        // JSON can spell half of a surrogate pair, which no Unicode text can hold.
        match serde_json::from_str::<&serde_json::value::RawValue>(raw) {
            Ok(_) => Ok(Value::Unsupported(raw.into())),
            Err(_) => self.invalid(),
        }
    }
}

fn quote(text: &str, out: &mut String) {
    out.push('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\0'..='\x1f' => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
}

impl Value {
    pub fn text(text: &str) -> Self {
        Value::Text(text.into())
    }
    pub fn integer(value: i128) -> Self {
        Value::Number(Number::new(value, 0))
    }
    /// Read exactly one JSON value.
    pub fn read(text: &str) -> Result<Self> {
        let (value, rest) = Self::prefix(text)?;
        if !rest.is_empty() {
            return Err("unexpected text after a JSON value".into());
        }
        Ok(value)
    }
    /// Read one JSON value from the start of the text and return what follows it.
    pub fn prefix(text: &str) -> Result<(Self, &str)> {
        let mut reader = Reader { text, at: 0 };
        let value = reader.value(0)?;
        reader.space();
        Ok((value, &text[reader.at..]))
    }
    /// The one spelling of a value: sorted names, and numbers without spare zeros.
    pub fn write(&self, out: &mut String) {
        self.spell(out, false);
    }
    /// The same value with decimals as declared, such as 2.50, for the application to read.
    pub fn send(&self, out: &mut String) {
        self.spell(out, true);
    }
    fn spell(&self, out: &mut String, places: bool) {
        match self {
            Value::Number(n) if places => out.push_str(&n.text()),
            Value::Null => out.push_str("null"),
            Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Value::Number(n) => out.push_str(&n.short().text()),
            Value::Huge(text) => out.push_str(text),
            Value::Text(text) | Value::Marked(text) => quote(text, out),
            Value::List(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    if i != 0 {
                        out.push(',');
                    }
                    item.spell(out, places);
                }
                out.push(']');
            }
            Value::Record(fields) => {
                out.push('{');
                for (i, (name, value)) in fields.iter().enumerate() {
                    if i != 0 {
                        out.push(',');
                    }
                    quote(name, out);
                    out.push(':');
                    value.spell(out, places);
                }
                out.push('}');
            }
            Value::Unsupported(text) => {
                out.push_str("{\"$unsupported\":");
                quote(text, out);
                out.push('}');
            }
        }
    }
    pub fn canonical(&self) -> String {
        let mut out = String::new();
        self.write(&mut out);
        out
    }
    /// Show a value in a report. A long number is quoted, because many readers would round it.
    pub fn shown(&self) -> serde_json::Value {
        use serde_json::{json, Value as Json};
        match self {
            Value::Null => Json::Null,
            Value::Bool(b) => Json::Bool(*b),
            Value::Number(_) | Value::Huge(_) => {
                let text = self.canonical();
                let digits = text.bytes().filter(u8::is_ascii_digit).count();
                if digits <= 15 {
                    serde_json::from_str(&text).unwrap_or_else(|_| json!({"$decimal": text}))
                } else {
                    json!({"$decimal": text})
                }
            }
            Value::Text(text) | Value::Marked(text) => Json::from(&**text),
            Value::List(items) => items.iter().map(Value::shown).collect(),
            Value::Record(fields) => fields.iter().map(|(k, v)| (k.clone(), v.shown())).collect(),
            Value::Unsupported(text) => json!({"$unsupported": &**text}),
        }
    }
    /// Roughly how much work a function does with this value.
    pub(super) fn cost(&self) -> usize {
        match self {
            Value::Text(text) => text.len() / 16,
            Value::List(items) => items.len(),
            _ => 0,
        }
    }
    pub fn get(&self, name: &str) -> Option<&Value> {
        match self {
            Value::Record(fields) => fields.get(name),
            _ => None,
        }
    }
    fn marked(&self) -> bool {
        match self {
            Value::Marked(_) => true,
            Value::List(items) => items.iter().any(Value::marked),
            Value::Record(fields) => fields.values().any(Value::marked),
            _ => false,
        }
    }
    /// Read marked text as the exact decimal the rule wants, or as plain text. Inside a list or
    /// record it is always text, or `!=` would hold for text that is the same.
    pub fn settle(&self, decimal: bool) -> Value {
        match self {
            Value::List(items) if self.marked() => {
                Value::List(items.iter().map(|v| v.settle(false)).collect())
            }
            Value::Record(fields) if self.marked() => {
                let plain = |(k, v): (&String, &Value)| (k.clone(), v.settle(false));
                Value::Record(Arc::new(fields.iter().map(plain).collect()))
            }
            Value::Marked(text) => decimal
                .then(|| number(text))
                .flatten()
                .unwrap_or_else(|| Value::Text(text.clone())),
            other => other.clone(),
        }
    }
    /// True when any part is something no JSON value can hold.
    pub fn unsupported(&self) -> bool {
        match self {
            Value::Unsupported(_) => true,
            Value::List(items) => items.iter().any(Value::unsupported),
            Value::Record(fields) => fields.values().any(Value::unsupported),
            _ => false,
        }
    }
    /// Name the type in an error message.
    pub fn describe(&self) -> &'static str {
        match self {
            Value::Null => "null",
            Value::Bool(_) => "true or false",
            Value::Number(_) | Value::Huge(_) => "a number",
            Value::Text(_) | Value::Marked(_) => "text",
            Value::List(_) => "a list",
            Value::Record(_) => "a record",
            Value::Unsupported(_) => "an unsupported value",
        }
    }
}

/// The one spelling of a JSON value.
pub fn canonical(text: &str) -> Result<String> {
    Value::read(text).map(|value| value.canonical())
}
