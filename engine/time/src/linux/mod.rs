//! Linux: follow every process of the application through the kernel's tracing interface.
//!
//! A filter in the kernel stops a thread only in a call that tells the time, waits for one, or talks to a service.
//! All other calls run as fast as before. This needs nothing of the program, so it also works for a static one.
mod alone;
mod calls;
mod clock;
mod detour;
mod filter;
mod process;
mod start;
mod stops;
#[cfg(test)]
mod tests;
mod timers;
mod tracer;
mod vdso;
mod world;

pub use calls::{clock, Clock};
pub use start::{missing, start};
pub use world::serve;

/// The third argument with which Proof Harness's own library reads the real clock.
pub const REAL: u64 = 0x5246_4c54;
