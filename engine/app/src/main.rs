//! Explicit worker commands only. Recorded evidence cannot start processes.
mod audit;
mod batch;
mod exchange;
mod inventory;
mod load;
mod shrink;
#[cfg(target_os = "linux")]
mod trace;

use clap::{Args, Parser, Subcommand};
use proof_harness_bridge::{CommandSpec, Kept, Protocol, Report, Request, Result, Session};
use proof_harness_rules::{Judge, Kind, Plan};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::{self, BufRead, Write},
    path::{Path, PathBuf},
    process::ExitCode,
};

#[derive(Parser)]
#[command(version, about = "Evaluate a portable behavioural contract")]
struct Cli {
    #[command(subcommand)]
    cmd: Action,
}

#[derive(Subcommand)]
enum Action {
    /// Compile a contract and list its inputs, expressions, outputs and pinned cases.
    Inspect { contract: PathBuf },
    /// Read a JSON array of contract paths and list finite domains and hashes in order.
    Inventory,
    /// Show a single expected result. Does not run a worker.
    Expect {
        contract: PathBuf,
        #[arg(long)]
        input: Option<String>,
        #[arg(long, default_value_t = 0)]
        index: u64,
        #[arg(long, default_value_t = 42)]
        seed: u64,
    },
    /// List the rows that a sampled run would send, each cell as JSON text. Does not run a worker.
    Draw {
        contract: PathBuf,
        #[arg(long)]
        count: u64,
        #[arg(long)]
        seed: u64,
        /// Largest number that the worker's language holds exactly.
        #[arg(long)]
        most: Option<i64>,
    },
    /// Check a generated range or one JSON input tuple.
    Run {
        contract: PathBuf,
        #[command(flatten)]
        run: Options,
        #[command(flatten)]
        worker: Worker,
    },
    /// Validate an array of inline contracts, reading stdin to EOF.
    Batch {
        /// Send small binary exhaustive requests together with per-contract deadlines.
        #[arg(long)]
        pipeline: bool,
        #[command(flatten)]
        worker: Worker,
    },
    /// Recompute both traces of a passing exhaustive record without starting a worker.
    Audit { contract: PathBuf, record: PathBuf },
    /// Supply every input to a parent runner and verify its indexed JSON observations.
    Exchange {
        contract: PathBuf,
        #[arg(long, default_value_t = 512)]
        batch: usize,
        /// Maximum wait for each response and the final EOF.
        #[arg(long, default_value_t = 15000)]
        timeout_ms: u64,
        /// Every row starts from fresh state, so do not repeat rows in another order.
        #[arg(long, conflicts_with = "calls")]
        fresh: bool,
        /// Rows to send at least. More of them cover every pair of more rows.
        #[arg(long)]
        calls: Option<u64>,
    },
    /// Replay a saved run against explicitly supplied worker binaries.
    Replay {
        contract: PathBuf,
        record: PathBuf,
        #[command(flatten)]
        worker: Worker,
    },
    /// Simplify a recorded failure while preserving its first mismatching field.
    Shrink(shrink::Options),
    /// Send one prepared HTTP request many times, as described by JSON on stdin, and print every time and answer.
    Load,
    /// Process newline-delimited JSON requests, retaining the worker between edits.
    Serve {
        contract: PathBuf,
        #[command(flatten)]
        worker: Worker,
    },
    /// Follow an application and answer its clocks. The runner starts this.
    #[cfg(target_os = "linux")]
    #[command(hide = true)]
    Trace {
        clock: PathBuf,
        #[arg(last = true)]
        program: Vec<std::ffi::OsString>,
    },
}

