//! Evaluate expressions over exact values. Anything undefined is an error, never a default.
use crate::{
    syntax::{Each, Expr, Func, Op},
    value::Number,
    Value,
};
use std::{cmp::Ordering, sync::Arc};

type Result<T> = std::result::Result<T, String>;

/// Bound the work and memory of one row, whatever a comprehension or a growing state does.
const MAX_WORK: usize = 10_000_000;
const MAX_LENGTH: usize = 1 << 20;

/// Values in scope while one row is evaluated.
#[derive(Clone, Debug, Default)]
pub(super) struct Memory {
    pub slots: Vec<Value>,
    /// Observations compared since the row began.
    pub compared: u64,
    work: usize,
}

fn number(value: &Value) -> Result<Number> {
    match value {
        Value::Number(n) => Ok(*n),
        Value::Bool(b) => Ok(Number::new((*b).into(), 0)),
        Value::Huge(_) => Err("a number is too large or too precise to calculate with".into()),
        other => Err(format!("expected a number, got {}", other.describe())),
    }
}

fn integer(value: &Value) -> Result<i128> {
    let n = number(value)?;
    n.integer()
        .ok_or_else(|| format!("expected a whole number, got {}", n.text()))
}

pub(super) fn truth(value: &Value) -> Result<bool> {
    match value {
        Value::Bool(b) => Ok(*b),
        Value::Number(n) if n.places == 0 => Ok(n.digits != 0),
        other => Err(format!("expected true or false, got {}", other.describe())),
    }
}

fn text(value: &Value) -> Result<&str> {
    match value {
        Value::Text(text) => Ok(text),
        other => Err(format!("expected text, got {}", other.describe())),
    }
}

fn list(value: &Value) -> Result<&Arc<[Value]>> {
    match value {
        Value::List(items) => Ok(items),
        other => Err(format!("expected a list, got {}", other.describe())),
    }
}

fn overflow<T>(value: Option<T>) -> Result<T> {
    value.ok_or_else(|| "arithmetic overflows the exact range".into())
}

fn compare(a: &Value, b: &Value) -> Result<Ordering> {
    overflow(number(a)?.compare(number(b)?))
}

/// Equality is exact. Comparing different types is a mistake in the rule or the reply.
fn equal(a: &Value, b: &Value) -> Result<bool> {
    use Value::*;
    match (a, b) {
        _ if a.unsupported() || b.unsupported() => {
            Err("cannot compare an unsupported value".into())
        }
        (Null, _) | (_, Null) | (Number(_) | Huge(_), Number(_) | Huge(_)) => Ok(a == b),
        _ if std::mem::discriminant(a) == std::mem::discriminant(b) => Ok(a == b),
        _ => Err(format!(
            "cannot compare {} with {}",
            a.describe(),
            b.describe()
        )),
    }
}

/// Divide and round to the nearest whole number, with ties to even.
fn nearest(n: i128, d: i128) -> Option<i128> {
    if d <= 0 {
        return None;
    }
    let (q, twice) = (n / d, (n % d).unsigned_abs() * 2);
    if twice > d as u128 || (twice == d as u128 && q & 1 != 0) {
        q.checked_add(n.signum())
    } else {
        Some(q)
    }
}

fn round(value: Number, places: i128) -> Result<Number> {
    let places = u32::try_from(places).ok().filter(|&n| n <= 18);
    let places = places.ok_or("round needs 0 to 18 decimal places")?;
    if value.places <= places {
        return overflow(value.widen(places));
    }
    let unit = overflow(10_i128.checked_pow(value.places - places))?;
    Ok(Number::new(overflow(nearest(value.digits, unit))?, places))
}

