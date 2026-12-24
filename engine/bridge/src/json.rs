//! Adapt positional JSON streams to the same checked integer rows as binary workers.
use crate::{
    cells::{write_row, Reader, Unlisted},
    Protocol, Result,
};
use proof_harness_rules::{Plan, Value};
use std::io::{BufRead, Read, Write};

const HEADER: usize = 24;

pub(super) fn exchange(
    (protocol, numbered): (Protocol, bool),
    writer: &mut impl Write,
    reader: &mut impl BufRead,
    frame: &[u8],
    reply: &mut [u8],
) -> Result<()> {
    // Both buffers are sized by the verifier. JSON commands have no control frames.
    reply[..HEADER].copy_from_slice(&frame[..HEADER]);
    reply[..4].copy_from_slice(b"RFO1");
    let n = u32::from_le_bytes(frame[4..8].try_into().unwrap()) as usize;
    if n == 0 {
        return Ok(());
    }
    let batch = protocol == Protocol::JsonBatch;
    let chunk = if batch { n } else { 1 };
    let source_width = (frame.len() - HEADER) / n;
    let target_width = (reply.len() - HEADER) / n;
    let limit = (chunk * target_width * 4 + 64).max(4096);
    if limit > 16 << 20 || chunk * source_width * 3 > 16 << 20 {
        return Err("JSON batch exceeds 16 MiB limit, lower the batch size".into());
    }
    let mut line = Vec::new();
    let mut values = Vec::with_capacity(source_width / 8);
    let source = frame[HEADER..].chunks_exact(chunk * source_width);
    let target = reply[HEADER..].chunks_exact_mut(chunk * target_width);
    for (inputs, outputs) in source.zip(target) {
        line.clear();
        if batch {
            line.push(b'[');
        }
        for (i, row) in inputs.chunks_exact(source_width).enumerate() {
            if i != 0 {
                line.push(b',');
            }
            values.clear();
            values.extend(
                row[if numbered { 0 } else { 8 }..]
                    .as_chunks::<8>()
                    .0
                    .iter()
                    .map(|&v| i64::from_le_bytes(v)),
            );
            serde_json::to_writer(&mut line, &values).map_err(|e| e.to_string())?;
        }
        if batch {
            line.push(b']');
        }
        line.push(b'\n');
        writer
            .write_all(&line)
            .map_err(|e| format!("JSON write: {e}"))?;
        line.clear();
        reader
            .take(limit as u64 + 1)
            .read_until(b'\n', &mut line)
            .map_err(|e| format!("JSON read or deadline: {e}"))?;
        if line.len() > limit || line.last() != Some(&b'\n') {
            return Err("missing, truncated or oversized JSON response".into());
        }
        refused(&line)?;
        if batch {
            let rows: Vec<Vec<i64>> = match serde_json::from_slice(&line) {
                Ok(rows) => rows,
                Err(e) => match spelled(&line) {
                    Some(Value::List(rows)) => rows.iter().map(whole).collect::<Option<_>>(),
                    _ => None,
                }
                .ok_or_else(|| e.to_string())?,
            };
            if rows.len() != chunk {
                return Err("wrong JSON batch length".into());
            }
            for ((input, output), row) in inputs
                .chunks_exact(source_width)
                .zip(outputs.chunks_exact_mut(target_width))
                .zip(rows)
            {
                store(input, output, &row)?;
            }
        } else {
            let row: Vec<i64> = serde_json::from_slice(&line).or_else(|e| {
                let row = spelled(&line).as_ref().and_then(whole);
                row.ok_or_else(|| e.to_string())
            })?;
            store(inputs, outputs, &row)?;
        }
    }
    Ok(())
}

/// A worker that cannot observe a case says why, in place of the reply or after the last one.
pub fn refused(line: &[u8]) -> Result<()> {
    #[derive(serde::Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Refusal {
        #[serde(rename = "$error")]
        reason: String,
    }
    if line.starts_with(br#"{"$error":"#) {
        if let Ok(refusal) = serde_json::from_slice::<Refusal>(line) {
            return Err(refusal.reason);
        }
    }
    Ok(())
}

/// Read a reply again with every spelling of a whole number, such as 1e3 or 2.0. It is slower and rare.
fn spelled(line: &[u8]) -> Option<Value> {
    Value::read(std::str::from_utf8(line).ok()?.trim_end()).ok()
}

fn whole(row: &Value) -> Option<Vec<i64>> {
    let Value::List(items) = row else { return None };
    let cell = |item: &Value| match item {
        Value::Number(n) => n.integer()?.try_into().ok(),
        _ => None,
    };
    items.iter().map(cell).collect()
}

