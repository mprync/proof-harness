//! Let a stopped thread make other calls before it goes on.
use super::process::{change, follow, mask, resume, Call, Registers, EVENT_STOP};
use libc::{c_int, pid_t};

pub struct Detour {
    tid: pid_t,
    start: Registers,
    /// The end of an instruction that makes a call.
    pc: u64,
    /// The thread stands before a call that can be replaced.
    before: bool,
    signals: u64,
    /// How the thread ended, if it did.
    pub lost: Option<c_int>,
}

impl Detour {
    /// This thread is about to make a call.
    pub fn before(tid: pid_t, start: Registers) -> Self {
        Self::new(tid, start, start.pc(), true)
    }

    /// This thread was taken out of a call, or has just ended one.
    pub fn after(tid: pid_t, start: Registers, pc: u64) -> Self {
        Self::new(tid, start, pc, false)
    }

    fn new(tid: pid_t, start: Registers, pc: u64, before: bool) -> Self {
        Self {
            tid,
            start,
            pc,
            before,
            signals: mask(tid, u64::MAX),
            lost: None,
        }
    }

    pub fn call(&mut self, number: i64, args: [u64; 6]) -> Option<i64> {
        let call = Call { number, args };
        let mut registers = self.start;
        if !self.before {
            registers.again(&call, self.pc);
            registers.write(self.tid);
            self.stop()?;
            registers = Registers::read(self.tid)?;
        }
        registers.replace(self.tid, &call);
        self.before = false;
        self.stop()?;
        Some(Registers::read(self.tid)?.result())
    }

    /// Go to the next start or end of a call.
    fn stop(&mut self) -> Option<()> {
        if self.lost.is_some() {
            return None;
        }
        let mut signal = 0;
        loop {
            follow(self.tid, signal);
            let (_, status) = change(self.tid, 0)?;
            if !libc::WIFSTOPPED(status) {
                self.lost = Some(status);
                return None;
            }
            signal = match (status >> 16, libc::WSTOPSIG(status)) {
                (0, stop) if stop == libc::SIGTRAP | 0x80 => return Some(()),
                (0, signal) => signal,
                _ => 0,
            };
        }
    }

    /// Make the thread's own call, which it was about to make or was taken out of.
    pub fn again(self, call: &Call) {
        let mut registers = self.start;
        registers.again(call, self.pc);
        self.go(&registers);
    }

    /// Go on after the call that had ended.
    pub fn done(self) {
        let start = self.start;
        self.go(&start);
    }

    fn go(self, registers: &Registers) {
        registers.write(self.tid);
        mask(self.tid, self.signals);
        resume(self.tid, 0);
    }
}

/// True for the stop that was asked for, and not for a signal that stops the whole process.
pub fn asked_for(status: c_int) -> bool {
    status >> 16 == EVENT_STOP && libc::WSTOPSIG(status) == libc::SIGTRAP
}
