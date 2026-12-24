//! Run a bounded group of inline contracts against one explicit command.
use super::{emit, marked_report, Worker};
use proof_harness_bridge::{Report, Request, Result as EngineResult};
use proof_harness_rules::Plan;
use serde::{
    de::{value::MapAccessDeserializer, DeserializeSeed, Error, MapAccess, SeqAccess, Visitor},
    Deserialize, Deserializer,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fmt,
    io::{self, Read},
};

const MAX_BYTES: u64 = 16 * 1024 * 1024;
const MAX_ITEMS: usize = 4096;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Item {
    source: String,
    count: u64,
    seed: u64,
    #[serde(default)]
    exhaustive: bool,
    #[serde(default)]
    fresh: bool,
    calls: Option<u64>,
    #[serde(default)]
    rows: Vec<Vec<String>>,
    most: Option<i64>,
}

impl Item {
    fn request(&self, plan: &Plan) -> Request {
        Request {
            count: self.count,
            seed: self.seed,
            exhaustive: self.exhaustive,
            fresh: self.fresh,
            calls: self.calls,
            rows: self.rows.clone(),
            most: self.most,
            ..Request::default()
        }
        .for_plan(plan)
    }
}

// Derived struct deserialisers also accept positional arrays. Require an object
// while retaining Serde's checks for missing, duplicate and unknown fields.
struct Object;

impl<'de> DeserializeSeed<'de> for Object {
    type Value = Item;

    fn deserialize<D: Deserializer<'de>>(self, de: D) -> Result<Item, D::Error> {
        de.deserialize_map(self)
    }
}

impl<'de> Visitor<'de> for Object {
    type Value = Item;

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("an object with source, count and seed")
    }

    fn visit_map<M: MapAccess<'de>>(self, map: M) -> Result<Item, M::Error> {
        Item::deserialize(MapAccessDeserializer::new(map))
    }
}

struct Items;

impl<'de> Visitor<'de> for Items {
    type Value = Vec<Item>;

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("an array of 1..4096 contracts")
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Vec<Item>, A::Error> {
        let mut items = Vec::new();
        while let Some(item) = seq
            .next_element_seed(Object)
            .map_err(|e| A::Error::custom(format!("batch item {}: {e}", items.len())))?
        {
            if items.len() == MAX_ITEMS {
                return Err(A::Error::custom(format!(
                    "batch item {MAX_ITEMS}: maximum of {MAX_ITEMS} items"
                )));
            }
            items.push(item);
        }
        if items.is_empty() {
            return Err(A::Error::custom("batch requires at least one item"));
        }
        Ok(items)
    }
}

fn read_items() -> EngineResult<Vec<Item>> {
    let mut bytes = Vec::new();
    io::stdin()
        .lock()
        .take(MAX_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|e| e.to_string())?;
    if bytes.len() as u64 > MAX_BYTES {
        return Err("batch exceeds 16 MiB".into());
    }
    let mut de = serde_json::Deserializer::from_slice(&bytes);
    let items = de.deserialize_seq(Items).map_err(|e| e.to_string())?;
    de.end().map_err(|e| e.to_string())?;
    Ok(items)
}

fn at<T>(index: usize, result: EngineResult<T>) -> EngineResult<T> {
    result.map_err(|reason| format!("batch item {index}: {reason}"))
}

fn preflight(items: &[Item]) -> EngineResult<usize> {
    // Reject the whole request before launch. Recompile during execution so
    // thousands of expanded sweeps never have to reside in memory together.
    let mut shape = None;
    let mut window = items.len();
    for (index, item) in items.iter().enumerate() {
        let plan = at(index, Plan::compile(&item.source))?;
        let request = item.request(&plan);
        at(
            index,
            request
                .widen(&plan)
                .and_then(|plan| request.validate(&plan)),
        )?;
        // Bound the compiled plans held at once, including any expanded pins.
        if item.source.len() > 4096 || plan.pins().len() > 64 {
            window = 1;
        } else {
            window = window.min(proof_harness_bridge::pipeline_capacity(&plan, &request));
        }
        if !item.exhaustive && item.count < plan.pins().len() as u64 {
            return Err(format!("batch item {index}: count does not cover all pins"));
        }
        let dimensions = (plan.inputs().len(), plan.outputs().len());
        if *shape.get_or_insert(dimensions) != dimensions {
            return Err(format!(
                "batch item {index}: worker shape differs from item 0"
            ));
        }
    }
    Ok(window)
}

pub(super) fn run(worker: Worker, pipeline: bool) -> EngineResult<u8> {
    let items = read_items()?;
    let capacity = preflight(&items)?;
    let framed = worker.protocol == super::Protocol::Binary;
    let window = if pipeline && framed { capacity } else { 1 };
    let mut session = at(0, worker.session())?;
    let mut reports = Vec::<Report>::with_capacity(items.len());
    for chunk in items.chunks(window) {
        let index = reports.len();
        let mut trials = Vec::with_capacity(chunk.len());
        for (i, item) in chunk.iter().enumerate() {
            let plan = at(index + i, Plan::compile(&item.source))?;
            let hash = hex::encode(Sha256::digest(item.source.as_bytes()));
            let request = item.request(&plan);
            trials.push((plan, hash, request));
        }
        if let [(plan, hash, request)] = &trials[..] {
            reports.push(at(index, session.run(plan, hash, request))?);
        } else {
            reports.extend(session.pipeline(&trials, index)?);
        }
        // EOF is the only reliable boundary between positional JSON contracts.
        if !framed {
            reports[index].kept = at(index, session.finish())?;
        }
        let first = &reports[0];
        if reports[index..]
            .iter()
            .any(|report| first.worker != report.worker || (framed && first.pid != report.pid))
        {
            return Err(format!("batch item {index}: worker changed during batch"));
        }
    }
    let kept = at(reports.len() - 1, session.finish())?;
    if framed {
        // One process answered all of them.
        for report in &mut reports {
            report.kept.clone_from(&kept);
        }
    }

    let failed = reports.iter().any(|report| report.failed != 0);
    let status = if failed { "fail" } else { "pass" };
    let mut response = json!({"status":status, "final":true});
    response["reports"] = Value::Array(
        reports
            .into_iter()
            .map(|report| marked_report(report, true))
            .collect(),
    );
    emit(response)?;
    Ok(u8::from(failed))
}