fn arithmetic(op: Op, a: &Value, b: &Value) -> Result<Value> {
    if op == Op::Add {
        match (a, b) {
            (Value::Text(a), Value::Text(b)) => return bounded(format!("{a}{b}")),
            (Value::List(a), Value::List(b)) => return collect([&a[..], &b[..]].concat()),
            _ => {}
        }
    }
    let (x, y) = (number(a)?, number(b)?);
    let aligned = |f: fn(i128, i128) -> Option<i128>| {
        let found = x.align(y);
        overflow(found.and_then(|(x, y, places)| Some(Number::new(f(x, y)?, places))))
    };
    let out = match op {
        Op::Add => aligned(i128::checked_add)?,
        Op::Sub => aligned(i128::checked_sub)?,
        Op::Mul => {
            let places = x.places + y.places;
            if places > 38 {
                return Err("product has more than 38 decimal places, use round".into());
            }
            Number::new(overflow(x.digits.checked_mul(y.digits))?, places)
        }
        Op::Div | Op::Rem => {
            let divisor = integer(b)?;
            if divisor == 0 {
                return Err("division by zero".into());
            }
            let digits = if op == Op::Div {
                x.digits.checked_div(divisor)
            } else {
                // Count the divisor in the units of the left side: 5.50 % 2 is 1.50.
                let divisor = Number::new(divisor, 0).widen(x.places);
                x.digits.checked_rem(overflow(divisor)?.digits)
            };
            Number::new(overflow(digits)?, x.places)
        }
        Op::BitAnd => Number::new(integer(a)? & integer(b)?, 0),
        _ => Number::new(integer(a)? | integer(b)?, 0),
    };
    Ok(Value::Number(out))
}

fn bounded(text: String) -> Result<Value> {
    if text.len() > MAX_LENGTH {
        return Err("text is too long".into());
    }
    Ok(Value::Text(text.into()))
}

fn collect(items: Vec<Value>) -> Result<Value> {
    if items.len() > MAX_LENGTH {
        return Err("list is too long".into());
    }
    Ok(Value::List(items.into()))
}

/// Positions count from zero. A position outside the value is an error.
fn position(value: &Value, limit: usize) -> Result<usize> {
    let at = integer(value)?;
    usize::try_from(at)
        .ok()
        .filter(|&n| n <= limit)
        .ok_or_else(|| format!("position {at} is outside a length of {limit}"))
}

fn characters(text: &str, start: usize, end: usize) -> String {
    text.chars().skip(start).take(end - start).collect()
}

fn sorted(items: &[Value]) -> Result<Vec<Value>> {
    let mut out = items.to_vec();
    if out.iter().all(|v| matches!(v, Value::Text(_))) {
        out.sort_by(|a, b| text(a).unwrap_or("").cmp(text(b).unwrap_or("")));
        return Ok(out);
    }
    let mut problem = None;
    for v in &out {
        if !matches!(v, Value::Number(_)) {
            return Err("sort needs only numbers or only text".into());
        }
    }
    out.sort_by(|a, b| {
        compare(a, b).unwrap_or_else(|e| {
            problem = Some(e);
            Ordering::Equal
        })
    });
    problem.map_or(Ok(out), Err)
}