#[derive(Args, Clone)]
struct Worker {
    /// Use binary, jsonl (one array per line), json-batch (an array of rows per line)
    /// or json-values (json-batch with returned objects and raised errors).
    #[arg(long, default_value = "binary")]
    protocol: Protocol,
    /// Say on a line of its own how many rows each proof has, and put the place of each before its values.
    #[arg(long)]
    numbered: bool,
    /// Files that must invalidate the running worker when replaced.
    #[arg(long)]
    watch: Vec<PathBuf>,
    #[arg(long, default_value_t = 15000)]
    timeout_ms: u64,
    /// Copies of the worker a long exhaustive proof may share. Zero uses most cores.
    #[arg(long, default_value_t = 1, value_parser = clap::value_parser!(u8).range(0..=128))]
    jobs: u8,
    #[arg(last=true,required=true,num_args=1..)]
    command: Vec<String>,
}

#[derive(Args)]
struct Options {
    #[arg(long)]
    count: Option<u64>,
    #[arg(long)]
    seed: Option<u64>,
    /// Check every declared input combination once, with the last input changing fastest.
    #[arg(long)]
    exhaustive: bool,
    /// Every row starts from fresh state, so do not repeat rows in another order.
    #[arg(long, requires = "exhaustive")]
    fresh: bool,
    /// Calls that the same process answers at least. More of them cover every pair of more rows.
    #[arg(long, requires = "exhaustive")]
    calls: Option<u64>,
    #[arg(long, default_value_t = 0)]
    offset: u64,
    #[arg(long, default_value_t = 512)]
    batch: usize,
    #[arg(long)]
    input: Option<String>,
    /// Create a new record, refusing to overwrite prior evidence.
    #[arg(long)]
    save: Option<PathBuf>,
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "lowercase", deny_unknown_fields)]
enum Message {
    Inspect,
    Layout {},
    Expect {
        input: Vec<i64>,
    },
    Run {
        count: Option<u64>,
        offset: Option<u64>,
        batch: Option<usize>,
        seed: Option<u64>,
        input: Option<Vec<i64>>,
        #[serde(default)]
        exhaustive: bool,
        #[serde(default)]
        fresh: bool,
        calls: Option<u64>,
        #[serde(default)]
        rows: Vec<Vec<String>>,
        most: Option<i64>,
        #[serde(default, rename = "final")]
        finalize: bool,
    },
}

struct Source {
    path: PathBuf,
    hash: String,
    plan: Plan,
}

fn read_contract(path: &Path) -> Result<(Vec<u8>, String)> {
    let bytes = fs::read(path).map_err(|e| format!("contract {}: {e}", path.display()))?;
    let hash = hex::encode(Sha256::digest(&bytes));
    Ok((bytes, hash))
}

fn load<'a>(cached: &'a mut Option<Source>, path: &Path) -> Result<&'a Source> {
    let (bytes, hash) = read_contract(path)?;
    if cached
        .as_ref()
        .is_none_or(|s| s.path != path || s.hash != hash)
    {
        let plan = Plan::compile(std::str::from_utf8(&bytes).map_err(|e| e.to_string())?)?;
        *cached = Some(Source {
            path: path.to_owned(),
            hash,
            plan,
        })
    }
    Ok(cached.as_ref().unwrap())
}

impl Source {
    fn finish(&self, session: &mut Session) -> Result<Option<Kept>> {
        let kept = session.finish()?;
        // The worker can still edit the contract while handling EOF.
        if !self.path.is_file() || read_contract(&self.path)?.1 != self.hash {
            return Err(format!("contract changed: {}", self.path.display()));
        }
        Ok(kept)
    }

