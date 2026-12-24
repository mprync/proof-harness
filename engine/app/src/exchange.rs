//! The runner owns the application. Only the returned observations can be certified.
use super::{audit, emit, read_contract, Result, Source};
use proof_harness_bridge::{cells::write_row, repeats, External, Pairs, Request};
use proof_harness_rules::{Plan, Value};
use serde::Serialize;
use serde_json::{json, value::RawValue};
use sha2::{Digest, Sha256};
use std::{
    io::{self, BufRead, Read},
    sync::mpsc::{sync_channel, Receiver, RecvTimeoutError},
    thread,
    time::{Duration, Instant},
};

const LIMIT: usize = 16 << 20;

#[derive(Serialize)]
struct Cases<'a> {
    op: &'static str,
    contract: &'a str,
    last: bool,
    rows: Box<RawValue>,
}

/// Write each case as its row number and the application's own values.
fn encode(plan: &Plan, rows: &[Vec<i64>]) -> Result<Box<RawValue>> {
    let mut text = String::from("[");
    for (i, row) in rows.iter().enumerate() {
        text.push_str(if i == 0 { "[" } else { ",[" });
        text.push_str(&row[0].to_string());
        text.push(',');
        write_row(plan, &row[1..], &mut text)?;
        text.push(']');
    }
    text.push(']');
    RawValue::from_string(text).map_err(|e| e.to_string())
}

/// Read the observations. A special reply is recognised by its parsed name.
fn decode(plan: &Plan, line: &[u8]) -> Result<(String, Vec<i64>, Vec<Value>)> {
    let text = std::str::from_utf8(line).map_err(|e| e.to_string())?;
    let reply = Value::read(text)?;
    let (Value::Record(fields), Some(Value::Text(contract)), Some(Value::List(rows))) =
        (&reply, reply.get("contract"), reply.get("rows"))
    else {
        return Err("expected a runner reply with its contract and rows".into());
    };
    if fields.len() != 2 {
        return Err("expected only the contract and rows".into());
    }
    let (mut ids, mut whole) = (
        Vec::with_capacity(rows.len()),
        Vec::with_capacity(rows.len()),
    );
    for (i, row) in rows.iter().enumerate() {
        let Value::List(cells) = row else {
            return Err(format!("runner row {i} is not a list"));
        };
        let (id, cells) = cells
            .split_first()
            .ok_or_else(|| format!("runner row {i} is empty"))?;
        ids.push(id.scaled(0).ok_or("invalid runner row ID")?);
        let special = |cell: &Value| {
            ["$return", "$raised", "$orders", "$threads"]
                .iter()
                .any(|name| cell.get(name).is_some())
        };
        // An integer contract still refuses other numbers and types outright.
        let integer = |cell: &Value| {
            let mut text = String::new();
            cell.send(&mut text);
            cell.unsupported() || special(cell) || text.parse::<i64>().is_ok()
        };
        if !plan.typed() && !cells.iter().all(integer) {
            return Err(format!("runner row {i} needs signed 64-bit integers"));
        }
        whole.push(match cells {
            // A sequence returns one list of results, just as it receives one list of steps.
            [cell] if plan.sequence() || special(cell) => cell.clone(),
            _ if plan.sequence() => {
                return Err(format!("runner row {i} needs one list of results"))
            }
            _ => Value::List(cells.into()),
        });
    }
    Ok((contract.to_string(), ids, whole))
}

// Bound each read and allow the CLI to exit even when the caller never closes stdin.
fn reader() -> Result<Receiver<Result<Vec<u8>>>> {
    let (tx, rx) = sync_channel(0);
    thread::Builder::new()
        .name("runner-input".into())
        .spawn(move || {
            let mut input = io::stdin().lock();
            loop {
                let mut line = Vec::new();
                let result = input
                    .by_ref()
                    .take(LIMIT as u64 + 1)
                    .read_until(b'\n', &mut line);
                let eof = matches!(result, Ok(0));
                let reply = match result {
                    Err(e) => Err(e.to_string()),
                    Ok(0) => Ok(line),
                    Ok(n) if n <= LIMIT && line.last() == Some(&b'\n') => Ok(line),
                    Ok(_) => Err("oversized or truncated runner reply".into()),
                };
                if tx.send(reply).is_err() || eof {
                    break;
                }
            }
        })
        .map_err(|e| e.to_string())?;
    Ok(rx)
}

