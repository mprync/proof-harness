//! Read what an application returned for one call. Only the shape is decided here.
use crate::Value;

pub enum Reply<'a> {
    Raised {
        name: &'a str,
        message: &'a str,
    },
    /// One value for each observation, or none where the application left it out.
    Values(Vec<Option<&'a Value>>),
    /// One returned record that has a value under the observation's name. The expected
    /// value decides whether the record or that value was meant.
    Either {
        whole: &'a Value,
        inner: &'a Value,
    },
}

type Result<T> = std::result::Result<T, String>;

/// Split a row into its orders. An ordinary reply has a single unnamed one.
pub fn orders(row: &Value) -> Result<Vec<(Option<&str>, &Value)>> {
    let Some(orders) = row.get("$orders") else {
        return Ok(vec![(None, row)]);
    };
    let (Value::Record(fields), Value::List(orders)) = (row, orders) else {
        return Err("$orders needs a list".into());
    };
    if fields.len() != 1 || orders.is_empty() {
        return Err("$orders needs at least one order and nothing beside it".into());
    }
    let mut out: Vec<(Option<&str>, &Value)> = Vec::with_capacity(orders.len());
    for order in orders.iter() {
        let (Value::Record(fields), Some(Value::Text(name)), Some(result)) =
            (order, order.get("order"), order.get("result"))
        else {
            return Err("each order needs an order name and a result".into());
        };
        if fields.len() != 2 || name.is_empty() {
            return Err("each order needs an order name and a result".into());
        }
        if out.iter().any(|(other, _)| *other == Some(&**name)) {
            return Err(format!("order {name:?} is repeated"));
        }
        out.push((Some(name), result));
    }
    Ok(out)
}

impl<'a> Reply<'a> {
    /// Match one reply to named observations. A mismatch in type is evidence, not an error.
    pub fn read(raw: &'a Value, names: &[String]) -> Result<Self> {
        let count = names.len();
        let positional = |items: &'a [Value]| {
            if items.len() != count {
                return Err(format!("returned {} values, expected {count}", items.len()));
            }
            Ok(Reply::Values(items.iter().map(Some).collect()))
        };
        let named =
            |value: &'a Value| Reply::Values(names.iter().map(|name| value.get(name)).collect());
        if raw.get("$orders").is_some() {
            return Err("an order cannot contain other orders".into());
        }
        if let Some(name) = raw.get("$raised") {
            let Value::Text(name) = name else {
                return Err("$raised needs the error's name".into());
            };
            if raw.get("$return").is_some() {
                return Err("a call either returns or raises".into());
            }
            let message = match raw.get("message") {
                Some(Value::Text(message)) => message,
                _ => "",
            };
            return Ok(Reply::Raised { name, message });
        }
        let Some(value) = raw.get("$return") else {
            return match raw {
                Value::List(items) => positional(items),
                Value::Record(_) => Ok(named(raw)),
                _ => Err("is not a JSON array or object".into()),
            };
        };
        if !matches!(raw, Value::Record(fields) if fields.len() == 1) {
            return Err("$return must stand alone".into());
        }
        if let [name] = names {
            return Ok(match value.get(name) {
                Some(inner) => Reply::Either {
                    whole: value,
                    inner,
                },
                None => Reply::Values(vec![Some(value)]),
            });
        }
        match value {
            Value::List(items) => positional(items),
            Value::Record(_) => Ok(named(value)),
            // A single value cannot supply several observations.
            _ => {
                let mut out = vec![None; count];
                if let Some(first) = out.first_mut() {
                    *first = Some(value);
                }
                Ok(Reply::Values(out))
            }
        }
    }
}

/// Object addresses differ between runs and would make a repeated failure look new.
pub fn stable(message: &str) -> String {
    let mut out = String::new();
    let mut rest = message;
    while let Some(at) = rest.find("0x") {
        out.push_str(&rest[..at + 2]);
        rest = rest[at + 2..].trim_start_matches(|c: char| c.is_ascii_hexdigit());
    }
    out.push_str(rest);
    out.chars().take(500).collect()
}
