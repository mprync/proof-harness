//! Replace the functions with which the kernel lets a program read the clocks without a call.
//!
//! The new one asks the kernel and adds how far the monotonic clock was moved. Reading that clock then stops
//! nothing. The time of day still goes through a call that stops, so that the runner sees that it was read.
use super::{process::Memory, REAL};
use crate::SECOND;
use std::{ffi::CStr, fs, ops::Range, slice, sync::OnceLock};

// All of it is copied to one place, so it must not refer to anything outside itself.
#[cfg(target_arch = "aarch64")]
std::arch::global_asm!(
    ".balign 8",
    "proof_harness_gettime:",
    "hint #34", // A valid target of an indirect branch.
    "mov x8, #113",
    "cmp w0, #1",
    "ccmp w0, #4, #4, ne",
    "ccmp w0, #6, #4, ne",
    "ccmp w0, #7, #4, ne",
    "b.eq 1f",
    "mov x2, #0",
    "svc #0",
    "ret",
    "1: movz x2, #{low}",
    "movk x2, #{high}, lsl #16",
    "svc #0",
    "cbnz x0, 3f",
    "adr x3, proof_harness_moved",
    "ldp x4, x5, [x3]",
    "ldp x6, x7, [x1]",
    "add x6, x6, x4",
    "add x7, x7, x5",
    "ldr x5, [x3, #16]",
    "subs x4, x7, x5",
    "b.lt 2f",
    "mov x7, x4",
    "add x6, x6, #1",
    "2: stp x6, x7, [x1]",
    "3: ret",
    ".balign 8",
    "proof_harness_moved: .quad 0, 0, 1000000000",
    "proof_harness_timeofday:",
    "hint #34",
    "mov x8, #169",
    "svc #0",
    "ret",
    "proof_harness_end:",
    low = const REAL & 0xffff,
    high = const REAL >> 16,
);
#[cfg(target_arch = "x86_64")]
std::arch::global_asm!(
    ".balign 8",
    "proof_harness_gettime:",
    "endbr64",
    "mov eax, 228",
    "cmp edi, 1",
    "je 2f",
    "cmp edi, 4",
    "je 2f",
    "cmp edi, 6",
    "je 2f",
    "cmp edi, 7",
    "je 2f",
    "xor edx, edx",
    "syscall",
    "ret",
    "2: mov edx, {real}",
    "syscall",
    "test eax, eax",
    "jnz 4f",
    "mov rax, [rip + proof_harness_moved]",
    "mov rcx, [rip + proof_harness_moved + 8]",
    "add rax, [rsi]",
    "add rcx, [rsi + 8]",
    "cmp rcx, 1000000000",
    "jl 3f",
    "sub rcx, 1000000000",
    "inc rax",
    "3: mov [rsi], rax",
    "mov [rsi + 8], rcx",
    "xor eax, eax",
    "4: ret",
    ".balign 8",
    "proof_harness_moved: .quad 0, 0, 0",
    "proof_harness_timeofday:",
    "endbr64",
    "mov eax, 96",
    "syscall",
    "ret",
    "proof_harness_time:",
    "endbr64",
    "mov eax, 201",
    "syscall",
    "ret",
    "proof_harness_end:",
    real = const REAL,
);

extern "C" {
    static proof_harness_gettime: u8;
    static proof_harness_moved: u8;
    static proof_harness_timeofday: u8;
    #[cfg(target_arch = "x86_64")]
    static proof_harness_time: u8;
    static proof_harness_end: u8;
}

/// Each function of the kernel with the one that takes its place.
fn functions() -> Vec<(&'static CStr, *const u8)> {
    #[cfg(target_arch = "aarch64")]
    return vec![
        (c"__kernel_clock_gettime", &raw const proof_harness_gettime),
        (c"__kernel_gettimeofday", &raw const proof_harness_timeofday),
    ];
    #[cfg(target_arch = "x86_64")]
    return vec![
        (c"__vdso_clock_gettime", &raw const proof_harness_gettime),
        (c"__vdso_gettimeofday", &raw const proof_harness_timeofday),
        (c"__vdso_time", &raw const proof_harness_time),
    ];
}

fn code() -> Range<*const u8> {
    &raw const proof_harness_gettime..&raw const proof_harness_end
}

