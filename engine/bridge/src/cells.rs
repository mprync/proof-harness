//! Translate engine cells to the JSON values an application really accepts and returns.
use crate::Result;
use proof_harness_rules::{
    reply::{self, Reply},
    Kind, Plan, Value,
};
use serde_json::{Map, Value as Json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap, HashSet};

/// What the application returned beyond the values a contract can name.
/// These cells always differ from the expectation, whatever number stands in for them.
#[derive(Default)]
pub struct Unlisted {
    pub cells: HashMap<(usize, usize), Value>,
    pub raised: HashSet<usize>,
    /// Every named order of a row that ran its concurrent calls more than once.
    pub orders: BTreeMap<usize, Vec<Order>>,
}

/// What one row returned in one order. Its own unlisted values are under row 0.
pub struct Order {
    pub name: String,
    pub cells: Vec<i64>,
    pub unlisted: Unlisted,
}

impl Unlisted {
    pub fn clear(&mut self) {
        self.cells.clear();
        self.raised.clear();
        self.orders.clear();
    }
    /// The first observation of a row that no expected value can equal.
    pub fn first(&self, row: usize, columns: usize) -> Option<usize> {
        if self.cells.is_empty() {
            return None;
        }
        (0..columns).find(|&column| self.cells.contains_key(&(row, column)))
    }
}

/// Append one input row as positional JSON values.
pub fn write_row(plan: &Plan, row: &[i64], line: &mut String) -> Result<()> {
    if let Some(values) = plan.values(row) {
        for (i, value) in values.iter().enumerate() {
            if i != 0 {
                line.push(',');
            }
            value.send(line);
        }
        return Ok(());
    }
    for (i, (d, &cell)) in plan.inputs().iter().zip(row).enumerate() {
        if i != 0 {
            line.push(',');
        }
        match d.kind {
            Kind::Bool => line.push_str(if cell != 0 { "true" } else { "false" }),
            Kind::Value => line.push_str(plan.choice(i, cell).ok_or("input is outside its list")?),
            kind => line.push_str(&kind.number(cell)),
        }
    }
    Ok(())
}

fn stand_in(value: &Value) -> i64 {
    let digest = Sha256::digest(value.canonical().as_bytes());
    i64::from_le_bytes(digest[..8].try_into().unwrap())
}

fn read_cell(plan: &Plan, kind: Kind, value: &Value) -> Option<i64> {
    match (kind, value) {
        (_, Value::Marked(_)) => {
            read_cell(plan, kind, &value.settle(matches!(kind, Kind::Decimal(_))))
        }
        (Kind::Bool, Value::Bool(b)) => Some((*b).into()),
        (Kind::Bool, _) => None,
        (Kind::Value, _) if value.unsupported() => None,
        (Kind::Value, _) => plan.code(&value.canonical()),
        (Kind::Int, _) => value.scaled(0),
        (Kind::Decimal(places), _) => value.scaled(places),
    }
}

/// Reads application results as the cells of one contract.
pub struct Reader<'a> {
    plan: &'a Plan,
    kinds: Vec<Kind>,
    /// What the application returns: every observation except the expected error.
    names: Vec<String>,
}

impl<'a> Reader<'a> {
    pub fn new(plan: &'a Plan) -> Self {
        let returned = plan.outputs().skip(plan.fails().into());
        Self {
            plan,
            kinds: plan.output_kinds().collect(),
            names: returned.map(|field| field.name.clone()).collect(),
        }
    }

    /// True when replies stay whole, because the contract compares exact values.
    pub fn rich(&self) -> bool {
        self.plan.rich()
    }

    /// Read one row. A mismatch in type is evidence, not a protocol error.
    pub fn read(
        &self,
        row: usize,
        raw: &Value,
        unlisted: &mut Unlisted,
        mut put: impl FnMut(usize, i64),
    ) -> Result<()> {
        let at = |e| format!("row {row} {e}");
        for (name, result) in reply::orders(raw).map_err(at)? {
            let Some(name) = name else {
                return self.one(row, result, unlisted, put).map_err(at);
            };
            let mut order = Order {
                name: name.into(),
                cells: vec![0; self.kinds.len()],
                unlisted: Unlisted::default(),
            };
            let cells = &mut order.cells;
            self.one(0, result, &mut order.unlisted, |column, value| {
                cells[column] = value
            })
            .map_err(|e| at(format!("order {name}: {e}")))?;
            let orders = unlisted.orders.entry(row).or_default();
            if orders.is_empty() {
                for (column, &value) in order.cells.iter().enumerate() {
                    put(column, value);
                }
            }
            orders.push(order);
        }
        Ok(())
    }

