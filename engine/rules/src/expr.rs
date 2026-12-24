//! Pratt parser with forward branches for conditional and short-circuit evaluation.
use crate::{
    compile::ident,
    kind::{self, MAX_PLACES},
    vm::{Instruction, Op},
    Kind, Plan,
};
use std::collections::HashMap;

struct Parser<'a> {
    plan: &'a mut Plan,
    names: &'a HashMap<String, usize>,
    rest: &'a str,
    line: usize,
}

pub(super) fn compile(
    plan: &mut Plan,
    names: &HashMap<String, usize>,
    rhs: &str,
    line: usize,
) -> Result<usize, String> {
    let (out, rest) = prefix(plan, names, rhs, line)?;
    if !rest.is_empty() {
        return Err(format!("unexpected text {rest:?}"));
    }
    Ok(out)
}

/// Compile the longest expression and return the unread text.
pub(super) fn prefix<'a>(
    plan: &mut Plan,
    names: &HashMap<String, usize>,
    text: &'a str,
    line: usize,
) -> Result<(usize, &'a str), String> {
    let mut p = Parser {
        plan,
        names,
        rest: text,
        line,
    };
    let out = p.expr(0, 0)?;
    let left = p.rest.len();
    Ok((out, &text[text.len() - left..]))
}

pub(super) fn constant(plan: &mut Plan, kind: Kind, value: i64) -> usize {
    if let Some(&slot) = plan.literals.get(&(kind, value)) {
        return slot;
    }
    let slot = plan.registers;
    plan.registers += 1;
    plan.kinds.push(kind);
    plan.literals.insert((kind, value), slot);
    slot
}

/// Make any number other than zero 1, unless the slot can only hold 1 or 0.
pub(super) fn flag(plan: &mut Plan, slot: usize, line: usize) -> usize {
    use Op::*;
    let maker = plan.code.iter().rev().find(|ins| ins.dest == slot);
    let tested = matches!(maker, Some(ins) if matches!(
        ins.op, Not | All | Any | Eq | Ne | Lt | Le | Gt | Ge
    ));
    let input = plan.inputs.get(slot).is_some_and(|d| d.kind == Kind::Bool);
    let literal = [0, 1]
        .iter()
        .any(|&n| plan.literals.get(&(Kind::Int, n)) == Some(&slot));
    if tested || input || literal {
        return slot;
    }
    let zero = constant(plan, Kind::Int, 0);
    let dest = plan.registers;
    plan.registers += 1;
    plan.kinds.push(Kind::Int);
    plan.code.push(Instruction {
        op: Ne,
        a: slot,
        b: zero,
        dest,
        line,
    });
    dest
}

pub(super) fn fail(plan: &mut Plan, condition: usize, code: i64, line: usize) {
    let b = constant(plan, Kind::Value, code);
    plan.code.push(Instruction {
        op: Op::Fail,
        a: condition,
        b,
        dest: 0,
        line,
    });
}

