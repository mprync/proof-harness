//! Process-wide CLI cancellation. Only the owning watchdog may signal a group.
use super::Control;
use crate::Result;
use signal_hook::{
    consts::{SIGINT, SIGTERM},
    iterator::Signals,
    low_level,
};
use std::{
    sync::{mpsc, Mutex, MutexGuard, OnceLock},
    thread::{self, ThreadId},
    time::{Duration, Instant},
};

struct Watchdog {
    owner: ThreadId,
    control: mpsc::Sender<Control>,
    stopped: mpsc::Receiver<()>,
}

static WATCHDOGS: OnceLock<Mutex<Vec<Watchdog>>> = OnceLock::new();

fn watchdogs() -> Option<MutexGuard<'static, Vec<Watchdog>>> {
    WATCHDOGS
        .get()
        .map(|m| m.lock().unwrap_or_else(|e| e.into_inner()))
}

pub(super) struct Registration(mpsc::Sender<()>);

// Register before spawn so a signal during launch queues an abort for this child.
pub(super) fn register(control: &mpsc::Sender<Control>) -> Option<Registration> {
    let mut active = watchdogs()?;
    let (done, stopped) = mpsc::channel();
    active.push(Watchdog {
        owner: thread::current().id(),
        control: control.clone(),
        stopped,
    });
    Some(Registration(done))
}

impl Drop for Registration {
    fn drop(&mut self) {
        // Acknowledge cleanup before locking. During cancellation the listener
        // holds this lock through exit, blocking new launches and joiners.
        let _ = self.0.send(());
        if let Some(mut active) = watchdogs() {
            active.retain(|w| w.owner != thread::current().id());
        }
    }
}

/// Install once at CLI startup. Library sessions leave signal policy to the caller.
pub fn install_cli_signals() -> Result<()> {
    // Inherited SIG_IGN can reap the group leader before the watchdog calls waitid.
    // SAFETY: The CLI owns signal policy before launching workers. SIG_DFL installs no callback.
    if unsafe { libc::signal(libc::SIGCHLD, libc::SIG_DFL) } == libc::SIG_ERR {
        let e = std::io::Error::last_os_error();
        return Err(format!("could not reset SIGCHLD: {e}"));
    }
    let mut signals = Signals::new([SIGINT, SIGTERM])
        .map_err(|e| format!("could not listen for cancellation: {e}"))?;
    WATCHDOGS
        .set(Mutex::default())
        .map_err(|_| "CLI signals already installed")?;
    thread::Builder::new()
        .name("proof-harness-cancel".into())
        .spawn(move || {
            if let Some(signal) = signals.forever().next() {
                let active = watchdogs().expect("installed before listener startup");
                let end = Instant::now() + Duration::from_secs(1);
                for worker in active.iter() {
                    let _ = worker.control.send(Control::Abort);
                }
                for worker in active.iter() {
                    let _ = worker
                        .stopped
                        .recv_timeout(end.saturating_duration_since(Instant::now()));
                }
                // The main thread may be blocked holding a standard stream lock.
                low_level::exit(128 + signal);
            }
        })
        .map_err(|e| format!("could not start cancellation listener: {e}"))?;
    Ok(())
}