    fn one(
        &self,
        row: usize,
        raw: &Value,
        unlisted: &mut Unlisted,
        mut put: impl FnMut(usize, i64),
    ) -> Result<()> {
        let (plan, shift) = (self.plan, usize::from(self.plan.fails()));
        let values = match Reply::read(raw, &self.names)? {
            Reply::Raised { name, message } => {
                let named = Value::text(name);
                let known = plan.code(&named.canonical()).filter(|_| plan.fails());
                put(0, known.unwrap_or_else(|| stand_in(&named)));
                if known.is_none() {
                    let detail = format!("raised {name}: {}", reply::stable(message));
                    unlisted.cells.insert((row, 0), Value::text(&detail));
                    unlisted.raised.insert(row);
                }
                for column in 1..self.kinds.len() {
                    put(column, 0);
                }
                return Ok(());
            }
            // The whole record was meant only when the contract names that record.
            Reply::Either { whole, inner } => {
                let listed = self.kinds[shift] == Kind::Value
                    && read_cell(plan, Kind::Value, whole).is_some();
                vec![Some(if listed { whole } else { inner })]
            }
            Reply::Values(values) => values,
        };
        for (column, value) in values.into_iter().enumerate() {
            let column = column + shift;
            let known = value.and_then(|value| read_cell(plan, self.kinds[column], value));
            put(
                column,
                known.unwrap_or_else(|| {
                    let value = value.cloned().unwrap_or_else(|| Value::text("(missing)"));
                    let cell = stand_in(&value);
                    unlisted.cells.insert((row, column), value);
                    cell
                }),
            );
        }
        if plan.fails() {
            put(0, plan.code("null").ok_or("missing success marker")?);
        }
        Ok(())
    }
}

fn render(kind: Kind, cell: i64, text: Option<&str>) -> Json {
    match kind {
        Kind::Bool => Json::Bool(cell != 0),
        Kind::Int => Json::from(cell),
        Kind::Decimal(_) => Json::from(kind.number(cell)),
        Kind::Value => text
            .and_then(|t| serde_json::from_str(t).ok())
            .unwrap_or(Json::Null),
    }
}

/// Name the values of one row.
pub fn inputs(plan: &Plan, row: &[i64]) -> Json {
    let named = plan.inputs().iter().map(|d| d.name.clone());
    let fields: Map<String, Json> = match plan.values(row) {
        Some(values) => named.zip(values.iter().map(Value::shown)).collect(),
        None => {
            let cells = plan.inputs().iter().zip(row).enumerate();
            named
                .zip(cells.map(|(i, (d, &cell))| render(d.kind, cell, plan.choice(i, cell))))
                .collect()
        }
    };
    Json::Object(fields)
}

/// Name the values of the first failure in the application's own terms.
pub fn shown(
    plan: &Plan,
    row: usize,
    input: &[i64],
    expected: &[i64],
    actual: &[i64],
    unlisted: &Unlisted,
) -> Json {
    let success = plan.code("null");
    let outputs = |cells: &[i64], actual: bool| -> Map<String, Json> {
        let failed =
            plan.fails() && Some(cells[0]) != success || actual && unlisted.raised.contains(&row);
        plan.outputs()
            .zip(plan.output_kinds())
            .zip(cells)
            .enumerate()
            .filter(|(i, _)| *i == 0 || !failed)
            .map(|(i, ((field, kind), &cell))| {
                let value = match unlisted.cells.get(&(row, i)).filter(|_| actual) {
                    // Many JSON readers would round this number to the expected one.
                    Some(value @ (Value::Number(_) | Value::Huge(_)))
                        if matches!(kind, Kind::Decimal(_)) =>
                    {
                        Json::from(value.canonical())
                    }
                    // A decimal is written in quotes, so a text would look like the number.
                    Some(Value::Text(text))
                        if matches!(kind, Kind::Decimal(_))
                            && text.trim().parse::<f64>().is_ok() =>
                    {
                        Json::from(format!("{text} (text, not a number)"))
                    }
                    Some(value) => value.shown(),
                    None => render(kind, cell, plan.symbol(cell)),
                };
                (field.name.clone(), value)
            })
            .collect()
    };
    serde_json::json!({
        "input": inputs(plan, input), "expected": outputs(expected, false), "actual": outputs(actual, true),
    })
}
