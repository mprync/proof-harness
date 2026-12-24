//! Parse expressions over exact values. Known types are checked before anything runs.
use crate::{compile::ident, kind, Value};
use std::collections::HashMap;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Type {
    Any,
    Null,
    Bool,
    Number,
    Text,
    List,
    Record,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Op {
    Or,
    And,
    BitOr,
    BitAnd,
    Eq,
    Ne,
    Le,
    Ge,
    Lt,
    Gt,
    Add,
    Sub,
    Mul,
    Div,
    Rem,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Func {
    Len,
    Upper,
    Lower,
    Trim,
    Contains,
    Starts,
    Ends,
    Replace,
    Split,
    Join,
    Slice,
    Find,
    Text,
    Sum,
    Min,
    Max,
    Sort,
    Reverse,
    Unique,
    Round,
    Even,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Each {
    Collect,
    All,
    Any,
}

#[derive(Clone, Debug)]
pub(super) enum Expr {
    Literal(Value),
    Slot(usize),
    Not(Box<Expr>),
    Neg(Box<Expr>),
    Binary(Op, Box<Expr>, Box<Expr>),
    If(Box<[Expr; 3]>),
    /// The same number written with at least this many decimal places.
    Widen(Box<Expr>, u32),
    Call(Func, Vec<Expr>),
    List(Vec<Expr>),
    Record(Vec<(String, Expr)>),
    Each {
        kind: Each,
        slot: usize,
        list: Box<Expr>,
        condition: Option<Box<Expr>>,
        body: Box<Expr>,
    },
    Field(Box<Expr>, String),
    Index(Box<Expr>, Box<Expr>),
}

type Typed = (Expr, Type);
type Result<T> = std::result::Result<T, String>;

const FUNCTIONS: [(&str, Func, usize, Type); 21] = [
    ("len", Func::Len, 1, Type::Number),
    ("upper", Func::Upper, 1, Type::Text),
    ("lower", Func::Lower, 1, Type::Text),
    ("trim", Func::Trim, 1, Type::Text),
    ("contains", Func::Contains, 2, Type::Bool),
    ("starts", Func::Starts, 2, Type::Bool),
    ("ends", Func::Ends, 2, Type::Bool),
    ("replace", Func::Replace, 3, Type::Text),
    ("split", Func::Split, 2, Type::List),
    ("join", Func::Join, 2, Type::Text),
    ("slice", Func::Slice, 3, Type::Any),
    ("find", Func::Find, 2, Type::Number),
    ("text", Func::Text, 1, Type::Text),
    ("sum", Func::Sum, 1, Type::Number),
    ("min", Func::Min, 2, Type::Number),
    ("max", Func::Max, 2, Type::Number),
    ("sort", Func::Sort, 1, Type::List),
    ("reverse", Func::Reverse, 1, Type::Any),
    ("unique", Func::Unique, 1, Type::List),
    ("round", Func::Round, 2, Type::Number),
    ("even", Func::Even, 2, Type::Number),
];

/// Names visible to an expression and the type held by each slot.
#[derive(Clone, Debug, Default)]
pub(super) struct Scope {
    pub names: HashMap<String, usize>,
    pub types: Vec<Type>,
    /// Decimal places of each slot's number, where every row has the same.
    pub places: Vec<Option<u32>>,
}

impl Scope {
    pub fn slot(&mut self, kind: Type) -> usize {
        self.types.push(kind);
        self.places.push(None);
        self.types.len() - 1
    }
    /// The decimal places every result of this expression has, when the rule alone decides them.
    pub fn places(&self, expr: &Expr) -> Option<u32> {
        let both = |a: &Expr, b: &Expr| Some((self.places(a)?, self.places(b)?));
        match expr {
            Expr::Literal(Value::Number(n)) => Some(n.places),
            Expr::Literal(Value::Bool(_)) | Expr::Not(_) => Some(0),
            Expr::Slot(slot) => self.places[*slot],
            Expr::Neg(x) => self.places(x),
            Expr::Widen(_, places) => Some(*places),
            Expr::If(parts) => both(&parts[1], &parts[2])
                .filter(|(a, b)| a == b)
                .map(|(a, _)| a),
            Expr::Binary(op, a, b) => match op {
                Op::Add | Op::Sub => both(a, b).map(|(a, b)| a.max(b)),
                Op::Mul => both(a, b).map(|(a, b)| a + b),
                Op::Div | Op::Rem => self.places(a),
                _ => Some(0),
            },
            Expr::Call(func, args) => match (func, &args[..]) {
                (Func::Min | Func::Max, [a, b]) => both(a, b).map(|(a, b)| a.max(b)),
                (Func::Round, [_, Expr::Literal(Value::Number(n))]) => n.integer()?.try_into().ok(),
                (Func::Even, [n, _]) => self.places(n),
                (Func::Len | Func::Find, _) => Some(0),
                _ => None,
            },
            Expr::Each { kind, .. } if *kind != Each::Collect => Some(0),
            _ => None,
        }
    }
}

pub(super) fn type_of(value: &Value) -> Type {
    match value {
        Value::Null => Type::Null,
        Value::Bool(_) => Type::Bool,
        Value::Number(_) | Value::Huge(_) => Type::Number,
        Value::Text(_) | Value::Marked(_) => Type::Text,
        Value::List(_) => Type::List,
        Value::Record(_) => Type::Record,
        Value::Unsupported(_) => Type::Any,
    }
}

struct Parser<'a, 'b> {
    scope: &'b mut Scope,
    rest: &'a str,
    /// Slots read by this expression.
    used: Vec<usize>,
}

pub(super) struct Parsed<'a> {
    pub expr: Expr,
    pub kind: Type,
    pub used: Vec<usize>,
    pub rest: &'a str,
}

/// Read the longest expression and return the unread text.
pub(super) fn prefix<'a>(scope: &mut Scope, text: &'a str) -> Result<Parsed<'a>> {
    let mut parser = Parser {
        scope,
        rest: text,
        used: vec![],
    };
    let (expr, kind) = parser.expr(0, 0)?;
    Ok(Parsed {
        expr,
        kind,
        used: parser.used,
        rest: parser.rest,
    })
}

