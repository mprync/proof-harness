//! Follow an application on Linux for the runner in agent/clock.py.
use proof_harness_bridge::Result;
use proof_harness_time::{
    linux::{missing, serve, start},
    page::{Page, MAGIC, SIZE},
};
use std::{ffi::OsString, fs::File, os::fd::AsRawFd, path::Path, ptr};

fn map(clock: &Path) -> Result<&'static Page> {
    let failed = |reason| format!("cannot use the clock file: {reason}");
    let file = File::options().read(true).write(true).open(clock);
    let file = file.map_err(|e| failed(e.to_string()))?;
    let size = file.metadata().map_err(|e| failed(e.to_string()))?.len();
    if size != SIZE as u64 {
        return Err(failed("it is of another version".into()));
    }
    let access = libc::PROT_READ | libc::PROT_WRITE;
    // SAFETY: a new mapping as large as the file. It stays for the life of this process, and every shared field
    // is atomic or written once.
    let page = unsafe {
        let map = libc::mmap(
            ptr::null_mut(),
            SIZE,
            access,
            libc::MAP_SHARED,
            file.as_raw_fd(),
            0,
        );
        if map == libc::MAP_FAILED {
            return Err(failed(std::io::Error::last_os_error().to_string()));
        }
        &*map.cast::<Page>()
    };
    if page.magic != MAGIC {
        return Err(failed("it is of another version".into()));
    }
    Ok(page)
}

/// Without a program, follow every one that is started with the same clock file until the input ends.
pub fn run(clock: &Path, program: &[OsString]) -> Result<()> {
    if !program.is_empty() {
        // The output is that of the program.
        eprintln!(
            "Proof Harness cannot start the application: {}",
            start(map(clock)?, program)
        );
        std::process::exit(127);
    }
    if let Some(reason) = missing() {
        return Err(reason);
    }
    serve(map(clock)?).map_err(|e| e.to_string())
}
