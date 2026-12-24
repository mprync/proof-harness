//! Connections that this application opened, and which of them wait for an answer.
use crate::{
    address::{self, ANSWERS},
    page::{Doubt, Page},
    system, NAME,
};
use libc::{c_int, pid_t, sockaddr, socklen_t};
use std::sync::atomic::{AtomicI32, AtomicU16, AtomicU32, AtomicU64, AtomicU8, Ordering::*};

const PEERS: usize = 512;
const FILES: usize = 8192;
const SILENT: usize = 64;

const IDLE: u32 = 0;
const ASKED: u32 = 1;

#[repr(C)]
pub struct Peer {
    pid: AtomicI32,
    state: AtomicU32,
    /// The size of the last message to it.
    size: AtomicU64,
    /// What it is called, for a person and to recognise it again.
    name: [AtomicU8; NAME],
}

#[repr(C)]
pub struct Peers {
    pub asked: AtomicI32,
    /// How many answers have come, and how many questions were sent.
    pub heard: AtomicU32,
    pub trips: AtomicU32,
    top: AtomicU32,
    all: [Peer; PEERS],
    /// Messages that got no answer for a long time. Nobody waits for them again.
    silent: [AtomicU64; SILENT],
}

/// The connection behind each open file of this process, plus one.
static FILE: [AtomicU16; FILES] = [const { AtomicU16::new(0) }; FILES];

impl Peer {
    fn read(&self) -> [u8; NAME] {
        std::array::from_fn(|at| self.name[at].load(Relaxed))
    }

    fn mark(&self) -> u64 {
        address::mark(&self.read(), self.size.load(Relaxed))
    }
}

fn slot(file: c_int) -> Option<&'static AtomicU16> {
    FILE.get(usize::try_from(file).ok()?)
}

impl Page {
    fn peer(&self, file: c_int) -> Option<&Peer> {
        let at = slot(file)?.load(Relaxed);
        (at > 0).then(|| &self.peers.all[usize::from(at) - 1])
    }

    fn turn(&self, peer: &Peer, state: u32) {
        let before = peer.state.swap(state, AcqRel);
        if before != state {
            let change = if state == ASKED { 1 } else { -1 };
            if state == ASKED {
                self.peers.trips.fetch_add(1, AcqRel);
            }
            self.peers.asked.fetch_add(change, AcqRel);
        }
    }

    /// This process opens a connection. The other side may speak first.
    ///
    /// # Safety
    ///
    /// `at` is null or points to `size` readable bytes.
    pub unsafe fn connects(&self, file: c_int, at: *const sockaddr, size: socklen_t) {
        let port = if at.is_null() {
            None
        } else {
            address::port(at)
        };
        if !port.is_some_and(|port| port == ANSWERS || system::streams(file)) {
            return;
        }
        self.closes(file);
        if let Some(peer) = self.take(file) {
            let name = peer.name.iter().zip(address::name(at, size));
            name.for_each(|(to, byte)| to.store(byte, Relaxed));
            peer.size.store(0, Relaxed);
            self.ask(peer);
        }
    }

    fn take(&self, file: c_int) -> Option<&Peer> {
        let free = |peer: &Peer| {
            let pid = &peer.pid;
            pid.compare_exchange(0, system::pid(), AcqRel, Relaxed)
                .is_ok()
        };
        let found = slot(file).zip(self.peers.all.iter().position(free));
        let Some((file, index)) = found else {
            self.doubt(Doubt::Full);
            return None;
        };
        self.peers.top.fetch_max(index as u32 + 1, AcqRel);
        file.store(index as u16 + 1, Release);
        Some(&self.peers.all[index])
    }

    /// A forked process shares its parent's connections. Each notes what it asks itself.
    pub fn forked(&self) {
        for (file, slot) in FILE.iter().enumerate() {
            let at = slot.load(Relaxed);
            if at == 0 {
                continue;
            }
            slot.store(0, Relaxed);
            let old = &self.peers.all[usize::from(at) - 1];
            if let Some(new) = self.take(file as c_int) {
                let bytes = new.name.iter().zip(old.read());
                bytes.for_each(|(to, byte)| to.store(byte, Relaxed));
            }
        }
    }

    fn ask(&self, peer: &Peer) {
        let silent = &self.peers.silent;
        let known = silent[0].load(Relaxed) != 0 && {
            let mark = peer.mark();
            silent.iter().any(|known| known.load(Relaxed) == mark)
        };
        // Nor does what this connection waited for before the message come any more.
        self.turn(peer, if known { IDLE } else { ASKED });
    }

    /// This process sends a message.
    pub fn sends(&self, file: c_int, size: usize) {
        if let Some(peer) = self.peer(file) {
            peer.size.store(size as u64, Relaxed);
            self.ask(peer);
        }
    }

    /// An answer has come, or none will.
    pub fn hears(&self, file: c_int) {
        if let Some(peer) = self.peer(file) {
            self.peers.heard.fetch_add(1, AcqRel);
            self.turn(peer, IDLE);
        }
    }

    pub fn closes(&self, file: c_int) {
        if let Some(peer) = self.peer(file) {
            self.turn(peer, IDLE);
            if let Some(file) = slot(file) {
                file.store(0, Release);
            }
            peer.pid.store(0, Release);
        }
    }

    pub fn forget_peers(&self, pid: pid_t) {
        for peer in self.known().filter(|p| p.pid.load(Acquire) == pid) {
            self.turn(peer, IDLE);
            peer.pid.store(0, Release);
        }
    }

    fn known(&self) -> impl Iterator<Item = &Peer> {
        let top = self.peers.top.load(Acquire) as usize;
        self.peers.all[..top.min(PEERS)].iter()
    }

    /// Stop waiting for these answers, now and later. The name of one of them.
    pub fn give_up(&self) -> [u8; NAME] {
        let mut name = [0; NAME];
        for peer in self.known() {
            if peer.pid.load(Acquire) == 0 || peer.state.load(Acquire) != ASKED {
                continue;
            }
            name = peer.read();
            let mark = peer.mark();
            let free = |at: &AtomicU64| at.compare_exchange(0, mark, AcqRel, Relaxed).is_ok();
            // A full list only means that the next one is waited for again.
            let _ = self.peers.silent.iter().any(free);
            self.turn(peer, IDLE);
        }
        name
    }
}