pub(super) fn parse<'a>(scope: &mut Scope, text: &'a str) -> Result<Parsed<'a>> {
    let parsed = prefix(scope, text)?;
    if !parsed.rest.is_empty() {
        return Err(format!("unexpected text {:?}", parsed.rest));
    }
    Ok(parsed)
}

fn number(kind: Type) -> bool {
    matches!(kind, Type::Any | Type::Number | Type::Bool)
}

pub(super) fn condition(kind: Type) -> Result<()> {
    if !number(kind) {
        return Err("expected a true or false condition".into());
    }
    Ok(())
}

fn comparable(a: Type, b: Type) -> bool {
    a == b || [a, b].iter().any(|t| matches!(t, Type::Any | Type::Null))
}

impl<'a> Parser<'a, '_> {
    fn eat(&mut self, s: &str) -> bool {
        if let Some(rest) = self.rest.strip_prefix(s) {
            self.rest = rest.trim_start();
            return true;
        }
        false
    }
    fn expect(&mut self, s: &str) -> Result<()> {
        if self.eat(s) {
            return Ok(());
        }
        Err(format!("expected {s:?} near {:?}", self.rest))
    }
    /// The leading word, which may be empty.
    fn word(&self) -> &'a str {
        let end = self
            .rest
            .bytes()
            .take_while(|c| c.is_ascii_alphanumeric() || *c == b'_')
            .count();
        &self.rest[..end]
    }
    fn eat_word(&mut self, word: &str) -> bool {
        self.word() == word && self.eat(word)
    }
    fn name(&mut self) -> Result<&'a str> {
        let word = self.word();
        if !ident(word) {
            return Err(format!("expected a name near {:?}", self.rest));
        }
        self.eat(word);
        Ok(word)
    }
    /// Find `for NAME` ahead, because the body comes before the name it uses.
    fn binder(&self) -> Option<&'a str> {
        let bytes = self.rest.as_bytes();
        let (mut depth, mut quoted, mut at) = (0, false, 0);
        while at < bytes.len() {
            match bytes[at] {
                b'\\' if quoted => at += 1,
                b'"' => quoted = !quoted,
                _ if quoted => {}
                b'(' | b'[' | b'{' => depth += 1,
                b')' | b']' | b'}' if depth == 0 => return None,
                b')' | b']' | b'}' => depth -= 1,
                b',' if depth == 0 => return None,
                c if c.is_ascii_alphabetic() || c == b'_' => {
                    let rest = &self.rest[at..];
                    let word = Parser {
                        scope: &mut Scope::default(),
                        rest,
                        used: vec![],
                    }
                    .word();
                    if depth == 0 && word == "for" {
                        let rest = rest[3..].trim_start();
                        let end = rest.find(|c: char| !c.is_ascii_alphanumeric() && c != '_');
                        return Some(&rest[..end.unwrap_or(rest.len())]);
                    }
                    at += word.len();
                    continue;
                }
                // A number may be followed by letters only in an exponent.
                c if c.is_ascii_digit() => {
                    while bytes.get(at).is_some_and(|c| c.is_ascii_alphanumeric()) {
                        at += 1;
                    }
                    continue;
                }
                _ => {}
            }
            at += 1;
        }
        None
    }
    /// Read `BODY for NAME in LIST if CONDITION` up to its closing bracket.
    fn each(&mut self, kind: Each, name: &str, depth: usize) -> Result<Typed> {
        if !ident(name) || self.scope.names.contains_key(name) {
            return Err(format!("invalid or duplicate name {name:?}"));
        }
        let slot = self.scope.slot(Type::Any);
        self.scope.names.insert(name.into(), slot);
        let body = self.expr(0, depth + 1);
        self.scope.names.remove(name);
        let (body, body_kind) = body?;
        if kind != Each::Collect {
            condition(body_kind)?;
        }
        if !self.eat_word("for") {
            return Err(format!("expected \"for\" near {:?}", self.rest));
        }
        self.name()?;
        if !self.eat_word("in") {
            return Err(format!("expected \"in\" near {:?}", self.rest));
        }
        let (list, list_kind) = self.expr(0, depth + 1)?;
        if !matches!(list_kind, Type::Any | Type::List) {
            return Err("expected a list after \"in\"".into());
        }
        let mut filter = None;
        if self.eat_word("if") {
            self.scope.names.insert(name.into(), slot);
            let found = self.expr(0, depth + 1);
            self.scope.names.remove(name);
            let (found, found_kind) = found?;
            condition(found_kind)?;
            filter = Some(Box::new(found));
        }
        let result = if kind == Each::Collect {
            Type::List
        } else {
            Type::Bool
        };
        let (list, body) = (Box::new(list), Box::new(body));
        Ok((
            Expr::Each {
                kind,
                slot,
                list,
                condition: filter,
                body,
            },
            result,
        ))
    }
    fn list(&mut self, depth: usize) -> Result<Typed> {
        if let Some(name) = self.binder() {
            let each = self.each(Each::Collect, name, depth)?;
            self.expect("]")?;
            return Ok(each);
        }
        let mut items = Vec::new();
        if !self.eat("]") {
            loop {
                items.push(self.expr(0, depth + 1)?.0);
                if self.eat("]") {
                    break;
                }
                self.expect(",")?;
            }
        }
        Ok((Expr::List(items), Type::List))
    }
    fn record(&mut self, depth: usize) -> Result<Typed> {
        let mut fields: Vec<(String, Expr)> = Vec::new();
        if !self.eat("}") {
            loop {
                let name = if self.rest.starts_with('"') {
                    let (value, rest) = kind::json(self.rest)?;
                    self.rest = rest;
                    match value {
                        Value::Text(name) => name.to_string(),
                        _ => return Err("expected a name".into()),
                    }
                } else {
                    self.name()?.to_owned()
                };
                if name.starts_with('$') {
                    return Err(format!("{name:?} is reserved for the wire format"));
                }
                if fields.iter().any(|(n, _)| *n == name) {
                    return Err(format!("duplicate name {name:?}"));
                }
                self.expect(":")?;
                fields.push((name, self.expr(0, depth + 1)?.0));
                if self.eat("}") {
                    break;
                }
                self.expect(",")?;
            }
        }
        Ok((Expr::Record(fields), Type::Record))
    }
    fn number(&mut self) -> Result<Typed> {
        let bytes = self.rest.as_bytes();
        let mut end = 0;
        while end < bytes.len() {
            let c = bytes[end];
            let exponent = end > 0 && matches!(bytes[end - 1], b'e' | b'E');
            let point = c == b'.' && bytes.get(end + 1).is_some_and(u8::is_ascii_digit);
            if !(c.is_ascii_alphanumeric() || point || exponent && matches!(c, b'+' | b'-')) {
                break;
            }
            end += 1;
        }
        let text = &self.rest[..end];
        let value = Value::read(text).map_err(|_| format!("invalid number {text:?}"))?;
        self.rest = self.rest[end..].trim_start();
        Ok((Expr::Literal(value), Type::Number))
    }
    fn call(&mut self, name: &str, depth: usize) -> Result<Typed> {
        if name == "all" || name == "any" {
            let kind = if name == "all" { Each::All } else { Each::Any };
            let out = match self.binder() {
                Some(item) => self.each(kind, item, depth)?,
                None => {
                    // `all(LIST)` tests the items themselves.
                    let slot = self.scope.slot(Type::Any);
                    let (list, _) = self.expr(0, depth + 1)?;
                    let (list, body) = (Box::new(list), Box::new(Expr::Slot(slot)));
                    (
                        Expr::Each {
                            kind,
                            slot,
                            list,
                            condition: None,
                            body,
                        },
                        Type::Bool,
                    )
                }
            };
            self.expect(")")?;
            return Ok(out);
        }
        let mut args = Vec::new();
        let mut kinds = Vec::new();
        loop {
            let (arg, kind) = self.expr(0, depth + 1)?;
            args.push(arg);
            kinds.push(kind);
            if self.eat(")") {
                break;
            }
            self.expect(",")?;
        }
        if name == "if" {
            condition(kinds[0])?;
            let mut args: [Expr; 3] = args.try_into().map_err(|_| "if needs three values")?;
            let (yes, no) = (kinds[1], kinds[2]);
            if !comparable(yes, no) && !(number(yes) && number(no)) {
                return Err("both branches need the same type".into());
            }
            let kind = if yes == no { yes } else { Type::Any };
            // A quotient keeps its left side's places, so they cannot depend on the arm taken.
            let places = [1, 2].map(|i| self.scope.places(&args[i]));
            if let [Some(a), Some(b)] = places {
                if a != b {
                    let short = if a < b { &mut args[1] } else { &mut args[2] };
                    let narrow = std::mem::replace(short, Expr::Literal(Value::Null));
                    *short = Expr::Widen(Box::new(narrow), a.max(b));
                }
            }
            return Ok((Expr::If(Box::new(args)), kind));
        }
        let Some(&(_, func, count, kind)) = FUNCTIONS.iter().find(|f| f.0 == name) else {
            return Err(format!("unknown function {name}"));
        };
        let listed = matches!(func, Func::Min | Func::Max) && args.len() == 1;
        if args.len() != count && !listed {
            return Err(format!("{name} needs {count} values"));
        }
        for (i, &arg) in kinds.iter().enumerate() {
            use Func::*;
            let fits = match func {
                Min | Max if listed => arg == Type::List,
                Round | Even | Min | Max => number(arg),
                Len | Reverse => matches!(arg, Type::Text | Type::List | Type::Record),
                Contains | Slice | Find if i == 0 => matches!(arg, Type::Text | Type::List),
                Slice => number(arg),
                Contains | Find => true,
                Sum | Sort | Unique => arg == Type::List,
                Join if i == 0 => arg == Type::List,
                Text => matches!(arg, Type::Number | Type::Bool | Type::Text),
                _ => arg == Type::Text,
            };
            if !fits && arg != Type::Any {
                return Err(format!("{name} cannot use value {}", i + 1));
            }
        }
        let kind = match func {
            Func::Slice | Func::Reverse => kinds[0],
            Func::Min | Func::Max if listed => Type::Any,
            _ => kind,
        };
        Ok((Expr::Call(func, args), kind))
    }
    fn primary(&mut self, depth: usize) -> Result<Typed> {
        if self.eat("(") {
            let out = self.expr(0, depth + 1)?;
            self.expect(")")?;
            return Ok(out);
        }
        if self.eat("!") {
            let (x, kind) = self.expr(10, depth + 1)?;
            condition(kind)?;
            return Ok((Expr::Not(Box::new(x)), Type::Bool));
        }
        if self.eat("-") {
            let (x, kind) = self.expr(10, depth + 1)?;
            if !number(kind) {
                return Err("expected a number".into());
            }
            return Ok((Expr::Neg(Box::new(x)), Type::Number));
        }
        if self.eat("[") {
            return self.list(depth);
        }
        if self.eat("{") {
            return self.record(depth);
        }
        if self.rest.starts_with('"') {
            let (value, rest) = kind::json(self.rest)?;
            self.rest = rest;
            return Ok((Expr::Literal(value), Type::Text));
        }
        if self.rest.starts_with(|c: char| c.is_ascii_digit()) {
            return self.number();
        }
        let word = self.word();
        if word.is_empty() {
            return Err(format!("expected expression near {:?}", self.rest));
        }
        self.eat(word);
        if self.eat("(") {
            return self.call(word, depth);
        }
        if let Some(&slot) = self.scope.names.get(word) {
            self.used.push(slot);
            return Ok((Expr::Slot(slot), self.scope.types[slot]));
        }
        let value = match word {
            "true" => Value::Bool(true),
            "false" => Value::Bool(false),
            "null" => Value::Null,
            _ => return Err(format!("unknown value {word:?}")),
        };
        let kind = type_of(&value);
        Ok((Expr::Literal(value), kind))
    }
    fn postfix(&mut self, depth: usize) -> Result<Typed> {
        let (mut x, mut kind) = self.primary(depth)?;
        loop {
            if self.eat(".") {
                if !matches!(kind, Type::Any | Type::Record) {
                    return Err("only a record has named values".into());
                }
                x = Expr::Field(Box::new(x), self.name()?.into());
            } else if self.eat("[") {
                if !matches!(kind, Type::Any | Type::List | Type::Text) {
                    return Err("only a list or text has positions".into());
                }
                let (at, at_kind) = self.expr(0, depth + 1)?;
                if !number(at_kind) {
                    return Err("expected a position".into());
                }
                self.expect("]")?;
                x = Expr::Index(Box::new(x), Box::new(at));
            } else {
                return Ok((x, kind));
            }
            kind = Type::Any;
        }
    }
    fn expr(&mut self, min: u8, depth: usize) -> Result<Typed> {
        if depth > 64 {
            return Err("expression nesting exceeds 64".into());
        }
        const OPS: [(&str, u8, Op); 15] = [
            ("||", 1, Op::Or),
            ("&&", 2, Op::And),
            ("|", 3, Op::BitOr),
            ("&", 4, Op::BitAnd),
            ("==", 5, Op::Eq),
            ("!=", 5, Op::Ne),
            ("<=", 6, Op::Le),
            (">=", 6, Op::Ge),
            ("<", 6, Op::Lt),
            (">", 6, Op::Gt),
            ("+", 7, Op::Add),
            ("-", 7, Op::Sub),
            ("*", 8, Op::Mul),
            ("/", 8, Op::Div),
            ("%", 8, Op::Rem),
        ];
        let (mut a, mut left) = self.postfix(depth)?;
        while let Some(&(token, precedence, op)) =
            OPS.iter().find(|(s, _, _)| self.rest.starts_with(s))
        {
            if precedence < min {
                break;
            }
            self.eat(token);
            let (b, right) = self.expr(precedence + 1, depth + 1)?;
            left = combine(op, left, right)?;
            a = Expr::Binary(op, Box::new(a), Box::new(b));
        }
        Ok((a, left))
    }
}

fn combine(op: Op, a: Type, b: Type) -> Result<Type> {
    match op {
        Op::Eq | Op::Ne => {
            if !comparable(a, b) {
                return Err("values of different types are never equal".into());
            }
            Ok(Type::Bool)
        }
        Op::And | Op::Or => {
            condition(a)?;
            condition(b)?;
            Ok(Type::Bool)
        }
        Op::Add if matches!((a, b), (Type::Text, Type::Text) | (Type::List, Type::List)) => Ok(a),
        Op::Add if [a, b].contains(&Type::Any) => {
            let known = if a == Type::Any { b } else { a };
            if matches!(known, Type::Null | Type::Record) {
                return Err("expected numbers, text or lists".into());
            }
            Ok(if known == Type::Bool {
                Type::Number
            } else {
                known
            })
        }
        _ if !number(a) || !number(b) => Err("expected numbers".into()),
        Op::Le | Op::Ge | Op::Lt | Op::Gt => Ok(Type::Bool),
        _ => Ok(Type::Number),
    }
}