fn indexed(id: u64, row: &[i64]) -> Vec<i64> {
    [&[id as i64], row].concat()
}

pub(super) fn run(
    source: &Source,
    batch: usize,
    timeout_ms: u64,
    fresh: bool,
    calls: Option<u64>,
) -> Result<u8> {
    let plan = &source.plan;
    let count = plan.domain_size()?;
    let req = Request {
        seed: 0,
        count,
        exhaustive: true,
        fresh,
        calls,
        ..Request::default()
    }
    .for_plan(plan);
    req.validate(plan)?;
    if !(1..=65536).contains(&batch) || !(1..=86_400_000).contains(&timeout_ms) {
        return Err("batch must be 1..65536 and timeout-ms must be 1..86400000".into());
    }
    let width = plan.outputs().len();
    let batch = if plan.threads() { req.batch } else { batch };
    let n = batch.min(count as usize);
    if 256 + 24 * n * (width.max(plan.inputs().len()) + 1) > LIMIT {
        return Err("runner frame exceeds 16 MiB limit, lower the batch size".into());
    }
    let rx = reader()?;
    let timeout = Duration::from_millis(timeout_ms);
    let receive = || {
        rx.recv_timeout(timeout).map_err(|e| match e {
            RecvTimeoutError::Timeout => "runner reply timeout",
            RecvTimeoutError::Disconnected => "runner input stopped",
        })?
    };
    // Send one batch and read what the application returned for it.
    let trade = |rows: &[Vec<i64>], last| {
        emit(Cases {
            op: "cases",
            contract: &source.hash,
            last,
            rows: encode(plan, rows)?,
        })?;
        let (contract, ids, returned) = decode(plan, &receive()?)?;
        if contract != source.hash || ids.len() != rows.len() {
            let at = rows.first().map_or(count as i64, |row| row[0]);
            return Err(format!("wrong contract or row count at index {at}"));
        }
        if let Some((case, _)) = rows.iter().zip(&ids).find(|(case, id)| case[0] != **id) {
            return Err(format!("wrong row ID at index {}", case[0]));
        }
        Ok(returned)
    };
    let mut again = repeats(&source.hash, &req).peekable();
    let mut checker = External::new(plan);
    let mut domain = plan.enumerate()?;
    let mut inputs = Sha256::new();
    let mut bytes = Vec::new();
    let mut decoded = vec![0; plan.inputs().len()];
    let mut rows = Vec::with_capacity(n);
    for base in (0..count).step_by(batch) {
        let end = (base + batch as u64).min(count);
        rows.clear();
        for id in base..end {
            let row = domain.next_row().ok_or("domain ended early")?;
            audit::decode(plan, id, &mut decoded);
            if row != decoded {
                return Err(format!("wrong exhaustive input at index {id}"));
            }
            audit::append(&mut inputs, &mut bytes, id, row);
            rows.push(indexed(id, row));
        }
        let last = end == count && again.peek().is_none();
        let returned = trade(&rows, last)?;
        checker.check(&rows, &returned, Instant::now() + timeout)?;
    }
    if again.peek().is_some() && checker.failed() {
        // Only a run that matched is worth repeating. An empty batch ends the conversation.
        trade(&[], true)?;
    } else {
        while again.peek().is_some() {
            rows.clear();
            for id in again.by_ref().take(batch) {
                plan.row_at(id, &mut decoded);
                rows.push(indexed(id, &decoded));
            }
            let returned = trade(&rows, again.peek().is_none())?;
            checker.check_again(&rows, &returned, (count, Instant::now() + timeout))?;
        }
    }
    if !receive()?.is_empty() {
        return Err("unexpected data after final runner reply".into());
    }
    if read_contract(&source.path)?.1 != source.hash {
        return Err("contract changed during exchange".into());
    }
    let mut verdict = checker.finish();
    let failed = verdict["failed"] != 0;
    if let Some(pairs) = Pairs::of(&req).filter(|_| !failed) {
        verdict["pairs"] = json!(pairs);
    }
    verdict["status"] = if failed { "fail" } else { "verified" }.into();
    verdict["scope"] = "external_observations".into();
    verdict["coverage"] = "exhaustive".into();
    verdict["contract"] = source.hash.as_str().into();
    verdict["flow"] = plan.name().into();
    verdict["executed"] = count.into();
    verdict["inputs"] = hex::encode(inputs.finalize()).into();
    emit(verdict)?;
    Ok(u8::from(failed))
}
