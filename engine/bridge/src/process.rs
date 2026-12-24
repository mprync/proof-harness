//! One watchdog owns the child, so a deadline also interrupts blocked pipe I/O.
use crate::{json::Replies, kept::Kept, Request, Result};
use proof_harness_rules::Plan;
use sha2::{Digest, Sha256};
use std::{
    collections::VecDeque,
    fs::{self, Metadata},
    io::{self, BufReader, Read, Write},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
    sync::mpsc::{self, Sender},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

#[cfg(unix)]
#[path = "signals.rs"]
pub(super) mod signals;

#[cfg(unix)]
fn same(a: &Metadata, b: &Metadata) -> bool {
    use std::os::unix::fs::MetadataExt;
    let key = |m: &Metadata| {
        (
            m.dev(),
            m.ino(),
            m.len(),
            m.mtime(),
            m.mtime_nsec(),
            m.ctime(),
            m.ctime_nsec(),
        )
    };
    key(a) == key(b)
}
#[cfg(not(unix))]
fn same(_: &Metadata, _: &Metadata) -> bool {
    false
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Protocol {
    Binary,
    JsonLines,
    JsonBatch,
    /// Batched JSON whose replies also carry returned objects and raised errors.
    JsonValues,
}

impl std::str::FromStr for Protocol {
    type Err = String;

    fn from_str(value: &str) -> Result<Self> {
        match value {
            "binary" => Ok(Self::Binary),
            "jsonl" => Ok(Self::JsonLines),
            "json-batch" => Ok(Self::JsonBatch),
            "json-values" => Ok(Self::JsonValues),
            _ => Err("expected binary, jsonl, json-batch or json-values".into()),
        }
    }
}

#[derive(Clone)]
pub struct CommandSpec {
    program: PathBuf,
    args: Vec<String>,
    watch: Vec<PathBuf>,
    pub(super) timeout: Duration,
    pub(super) jobs: usize,
    pub(super) protocol: Protocol,
    pub(super) numbered: bool,
}

impl CommandSpec {
    pub fn new(command: &[String], mut watch: Vec<PathBuf>, timeout_ms: u64) -> Result<Self> {
        let (name, args) = command.split_first().ok_or("supply -- PROGRAM [ARGS...]")?;
        if !(1..=3600000).contains(&timeout_ms) {
            return Err("timeout must be 1..3600000 ms".into());
        }
        let program = if Path::new(name).components().count() > 1 {
            PathBuf::from(name)
        } else {
            std::env::split_paths(&std::env::var_os("PATH").unwrap_or_default())
                .map(|p| p.join(name))
                .find(|p| p.is_file())
                .ok_or_else(|| format!("executable not found: {name}"))?
        };
        watch.insert(0, program.clone());
        for arg in args {
            let path = PathBuf::from(arg);
            if path.is_file() && !watch.contains(&path) {
                watch.push(path)
            }
        }
        Ok(Self {
            program,
            args: args.to_vec(),
            watch,
            timeout: Duration::from_millis(timeout_ms),
            jobs: 1,
            protocol: Protocol::Binary,
            numbered: false,
        })
    }
    pub fn with_protocol(mut self, protocol: Protocol) -> Self {
        self.protocol = protocol;
        self
    }
    /// Tell a JSON worker how many rows there are, and the place of each.
    pub fn with_numbers(mut self, numbered: bool) -> Self {
        self.numbered = numbered;
        self
    }
    /// Let long exhaustive runs start further copies of the worker. Zero chooses from the machine.
    pub fn with_jobs(mut self, jobs: usize) -> Self {
        self.jobs = match jobs {
            0 => thread::available_parallelism().map_or(1, |n| (n.get() * 3 / 4).max(1)),
            n => n,
        };
        self
    }
    fn stamps(&self) -> Result<Vec<Metadata>> {
        self.watch
            .iter()
            .map(|path| {
                let m = fs::metadata(path).map_err(|e| format!("{}: {e}", path.display()))?;
                if !m.is_file() {
                    return Err(format!("{} is not a file", path.display()));
                }
                Ok(m)
            })
            .collect()
    }
    // -B prevents bytecode writes, but a same-size edit can still load an old .pyc.
    // An import via a different path can have its own cache beside the alias.
    fn python_sources(&self, command: &mut Command) -> Result<()> {
        let Some(source) = self.watch.iter().find(|p| {
            p.extension().is_some_and(|ext| {
                ext.eq_ignore_ascii_case("py") || ext.eq_ignore_ascii_case("pyw")
            })
        }) else {
            return Ok(());
        };
        let name = self
            .program
            .file_name()
            .unwrap_or_default()
            .to_ascii_lowercase();
        let direct = name.to_str().is_some_and(|s| {
            s.trim_end_matches(".exe")
                .strip_prefix("python")
                .is_some_and(|v| {
                    v.chars()
                        .all(|c| c.is_ascii_digit() || matches!(c, '.' | 't' | 'w'))
                })
        });
        command.env("PYTHONDONTWRITEBYTECODE", "1");
        // A watched regular file cannot contain a cache tree. Leave existing caches intact.
        let prefix = std::path::absolute(source).map_err(|e| e.to_string())?;
        command.env("PYTHONPYCACHEPREFIX", &prefix);
        if direct {
            // Isolated Python and -E ignore the environment.
            let mut option = std::ffi::OsString::from("pycache_prefix=");
            option.push(prefix);
            command.args(["-B", "-X"]).arg(option);
        }
        Ok(())
    }
    fn files(&self) -> impl Iterator<Item = Result<fs::File>> + '_ {
        self.watch
            .iter()
            .map(|path| fs::File::open(path).map_err(|e| format!("{}: {e}", path.display())))
    }
    fn digest(&self) -> Result<String> {
        self.digest_files(self.files(), &mut [0; 8 * 1024])
    }
    fn digest_files(
        &self,
        files: impl Iterator<Item = Result<fs::File>>,
        buffer: &mut [u8],
    ) -> Result<String> {
        let mut hash = Sha256::new();
        if self.protocol != Protocol::Binary {
            // Keep existing binary records replayable. This cannot be an argument length.
            hash.update(u64::MAX.to_le_bytes());
            hash.update([match self.protocol {
                Protocol::Binary | Protocol::JsonLines => 0,
                Protocol::JsonBatch => 1,
                Protocol::JsonValues => 2,
            }]);
        }
        for arg in &self.args {
            hash.update((arg.len() as u64).to_le_bytes());
            hash.update(arg.as_bytes());
        }
        hash.update((self.watch.len() as u64).to_le_bytes());
        for file in files {
            let mut file = file?;
            hash.update(
                file.metadata()
                    .map_err(|e| e.to_string())?
                    .len()
                    .to_le_bytes(),
            );
            loop {
                match file.read(buffer) {
                    Ok(0) => break,
                    Ok(n) => hash.update(&buffer[..n]),
                    Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                    Err(e) => return Err(e.to_string()),
                }
            }
        }
        Ok(hex::encode(hash.finalize()))
    }
}

enum Control {
    Arm(Instant),
    Idle,
    Stop,
    Abort,
}

fn stop_deadline(rx: &mpsc::Receiver<Control>) -> Result<Instant> {
    let mut deadline: Option<Instant> = None;
    loop {
        let signal = match deadline {
            Some(t) => match rx.recv_timeout(t.saturating_duration_since(Instant::now())) {
                Ok(v) => v,
                Err(mpsc::RecvTimeoutError::Timeout) => return Err("worker timeout".into()),
                Err(_) => return Err("worker stopped".into()),
            },
            None => rx.recv().map_err(|_| "worker stopped")?,
        };
        match signal {
            Control::Arm(t) => deadline = Some(t),
            Control::Idle => deadline = None,
            Control::Abort => return Err("worker stopped".into()),
            Control::Stop => return deadline.ok_or_else(|| "worker deadline missing".into()),
        }
    }
}

#[cfg(unix)]
fn exited(child: &mut Child) -> io::Result<bool> {
    // WNOWAIT pins the leader's PID until we have signalled the group. A
    // reaping try_wait here could let a new group reuse the ID before killpg.
    // SAFETY: waitid writes to a zero-initialised siginfo_t for our own child.
    let mut info: libc::siginfo_t = unsafe { std::mem::zeroed() };
    let rc = unsafe {
        libc::waitid(
            libc::P_PID,
            child.id() as _,
            &mut info,
            libc::WEXITED | libc::WNOHANG | libc::WNOWAIT,
        )
    };
    if rc == -1 {
        return Err(io::Error::last_os_error());
    }
    Ok(info.si_signo != 0)
}

#[cfg(not(unix))]
fn exited(child: &mut Child) -> io::Result<bool> {
    Ok(child.try_wait()?.is_some())
}

#[cfg(target_os = "macos")]
fn only_group_leader(group: libc::pid_t) -> bool {
    unsafe extern "C" {
        fn proc_listpgrppids(
            group: libc::pid_t,
            buffer: *mut libc::c_void,
            bytes: libc::c_int,
        ) -> libc::c_int;
    }

    // Two slots distinguish a lone leader from a truncated list of members.
    let mut members: [libc::pid_t; 2] = [0; 2];
    // SAFETY: libSystem takes the writable buffer size in bytes and returns a PID count.
    let count = unsafe {
        proc_listpgrppids(
            group,
            members.as_mut_ptr().cast(),
            std::mem::size_of_val(&members) as libc::c_int,
        )
    };
    count == 1 && members[0] == group
}

#[cfg(unix)]
// Only macOS tries again.
#[cfg_attr(not(target_os = "macos"), allow(clippy::never_loop))]
fn kill_group(child: &Child, leader_exited: bool) -> Result<()> {
    let Ok(group @ 2..) = libc::pid_t::try_from(child.id()) else {
        return Err("invalid worker process group".into());
    };
    #[cfg(target_os = "macos")]
    let end = Instant::now() + Duration::from_secs(2);
    // SAFETY: process_group(0) created this private group, waitid confirmed
    // ownership, and this thread is the sole waiter. Never signal after wait.
    while unsafe { libc::killpg(group, libc::SIGKILL) } == -1 {
        let e = io::Error::last_os_error();
        match (e.raw_os_error(), leader_exited) {
            (Some(libc::ESRCH), _) => break,
            // Darwin reports EPERM for a group containing only our unreaped leader.
            #[cfg(target_os = "macos")]
            (Some(libc::EPERM), true) if only_group_leader(group) => break,
            // It says the same while the last of the others is ending, which takes a moment.
            #[cfg(target_os = "macos")]
            (Some(libc::EPERM), true) if Instant::now() < end => {
                std::thread::sleep(Duration::from_millis(1));
            }
            _ => return Err(format!("worker group cleanup: {e}")),
        }
    }
    Ok(())
}

fn supervise(mut child: Child, rx: mpsc::Receiver<Control>) -> Result<()> {
    let stop = stop_deadline(&rx);
    // On a timeout or disconnect, kill immediately. After exact EOF give the
    // worker the rest of its deadline to exit voluntarily.
    let done = loop {
        match exited(&mut child) {
            Ok(false) if stop.as_ref().is_ok_and(|&end| Instant::now() < end) => {
                // Stop has already been consumed. An abort must still interrupt
                // shutdown if the worker closed stdout but has not exited.
                match rx.recv_timeout(Duration::from_millis(1)) {
                    Err(mpsc::RecvTimeoutError::Timeout) => continue,
                    _ => break false,
                }
            }
            Ok(done) => break done,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(format!("worker wait: {e}")),
        }
    };
    // Descendants can still hold pipes open after the leader has exited.
    #[cfg(unix)]
    let cleanup = kill_group(&child, done);
    if !done {
        let _ = child.kill();
    }
    let status = child.wait().map_err(|e| format!("worker wait: {e}"))?;
    stop?;
    #[cfg(unix)]
    cleanup?;
    if !done {
        return Err("worker did not exit".into());
    }
    if !status.success() {
        return Err(stopped(&format!("worker exited with {status}")));
    }
    Ok(())
}

/// The worker's own error can hold a secret, so say where it is instead of copying it into a report.
pub(super) fn stopped(what: &str) -> String {
    format!("{what}. Any message of its own is on standard error")
}

pub(super) struct Process {
    pub digest: String,
    pub pid: u32,
    pub seq: u64,
    /// How many rows this process has answered.
    pub served: u64,
    stamps: Vec<Metadata>,
    tx: Sender<Control>,
    watch: Option<JoinHandle<Result<()>>>,
    input: Option<ChildStdin>,
    output: BufReader<ChildStdout>,
    sent: VecDeque<u8>,
    protocol: Protocol,
    numbered: bool,
    launched: Instant,
    /// Time from launch to the first reply.
    startup: Option<Duration>,
    /// What each copy of this worker kept, once it has closed.
    pub copies: Vec<Option<Kept>>,
}

impl Process {
    pub fn current(&self, spec: &CommandSpec) -> Result<bool> {
        let new = spec.stamps()?;
        if cfg!(unix) {
            Ok(self.stamps.iter().zip(new).all(|(a, b)| same(a, &b)))
        } else {
            Ok(self.digest == spec.digest()?)
        }
    }
    pub fn check_unchanged(&self, spec: &CommandSpec) -> Result<()> {
        if !self.current(spec)? {
            return Err("worker changed during run".into());
        }
        Ok(())
    }
    pub fn launch(spec: &CommandSpec) -> Result<Self> {
        let launched = Instant::now();
        let stamps = spec.stamps()?;
        // Only defer for large executables where we can recheck Unix stamps.
        // Open every input before launch and cap the descriptors held across spawn.
        let (digest, pending) = if cfg!(unix) && stamps[0].len() >= 16 << 20 && stamps.len() <= 8 {
            let files = spec.files().collect::<Result<Vec<_>>>()?;
            (String::new(), Some(files))
        } else {
            (spec.digest()?, None)
        };
        let mut command = Command::new(&spec.program);
        spec.python_sources(&mut command)?;
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            command.process_group(0);
        }
        command
            .args(&spec.args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped());
        // Start supervision first. Even a failed thread launch cannot strand a child.
        let (started, ready) = mpsc::channel();
        let watch = thread::Builder::new()
            .spawn(move || {
                let (tx, rx) = mpsc::channel();
                #[cfg(unix)]
                let _registration = signals::register(&tx);
                let mut child = command
                    .spawn()
                    .map_err(|e| format!("could not start worker: {e}"))?;
                let pipes = (child.id(), child.stdin.take(), child.stdout.take().unwrap());
                if let Err(mpsc::SendError((tx, _))) = started.send((tx, pipes)) {
                    let _ = tx.send(Control::Abort);
                }
                supervise(child, rx)
            })
            .map_err(|e| format!("could not start watchdog: {e}"))?;
        let Ok((tx, (pid, input, output))) = ready.recv() else {
            watch.join().map_err(|_| "watchdog failed")??;
            return Err("worker did not start".into());
        };
        let mut host = Self {
            digest,
            pid,
            seq: 0,
            served: 0,
            stamps,
            tx,
            watch: Some(watch),
            input,
            output: BufReader::new(output),
            sent: VecDeque::new(),
            protocol: spec.protocol,
            numbered: spec.numbered,
            launched,
            startup: None,
            copies: Vec::new(),
        };
        // Drop now aborts and joins the watchdog on any read or stamp error.
        if let Some(files) = pending {
            let mut buffer = vec![0; 64 * 1024];
            host.digest = spec.digest_files(files.into_iter().map(Ok), &mut buffer)?;
        }
        if !host.current(spec)? {
            return Err("worker changed during start".into());
        }
        Ok(host)
    }
    fn signal(&self, c: Control) -> Result<()> {
        self.tx
            .send(c)
            .map_err(|_| "worker exited or timed out".into())
    }
    pub fn arm(&self, timeout: Duration) -> Result<Instant> {
        let deadline = Instant::now() + timeout;
        self.signal(Control::Arm(deadline))?;
        Ok(deadline)
    }
    pub fn idle(&self, deadline: Instant) -> Result<()> {
        if Instant::now() >= deadline {
            return Err("worker timeout".into());
        }
        self.signal(Control::Idle)
    }
    pub fn send_ahead(&mut self, frames: Vec<u8>) -> Result<()> {
        if self.protocol != Protocol::Binary || !self.sent.is_empty() {
            return Err("expected an idle binary worker".into());
        }
        self.input
            .as_mut()
            .unwrap()
            .write_all(&frames)
            .map_err(|e| format!("worker write: {e}"))?;
        self.sent = frames.into();
        Ok(())
    }
    pub fn sent_all_verified(&self) -> bool {
        self.sent.is_empty()
    }
    /// Return the start-up time once a reply after the first has shown what the work costs.
    pub fn startup(&mut self) -> Option<Duration> {
        let known = self.startup;
        self.startup.get_or_insert_with(|| self.launched.elapsed());
        known
    }
    /// Exchange JSON values, keeping everything the contract does not list as evidence.
    pub fn values(
        &mut self,
        plan: &Plan,
        frames: (&[u8], &mut [u8]),
        replies: &mut Replies,
    ) -> Result<()> {
        if self.protocol == Protocol::Binary {
            return Err("only plain integer rules can use a binary worker, \
                 other rules need a JSON worker"
                .into());
        }
        let stdin = self.input.as_mut().unwrap();
        crate::json::values(
            (self.protocol, self.numbered),
            stdin,
            &mut self.output,
            plan,
            frames,
            replies,
        )
    }
    /// Say what the next rows belong to: how many there are, and how many values each input has if all are listed.
    pub fn announce(&mut self, plan: &Plan, req: &Request) -> Result<()> {
        if !self.numbered {
            return Ok(());
        }
        let widths: Vec<_> = plan
            .inputs()
            .iter()
            .filter(|_| req.exhaustive)
            .map(|input| input.hi.abs_diff(input.lo) + 1)
            .collect();
        let line = serde_json::json!({
            "rule": plan.name(),
            "count": req.count,
            "widths": widths,
            "repeats": crate::repeat::repeated(req),
        });
        writeln!(self.input.as_mut().unwrap(), "{line}").map_err(|e| format!("worker write: {e}"))
    }
    pub fn reads_values(&self, plan: &Plan) -> bool {
        plan.typed() || self.protocol == Protocol::JsonValues
    }
    pub fn exchange(
        &mut self,
        req: &[u8],
        response: &mut [u8],
        after_write: impl FnOnce(&[u8]),
    ) -> Result<()> {
        let stdin = self.input.as_mut().unwrap();
        if self.protocol != Protocol::Binary {
            crate::json::exchange(
                (self.protocol, self.numbered),
                stdin,
                &mut self.output,
                req,
                response,
            )?;
            after_write(req);
            return Ok(());
        }
        if self.sent.is_empty() {
            stdin
                .write_all(req)
                .map_err(|e| format!("worker write: {e}"))?;
        } else {
            if !self.sent.make_contiguous().starts_with(req) {
                return Err("pipelined request differs from generated frame".into());
            }
            self.sent.drain(..req.len());
        }
        after_write(req);
        self.output
            .read_exact(response)
            .map_err(|e| match e.kind() {
                std::io::ErrorKind::UnexpectedEof => {
                    stopped("worker read or deadline: it stopped before replying")
                }
                _ => format!("worker read or deadline: {e}"),
            })?;
        Ok(())
    }
    /// Close this worker and hear what it and its copies kept.
    pub fn finish(&mut self, spec: &CommandSpec) -> Result<Option<Kept>> {
        let deadline = self.arm(spec.timeout)?;
        drop(self.input.take());
        let kept = Kept::read(&mut self.output)?;
        if Instant::now() >= deadline {
            return Err("worker timeout during shutdown".into());
        }
        self.signal(Control::Stop)?;
        self.watch
            .take()
            .unwrap()
            .join()
            .map_err(|_| "watchdog failed".to_owned())??;
        self.copies.push(kept);
        Ok(Kept::all(self.copies.drain(..)))
    }
}
impl Drop for Process {
    fn drop(&mut self) {
        if let Some(handle) = self.watch.take() {
            let _ = self.tx.send(Control::Abort);
            let _ = handle.join();
        }
    }
}
