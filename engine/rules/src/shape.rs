//! Input domains whose members are generated. Every member has one position, shortest first.
use crate::{
    kind::{self, Kind, MAX_PLACES},
    value::Number,
    Value,
};
use std::collections::HashSet;

/// Positions fit a signed cell. A larger domain is refused by `prove` and sampled up to here.
const LIMIT: u128 = i64::MAX as u128;

#[derive(Clone, Debug)]
pub enum Shape {
    Int {
        lo: i64,
        hi: i64,
    },
    Decimal {
        places: u8,
        lo: i64,
        hi: i64,
    },
    Bool,
    Listed(Vec<Value>),
    List {
        min: u32,
        max: u32,
        item: Box<Shape>,
    },
    Text {
        min: u32,
        max: u32,
        alphabet: Vec<char>,
    },
    /// Any whole number or decimal a signed 64-bit cell can hold, or up to `most` cells either side of zero.
    AnyNumber {
        places: u8,
        most: i64,
    },
    /// Short text over varied characters, then the texts a run or a `case` names, then the awkward values.
    AnyText(Texts),
}

/// The texts that short varied characters cannot spell, and the characters they add.
#[derive(Clone, Debug)]
pub struct Texts {
    letters: Vec<char>,
    known: Vec<String>,
}

impl Texts {
    /// Every text of ten characters from this many letters still has a position.
    const LETTERS: usize = 78;

    pub fn new() -> Self {
        Self {
            letters: VARIED.chars().collect(),
            known: vec![],
        }
    }
    /// Positions of short text depend on the letters, so name every text before using a cell.
    pub fn learn(&mut self, texts: &[&str]) {
        for letter in texts.iter().flat_map(|text| text.chars()) {
            if self.letters.len() < Self::LETTERS && !self.letters.contains(&letter) {
                self.letters.push(letter);
            }
        }
        for text in texts {
            if self.find(text).is_none() {
                self.known.push((*text).into());
            }
        }
    }
    fn first(&self) -> i64 {
        LIMIT as i64 - awkward() as i64 - self.known.len() as i64
    }
    fn short(&self, max: u32) -> Shape {
        Shape::Text {
            min: 0,
            max,
            alphabet: self.letters.clone(),
        }
    }
    fn find(&self, text: &str) -> Option<i64> {
        let last = LIMIT as i64 - awkward() as i64;
        if let Some(at) = AWKWARD.iter().position(|&a| a == text) {
            return Some(last + at as i64);
        }
        let long = LONG.iter().position(|&n| n == text.len());
        if let Some(at) = long.filter(|_| text.bytes().all(|b| b == b'x')) {
            return Some(last + (AWKWARD.len() + at) as i64);
        }
        if let Some(at) = self.known.iter().position(|known| known == text) {
            return Some(last - 1 - at as i64);
        }
        self.short(30)
            .find(&Value::text(text))
            .filter(|&cell| cell < self.first())
    }
    fn value(&self, cell: i64) -> Value {
        let last = LIMIT as i64 - awkward() as i64;
        if cell < self.first() {
            return self.short(30).value(cell);
        }
        if cell < last {
            return Value::text(&self.known[(last - 1 - cell) as usize]);
        }
        let at = (cell - last) as usize;
        match AWKWARD.get(at) {
            Some(text) => Value::text(text),
            None => Value::Text("x".repeat(LONG[at - AWKWARD.len()]).into()),
        }
    }
    /// Both ends of a long text, and every simpler form of a short one.
    fn simpler(&self, cell: i64) -> Vec<i64> {
        let Value::Text(text) = self.value(cell) else {
            return vec![];
        };
        let letters: Vec<char> = text.chars().collect();
        // Ten characters always fit below the known texts.
        let ends = [
            letters.iter().take(10).collect::<String>(),
            letters.iter().rev().take(10).rev().collect(),
        ];
        let short = self.short(30);
        let mut found: Vec<i64> = ends
            .iter()
            .filter_map(|end| short.find(&Value::text(end)))
            .collect();
        if letters.len() <= 10 {
            found.extend(found.clone().iter().flat_map(|&c| short.simpler(c)));
        }
        found.push(0);
        found
    }
}