fn call(func: Func, args: &[Value]) -> Result<Value> {
    if args.iter().any(Value::unsupported) {
        return Err("cannot use an unsupported value".into());
    }
    let a = &args[0];
    let flag = |b: bool| Ok(Value::Bool(b));
    match func {
        Func::Len => {
            let n = match a {
                Value::Text(text) => text.chars().count(),
                Value::Record(fields) => fields.len(),
                other => list(other)?.len(),
            };
            Ok(Value::integer(n as i128))
        }
        Func::Upper => bounded(text(a)?.to_uppercase()),
        Func::Lower => bounded(text(a)?.to_lowercase()),
        Func::Trim => bounded(text(a)?.trim().into()),
        Func::Contains => match a {
            Value::List(items) => flag(items.contains(&args[1])),
            _ => flag(text(a)?.contains(text(&args[1])?)),
        },
        Func::Starts => flag(text(a)?.starts_with(text(&args[1])?)),
        Func::Ends => flag(text(a)?.ends_with(text(&args[1])?)),
        Func::Replace => {
            let (all, from, to) = (text(a)?, text(&args[1])?, text(&args[2])?);
            if from.is_empty() {
                return Err("replace needs text to look for".into());
            }
            if all.len() + all.matches(from).count().saturating_mul(to.len()) > 2 * MAX_LENGTH {
                return Err("text is too long".into());
            }
            bounded(all.replace(from, to))
        }
        Func::Split => {
            let (all, by) = (text(a)?, text(&args[1])?);
            if by.is_empty() {
                return Err("split needs a separator".into());
            }
            collect(all.split(by).map(Value::text).collect())
        }
        Func::Join => {
            let (items, by) = (list(a)?, text(&args[1])?);
            let words = items.iter().map(text).collect::<Result<Vec<_>>>()?;
            let size: usize = words.iter().map(|w| w.len() + by.len()).sum();
            if size > 2 * MAX_LENGTH {
                return Err("text is too long".into());
            }
            bounded(words.join(by))
        }
        Func::Slice => {
            let size = match a {
                Value::Text(text) => text.chars().count(),
                other => list(other)?.len(),
            };
            let (start, end) = (position(&args[1], size)?, position(&args[2], size)?);
            if start > end {
                return Err(format!("slice starts at {start} but ends at {end}"));
            }
            match a {
                Value::Text(text) => bounded(characters(text, start, end)),
                other => collect(list(other)?[start..end].to_vec()),
            }
        }
        Func::Find => {
            let at = match a {
                Value::List(items) => items.iter().position(|v| *v == args[1]),
                _ => {
                    let all = text(a)?;
                    let at = all.find(text(&args[1])?);
                    at.map(|at| all[..at].chars().count())
                }
            };
            Ok(Value::integer(at.map_or(-1, |n| n as i128)))
        }
        Func::Text => match a {
            Value::Text(_) => Ok(a.clone()),
            Value::Bool(b) => Ok(Value::text(if *b { "true" } else { "false" })),
            other => Ok(Value::Text(number(other)?.text().into())),
        },
        Func::Sum => {
            let mut total = Value::integer(0);
            for item in list(a)?.iter() {
                total = Value::Number(number(&arithmetic(Op::Add, &total, item)?)?);
            }
            Ok(total)
        }
        Func::Min | Func::Max => {
            let items = if args.len() == 1 { &list(a)?[..] } else { args };
            let want = if func == Func::Min {
                Ordering::Less
            } else {
                Ordering::Greater
            };
            let mut best = items
                .first()
                .ok_or("an empty list has no least or greatest value")?;
            let mut places = number(best)?.places;
            for item in &items[1..] {
                places = places.max(number(item)?.places);
                if compare(item, best)? == want {
                    best = item;
                }
            }
            Ok(Value::Number(overflow(number(best)?.widen(places))?))
        }
        Func::Sort => collect(sorted(list(a)?)?),
        Func::Reverse => match a {
            Value::Text(text) => bounded(text.chars().rev().collect()),
            other => collect(list(other)?.iter().rev().cloned().collect()),
        },
        Func::Unique => {
            let mut out: Vec<Value> = Vec::new();
            for item in list(a)?.iter() {
                if !out.contains(item) {
                    out.push(item.clone());
                }
            }
            collect(out)
        }
        Func::Round => Ok(Value::Number(round(number(a)?, integer(&args[1])?)?)),
        Func::Even => {
            let (n, d) = (number(a)?, integer(&args[1])?);
            let digits = nearest(n.digits, d).ok_or("even needs a positive divisor")?;
            Ok(Value::Number(Number::new(digits, n.places)))
        }
    }
}