    fn inspect(&self) -> Value {
        json!({"contract":self.hash,"schema":self.plan})
    }
    fn draw(&self, count: u64, seed: u64, most: Option<i64>) -> Result<Value> {
        if count > MAX_DRAWN {
            return Err(format!("draw lists at most {MAX_DRAWN} rows"));
        }
        let request = Request {
            count,
            most,
            ..Request::default()
        };
        let plan = &*request.widen(&self.plan)?;
        let text = |value: &proof_harness_rules::Value| {
            let mut out = String::new();
            value.send(&mut out);
            out
        };
        let rows = (0..count).map(|index| {
            let values = plan.values(&plan.case(index, seed))?;
            Some(values.iter().map(text).collect())
        });
        let rows: Option<Vec<Vec<String>>> = rows.collect();
        // A number is known by its decimal places.
        let kinds = plan.inputs().iter().map(|d| match d.kind {
            _ if !d.any => Value::Null,
            Kind::Int => 0.into(),
            Kind::Decimal(places) => places.into(),
            _ => "text".into(),
        });
        Ok(json!({
            "contract": self.hash,
            "any": kinds.collect::<Vec<_>>(),
            "rows": rows.ok_or("only a rule over values can be drawn")?,
        }))
    }
    fn expect(&self, input: &[i64]) -> Result<Value> {
        if !self.plan.rich() {
            let values = self.plan.evaluate(input)?;
            return Ok(json!({"contract":self.hash,"input":input,"expected":values}));
        }
        let (named, _) = Judge::default().expect(&self.plan, input)?;
        let values = self.plan.values(input).unwrap_or_default();
        let values: Vec<_> = values.iter().map(|v| v.shown()).collect();
        Ok(json!({"contract":self.hash,"input":input,"values":values,"expected":named}))
    }
}

fn request(
    plan: &Plan,
    count: Option<u64>,
    offset: u64,
    seed: Option<u64>,
    batch: usize,
    input: Option<Vec<i64>>,
    (exhaustive, fresh, calls): (bool, bool, Option<u64>),
) -> Result<Request> {
    let count = match count {
        Some(n) => n,
        None if exhaustive => plan.domain_size()?,
        None if input.is_some() => 1,
        None => 4096,
    };
    Ok(Request {
        seed: seed.unwrap_or(if exhaustive { 0 } else { 42 }),
        count,
        offset,
        batch,
        input,
        exhaustive,
        fresh,
        calls,
        rows: vec![],
        most: None,
    }
    .for_plan(plan))
}

/// Rows that one `draw` lists at most.
const MAX_DRAWN: u64 = 65_536;

/// How often a race that was only sampled may fail to show before it counts as gone.
const ATTEMPTS: usize = 5;

fn sampled(report: &Report) -> bool {
    report.schedules.is_some_and(|s| s.switches.is_none())
}

impl Worker {
    fn session(self) -> Result<Session> {
        let spec = CommandSpec::new(&self.command, self.watch, self.timeout_ms)?;
        let spec = spec
            .with_protocol(self.protocol)
            .with_numbers(self.numbered);
        Ok(Session::new(spec.with_jobs(self.jobs.into())))
    }
    fn once(self, source: &Source, req: &Request) -> Result<Report> {
        let mut session = self.session()?;
        let mut report = session.run(&source.plan, &source.hash, req)?;
        report.kept = source.finish(&mut session)?;
        Ok(report)
    }
    fn replay(self, source: &Source, mut prev: Report) -> Result<Report> {
        if prev.contract != source.hash {
            return Err("contract changed".into());
        }
        if sampled(&prev) {
            return self.race(source, &prev);
        }
        let report = self.once(source, &prev.request)?;
        prev.pid = report.pid;
        // Audits bound this count. It grows when copies of the worker shared the rows.
        prev.repeated = report.repeated;
        // Only the answers count. What an application keeps can depend on how copies shared the rows.
        prev.kept.clone_from(&report.kept);
        let mut again = report.clone();
        if source.plan.unpredictable() {
            // Generated values differ every time. The verdict on them must not.
            for report in [&mut prev, &mut again] {
                report.observations.clear();
                if let Some(first) = &mut report.first {
                    first.values = None;
                }
            }
        }
        if again != prev {
            return Err("worker identity, inputs, observations or verdict changed".into());
        }
        Ok(report)
    }
    /// A sampled schedule cannot be chosen again, only its verdict.
    fn race(self, source: &Source, prev: &Report) -> Result<Report> {
        let mut session = self.session()?;
        for _ in 0..ATTEMPTS {
            let mut report = session.run(&source.plan, &source.hash, &prev.request)?;
            if (&report.worker, &report.inputs) != (&prev.worker, &prev.inputs) {
                return Err("worker identity or inputs changed".into());
            }
            if report.status == prev.status {
                report.kept = source.finish(&mut session)?;
                return Ok(report);
            }
            if prev.status == "pass" {
                return Err("a schedule failed that passed before".into());
            }
        }
        Err(format!(
            "the failure did not show again in {ATTEMPTS} runs. Its schedules are only sampled"
        ))
    }
}