/// Steps from a cell to the simplest one: all the way, then half, a quarter and so on down to one.
fn closer(cell: i64, closest: i64) -> impl Iterator<Item = i64> {
    let away = i128::from(cell) - i128::from(closest);
    std::iter::successors(Some(away), |step| Some(step / 2))
        .take_while(|&step| step != 0)
        .map(move |step| (i128::from(cell) - step) as i64)
}

/// Text that commonly breaks parsers, encoders, queries and layouts.
const AWKWARD: [&str; 17] = [
    " ",
    "  padded  ",
    "\t",
    "line\nbreak",
    "\r\n",
    "\0",
    "\"quoted\"",
    "it's",
    "back\\slash",
    "'; DROP TABLE users; --",
    "<script>alert(1)</script>",
    "%s %d {0} ${x}",
    "null",
    "-1",
    "e\u{301}",
    "\u{202e}abc",
    "👩‍👩‍👧 ẞ İ ﬁ",
];
/// Beyond the common length limits of 255, 1,000 and 4,000 characters.
const LONG: [usize; 3] = [256, 1001, 4001];
const VARIED: &str = "aZ09 _-.,;:/\\'\"%&<>{}[]()+=*#@!?|~^$`\n\tbcdexéßñøİıπЖ中文あ한ا👍\u{200b}";

fn awkward() -> usize {
    AWKWARD.len() + LONG.len()
}

pub(super) fn count(min: u32, max: u32, base: u128) -> u128 {
    let mut total = 0_u128;
    for length in min..=max {
        let more = base.checked_pow(length).unwrap_or(u128::MAX);
        total = total.saturating_add(more);
        if total > LIMIT {
            break;
        }
    }
    total
}

/// Find the length at a position, and the position among members of that length.
pub(super) fn length(min: u32, max: u32, base: u128, mut position: u128) -> (u32, u128) {
    for length in min..max {
        let size = base.checked_pow(length).unwrap_or(u128::MAX);
        if position < size {
            return (length, position);
        }
        position -= size;
    }
    (max, position)
}

/// Digits of a position, most significant first, so the last item changes fastest.
pub(super) fn digits(length: u32, base: u128, mut position: u128) -> Vec<u128> {
    let mut out = vec![0; length as usize];
    for digit in out.iter_mut().rev() {
        *digit = position % base;
        position /= base;
    }
    out
}

pub(super) fn position(min: u32, base: u128, digits: &[u128]) -> Option<u128> {
    let shorter = count(min, (digits.len() as u32).saturating_sub(1), base);
    let shorter = if digits.len() as u32 > min {
        shorter
    } else {
        0
    };
    let mut at = 0_u128;
    for &digit in digits {
        at = at.checked_mul(base)?.checked_add(digit)?;
    }
    at.checked_add(shorter)
}

/// Simpler sequences of digits: shorter first, then one simpler item at a time.
pub(super) fn simpler(
    min: u32,
    digits: &[u128],
    item: impl Fn(u128) -> Vec<u128>,
) -> Vec<Vec<u128>> {
    let mut out = Vec::new();
    let n = digits.len();
    let mut size = n;
    while size > 0 {
        for start in (0..n).step_by(size) {
            let end = (start + size).min(n);
            if n - (end - start) >= min as usize {
                out.push([&digits[..start], &digits[end..]].concat());
            }
        }
        size /= 2;
    }
    for (i, &digit) in digits.iter().enumerate() {
        for value in item(digit) {
            let mut next = digits.to_vec();
            next[i] = value;
            out.push(next);
        }
    }
    out
}

/// Choose a position from random bits. Every length is equally likely.
pub(super) fn spread(min: u32, max: u32, base: u128, z: u64, mix: impl Fn(u64) -> u64) -> i64 {
    let upto = |n: u32| count(min, n, base).min(LIMIT);
    let top = (min..=max).find(|&n| upto(n) == LIMIT).unwrap_or(max);
    let length = min + (z % u64::from(top - min + 1)) as u32;
    let start = if length == min { 0 } else { upto(length - 1) };
    let width = (upto(length) - start).max(1);
    (start + u128::from(mix(z)) % width).min(LIMIT - 1) as i64
}