/// What to write into the kernel's page of a process, by its place there.
struct Change {
    parts: Vec<(u64, Vec<u8>)>,
    /// Where the page then keeps how far the clock was moved.
    moved: u64,
}

/// The page is the same in every process, so this one's own shows where each function is.
fn change() -> Option<Change> {
    let maps = fs::read_to_string("/proc/self/maps").ok()?;
    let line = maps.lines().find(|line| line.ends_with("[vdso]"))?;
    let (start, end) = line.split_once(' ')?.0.split_once('-')?;
    let start = usize::from_str_radix(start, 16).ok()?;
    let size = usize::from_str_radix(end, 16).ok()? - start;
    // SAFETY: the kernel keeps this mapping readable for the life of the process.
    let page = unsafe { slice::from_raw_parts(start as *const u8, size) };
    let new = code();
    let length = new.end as usize - new.start as usize;
    // Nothing uses the rest of the last page.
    let place = (size - length) & !15;
    if page[place..].iter().any(|&byte| byte != 0) {
        return None;
    }
    // SAFETY: the bytes between two labels of this program.
    let bytes = unsafe { slice::from_raw_parts(new.start, length) };
    let mut parts = vec![(place as u64, bytes.to_vec())];
    for (name, function) in functions() {
        let old = symbol(page, name)?;
        let new = place + (function as usize - new.start as usize);
        parts.push((old as u64, jump(old, new)));
    }
    let moved = place + (&raw const proof_harness_moved as usize - new.start as usize);
    Some(Change {
        parts,
        moved: moved as u64,
    })
}

/// Go on at another place in the same page.
fn jump(from: usize, to: usize) -> Vec<u8> {
    if cfg!(target_arch = "aarch64") {
        // The first instruction says that this is a valid target of an indirect branch.
        let words = [0xd503_245f, 0x1400_0000 | ((to - from - 4) / 4) as u32];
        return words.iter().flat_map(|word| word.to_le_bytes()).collect();
    }
    let distance = (to - from - 5) as u32;
    [&[0xe9], &distance.to_le_bytes()[..]].concat()
}

/// Where a program file in memory keeps this function.
fn symbol(page: &[u8], name: &CStr) -> Option<usize> {
    const DYNAMIC: u64 = 2;
    const NAMES: u64 = 5;
    const SYMBOLS: u64 = 6;
    let number = |at: usize, size: usize| {
        let mut bytes = [0; 8];
        bytes[..size].copy_from_slice(page.get(at..at + size)?);
        Some(u64::from_le_bytes(bytes))
    };
    let (parts, count) = (number(32, 8)? as usize, number(56, 2)? as usize);
    let mut parts = (0..count).map(|index| parts + 56 * index);
    let part = parts.find(|&at| number(at, 4) == Some(DYNAMIC))?;
    let entries = number(part + 16, 8)? as usize;
    let entry = |kind| {
        let mut all = (0..).map(|index| entries + 16 * index);
        let at = all.find(|&at| number(at, 8).is_none_or(|found| found == kind || found == 0))?;
        (number(at, 8)? == kind).then(|| number(at + 8, 8))?
    };
    let (names, symbols) = (entry(NAMES)? as usize, entry(SYMBOLS)? as usize);
    // The names follow the last symbol.
    (symbols..names).step_by(24).find_map(|at| {
        let text = page.get(names + number(at, 4)? as usize..)?;
        let place = number(at + 8, 8)? as usize;
        (place != 0 && text.starts_with(name.to_bytes_with_nul())).then_some(place)
    })
}

/// Replace the functions in the page at `start` of a process. Where that keeps how far its clock was moved.
pub fn replace(memory: &Memory, start: u64) -> Option<u64> {
    static CHANGE: OnceLock<Option<Change>> = OnceLock::new();
    let change = CHANGE.get_or_init(change).as_ref()?;
    let mut parts = change.parts.iter();
    let done = parts.all(|(place, bytes)| memory.put(start + place, bytes));
    done.then_some(start + change.moved)
}

/// Tell the replaced functions how far the clock was moved.
pub fn shift(memory: &Memory, moved: u64, skew: i64) {
    let words = [skew.div_euclid(SECOND), skew.rem_euclid(SECOND)];
    memory.put_words(moved, &words.map(|word| word as u64));
}