impl Memory {
    pub fn reset(&mut self, slots: usize) {
        self.slots.clear();
        self.slots.resize(slots, Value::Null);
        self.compared = 0;
        self.work = 0;
    }
    fn spend(&mut self, work: usize) -> Result<()> {
        self.work = self.work.saturating_add(work);
        if self.work > MAX_WORK {
            return Err("the rule does too much work for one row".into());
        }
        Ok(())
    }
    pub fn eval(&mut self, expr: &Expr) -> Result<Value> {
        self.spend(1)?;
        Ok(match expr {
            Expr::Literal(value) => value.clone(),
            Expr::Slot(slot) => self.slots[*slot].clone(),
            Expr::Not(x) => Value::Bool(!truth(&self.eval(x)?)?),
            Expr::Neg(x) => {
                let n = number(&self.eval(x)?)?;
                Value::Number(Number::new(overflow(n.digits.checked_neg())?, n.places))
            }
            Expr::If(parts) => {
                let [condition, yes, no] = &**parts;
                let taken = if truth(&self.eval(condition)?)? {
                    yes
                } else {
                    no
                };
                self.eval(taken)?
            }
            Expr::Widen(x, places) => {
                Value::Number(overflow(number(&self.eval(x)?)?.widen(*places))?)
            }
            Expr::Binary(op, a, b) => {
                let a = self.eval(a)?;
                if matches!(op, Op::And | Op::Or) {
                    let first = truth(&a)?;
                    if first == (*op == Op::Or) {
                        return Ok(Value::Bool(first));
                    }
                    let second = self.eval(b)?;
                    return Ok(Value::Bool(truth(&second)?));
                }
                let b = self.eval(b)?;
                match op {
                    Op::Eq => Value::Bool(equal(&a, &b)?),
                    Op::Ne => Value::Bool(!equal(&a, &b)?),
                    Op::Lt => Value::Bool(compare(&a, &b)?.is_lt()),
                    Op::Le => Value::Bool(compare(&a, &b)?.is_le()),
                    Op::Gt => Value::Bool(compare(&a, &b)?.is_gt()),
                    Op::Ge => Value::Bool(compare(&a, &b)?.is_ge()),
                    op => arithmetic(*op, &a, &b)?,
                }
            }
            Expr::Call(func, args) => {
                let args = args
                    .iter()
                    .map(|x| self.eval(x))
                    .collect::<Result<Vec<_>>>()?;
                let size: usize = args.iter().map(Value::cost).sum();
                // Every pair may be compared.
                let pairs = if *func == Func::Unique { size / 2 } else { 1 };
                self.spend(size.saturating_mul(pairs.max(1)))?;
                call(*func, &args)?
            }
            Expr::List(items) => {
                collect(items.iter().map(|x| self.eval(x)).collect::<Result<_>>()?)?
            }
            Expr::Record(fields) => {
                let read = |(name, x): &(String, Expr)| Ok((name.clone(), self.eval(x)?));
                Value::Record(Arc::new(fields.iter().map(read).collect::<Result<_>>()?))
            }
            Expr::Each {
                kind,
                slot,
                list: items,
                condition,
                body,
            } => {
                let items = self.eval(items)?;
                let mut out = Vec::new();
                for item in list(&items)?.iter() {
                    self.slots[*slot] = item.clone();
                    if let Some(condition) = condition {
                        if !truth(&self.eval(condition)?)? {
                            continue;
                        }
                    }
                    let value = self.eval(body)?;
                    match kind {
                        Each::Collect => out.push(value),
                        Each::All if !truth(&value)? => return Ok(Value::Bool(false)),
                        Each::Any if truth(&value)? => return Ok(Value::Bool(true)),
                        _ => {}
                    }
                }
                match kind {
                    Each::Collect => collect(out)?,
                    kind => Value::Bool(*kind == Each::All),
                }
            }
            Expr::Field(x, name) => {
                let x = self.eval(x)?;
                match (&x, x.get(name)) {
                    (_, Some(value)) => value.clone(),
                    (Value::Record(_), None) => return Err(format!("no value named {name:?}")),
                    _ => return Err(format!("{} has no named values", x.describe())),
                }
            }
            Expr::Index(x, at) => {
                let (x, at) = (self.eval(x)?, self.eval(at)?);
                let size = match &x {
                    Value::Text(text) => text.chars().count(),
                    other => list(other)?.len(),
                };
                let at = position(&at, size)?;
                if at == size {
                    return Err(format!("position {at} is outside a length of {size}"));
                }
                match &x {
                    Value::Text(text) => Value::Text(characters(text, at, at + 1).into()),
                    other => list(other)?[at].clone(),
                }
            }
        })
    }
}
