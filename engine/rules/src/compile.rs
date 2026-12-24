use crate::{expr, kind, Domain, Field, Kind, Output, Plan};
use std::collections::HashMap;

pub(super) mod sweep;

pub(super) fn ident(s: &str) -> bool {
    matches!(s.as_bytes().first(), Some(b'a'..=b'z' | b'A'..=b'Z' | b'_'))
        && s.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
}
fn number(s: &str) -> Result<i64, String> {
    s.parse()
        .map_err(|_| format!("expected a signed integer, got {s:?}"))
}

impl Plan {
    /// Integer and listed rules use the fast engine. Every other rule uses exact values.
    pub fn compile(src: &str) -> Result<Self, String> {
        if src.len() > 1 << 20 {
            return Err("contract exceeds 1 MiB".into());
        }
        let first = match Self::cells_only(src) {
            Ok(plan) => return Ok(plan),
            Err(e) => e,
        };
        // Report the problem from whichever engine understood more of the rule.
        let line = |e: &str| -> usize {
            let number = e.strip_prefix("line ").and_then(|e| e.split_once(':'));
            number
                .and_then(|(n, _)| n.parse().ok())
                .unwrap_or(usize::MAX)
        };
        Self::over_values(src).map_err(|e: String| if line(&e) >= line(&first) { e } else { first })
    }

    pub(super) fn empty() -> Self {
        Self {
            name: String::new(),
            inputs: vec![],
            fields: vec![],
            pinned: vec![],
            outputs: vec![],
            code: vec![],
            literals: Default::default(),
            registers: 0,
            kinds: vec![],
            symbols: vec![],
            lookup: Default::default(),
            fails: false,
            rich: None,
        }
    }

    pub(super) fn title(&mut self, line: &str) -> Result<(), String> {
        let mut words = line.split_whitespace();
        let (keyword, name) = (words.next(), words.next().unwrap_or(""));
        if keyword != Some("flow") || !ident(name) || words.next().is_some() {
            return Err("expected flow NAME".into());
        }
        self.name = name.into();
        Ok(())
    }