impl Parser<'_> {
    fn eat(&mut self, s: &str) -> bool {
        if let Some(r) = self.rest.strip_prefix(s) {
            self.rest = r.trim_start();
            true
        } else {
            false
        }
    }
    fn expect(&mut self, s: &str) -> Result<(), String> {
        if self.eat(s) {
            Ok(())
        } else {
            Err(format!("expected {s:?} near {:?}", self.rest))
        }
    }
    fn put(&mut self, op: Op, a: usize, b: usize, dest: usize) -> usize {
        let idx = self.plan.code.len();
        self.plan.code.push(Instruction {
            op,
            a,
            b,
            dest,
            line: self.line,
        });
        idx
    }
    fn emit(&mut self, op: Op, a: usize, b: usize, kind: Kind) -> usize {
        let dst = self.plan.registers;
        self.plan.registers += 1;
        self.plan.kinds.push(kind);
        self.put(op, a, b, dst);
        dst
    }
    fn literal(&mut self, kind: Kind, value: i64) -> usize {
        constant(self.plan, kind, value)
    }
    fn kind(&self, slot: usize) -> Kind {
        self.plan.kinds[slot]
    }
    fn integer(&self, slot: usize) -> Result<(), String> {
        match self.kind(slot) {
            Kind::Int => Ok(()),
            _ => Err("expected an integer or true/false expression".into()),
        }
    }
    /// Give a constant more decimal places without adding an instruction.
    fn rescale(&mut self, slot: usize, places: u8) -> Result<Option<usize>, String> {
        let from = self.kind(slot);
        let found = self.plan.literals.iter().find(|(_, &s)| s == slot);
        let Some((&(_, value), _)) = found else {
            return Ok(None);
        };
        let value = 10_i64
            .pow(u32::from(places - from.places().unwrap_or(0)))
            .checked_mul(value)
            .ok_or("decimal literal overflows")?;
        Ok(Some(self.literal(Kind::decimal(places), value)))
    }
    fn widen(&mut self, slot: usize, places: u8) -> Result<usize, String> {
        let from = self.kind(slot).places().unwrap_or(0);
        if from == places {
            return Ok(slot);
        }
        if let Some(slot) = self.rescale(slot, places)? {
            return Ok(slot);
        }
        let factor = self.literal(Kind::Int, 10_i64.pow(u32::from(places - from)));
        Ok(self.emit(Op::Mul, slot, factor, Kind::decimal(places)))
    }
    /// Match decimal places exactly before two numbers are combined.
    fn align(&mut self, a: usize, b: usize) -> Result<(usize, usize, Kind), String> {
        if self.kind(a) == self.kind(b) {
            return Ok((a, b, self.kind(a)));
        }
        let (Some(x), Some(y)) = (self.kind(a).places(), self.kind(b).places()) else {
            return Err("cannot combine a number with text, null or a structured value".into());
        };
        let places = x.max(y);
        Ok((
            self.widen(a, places)?,
            self.widen(b, places)?,
            Kind::decimal(places),
        ))
    }
    fn choose(&mut self, a: usize, yes: usize, no: usize) -> Result<usize, String> {
        let (mut yes, mut no) = (yes, no);
        if self.kind(yes) != self.kind(no) {
            let (Some(x), Some(y)) = (self.kind(yes).places(), self.kind(no).places()) else {
                return Err("both branches need the same type".into());
            };
            // Code here would run for the branch that was not taken. Only constants can widen.
            let short = if x < y { &mut yes } else { &mut no };
            *short = self
                .rescale(*short, x.max(y))?
                .ok_or("both branches need the same number of decimal places, use round")?;
        }
        Ok(self.emit(Op::Select(no), a, yes, self.kind(yes)))
    }
    fn combine(&mut self, op: Op, a: usize, b: usize) -> Result<usize, String> {
        use Op::*;
        let (x, y) = (self.kind(a), self.kind(b));
        match op {
            Eq | Ne => {
                let (a, b, _) = self.align(a, b)?;
                Ok(self.emit(op, a, b, Kind::Int))
            }
            Lt | Le | Gt | Ge | Add | Sub | Min | Max => {
                let (a, b, kind) = self.align(a, b)?;
                if kind == Kind::Value {
                    return Err("text, null and structured values support only == and !=".into());
                }
                let compare = matches!(op, Lt | Le | Gt | Ge);
                Ok(self.emit(op, a, b, if compare { Kind::Int } else { kind }))
            }
            Mul => {
                let (Some(x), Some(y)) = (x.places(), y.places()) else {
                    return Err("expected numbers".into());
                };
                if x + y > MAX_PLACES {
                    return Err(format!(
                        "product exceeds {MAX_PLACES} decimal places, use round"
                    ));
                }
                Ok(self.emit(op, a, b, Kind::decimal(x + y)))
            }
            Div | Rem | Even => {
                if x == Kind::Value || y != Kind::Int {
                    return Err("divide a number by an integer".into());
                }
                // Count the divisor in the units of the left side: 5.50 % 2 is 1.50.
                let b = match op {
                    Rem => self.widen(b, x.places().unwrap_or(0))?,
                    _ => b,
                };
                Ok(self.emit(op, a, b, x))
            }
            _ => {
                self.integer(a)?;
                self.integer(b)?;
                Ok(self.emit(op, a, b, Kind::Int))
            }
        }
    }
    fn round(&mut self, a: usize) -> Result<usize, String> {
        let end = self.rest.bytes().take_while(u8::is_ascii_digit).count();
        let places = self.rest[..end]
            .parse::<u8>()
            .ok()
            .filter(|&n| n <= MAX_PLACES);
        let places = places.ok_or("round needs a literal number of decimal places")?;
        self.rest = self.rest[end..].trim_start();
        let from = self.kind(a).places().ok_or("round needs a number")?;
        if from <= places {
            return self.widen(a, places);
        }
        let unit = self.literal(Kind::Int, 10_i64.pow(u32::from(from - places)));
        Ok(self.emit(Op::Even, a, unit, Kind::decimal(places)))
    }
    fn guarded(
        &mut self,
        condition: usize,
        skip_on: bool,
        min: u8,
        depth: u8,
    ) -> Result<usize, String> {
        use Op::*;
        let guard = self.put(Skip(skip_on, 0), condition, 0, 0);
        let slot = self.expr(min, depth)?;
        let body = &self.plan.code[guard + 1..];
        // A register read or one comparison of existing registers cannot fail.
        // Keep every guard around arithmetic, including a comparison's operands.
        if matches!(
            body,
            [] | [Instruction {
                op: Not | Eq | Ne | Lt | Le | Gt | Ge,
                ..
            }]
        ) {
            self.plan.code.remove(guard);
        } else {
            self.plan.code[guard].op = Skip(skip_on, self.plan.code.len());
        }
        Ok(slot)
    }
    fn primary(&mut self, depth: u8) -> Result<usize, String> {
        if self.eat("(") {
            let x = self.expr(0, depth + 1)?;
            self.expect(")")?;
            return Ok(x);
        }
        if self.eat("!") {
            let x = self.expr(10, depth + 1)?;
            self.integer(x)?;
            return Ok(self.emit(Op::Not, x, 0, Kind::Int));
        }
        if self.eat("-") {
            if self.rest.starts_with("9223372036854775808") {
                self.expect("9223372036854775808")?;
                return Ok(self.literal(Kind::Int, i64::MIN));
            }
            let x = self.expr(10, depth + 1)?;
            let kind = self.kind(x);
            if kind == Kind::Value {
                return Err("expected a number".into());
            }
            return Ok(self.emit(Op::Neg, x, 0, kind));
        }
        if self.rest.starts_with(['"', '{', '[']) {
            let (value, rest) = kind::json(self.rest)?;
            self.rest = rest;
            let code = self.plan.intern(value.canonical());
            return Ok(self.literal(Kind::Value, code));
        }
        let end = self
            .rest
            .bytes()
            .take_while(|c| c.is_ascii_alphanumeric() || *c == b'_')
            .count();
        let token = &self.rest[..end];
        if token.is_empty() {
            return Err(format!("expected expression near {:?}", self.rest));
        }
        let tail = &self.rest[end..];
        if !ident(token) && tail.starts_with('.') {
            let digits = tail[1..].bytes().take_while(u8::is_ascii_digit).count();
            let text = &self.rest[..end + 1 + digits];
            let kind = Kind::decimal(digits.min(255) as u8);
            if digits == 0 || digits > usize::from(MAX_PLACES) {
                return Err(format!("invalid decimal {text:?}"));
            }
            let value = kind
                .scaled(text)
                .ok_or_else(|| format!("invalid decimal {text:?}"))?;
            self.rest = tail[1 + digits..].trim_start();
            return Ok(self.literal(kind, value));
        }
        self.rest = tail.trim_start();
        if !ident(token) {
            let n = token
                .parse()
                .map_err(|_| format!("invalid integer {token:?}"))?;
            return Ok(self.literal(Kind::Int, n));
        }
        if !self.eat("(") {
            if let Some(&slot) = self.names.get(token) {
                return Ok(slot);
            }
            return match token {
                "true" => Ok(self.literal(Kind::Int, 1)),
                "false" => Ok(self.literal(Kind::Int, 0)),
                "null" => {
                    let code = self.plan.intern("null".into());
                    Ok(self.literal(Kind::Value, code))
                }
                _ => Err(format!("unknown value {token:?}")),
            };
        }
        let a = self.expr(0, depth + 1)?;
        self.expect(",")?;
        let out = if token == "round" {
            self.round(a)?
        } else if token == "if" {
            self.integer(a)?;
            let yes = self.guarded(a, false, 0, depth + 1)?;
            self.expect(",")?;
            let no = self.guarded(a, true, 0, depth + 1)?;
            self.choose(a, yes, no)?
        } else {
            let op = match token {
                "max" => Op::Max,
                "min" => Op::Min,
                "even" => Op::Even,
                _ => return Err(format!("unknown function {token}")),
            };
            let b = self.expr(0, depth + 1)?;
            self.combine(op, a, b)?
        };
        self.expect(")")?;
        Ok(out)
    }
    fn expr(&mut self, min: u8, depth: u8) -> Result<usize, String> {
        if depth > 64 {
            return Err("expression nesting exceeds 64".into());
        }
        let mut a = self.primary(depth)?;
        use Op::*;
        const OPS: [(&str, u8, Op); 15] = [
            ("||", 1, Any),
            ("&&", 2, All),
            ("|", 3, Or),
            ("&", 4, And),
            ("==", 5, Eq),
            ("!=", 5, Ne),
            ("<=", 6, Le),
            (">=", 6, Ge),
            ("<", 6, Lt),
            (">", 6, Gt),
            ("+", 7, Add),
            ("-", 7, Sub),
            ("*", 8, Mul),
            ("/", 8, Div),
            ("%", 8, Rem),
        ];
        while let Some(&(token, precedence, op)) =
            OPS.iter().find(|(s, _, _)| self.rest.starts_with(s))
        {
            if precedence < min {
                break;
            }
            self.eat(token);
            let b = match op {
                Any | All => self.guarded(a, matches!(op, Any), precedence + 1, depth + 1)?,
                _ => self.expr(precedence + 1, depth + 1)?,
            };
            a = self.combine(op, a, b)?;
        }
        Ok(a)
    }
}
