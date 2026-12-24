//! Reconstruct a successful finite trace independently of worker I/O and the live cursor.
use super::{read_contract, Report, Result, Source};
use proof_harness_bridge::{bounds, Pairs};
use proof_harness_rules::Judge;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

pub(super) fn append(hash: &mut Sha256, bytes: &mut Vec<u8>, id: u64, row: &[i64]) {
    bytes.clear();
    bytes.extend_from_slice(&id.to_le_bytes());
    for value in row {
        bytes.extend_from_slice(&value.to_le_bytes());
    }
    hash.update(bytes);
}

// Call only after validating the bounded domain. Independent of the live cursor.
pub(super) fn decode(plan: &super::Plan, mut id: u64, row: &mut [i64]) {
    for (cell, d) in row.iter_mut().zip(plan.inputs()).rev() {
        let width = (d.hi - d.lo + 1) as u64;
        *cell = d.lo + (id % width) as i64;
        id /= width;
    }
}

pub(super) fn verify(source: &Source, report: Report) -> Result<Value> {
    let plan = &source.plan;
    report.request.validate(plan)?;
    let rows = report.request.count;
    if plan.unpredictable() || plan.threads() || report.orders != 0 {
        return Err(
            "the contract cannot predict every observation, so replay this record instead".into(),
        );
    }
    if !report.request.exhaustive
        || report.status != "pass"
        || report.flow != plan.name()
        || report.contract != source.hash
        || report.executed != rows
        || !bounds(&report.request).contains(&report.repeated)
        || report.pairs != Pairs::of(&report.request)
        || report.failed != 0
        || report.first.is_some()
        || report.pid == 0
        || report.worker.len() != 64
        || !report
            .worker
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    {
        return Err("expected a complete passing exhaustive record for this contract".into());
    }
    let mut inputs = Sha256::new();
    let mut outputs = Sha256::new();
    let mut bytes = Vec::new();
    let mut row = vec![0; plan.inputs().len()];
    let mut checks = 0;
    let mut eval = (!plan.rich()).then(|| plan.evaluator());
    let mut judge = Judge::default();
    for id in 0..rows {
        decode(plan, id, &mut row);
        append(&mut inputs, &mut bytes, id, &row);
        if let Some(eval) = &mut eval {
            append(&mut outputs, &mut bytes, id, eval.evaluate(&row)?);
            checks += eval.compared();
        } else {
            let (_, trace) = judge.expect(plan, &row)?;
            append(&mut outputs, &mut bytes, id, &[trace.len() as i64]);
            outputs.update(trace);
            checks += judge.compared();
        }
    }
    if report.checks != checks
        || report.inputs != hex::encode(inputs.finalize())
        || report.observations != hex::encode(outputs.finalize())
        || read_contract(&source.path)?.1 != source.hash
    {
        return Err("contract or exhaustive trace changed".into());
    }
    Ok(json!({
        "status": "verified", "scope": "contract_traces", "contract": source.hash,
        "rows": rows, "checks": report.checks, "inputs": report.inputs,
        "observations": report.observations,
    }))
}