    fn cells_only(src: &str) -> Result<Self, String> {
        let mut plan = Self::empty();
        let mut names = HashMap::new();
        let mut sweeps = sweep::Sweeps::default();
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
            plan.statement(text, n, &mut names, &mut sweeps, notes.join(" "))
                .map_err(|e| format!("line {n}: {e}"))?;
            notes.clear();
        }
        if plan.outputs.is_empty() {
            return Err("contract has no observations".into());
        }
        Ok(plan)
    }

    fn statement(
        &mut self,
        s: &str,
        line: usize,
        names: &mut HashMap<String, usize>,
        sweeps: &mut sweep::Sweeps,
        description: String,
    ) -> Result<(), String> {
        let mut words = s.split_whitespace();
        let keyword = words.next().unwrap();
        if self.name.is_empty() {
            return self.title(s);
        }
        if matches!(keyword, "case" | "sweep" | "cross") {
            if self.inputs.is_empty() {
                return Err(format!("{keyword} before input declarations"));
            }
            let row = if self.inputs.iter().all(|d| d.kind == Kind::Int) {
                words.map(number).collect::<Result<Vec<_>, _>>()?
            } else {
                self.cells(s[keyword.len()..].trim())?
            };
            self.validate(&row)?;
            if keyword == "case" {
                self.pinned.push(row);
                return Ok(());
            }
            return sweeps.expand(self, row, keyword == "cross");
        }
        let rest = s[keyword.len()..].trim();
        if keyword == "fails" {
            return self.failure(rest, line, names, description);
        }
        let name = rest.split([' ', '\t', '=']).next().unwrap_or("");
        if !ident(name) || names.contains_key(name) {
            return Err(format!("invalid or duplicate name {name:?}"));
        }
        let tail = rest[name.len()..].trim_start();
        match keyword {
            "in" => {
                if !self.fields.is_empty() || !self.pinned.is_empty() {
                    return Err("declare inputs before expressions and cases".into());
                }
                if self.inputs.len() >= 256 {
                    return Err("maximum 256 inputs".into());
                }
                let (kind, lo, hi, examples, codes) = self.domain(tail)?;
                if lo > hi || examples.iter().any(|x| !(lo..=hi).contains(x)) {
                    return Err("invalid range or out-of-domain example".into());
                }
                names.insert(name.into(), self.inputs.len());
                self.inputs.push(Domain {
                    name: name.into(),
                    lo,
                    hi,
                    examples,
                    kind,
                    codes,
                    text: None,
                    any: false,
                });
                self.registers += 1;
                self.kinds
                    .push(if kind == Kind::Bool { Kind::Int } else { kind });
            }
            "let" | "out" => {
                if self.inputs.is_empty() {
                    return Err("declare at least one input".into());
                }
                let output = keyword == "out";
                let (flag, tail) = match tail.strip_prefix("bool") {
                    Some(rest) if output && rest.trim_start().starts_with('=') => {
                        (true, rest.trim_start())
                    }
                    _ => (false, tail),
                };
                let rhs = tail
                    .strip_prefix('=')
                    .ok_or("expected = expression")?
                    .trim();
                // A bare flag is a flag. Comparisons stay 1 or 0 unless the line says bool.
                let flag = flag || output && matches!(rhs, "true" | "false");
                let mut slot = expr::compile(self, names, rhs, line)?;
                if flag && self.kinds[slot] == Kind::Int {
                    slot = expr::flag(self, slot, line);
                }
                names.insert(name.into(), slot);
                if output {
                    let kind = match (flag, self.kinds[slot]) {
                        (false, kind) => kind,
                        (true, Kind::Int) => Kind::Bool,
                        (true, _) => return Err("expected a true or false expression".into()),
                    };
                    if self.outputs.len() >= 256 {
                        return Err("maximum 256 outputs".into());
                    }
                    self.outputs.push(Output {
                        field: self.fields.len(),
                        slot,
                        kind,
                    });
                }
                self.fields.push(Field {
                    name: name.into(),
                    line,
                    expression: rhs.into(),
                    description,
                    output,
                });
            }
            _ => return Err(format!("unknown statement {keyword:?}")),
        }
        Ok(())
    }

    /// Read an integer range, a decimal range, `bool` or a list of JSON values.
    #[allow(clippy::type_complexity)]
    fn domain(&mut self, tail: &str) -> Result<(Kind, i64, i64, Vec<i64>, Vec<i64>), String> {
        if tail == "bool" {
            return Ok((Kind::Bool, 0, 1, vec![], vec![]));
        }
        let first = tail.split_whitespace().next().unwrap_or("");
        if let Some((lo, hi)) = first.split_once("..") {
            if first.starts_with(|c: char| c == '-' || c.is_ascii_digit()) {
                let places = lo.split_once('.').map_or(0, |(_, f)| f.len());
                if places == 0 && !hi.contains('.') {
                    let examples = tail.split_whitespace().skip(1).map(number);
                    let examples = examples.collect::<Result<Vec<_>, _>>()?;
                    return Ok((Kind::Int, number(lo)?, number(hi)?, examples, vec![]));
                }
                if places > usize::from(kind::MAX_PLACES)
                    || hi.split_once('.').map_or(0, |(_, f)| f.len()) != places
                {
                    return Err("both bounds need the same number of decimal places".into());
                }
                let kind = Kind::decimal(places as u8);
                let read = |s: &str| {
                    kind.scaled(s)
                        .ok_or_else(|| format!("expected {places} decimal places, got {s:?}"))
                };
                let examples = tail.split_whitespace().skip(1).map(read);
                let examples = examples.collect::<Result<Vec<_>, _>>()?;
                return Ok((kind, read(lo)?, read(hi)?, examples, vec![]));
            }
        }
        if !tail.starts_with(|c: char| "\"{[-".contains(c) || c.is_ascii_alphanumeric()) {
            return Err("expected lower..upper, bool or a list of JSON values".into());
        }
        if !tail.starts_with(['"', '{', '[']) && !["null", "true", "false"].contains(&first) {
            return Err("expected lower..upper".into());
        }
        let (mut rest, mut codes) = (tail, Vec::new());
        while !rest.is_empty() {
            let (value, next) = kind::json(rest)?;
            let code = self.intern(value.canonical());
            if codes.contains(&code) {
                return Err("duplicate value in an input list".into());
            }
            codes.push(code);
            rest = next;
        }
        Ok((Kind::Value, 0, codes.len() as i64 - 1, vec![], codes))
    }

    /// `fails CONDITION "Name"` expects the call to raise instead of returning observations.
    fn failure(
        &mut self,
        text: &str,
        line: usize,
        names: &mut HashMap<String, usize>,
        description: String,
    ) -> Result<(), String> {
        if self.inputs.is_empty() || self.outputs.len() > usize::from(self.fails) {
            return Err("declare failures after inputs and before observations".into());
        }
        let (condition, rest) = expr::prefix(self, names, text, line)?;
        if self.kinds[condition] != Kind::Int {
            return Err("expected a true or false condition".into());
        }
        let (name, tail) = kind::json(rest)?;
        let name = name.canonical();
        if !name.starts_with('"') || name.len() < 3 || !tail.is_empty() {
            return Err("expected fails CONDITION \"ErrorName\"".into());
        }
        if !self.fails {
            if names.contains_key("error") {
                return Err("failures already define an observation named error".into());
            }
            let null = self.intern("null".into());
            let slot = expr::constant(self, Kind::Value, null);
            names.insert("error".into(), slot);
            self.outputs.push(Output {
                field: self.fields.len(),
                slot,
                kind: Kind::Value,
            });
            self.fields.push(Field {
                name: "error".into(),
                line,
                expression: text.into(),
                description,
                output: true,
            });
            self.fails = true;
        } else {
            let field = self.outputs[0].field;
            self.fields[field].expression += &format!("; {text}");
        }
        let code = self.intern(name);
        expr::fail(self, condition, code, line);
        Ok(())
    }
}