impl Shape {
    /// The number of members, saturating far above the exhaustive limit.
    pub fn size(&self) -> u128 {
        match self {
            Shape::Int { lo, hi } | Shape::Decimal { lo, hi, .. } => hi.abs_diff(*lo) as u128 + 1,
            Shape::Bool => 2,
            Shape::Listed(values) => values.len() as u128,
            Shape::List { min, max, item } => count(*min, *max, item.size()),
            Shape::Text { min, max, alphabet } => count(*min, *max, alphabet.len() as u128),
            Shape::AnyNumber { .. } => {
                let (lo, hi) = self.cells();
                u128::from(hi.abs_diff(lo)) + 1
            }
            Shape::AnyText(_) => LIMIT,
        }
    }
    /// Range of cells that select a member. Integers are their own cells.
    pub fn cells(&self) -> (i64, i64) {
        match self {
            Shape::Int { lo, hi } | Shape::Decimal { lo, hi, .. } => (*lo, *hi),
            Shape::AnyNumber { most: i64::MAX, .. } => (i64::MIN, i64::MAX),
            Shape::AnyNumber { most, .. } => (-most, *most),
            _ => (0, (self.size().min(LIMIT) - 1) as i64),
        }
    }
    /// Keep a number that cannot be listed within what a language holds exactly.
    pub fn limit(&mut self, largest: i64) {
        if let Shape::AnyNumber { places, most } = self {
            // Binary fractions keep every number of 15 digits.
            let fraction = if *places > 0 && largest < i64::MAX {
                999_999_999_999_999
            } else {
                i64::MAX
            };
            *most = largest.min(fraction);
        }
    }
    fn cell(&self, position: u128) -> i64 {
        (i128::from(self.cells().0) + position as i128) as i64
    }
    /// The member at a position counted from zero.
    pub fn at(&self, position: u128) -> Value {
        self.value(self.cell(position))
    }
    pub fn position_of(&self, value: &Value) -> Option<u128> {
        let cell = i128::from(self.find(value)?);
        Some((cell - i128::from(self.cells().0)) as u128)
    }
    /// Lower positions worth trying for an item of a list or a step.
    pub fn easier(&self, at: u128) -> Vec<u128> {
        let nested = match self {
            Shape::List { .. } | Shape::Text { .. } => self.simpler(at as i64),
            _ => vec![],
        };
        let nested = nested.into_iter().map(|cell| cell as u128);
        // Positions only fall, so shrinking always ends.
        nested
            .chain([0, at / 2, at.saturating_sub(1)])
            .filter(|&next| next < at)
            .collect()
    }
    pub fn value(&self, cell: i64) -> Value {
        match self {
            Shape::Int { .. } => Value::integer(cell.into()),
            Shape::Decimal { places, .. } | Shape::AnyNumber { places, .. } => {
                Value::Number(Number::new(cell.into(), (*places).into()))
            }
            Shape::Bool => Value::Bool(cell != 0),
            Shape::Listed(values) => values[cell as usize].clone(),
            Shape::List { min, max, item } => {
                let base = item.size();
                let (length, rest) = length(*min, *max, base, cell as u128);
                let items = digits(length, base, rest);
                Value::List(items.iter().map(|&at| item.at(at)).collect())
            }
            Shape::Text { min, max, alphabet } => {
                let base = alphabet.len() as u128;
                let (length, rest) = length(*min, *max, base, cell as u128);
                let text: String = digits(length, base, rest)
                    .iter()
                    .map(|&at| alphabet[at as usize])
                    .collect();
                Value::Text(text.into())
            }
            Shape::AnyText(texts) => texts.value(cell),
        }
    }
    /// Boundary and awkward members that a sample must always visit.
    pub fn awkward(&self) -> Vec<i64> {
        match self {
            Shape::AnyText(_) => {
                let last = LIMIT as i64;
                let long = last - awkward() as i64..last;
                // Empty text and one ordinary character come first.
                [0, 1].into_iter().chain(long).collect()
            }
            Shape::AnyNumber { places, .. } => {
                let (lo, hi) = self.cells();
                let unit = 10_i64.pow((*places).into());
                let mut out: Vec<i64> = vec![0, 1, -1, unit, -unit, unit / 2, -unit / 2];
                for bits in [7, 8, 15, 16, 31, 32, 53] {
                    let edge = 1_i64 << bits;
                    for near in [edge - 1, edge, edge + 1] {
                        // Test the boundary both as the value and as its smallest units.
                        out.extend([near, -near]);
                        out.extend(near.checked_mul(unit).into_iter().flat_map(|n| [n, -n]));
                    }
                }
                out.extend([hi, lo]);
                let mut seen = HashSet::new();
                out.retain(|&n| (lo..=hi).contains(&n) && seen.insert(n));
                out
            }
            _ => vec![],
        }
    }
    /// The cell for a listed or written value, when the domain has it.
    pub fn find(&self, value: &Value) -> Option<i64> {
        match (self, value) {
            (Shape::Int { lo, hi }, value) => value.scaled(0).filter(|n| (lo..=hi).contains(&n)),
            (Shape::Decimal { places, lo, hi }, value) => {
                value.scaled(*places).filter(|n| (lo..=hi).contains(&n))
            }
            (Shape::AnyNumber { places, .. }, value) => {
                let (lo, hi) = self.cells();
                value.scaled(*places).filter(|n| (lo..=hi).contains(n))
            }
            (Shape::Bool, Value::Bool(b)) => Some((*b).into()),
            (Shape::Listed(values), value) => {
                values.iter().position(|v| v == value).map(|at| at as i64)
            }
            (Shape::List { min, max, item }, Value::List(items)) => {
                if !(*min as usize..=*max as usize).contains(&items.len()) {
                    return None;
                }
                let found = items.iter().map(|v| item.position_of(v));
                let digits = found.collect::<Option<Vec<_>>>()?;
                position(*min, item.size(), &digits)?.try_into().ok()
            }
            (Shape::Text { min, max, alphabet }, Value::Text(text)) => {
                let digits = text
                    .chars()
                    .map(|c| alphabet.iter().position(|&a| a == c).map(|at| at as u128))
                    .collect::<Option<Vec<_>>>()?;
                if !(*min as usize..=*max as usize).contains(&digits.len()) {
                    return None;
                }
                position(*min, alphabet.len() as u128, &digits)?
                    .try_into()
                    .ok()
            }
            (Shape::AnyText(texts), Value::Text(text)) => texts.find(text),
            _ => None,
        }
    }
    /// Cells for smaller members of the same domain, most drastic first.
    pub fn simpler(&self, cell: i64) -> Vec<i64> {
        let cells = |min: u32, base: u128, found: Vec<Vec<u128>>| {
            let read = |d: Vec<u128>| position(min, base, &d).and_then(|at| at.try_into().ok());
            found.into_iter().filter_map(read).collect::<Vec<i64>>()
        };
        let mut out = match self {
            Shape::List { min, max, item } => {
                let base = item.size();
                let (length, rest) = length(*min, *max, base, cell as u128);
                let easier = |at: u128| item.easier(at);
                cells(
                    *min,
                    base,
                    simpler(*min, &digits(length, base, rest), easier),
                )
            }
            Shape::Text { min, max, alphabet } => {
                let base = alphabet.len() as u128;
                let (length, rest) = length(*min, *max, base, cell as u128);
                let easier = |at: u128| {
                    if at == 0 {
                        vec![]
                    } else {
                        vec![0, at / 2, at - 1]
                    }
                };
                cells(
                    *min,
                    base,
                    simpler(*min, &digits(length, base, rest), easier),
                )
            }
            Shape::AnyText(texts) => texts.simpler(cell),
            Shape::Int { lo, hi } | Shape::Decimal { lo, hi, .. } => {
                let closest = 0_i64.clamp(*lo, *hi);
                closer(cell, closest).collect()
            }
            Shape::AnyNumber { .. } => {
                let powers = (1..18).map(|n| cell / 10_i64.pow(n));
                [0].into_iter()
                    .chain(powers)
                    .chain(closer(cell, 0))
                    .collect()
            }
            Shape::Bool | Shape::Listed(_) => (0..cell.min(8)).collect(),
        };
        let mut seen = HashSet::new();
        out.retain(|&c| c.unsigned_abs() < cell.unsigned_abs() && seen.insert(c));
        out
    }
    /// Choose a member from random bits.
    pub fn sample(&self, z: u64, mix: impl Fn(u64) -> u64) -> i64 {
        let (lo, hi) = self.cells();
        match self {
            Shape::List { min, max, item } => spread(*min, *max, item.size(), z, mix),
            Shape::Text { min, max, alphabet } => {
                spread(*min, *max, alphabet.len() as u128, z, mix)
            }
            // Leave out the lengths that would run into the awkward values.
            Shape::AnyText(texts) => texts.short(10).sample(z, mix),
            // Every magnitude is equally likely, or nearly all samples would be enormous.
            Shape::AnyNumber { most, .. } => (mix(z) as i64 >> (z % 64)) % most,
            _ => {
                let width = (i128::from(hi) - i128::from(lo) + 1) as u128;
                (i128::from(lo) + (u128::from(mix(z)) % width) as i128) as i64
            }
        }
    }
}