fn read_record(path: PathBuf) -> Result<Report> {
    use std::io::Read;
    const LIMIT: u64 = 4 << 20;
    let file = fs::File::open(path).map_err(|e| e.to_string())?;
    let mut input = Vec::new();
    file.take(LIMIT + 1)
        .read_to_end(&mut input)
        .map_err(|e| e.to_string())?;
    if input.len() as u64 > LIMIT {
        return Err("record exceeds 4 MiB".into());
    }
    // The typed parse rejects duplicate keys. Round-trip to reject positional
    // structs and omissions that Serde silently fills with a default or null.
    let report: Report = serde_json::from_slice(&input).map_err(|e| e.to_string())?;
    let actual: Value = serde_json::from_slice(&input).map_err(|e| e.to_string())?;
    if actual != json!(&report) {
        return Err("record must contain the original named fields".into());
    }
    Ok(report)
}

// Reject existing inputs before a worker could remove them. Still create exclusively at save time.
fn check_save(path: Option<&Path>) -> Result<()> {
    if let Some(path) = path {
        match fs::symlink_metadata(path) {
            Ok(_) => return Err(format!("save path already exists: {}", path.display())),
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(format!("{}: {e}", path.display())),
        }
    }
    Ok(())
}

fn save_record(path: PathBuf, report: &Report) -> Result<()> {
    let mut file = fs::File::create_new(path).map_err(|e| e.to_string())?;
    serde_json::to_writer(&mut file, report).map_err(|e| e.to_string())?;
    file.sync_all().map_err(|e| e.to_string())
}

fn emit(value: impl serde::Serialize) -> Result<()> {
    let mut output = io::stdout().lock();
    serde_json::to_writer(&mut output, &value).map_err(|e| e.to_string())?;
    writeln!(output)
        .and_then(|_| output.flush())
        .map_err(|e| e.to_string())
}
fn error(reason: String) -> Value {
    json!({"status":"error","reason":reason})
}
// Keep the finality marker outside the strict single-shot replay record.
fn marked_report(report: Report, finalized: bool) -> Value {
    let mut value = json!(report);
    value["final"] = Value::Bool(finalized);
    value
}
fn serve(contract: PathBuf, worker: Worker) -> Result<u8> {
    let positional = worker.protocol != Protocol::Binary;
    let mut session = worker.session()?;
    let mut cached = None;
    for line in io::stdin().lock().lines() {
        let text = line.map_err(|e| e.to_string())?;
        let value = (|| {
            let msg: Message = serde_json::from_str(&text).map_err(|e| e.to_string())?;
            let source = load(&mut cached, &contract)?;
            match msg {
                Message::Inspect => Ok(source.inspect()),
                Message::Layout {} => Ok(json!({
                    "contract": source.hash,
                    "name": source.plan.name(),
                    "inputs": source.plan.inputs().len(),
                    "outputs": source.plan.outputs().map(|f| f.name.as_str()).collect::<Vec<_>>(),
                    "pins": source.plan.pins().len(),
                    "sampled": source.plan.inputs().iter().filter(|d| d.any)
                        .map(|d| d.name.as_str()).collect::<Vec<_>>(),
                })),
                Message::Expect { input } => source.expect(&input),
                Message::Run {
                    count,
                    offset,
                    seed,
                    batch,
                    input,
                    exhaustive,
                    fresh,
                    calls,
                    rows,
                    most,
                    finalize,
                } => {
                    let mut req = request(
                        &source.plan,
                        count,
                        offset.unwrap_or(0),
                        seed,
                        batch.unwrap_or(512),
                        input,
                        (exhaustive, fresh, calls),
                    )?;
                    (req.rows, req.most) = (rows, most);
                    // Positional JSON has no request IDs or end-of-request barrier.
                    if finalize && (exhaustive || positional) {
                        session.retire_preview()?;
                    }
                    let mut verdict = session.run(&source.plan, &source.hash, &req)?;
                    if finalize {
                        verdict.kept = source.finish(&mut session)?;
                    }
                    Ok(marked_report(verdict, finalize))
                }
            }
        })()
        .unwrap_or_else(|reason| {
            let mut response = error(reason);
            response["final"] = Value::Bool(false);
            response
        });
        emit(value)?;
    }
    session.retire_preview()?;
    Ok(0)
}

