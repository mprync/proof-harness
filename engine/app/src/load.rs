//! `load` reads one plan as JSON from stdin and writes one JSON outcome. Bytes travel as hexadecimal text.
use proof_harness_bridge::Result;
use proof_harness_load::{run, Plan, Text};
use serde::Deserialize;
use serde_json::json;
use std::{io, time::Duration};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Wire {
    port: u16,
    head: Vec<String>,
    body: Option<Vec<String>>,
    users: u16,
    seconds: f64,
    rate: Option<f64>,
    within: f64,
    headers: Vec<String>,
    bodies: bool,
    each: bool,
}

fn text(pieces: Vec<String>) -> Result<Text> {
    let pieces = pieces
        .iter()
        .map(hex::decode)
        .collect::<std::result::Result<_, _>>();
    pieces.map(Text).map_err(|e| e.to_string())
}

pub fn load() -> Result<()> {
    let wire: Wire = serde_json::from_reader(io::stdin().lock()).map_err(|e| e.to_string())?;
    let seconds = |value| Duration::try_from_secs_f64(value).map_err(|e| e.to_string());
    let outcome = run(&Plan {
        port: wire.port,
        head: text(wire.head)?,
        body: wire.body.map(text).transpose()?,
        users: wire.users.max(1).into(),
        span: seconds(wire.seconds)?,
        rate: wire.rate,
        within: seconds(wire.within)?,
        headers: wire.headers,
        bodies: wire.bodies,
        each: wire.each,
    })?;
    let failed: Vec<_> = outcome
        .failed
        .iter()
        .map(|(reason, (count, first))| json!({"reason": reason, "count": count, "first": first}))
        .collect();
    let answers: Vec<_> = outcome
        .answers
        .iter()
        .map(|answer| {
            let shown = &answer.shown;
            json!({"status": shown.status, "headers": shown.headers, "body": hex::encode(&shown.body),
                   "count": answer.count, "first": answer.first})
        })
        .collect();
    crate::emit(
        json!({"elapsed": outcome.elapsed.as_nanos() as u64, "times": outcome.times,
                       "failed": failed, "answers": answers}),
    )
}