/// Read `lower..upper` lengths and return the text after the comma.
fn lengths(text: &str) -> Result<(u32, u32, &str), String> {
    let (range, rest) = text
        .split_once(',')
        .ok_or("expected MIN..MAX and a comma")?;
    let read = |s: &str| s.trim().parse::<u32>().ok().filter(|&n| n <= 1000);
    let bounds = range
        .split_once("..")
        .and_then(|(lo, hi)| Some((read(lo)?, read(hi)?)))
        .filter(|(lo, hi)| lo <= hi)
        .ok_or("expected lengths from 0 to 1000, such as 0..3")?;
    Ok((bounds.0, bounds.1, rest.trim_start()))
}

/// Read one domain and return the unread text. `closing` domains end at a parenthesis.
pub(super) fn parse(text: &str, depth: usize) -> Result<(Shape, &str), String> {
    if depth > 8 {
        return Err("lists nest too deeply".into());
    }
    let close = |rest: &'_ str| -> Result<usize, String> {
        rest.starts_with(')')
            .then_some(1)
            .ok_or_else(|| format!("expected \")\" near {rest:?}"))
    };
    if let Some(rest) = text.strip_prefix("list(") {
        let (min, max, rest) = lengths(rest)?;
        let (item, rest) = parse(rest, depth + 1)?;
        close(rest)?;
        let shape = Shape::List {
            min,
            max,
            item: Box::new(item),
        };
        return Ok((shape, rest[1..].trim_start()));
    }
    if let Some(rest) = text.strip_prefix("text(") {
        let (min, max, rest) = lengths(rest)?;
        let (value, rest) = kind::json(rest)?;
        close(rest)?;
        let Value::Text(letters) = value else {
            return Err("expected the characters in quotes".into());
        };
        let alphabet: Vec<char> = letters.chars().collect();
        let distinct: HashSet<_> = alphabet.iter().collect();
        if alphabet.is_empty() || distinct.len() != alphabet.len() {
            return Err("list each character once".into());
        }
        return Ok((Shape::Text { min, max, alphabet }, rest[1..].trim_start()));
    }
    let end = text
        .find(|c: char| c.is_whitespace() || c == ')')
        .unwrap_or(text.len());
    let (word, rest) = (&text[..end], text[end..].trim_start());
    if word == "bool" {
        return Ok((Shape::Bool, rest));
    }
    if let Some((lo, hi)) = word.split_once("..") {
        if word.starts_with(|c: char| c == '-' || c.is_ascii_digit()) {
            let places = |s: &str| s.split_once('.').map_or(0, |(_, f)| f.len());
            if places(lo) != places(hi) || places(lo) > usize::from(MAX_PLACES) {
                return Err("both bounds need the same number of decimal places".into());
            }
            let places = places(lo) as u8;
            let read = |s: &str| {
                let bound = Kind::decimal(places).scaled(s);
                bound.ok_or_else(|| format!("expected a number, got {s:?}"))
            };
            let (lo, hi) = (read(lo)?, read(hi)?);
            if lo > hi {
                return Err("invalid range".into());
            }
            let shape = match places {
                0 => Shape::Int { lo, hi },
                _ => Shape::Decimal { places, lo, hi },
            };
            return Ok((shape, rest));
        }
    }
    let (mut rest, mut values) = (text, Vec::new());
    let literal = |s: &str| {
        let word = s
            .split(|c: char| !c.is_ascii_alphanumeric() && c != '_')
            .next();
        let number = s.starts_with(|c: char| c == '-' || c.is_ascii_digit())
            && !s
                .split_whitespace()
                .next()
                .is_some_and(|w| w.contains(".."));
        number
            || s.starts_with(['"', '{', '['])
            || ["null", "true", "false"].contains(&word.unwrap_or(""))
    };
    while literal(rest) {
        let (value, next) = kind::json(rest)?;
        if values.contains(&value) {
            return Err("duplicate value in an input list".into());
        }
        values.push(value);
        rest = next;
    }
    if values.is_empty() {
        return Err("expected lower..upper, bool, list(...), text(...) or JSON values".into());
    }
    Ok((Shape::Listed(values), rest))
}
