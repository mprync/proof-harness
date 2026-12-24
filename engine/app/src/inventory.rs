//! Read a bounded set of contracts without executing a worker or expanding inputs.
use super::{emit, Plan, Result};
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::{
    fs::File,
    io::{self, Read},
    thread,
};

#[derive(Serialize)]
struct Contract<'a> {
    path: &'a str,
    contract: String,
    /// Null when an input can only be sampled.
    rows: Option<u64>,
    inputs: usize,
    outputs: usize,
}

#[derive(Serialize)]
struct Inventory<'a> {
    contracts: Vec<Contract<'a>>,
}

fn limited(reader: impl Read, buffer: &mut Vec<u8>, limit: usize) -> Result<()> {
    buffer.clear();
    reader
        .take(limit as u64 + 1)
        .read_to_end(buffer)
        .map_err(|e| e.to_string())?;
    if buffer.len() > limit {
        return Err(format!("input exceeds {limit} bytes"));
    }
    Ok(())
}

fn inspect<'a>(path: &'a str, raw: &mut Vec<u8>) -> Result<Contract<'a>> {
    let file = File::open(path).map_err(|e| e.to_string())?;
    if !file.metadata().map_err(|e| e.to_string())?.is_file() {
        return Err("expected a regular contract file".into());
    }
    limited(file, raw, 1 << 20)?;
    let plan = Plan::compile(std::str::from_utf8(raw).map_err(|e| e.to_string())?)?;
    let outputs = plan.outputs().len();
    Ok(Contract {
        path,
        contract: hex::encode(Sha256::digest(raw)),
        rows: if plan.inputs().iter().any(|d| d.any) {
            None
        } else {
            Some(plan.domain_size()?)
        },
        inputs: plan.inputs().len(),
        outputs,
    })
}

fn chunk(paths: &[String]) -> Result<Vec<Contract<'_>>> {
    let mut buffer = Vec::with_capacity(1024);
    paths
        .iter()
        .map(|p| inspect(p, &mut buffer).map_err(|e| format!("contract {p}: {e}")))
        .collect()
}

pub(super) fn run() -> Result<()> {
    let mut bytes = Vec::new();
    limited(io::stdin().lock(), &mut bytes, 16 << 20)?;
    let paths: Vec<String> = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
    if !(1..=4096).contains(&paths.len()) {
        return Err("expected 1..4096 contract paths".into());
    }
    let contracts = if paths.len() < 128 {
        chunk(&paths)?
    } else {
        // More than two simultaneous readers slowed metadata-heavy local scans.
        let (first, second) = paths.split_at(paths.len() / 2);
        thread::scope(|scope| -> Result<_> {
            let other = scope.spawn(|| chunk(second));
            let mut entries = chunk(first)?;
            entries.extend(other.join().map_err(|_| "inventory reader failed")??);
            Ok(entries)
        })?
    };
    emit(Inventory { contracts })
}