fn result(report: Report) -> Result<u8> {
    let code = u8::from(report.failed != 0);
    emit(json!(report))?;
    Ok(code)
}

fn execute(cmd: Action) -> Result<u8> {
    let mut cached = None;
    match cmd {
        Action::Inspect { contract } => emit(load(&mut cached, &contract)?.inspect())?,
        Action::Inventory => inventory::run()?,
        Action::Draw {
            contract,
            count,
            seed,
            most,
        } => emit(load(&mut cached, &contract)?.draw(count, seed, most)?)?,
        Action::Audit { contract, record } => {
            let source = load(&mut cached, &contract)?;
            emit(audit::verify(source, read_record(record)?)?)?;
        }
        Action::Expect {
            contract,
            input,
            index,
            seed,
        } => {
            let source = load(&mut cached, &contract)?;
            let row = if let Some(s) = input {
                serde_json::from_str(&s).map_err(|e| e.to_string())?
            } else {
                source.plan.case(index, seed)
            };
            emit(source.expect(&row)?)?;
        }
        Action::Batch { worker, pipeline } => return batch::run(worker, pipeline),
        Action::Exchange {
            contract,
            batch,
            timeout_ms,
            fresh,
            calls,
        } => {
            let source = load(&mut cached, &contract)?;
            return exchange::run(source, batch, timeout_ms, fresh, calls);
        }
        Action::Serve { contract, worker } => return serve(contract, worker),
        Action::Run {
            contract,
            run,
            worker,
        } => {
            let source = load(&mut cached, &contract)?;
            let input = run
                .input
                .map(|s| serde_json::from_str(&s))
                .transpose()
                .map_err(|e| e.to_string())?;
            let req = request(
                &source.plan,
                run.count,
                run.offset,
                run.seed,
                run.batch,
                input,
                (run.exhaustive, run.fresh, run.calls),
            )?;
            check_save(run.save.as_deref())?;
            let report = worker.once(source, &req)?;
            if let Some(path) = run.save {
                save_record(path, &report)?;
            }
            return result(report);
        }
        Action::Shrink(args) => return args.run(),
        #[cfg(target_os = "linux")]
        Action::Trace { clock, program } => trace::run(&clock, &program)?,
        Action::Load => load::load()?,
        Action::Replay {
            contract,
            record,
            worker,
        } => {
            let source = load(&mut cached, &contract)?;
            return result(worker.replay(source, read_record(record)?)?);
        }
    }
    Ok(0)
}

fn main() -> ExitCode {
    let cli = Cli::try_parse().map_err(|e| {
        if e.use_stderr() && std::env::args_os().nth(1).is_some_and(|a| a == "batch") {
            e.to_string()
        } else {
            e.exit()
        }
    });
    match cli.and_then(|cli| {
        let quiet = matches!(
            &cli.cmd,
            Action::Inspect { .. } | Action::Expect { .. } | Action::Draw { .. }
        );
        // It takes its signals itself.
        #[cfg(target_os = "linux")]
        let quiet = quiet || matches!(&cli.cmd, Action::Trace { .. });
        #[cfg(unix)]
        if !quiet {
            proof_harness_bridge::install_cli_signals()?;
        }
        execute(cli.cmd)
    }) {
        Ok(status) => status.into(),
        Err(reason) => {
            let _ = emit(error(reason));
            2.into()
        }
    }
}