fn store(input: &[u8], output: &mut [u8], values: &[i64]) -> Result<()> {
    if values.len() != output.len() / 8 - 1 {
        return Err("wrong JSON observation count".into());
    }
    output[..8].copy_from_slice(&input[..8]);
    for (cell, value) in output[8..].as_chunks_mut::<8>().0.iter_mut().zip(values) {
        *cell = value.to_le_bytes();
    }
    Ok(())
}

/// What a JSON worker returned beyond the 64-bit cells.
#[derive(Default)]
pub(super) struct Replies {
    pub unlisted: Unlisted,
    /// Complete rows, for a contract over exact values.
    pub rows: Vec<Value>,
}

impl Replies {
    pub fn clear(&mut self) {
        self.unlisted.clear();
        self.rows.clear();
    }
    /// Keep one row, as cells where the contract has them.
    pub fn store(
        &mut self,
        table: &Reader,
        row: usize,
        raw: &Value,
        cells: &mut [u8],
    ) -> Result<()> {
        if table.rich() {
            self.rows.push(raw.clone());
            return Ok(());
        }
        table.read(row, raw, &mut self.unlisted, |column, value| {
            cells[column * 8..][..8].copy_from_slice(&value.to_le_bytes());
        })
    }
}

/// Carry typed rows. Every reply line is bounded, whatever text the application returns.
pub(super) fn values(
    (protocol, numbered): (Protocol, bool),
    writer: &mut impl Write,
    reader: &mut impl BufRead,
    plan: &Plan,
    (frame, reply): (&[u8], &mut [u8]),
    replies: &mut Replies,
) -> Result<()> {
    const LIMIT: u64 = 16 << 20;
    replies.clear();
    reply[..HEADER].copy_from_slice(&frame[..HEADER]);
    reply[..4].copy_from_slice(b"RFO1");
    let n = u32::from_le_bytes(frame[4..8].try_into().unwrap()) as usize;
    if n == 0 {
        return Ok(());
    }
    let batch = protocol != Protocol::JsonLines;
    let chunk = if batch { n } else { 1 };
    let source = (frame.len() - HEADER) / n;
    let target = (reply.len() - HEADER) / n;
    let table = Reader::new(plan);
    let (mut line, mut bytes, mut cells) = (String::new(), Vec::new(), Vec::new());
    for first in (0..n).step_by(chunk) {
        line.clear();
        if batch {
            line.push('[');
        }
        for row in first..first + chunk {
            if row != first {
                line.push(',');
            }
            let input = &frame[HEADER + row * source..][..source];
            cells.clear();
            cells.extend(
                input[8..]
                    .as_chunks::<8>()
                    .0
                    .iter()
                    .map(|&v| i64::from_le_bytes(v)),
            );
            line.push('[');
            if numbered {
                let id = i64::from_le_bytes(input[..8].try_into().unwrap());
                let comma = if cells.is_empty() { "" } else { "," };
                line.push_str(&format!("{id}{comma}"));
            }
            write_row(plan, &cells, &mut line)?;
            line.push(']');
            reply[HEADER + row * target..][..8].copy_from_slice(&input[..8]);
        }
        if batch {
            line.push(']');
        }
        line.push('\n');
        if line.len() as u64 > LIMIT {
            return Err("JSON batch exceeds 16 MiB limit, lower the batch size".into());
        }
        writer
            .write_all(line.as_bytes())
            .and_then(|_| writer.flush())
            .map_err(|e| format!("worker write: {e}"))?;
        bytes.clear();
        reader
            .take(LIMIT + 1)
            .read_until(b'\n', &mut bytes)
            .map_err(|e| format!("worker read or deadline: {e}"))?;
        if bytes.is_empty() {
            return Err(crate::process::stopped("worker stopped before replying"));
        }
        if bytes.pop() != Some(b'\n') || bytes.len() as u64 > LIMIT {
            return Err("worker JSON reply is missing, truncated or too large".into());
        }
        refused(&bytes)?;
        let text = std::str::from_utf8(&bytes).map_err(|e| format!("invalid worker JSON: {e}"))?;
        let value = Value::read(text).map_err(|e| format!("invalid worker JSON: {e}"))?;
        let rows = match &value {
            Value::List(rows) if batch => &rows[..],
            _ if batch => return Err("invalid worker JSON: expected a list of rows".into()),
            row => std::slice::from_ref(row),
        };
        if rows.len() != chunk {
            return Err(format!("expected {chunk} JSON rows, got {}", rows.len()));
        }
        for (i, raw) in rows.iter().enumerate() {
            let row = first + i;
            let cells = &mut reply[HEADER + row * target + 8..][..target - 8];
            replies.store(&table, row, raw, cells)?;
        }
    }
    Ok(())
}
