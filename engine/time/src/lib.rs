//! Virtual time for a whole application. Every process of it shares one file.
//!
//! The file holds how far the clocks have been moved, a log of started programs, every thread that waits for a
//! time, and every connection that waits for an answer. The runner moves time only while the whole application
//! waits, and wakes the threads whose time has come.
#![cfg(any(target_os = "macos", target_os = "linux"))]
// The libc crate warns there that its time_t will grow. It already has 64 bits on every processor supported here.
#![cfg_attr(target_env = "musl", allow(deprecated))]

pub mod address;
pub mod advance;
#[cfg(target_os = "macos")]
pub mod alone;
#[cfg(target_os = "linux")]
pub mod linux;
pub mod page;
#[cfg(target_os = "macos")]
pub mod peers;
#[cfg(target_os = "macos")]
#[path = "macos.rs"]
pub mod system;
#[cfg(target_os = "macos")]
pub mod waits;
#[cfg(target_os = "macos")]
pub mod world;

pub const SECOND: i64 = 1_000_000_000;
/// A time that never comes.
pub const NEVER: i64 = i64::MAX;
/// The room for the name of a connection.
pub const NAME: usize = 104;
