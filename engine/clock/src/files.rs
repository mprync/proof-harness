//! What every process asked of its files, so a stored pass is reused only while all the answers stay the same.
//!
//! Each first question about a path is logged with what was there before the call. The runner compares that with
//! what it finds after the run. Nothing here allocates, because it also runs between fork and exec.
//!
//! It can also run in a signal handler, on a stack of a few kilobytes and between any two steps of the same code. So
//! paths live outside the stack, nothing waits for a lock and errno is kept.
use crate::{nanos, shared, system};
use libc::{c_char, c_int};
use std::{
    cell::UnsafeCell,
    ffi::CStr,
    fmt::{self, Write},
    mem::{swap, MaybeUninit},
    net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr},
    ops::{Deref, DerefMut},
    ptr,
    sync::atomic::{AtomicBool, AtomicPtr, AtomicU32, AtomicU64, Ordering::*},
};

const MAGIC: u64 = u64::from_le_bytes(*b"RFFILES2");
const SIZE: usize = 64 << 20;
const PATH: usize = system::PATH;

pub const LOADED: u32 = 1;
const STARTED: u32 = 2;
const CANCELLED: u32 = 3;
/// Whether something is there, its kind, size and permissions, and where links lead.
pub const ASKED: u32 = 4;
pub const READ: u32 = 5;
/// The names in a folder and the kind of each.
pub const LISTED: u32 = 6;
/// The same, with the size of each.
#[cfg(target_os = "macos")]
pub const SIZED: u32 = 7;
const CONNECTED: u32 = 8;
/// Something this library cannot follow. The path holds the reason.
const DOUBT: u32 = 9;
/// Moved, linked or copied under another name. That reads a file, but this library cannot follow a whole folder.
pub const MOVED: u32 = 10;
/// Shared memory or a semaphore whose name was given up.
#[cfg(target_os = "macos")]
const REMOVED: u32 = 11;
#[cfg(target_os = "linux")]
pub const ATTRIBUTES: u32 = 12;
/// Asked for the path as the disk spells it.
#[cfg(target_os = "macos")]
pub const SPELLED: u32 = 13;
/// An address on the network that was connected to, or a host name that was looked up. "?" if it is not known.
const REACHED: u32 = 14;
/// Something this library cannot follow, not even to see where it connects. The path holds the reason.
const ESCAPED: u32 = 15;
/// An address on the network where others can reach the application. Port 0 stands for one that the system chooses.
const BOUND: u32 = 16;
/// The process that connected to a local socket of the application. 0 if it is gone.
const JOINED: u32 = 17;
/// Preferences of macOS, by the name of their application.
#[cfg(target_os = "macos")]
const PREFERRED: u32 = 18;
/// A process asked for the real time of day.
const TIMED: u32 = 19;
/// Only for the table of paths already seen: a folder that is no link, and a library or program that is loaded.
const PLAIN: u32 = 0;
const IMAGE: u32 = 99;

/// What a path led to. After an error the mode only tells whether the path is there itself, such as a link that leads
/// nowhere (1), and whether the place it leads to is there (2).
#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct Info {
    pub dev: u64,
    pub ino: u64,
    pub size: u64,
    pub mtime: i64,
    pub ctime: i64,
    pub mode: u32,
    pub error: i32,
}

#[repr(C)]
struct Entry {
    /// The size is stored first and the kind last, so a reader always knows a finished entry.
    kind: AtomicU32,
    size: AtomicU32,
    pid: c_int,
    /// The process that started it.
    parent: c_int,
    /// A started program has loaded the library if its process has a LOADED entry from here on.
    since: u64,
    at: i64,
    info: Info,
    path: u32,
    real: u32,
}

#[repr(C, align(64))]
struct Head {
    magic: u64,
    next: AtomicU64,
    /// How often links came, went or moved, and how many such changes are under way.
    changes: AtomicU64,
    changing: AtomicU64,
    /// Not zero when there was no memory to look at a path with.
    lost: AtomicU64,
    /// Not zero when the application is started from outside this log, so no process is the engine.
    outside: u64,
}

static HEAD: AtomicPtr<Head> = AtomicPtr::new(ptr::null_mut());
static STATE: AtomicU32 = AtomicU32::new(0);
/// The first process to load a log is the engine that starts the others. Its own files are not the application's.
static ENGINE: AtomicBool = AtomicBool::new(false);
static SEEN: [AtomicU64; 1 << 15] = [const { AtomicU64::new(0) }; 1 << 15];
/// When each path was seen. A path from before a change of links gives up its place.
static AGES: [AtomicU32; 1 << 15] = [const { AtomicU32::new(0) }; 1 << 15];

fn head() -> Option<&'static Head> {
    // SAFETY: the mapping is never removed and every shared field is atomic or written once.
    unsafe { HEAD.load(Acquire).as_ref() }
}

pub fn load() {
    if STATE.load(Acquire) == 0 && STATE.swap(1, AcqRel) == 0 {
        open_log();
    }
}

#[cold]
#[inline(never)]
fn open_log() {
    let Some(map) = shared::map(c"PROOF_HARNESS_FILES", SIZE, MAGIC) else {
        return;
    };
    HEAD.store(map.cast(), Release);
    // SAFETY: the room's paths end with a zero byte.
    let first = unsafe {
        with(|room| {
            system::program(room.path.whole());
            room.path.measure();
            let info = room.look();
            append(
                LOADED,
                libc::getpid(),
                next(),
                &info,
                room.path.bytes(),
                room.real.bytes(),
            )
            .is_some_and(|(_, at)| at == size_of::<Head>())
        })
    };
    if first == Some(true) && head().is_some_and(|head| head.outside == 0) {
        ENGINE.store(true, Release);
    } else {
        // SAFETY: the log is open now.
        unsafe {
            system::images();
            #[cfg(target_os = "linux")]
            system::fixed();
        }
    }
}

/// True in a process whose questions are logged.
pub fn active() -> bool {
    load();
    head().is_some() && !ENGINE.load(Acquire)
}

fn next() -> u64 {
    head().map_or(0, |head| head.next.load(Acquire))
}

/// The number of changes to links so far. None while one is under way, when nothing is worth remembering.
fn age() -> Option<u64> {
    let head = head()?;
    (head.changing.load(SeqCst) == 0).then(|| head.changes.load(SeqCst))
}

/// Make a call that can change where paths lead. Every process then asks again. If the caller is stopped half way,
/// nothing is remembered from there on.
pub fn change(moves: bool, call: impl FnOnce() -> c_int) -> c_int {
    let head = if moves { head() } else { None };
    if let Some(head) = head {
        head.changing.fetch_add(1, SeqCst);
    }
    let result = call();
    if let Some(head) = head {
        head.changes.fetch_add(1, SeqCst);
        head.changing.fetch_sub(1, SeqCst);
    }
    result
}

/// The same for a call whose end cannot be seen.
#[cfg(target_os = "linux")]
pub fn change_unseen(moves: bool) {
    if let (true, Some(head)) = (moves, head()) {
        head.changing.fetch_add(1, SeqCst);
    }
}

/// A path, always ended by a zero byte.
pub struct Text {
    bytes: MaybeUninit<[u8; PATH]>,
    size: usize,
}

impl Text {
    const fn new() -> Self {
        Self {
            bytes: MaybeUninit::uninit(),
            size: 0,
        }
    }

    pub fn as_ptr(&self) -> *const c_char {
        self.bytes.as_ptr().cast()
    }

    pub fn bytes(&self) -> &[u8] {
        // SAFETY: the first `size` bytes have been written.
        unsafe { std::slice::from_raw_parts(self.bytes.as_ptr().cast(), self.size) }
    }

    fn cut(&mut self, size: usize) {
        self.size = size;
        // SAFETY: the size is always less than that of the buffer.
        unsafe { *self.bytes.as_mut_ptr().cast::<u8>().add(size) = 0 };
    }

    /// All of the buffer, with a zero byte at its start and its end.
    pub unsafe fn whole(&mut self) -> &mut [u8] {
        self.cut(PATH - 1);
        self.cut(0);
        std::slice::from_raw_parts_mut(self.bytes.as_mut_ptr().cast(), PATH)
    }

    /// Take the size of what was written to the whole buffer.
    pub unsafe fn measure(&mut self) {
        self.size = libc::strnlen(self.as_ptr(), PATH - 1);
    }

    pub fn push(&mut self, text: &[u8]) -> Option<()> {
        if self.size + text.len() >= PATH {
            return None;
        }
        // SAFETY: the text and a zero byte fit.
        unsafe {
            let start = self.bytes.as_mut_ptr().cast::<u8>().add(self.size);
            ptr::copy_nonoverlapping(text.as_ptr(), start, text.len());
        }
        self.cut(self.size + text.len());
        Some(())
    }

    /// The folder that a relative path starts from.
    unsafe fn folder(&mut self, dir: c_int) -> Option<()> {
        if !system::folder(dir, self.whole().as_mut_ptr().cast()) {
            return None;
        }
        self.measure();
        // Linux describes a pipe or a removed folder in its own way.
        (self.bytes().first() == Some(&b'/')).then_some(())
    }

    pub unsafe fn at(&mut self, dir: c_int, path: &[u8]) -> Option<()> {
        self.cut(0);
        if path.first() != Some(&b'/') {
            self.folder(dir)?;
            self.push(b"/")?;
        }
        self.push(path)
    }

    fn hash(&self, kind: u32, age: u64) -> u64 {
        let mut hash = 0x9e37_79b9_7f4a_7c15_u64 ^ u64::from(kind) ^ age << 8;
        for part in self.bytes().chunks(8) {
            let mut word = [0; 8];
            word[..part.len()].copy_from_slice(part);
            let mixed = u128::from(hash ^ u64::from_le_bytes(word)) * 0xa076_1d64_78bd_642f;
            hash = mixed as u64 ^ (mixed >> 64) as u64 ^ part.len() as u64;
        }
        hash.max(1)
    }

    /// Find this path's place in the table, or one that is free.
    fn slot(&self, kind: u32, age: u64) -> Option<(usize, u64)> {
        let hash = self.hash(kind, age);
        (0..32).find_map(|step| {
            let at = (hash as usize).wrapping_add(step) % SEEN.len();
            let kept = SEEN[at].load(Acquire);
            let free = kept == 0 || kept == hash || AGES[at].load(Acquire) != age as u32;
            free.then_some((at, hash))
        })
    }

    fn seen(&self, kind: u32, age: Option<u64>) -> bool {
        age.and_then(|age| self.slot(kind, age))
            .is_some_and(|(at, hash)| SEEN[at].load(Acquire) == hash)
    }

    /// True the first time. A full table or a race only costs a repeated entry.
    fn first(&self, kind: u32, age: Option<u64>) -> bool {
        let Some((age, (at, hash))) = age.and_then(|age| Some((age, self.slot(kind, age)?))) else {
            return true;
        };
        let new = SEEN[at].swap(hash, AcqRel) != hash;
        AGES[at].store(age as u32, Release);
        new
    }
}

/// The path that a program asked about, where it leads, and two for following its links.
pub struct Room {
    pub path: Text,
    real: Text,
    rest: [Text; 2],
}

impl Room {
    const fn new() -> Self {
        Self {
            path: Text::new(),
            real: Text::new(),
            rest: [const { Text::new() }; 2],
        }
    }

    /// Follow every link, as Python's realpath does: names that are missing stay as they are. True if the last one is
    /// there.
    unsafe fn resolve(&mut self) -> Option<bool> {
        let Self { path, real, rest } = self;
        let [rest, spare] = rest;
        let (mut rest, mut spare, mut at, mut links) = (rest, spare, 0, 0);
        let age = age();
        let mut there = true;
        real.cut(0);
        rest.cut(0);
        rest.push(path.bytes())?;
        while at < rest.size {
            let left = &rest.bytes()[at..];
            let name = &left[..left.iter().position(|&c| c == b'/').unwrap_or(left.len())];
            at += name.len() + 1;
            let before = real.size;
            match name {
                b"" | b"." => continue,
                b".." => {
                    real.cut(real.bytes().iter().rposition(|&c| c == b'/').unwrap_or(0));
                    continue;
                }
                _ => {
                    real.push(b"/")?;
                    real.push(name)?;
                }
            }
            if real.seen(PLAIN, age) {
                there = true;
                continue;
            }
            let size = system::readlink(real.as_ptr(), spare.whole());
            if size < 0 {
                there = *system::errno() == libc::EINVAL;
                if there && at < rest.size {
                    real.first(PLAIN, age);
                }
                continue;
            }
            spare.cut(size as usize);
            links += 1;
            if links > 40 {
                return None;
            }
            real.cut(if spare.bytes().first() == Some(&b'/') {
                0
            } else {
                before
            });
            if at < rest.size {
                spare.push(b"/")?;
                spare.push(&rest.bytes()[at..])?;
            }
            swap(&mut rest, &mut spare);
            at = 0;
        }
        if real.size == 0 {
            real.push(b"/")?;
        }
        Some(there)
    }

    /// Find where the path leads, and tell what is there.
    unsafe fn look(&mut self) -> Info {
        let mut info = system::look(self.path.as_ptr(), true);
        let place = self.resolve();
        if place.is_none() {
            self.real.cut(0);
        }
        if info.error != 0 {
            let place = place == Some(true);
            let name = if self.path.bytes() == self.real.bytes() {
                place
            } else {
                system::look(self.path.as_ptr(), false).error == 0
            };
            info.mode = u32::from(name) | u32::from(place) << 1;
        }
        info
    }

    /// Log what is at the path, unless this process has already asked the same.
    pub unsafe fn note(&mut self, kind: u32) {
        let age = age();
        if self.path.seen(kind, age) {
            return;
        }
        let info = self.look();
        let folder = libc::S_IFDIR == info.mode as libc::mode_t & libc::S_IFMT;
        let read = kind == READ && folder;
        self.log(if read { system::FOLDER } else { kind }, &info);
        // Only now, or another thread could change the file before it was looked at.
        self.path.first(kind, age);
    }

    unsafe fn log(&self, kind: u32, info: &Info) -> Option<usize> {
        let (path, real) = (self.path.bytes(), self.real.bytes());
        append(kind, libc::getpid(), 0, info, path, real).map(|(_, at)| at)
    }
}

/// Rooms that wait for a call. More are mapped when signals and threads have taken them all, or a process that was
/// forked meanwhile will never give one back.
struct Place {
    taken: AtomicBool,
    room: UnsafeCell<Room>,
}
// SAFETY: a room belongs to the call that took it.
unsafe impl Sync for Place {}
static PLACES: [Place; 16] = [const {
    Place {
        taken: AtomicBool::new(false),
        room: UnsafeCell::new(Room::new()),
    }
}; 16];

pub struct Held {
    room: *mut Room,
    taken: Option<&'static AtomicBool>,
}

impl Held {
    fn new() -> Option<Self> {
        for place in &PLACES {
            if !place.taken.load(Relaxed) && !place.taken.swap(true, Acquire) {
                let room = place.room.get();
                return Some(Self {
                    room,
                    taken: Some(&place.taken),
                });
            }
        }
        let room = shared::memory(size_of::<Room>());
        if room.is_null() {
            head()?.lost.store(1, Release);
            return None;
        }
        // Fresh memory is all zero, which is what an empty room is.
        Some(Self {
            room: room.cast(),
            taken: None,
        })
    }
}

impl Deref for Held {
    type Target = Room;
    fn deref(&self) -> &Room {
        // SAFETY: only this call uses the room.
        unsafe { &*self.room }
    }
}

impl DerefMut for Held {
    fn deref_mut(&mut self) -> &mut Room {
        // SAFETY: only this call uses the room.
        unsafe { &mut *self.room }
    }
}

impl Drop for Held {
    fn drop(&mut self) {
        match self.taken {
            Some(taken) => taken.store(false, Release),
            // SAFETY: this room was mapped for this call alone.
            None => unsafe {
                libc::munmap(self.room.cast(), size_of::<Room>());
            },
        }
    }
}

/// Work on a path. Without any memory the runner learns that the log is not complete.
pub fn with<T>(work: impl FnOnce(&mut Room) -> T) -> Option<T> {
    Held::new().map(|mut held| work(&mut held))
}

pub unsafe fn bytes<'a>(text: *const c_char) -> &'a [u8] {
    std::slice::from_raw_parts(text.cast(), libc::strnlen(text, PATH))
}

fn append(
    kind: u32,
    pid: c_int,
    since: u64,
    info: &Info,
    path: &[u8],
    real: &[u8],
) -> Option<(&'static Entry, usize)> {
    let same = path == real;
    let real = if same { &[] } else { real };
    let size = (size_of::<Entry>() + path.len() + real.len()).next_multiple_of(8);
    // A full log leaves `next` beyond the end, which the runner reports.
    let head = head()?;
    let at = head.next.fetch_add(size as u64, AcqRel) as usize;
    if at + size > SIZE {
        return None;
    }
    if kind == READ {
        READS.fetch_add(1, Relaxed);
    }
    // SAFETY: fetch_add gave these bytes to this call alone, and `kind` publishes them last.
    unsafe {
        let start = ptr::from_ref(head).cast::<u8>().cast_mut().add(at);
        let entry = start.cast::<Entry>();
        (*entry).size.store(size as u32, Release);
        (*entry).pid = pid;
        (*entry).parent = if kind == STARTED {
            libc::getpid()
        } else {
            libc::getppid()
        };
        (*entry).since = since;
        (*entry).at = nanos(&system::real(libc::CLOCK_REALTIME));
        (*entry).info = *info;
        (*entry).path = path.len() as u32;
        // A path that leads to itself is marked, so an unknown destination is never taken for one.
        (*entry).real = if same { u32::MAX } else { real.len() as u32 };
        let text = start.add(size_of::<Entry>());
        ptr::copy_nonoverlapping(path.as_ptr(), text, path.len());
        ptr::copy_nonoverlapping(real.as_ptr(), text.add(path.len()), real.len());
        (*entry).kind.store(kind, Release);
        Some((&*entry, at))
    }
}

/// Keep the caller's errno, which our own calls may change.
pub unsafe fn quietly(work: impl FnOnce()) {
    let saved = *system::errno();
    work();
    *system::errno() = saved;
}

pub const HERE: c_int = libc::AT_FDCWD;

const LOST: &CStr = c"used a path whose folder is gone or whose name is too long";

/// Log a question about a path before the application's own call answers it.
pub unsafe fn note(kind: u32, dir: c_int, path: *const c_char) {
    if path.is_null() || *path == 0 {
        return;
    }
    with(|room| match room.path.at(dir, bytes(path)) {
        Some(()) => room.note(kind),
        None => tell(LOST),
    });
}

/// Log that a file in a folder is read.
#[cfg(target_os = "linux")]
pub unsafe fn note_in(folder: *const c_char, name: *const c_char) {
    let mut path = [0; libc::PATH_MAX as usize];
    let size = libc::snprintf(
        path.as_mut_ptr(),
        path.len(),
        c"%s/%s".as_ptr(),
        folder,
        name,
    );
    if usize::try_from(size).is_ok_and(|size| size < path.len()) {
        note(READ, HERE, path.as_ptr());
    } else {
        tell(LOST);
    }
}

pub unsafe fn ask(path: *const c_char) {
    note(ASKED, HERE, path);
}

/// Log a question about an open folder.
pub unsafe fn list(kind: u32, file: c_int) {
    with(|room| match room.path.folder(file) {
        Some(()) => room.note(kind),
        None => tell(c"listed a folder that is gone"),
    });
}

pub unsafe fn open(dir: c_int, path: *const c_char, flags: c_int) {
    let blind = flags & libc::O_ACCMODE == libc::O_WRONLY || flags & libc::O_TRUNC != 0;
    #[cfg(target_os = "linux")]
    let blind = blind || flags & libc::O_PATH != 0;
    note(if blind { ASKED } else { READ }, dir, path);
}

/// Open a stream. Only "w" and a plain "a" cannot read what was there.
pub unsafe fn stream(path: *const c_char, mode: *const c_char) {
    if path.is_null() {
        return tell(c"opened a stream again in another way");
    }
    let first = if mode.is_null() {
        0
    } else {
        *mode.cast::<u8>()
    };
    let both = !mode.is_null() && !libc::strchr(mode, c_int::from(b'+')).is_null();
    let blind = first == b'w' || first == b'a' && !both;
    note(if blind { ASKED } else { READ }, HERE, path);
}

/// Give a file another name, a second name or a copy. Two files can also change places. True if that moves links.
pub unsafe fn transfer(from: c_int, old: *const c_char, to: c_int, new: *const c_char) -> bool {
    note(MOVED, from, old);
    note(MOVED, to, new);
    // A folder can hold links.
    [(from, old), (to, new)].iter().any(|&(dir, path)| {
        !path.is_null() && [libc::S_IFLNK, libc::S_IFDIR].contains(&system::kind(dir, path))
    })
}

/// Make a link.
pub unsafe fn link(dir: c_int, path: *const c_char) -> bool {
    note(ASKED, dir, path);
    true
}

/// Remove a file or a link. True for a link.
pub unsafe fn unlink(dir: c_int, path: *const c_char) -> bool {
    note(ASKED, dir, path);
    !path.is_null() && system::kind(dir, path) == libc::S_IFLNK
}

/// A program that is started later opens this file at first.
pub unsafe fn open_later(path: *const c_char, flags: c_int) {
    if !path.is_null() && *path != b'/' as c_char {
        tell(c"opened a relative path for another program");
    }
    open(HERE, path, flags);
}

/// How many files this process has read, from 1, and how many when it was last noted that it asked for the time.
static READS: AtomicU32 = AtomicU32::new(1);
static TOLD: AtomicU32 = AtomicU32::new(0);

static ELSEWHERE: AtomicBool = AtomicBool::new(false);

/// A program that is started later may run in another folder.
pub unsafe fn move_later() {
    ELSEWHERE.store(true, Release);
}

/// Whether a program may be started in another folder than this one.
pub fn elsewhere() -> bool {
    ELSEWHERE.load(Acquire)
}

unsafe fn say(kind: u32, text: &[u8]) {
    with(|room| {
        room.path.cut(0);
        if room.path.push(text).is_some() && room.path.first(kind, Some(0)) {
            append(
                kind,
                libc::getpid(),
                0,
                &Info::default(),
                room.path.bytes(),
                &[],
            );
        }
    });
}

/// Log something this library cannot follow.
pub unsafe fn tell(reason: &CStr) {
    say(DOUBT, reason.to_bytes());
}

/// Log that the preferences of an application were read, or without a name those that all share.
#[cfg(target_os = "macos")]
pub unsafe fn prefer(application: &CStr) {
    say(PREFERRED, application.to_bytes());
}

/// Log that this process asked for the real time of day. It may ask at any moment, so only the first time after it has read
/// another file does any work: that tells whether the application or its language asked. See tracking.py.
pub fn timed() {
    let reads = READS.load(Relaxed);
    if TOLD.load(Relaxed) != reads && active() && TOLD.swap(reads, Relaxed) != reads {
        // SAFETY: getpid has no preconditions, and `append` takes no memory from the C library and keeps no lock.
        unsafe {
            quietly(|| {
                append(TIMED, libc::getpid(), 0, &Info::default(), &[], &[]);
            })
        }
    }
}

/// Log something that could open a connection where this library cannot see it.
pub unsafe fn escape(reason: &CStr) {
    say(ESCAPED, reason.to_bytes());
}

/// Log a path that the C library has just made. Nothing was there before.
#[cfg(target_os = "linux")]
pub unsafe fn made(path: *const c_char) {
    if path.is_null() {
        return;
    }
    with(|room| {
        if room.path.at(HERE, bytes(path)).is_some() {
            room.look();
            let info = Info {
                error: libc::ENOENT,
                ..Info::default()
            };
            room.log(ASKED, &info);
        }
    });
}

/// A pattern for names in one folder asks about that folder. Others lead to folders that are not known here.
#[cfg(target_os = "linux")]
pub unsafe fn search(pattern: *const c_char) {
    if pattern.is_null() {
        return;
    }
    let all = CStr::from_ptr(pattern).to_bytes();
    let special = all.iter().position(|c| b"*?[{\\~".contains(c));
    let Some(first) = special else {
        return ask(pattern);
    };
    let (before, after) = all.split_at(first);
    if after.iter().any(|c| b"/{\\~".contains(c)) {
        return tell(c"searched several folders through the C library");
    }
    let folder = before
        .iter()
        .rposition(|&c| c == b'/')
        .map_or(&b"."[..], |at| &before[..=at]);
    with(|room| match room.path.at(HERE, folder) {
        Some(()) => room.note(READ),
        None => tell(LOST),
    });
}

/// Words that stand for the folder of a library in the places where the linker looks for others.
const OWN: &[&[u8]] = if cfg!(target_os = "macos") {
    &[b"@loader_path", b"@executable_path"]
} else {
    &[b"$ORIGIN", b"${ORIGIN}"]
};

/// Log a library that the linker would look for here, on behalf of the library or program at `from`. True if it is
/// there.
pub unsafe fn note_library(place: &[u8], from: &[u8], name: &[u8]) -> bool {
    with(|room| {
        let path = &mut room.path;
        let own = OWN.iter().find_map(|word| place.strip_prefix(*word));
        let fits = match own {
            Some(rest) => {
                let folder = from.iter().rposition(|&c| c == b'/').unwrap_or(0);
                path.cut(0);
                path.push(&from[..folder]).and_then(|()| path.push(rest))
            }
            None => path.at(HERE, place),
        };
        let strange = if cfg!(target_os = "macos") {
            own.is_none() && place.starts_with(b"@")
        } else {
            own.unwrap_or(place).contains(&b'$')
        };
        if strange {
            tell(c"looked for a library in a way that Proof Harness cannot follow");
            return false;
        }
        let folder = path.size;
        if !name.is_empty() {
            if fits
                .and_then(|()| path.push(b"/"))
                .and_then(|()| path.push(name))
                .is_none()
            {
                return false;
            }
            room.note(READ);
        } else if fits.is_some() {
            room.note(READ);
        }
        let there = system::look(room.path.as_ptr(), true).error == 0;
        #[cfg(target_os = "linux")]
        if !name.is_empty() {
            // Folders for one kind of processor come before this one.
            room.path.cut(folder);
            if room.path.push(b"/glibc-hwcaps").is_some() {
                room.note(ASKED);
                if system::look(room.path.as_ptr(), true).error == 0 {
                    tell(c"used libraries for one kind of processor");
                }
            }
        }
        #[cfg(target_os = "macos")]
        let _ = folder;
        there
    })
    .unwrap_or(false)
}

/// Look for a library in each folder of a list.
pub unsafe fn note_along(places: *const c_char, from: &[u8], name: &[u8]) {
    if places.is_null() || name.is_empty() {
        return;
    }
    for place in CStr::from_ptr(places)
        .to_bytes()
        .split(|c| b":;".contains(c))
    {
        note_library(if place.is_empty() { b"." } else { place }, from, name);
    }
}

/// Log a loaded library or program once, and then what else it needs.
pub unsafe fn image(name: &[u8], needs: impl FnOnce(&[u8])) {
    with(|room| {
        if room.path.at(HERE, name).is_some() && room.path.first(IMAGE, age()) {
            room.note(READ);
            needs(room.path.bytes());
        }
    });
}

/// Libraries that were asked for and not yet seen: the thread above the place of its entry in the log.
static WANTED: [AtomicU64; 16] = [const { AtomicU64::new(0) }; 16];
/// Whether there ever was one.
pub static WANTS: AtomicBool = AtomicBool::new(false);

/// Doubt a library until it has loaded. One that fails to load could work after a change to anything it needs.
pub unsafe fn want(thread: u32, path: &[u8], info: &Info) {
    let reason = b"could not load";
    let entry = append(DOUBT, libc::getpid(), 0, info, reason, path);
    let Some((_, entry)) = entry else {
        return;
    };
    let mine = u64::from(thread) << 32 | entry as u64;
    WANTS.store(true, Release);
    // Without a free place the doubt stays.
    let _ = WANTED
        .iter()
        .any(|slot| slot.compare_exchange(0, mine, AcqRel, Relaxed).is_ok());
}

/// Take back each doubt about a library that has loaded. A thread that has gone on has its answer, so its other doubts
/// stay for good.
pub unsafe fn arrived(thread: Option<u32>, mut found: impl FnMut(&Info, &[u8]) -> bool) {
    let Some(head) = head() else {
        return;
    };
    for slot in &WANTED {
        let mine = slot.load(Acquire);
        if mine == 0 || thread.is_some_and(|thread| mine >> 32 != u64::from(thread)) {
            continue;
        }
        let start = ptr::from_ref(head).cast::<u8>().add(mine as u32 as usize);
        let entry = &*start.cast::<Entry>();
        // A process that was forked meanwhile has a copy of its parent's list.
        if entry.pid != libc::getpid() {
            continue;
        }
        let text = start.add(size_of::<Entry>() + entry.path as usize);
        if found(
            &entry.info,
            std::slice::from_raw_parts(text, entry.real as usize),
        ) {
            entry.kind.store(CANCELLED, Release);
            slot.store(0, Release);
        } else if thread.is_some() {
            slot.store(0, Release);
        }
    }
}

/// Shared memory and semaphores have names of their own. Linux keeps them as files here, so macOS shows them alike.
unsafe fn named(text: &mut Text, kind: &CStr, name: *const c_char) -> Option<()> {
    let name = name.add(usize::from(*name == b'/' as c_char));
    text.cut(0);
    text.push(b"/dev/shm/")?;
    text.push(kind.to_bytes())?;
    text.push(bytes(name))
}

#[cfg(target_os = "linux")]
pub unsafe fn share(kind: &CStr, name: *const c_char) {
    if name.is_null() {
        return;
    }
    with(|room| match named(&mut room.path, kind, name) {
        Some(()) => room.note(READ),
        None => tell(LOST),
    });
}

#[cfg(target_os = "macos")]
pub unsafe fn share(kind: &CStr, name: *const c_char, flags: c_int, there: bool) {
    with(|room| {
        if named(&mut room.path, kind, name).is_none() {
            return tell(LOST);
        }
        let kind = if flags & libc::O_CREAT != 0 {
            READ
        } else {
            ASKED
        };
        let info = Info {
            error: if there { 0 } else { libc::ENOENT },
            ..Info::default()
        };
        let path = room.path.bytes();
        append(kind, libc::getpid(), 0, &info, path, path);
    });
}

#[cfg(target_os = "macos")]
pub unsafe fn unshare(kind: &CStr, name: *const c_char) {
    if name.is_null() {
        return;
    }
    with(|room| {
        if named(&mut room.path, kind, name).is_some() {
            let path = room.path.bytes();
            append(REMOVED, libc::getpid(), 0, &Info::default(), path, path);
        }
    });
}

/// Another computer or program can answer differently next time.
pub unsafe fn connect() {
    say(REACHED, b"?");
}

pub unsafe fn connect_to(address: *const libc::sockaddr) {
    if address.is_null() || c_int::from((*address).sa_family) == libc::AF_UNSPEC {
        return;
    }
    if let Some(address) = remote(address) {
        return place(REACHED, address);
    }
    let name = local(address);
    if name.is_null() || *name == 0 {
        return connect();
    }
    // Another process of the application can have made this socket.
    note(CONNECTED, HERE, name);
}

/// Log an address on the network.
unsafe fn place(kind: u32, address: SocketAddr) {
    let mut text = Short {
        bytes: [0; 64],
        size: 0,
    };
    match write!(text, "{address}") {
        Ok(()) => say(kind, &text.bytes[..text.size]),
        Err(_) => connect(),
    }
}

/// Room for an address, because nothing here may allocate.
struct Short {
    bytes: [u8; 64],
    size: usize,
}

impl Write for Short {
    fn write_str(&mut self, text: &str) -> fmt::Result {
        let end = self.size + text.len();
        self.bytes
            .get_mut(self.size..end)
            .ok_or(fmt::Error)?
            .copy_from_slice(text.as_bytes());
        self.size = end;
        Ok(())
    }
}

/// An address on the network. The same one is always written alike.
unsafe fn remote(address: *const libc::sockaddr) -> Option<SocketAddr> {
    let (ip, port) = match c_int::from(address.as_ref()?.sa_family) {
        libc::AF_INET => {
            let at = address.cast::<libc::sockaddr_in>().read_unaligned();
            (
                IpAddr::V4(Ipv4Addr::from(at.sin_addr.s_addr.to_ne_bytes())),
                at.sin_port,
            )
        }
        libc::AF_INET6 => {
            let at = address.cast::<libc::sockaddr_in6>().read_unaligned();
            (
                IpAddr::V6(Ipv6Addr::from(at.sin6_addr.s6_addr)),
                at.sin6_port,
            )
        }
        _ => return None,
    };
    Some(SocketAddr::new(ip.to_canonical(), u16::from_be(port)))
}

/// The path of a local socket, or null.
unsafe fn local(address: *const libc::sockaddr) -> *const c_char {
    if address.is_null() || c_int::from((*address).sa_family) != libc::AF_UNIX {
        return ptr::null();
    }
    (&raw const (*address.cast::<libc::sockaddr_un>()).sun_path).cast()
}

#[cfg(target_os = "linux")]
pub unsafe fn send(message: *const libc::msghdr) {
    if let Some(message) = message.as_ref() {
        connect_to(message.msg_name.cast());
    }
}

#[cfg(target_os = "linux")]
pub unsafe fn send_all(messages: *const libc::mmsghdr, count: c_int) {
    for index in 0..count.clamp(0, 1024) as usize {
        send(&raw const (*messages.add(index)).msg_hdr);
    }
}

/// Binding a local socket creates its file. One on the network, or one without connections, takes what others send.
pub unsafe fn bind(file: c_int, address: *const libc::sockaddr) {
    if let Some(address) = remote(address) {
        return place(BOUND, address);
    }
    let name = local(address);
    note(ASKED, HERE, name);
    if !name.is_null() && option(file, libc::SOL_SOCKET, libc::SO_TYPE) == Some(libc::SOCK_DGRAM) {
        say(BOUND, bytes(name));
    }
}

pub unsafe fn option(file: c_int, level: c_int, name: c_int) -> Option<c_int> {
    let mut value: c_int = 0;
    let mut size = size_of_val(&value) as libc::socklen_t;
    (libc::getsockopt(file, level, name, (&raw mut value).cast(), &mut size) == 0).then_some(value)
}

/// Log who connected to a local socket. One on the network was already logged when it was opened.
pub unsafe fn accepted(file: c_int) {
    if file < 0 {
        return;
    }
    let mut address: libc::sockaddr_storage = std::mem::zeroed();
    let mut size = size_of_val(&address) as libc::socklen_t;
    if libc::getsockname(file, (&raw mut address).cast(), &mut size) == 0
        && c_int::from(address.ss_family) == libc::AF_UNIX
    {
        let mut text = Short {
            bytes: [0; 64],
            size: 0,
        };
        let _ = write!(text, "{}", system::peer(file));
        say(JOINED, &text.bytes[..text.size]);
    }
}

/// A socket that listens without an address gets one from the system.
pub unsafe fn listen(file: c_int) {
    let mut address: libc::sockaddr_storage = std::mem::zeroed();
    let mut size = size_of_val(&address) as libc::socklen_t;
    let start = (&raw mut address).cast::<libc::sockaddr>();
    if libc::getsockname(file, start, &mut size) == 0 {
        if let Some(address) = remote(start).filter(|address| address.port() == 0) {
            place(BOUND, address);
        }
    }
}

/// Look a host up. A number or this computer's own name needs no other computer.
pub unsafe fn find_host(name: *const c_char) {
    if name.is_null() {
        return;
    }
    let name = CStr::from_ptr(name).to_bytes();
    let number = name.contains(&b':') || name.iter().all(|c| c.is_ascii_digit() || *c == b'.');
    if name != b"localhost" && !number {
        say(REACHED, name);
    }
}

/// Look up the name of an address. This computer knows its own.
pub unsafe fn find_name(address: *const libc::sockaddr) {
    if !remote(address).is_some_and(|address| address.ip().is_loopback()) {
        connect();
    }
}

/// The same for an address without a port, as the older calls take it.
pub unsafe fn find_name_of(address: *const c_char, size: c_int) {
    let known = !address.is_null()
        && match size {
            4 => address.cast::<Ipv4Addr>().read_unaligned().is_loopback(),
            16 => address.cast::<Ipv6Addr>().read_unaligned().is_loopback(),
            _ => false,
        };
    if !known {
        connect();
    }
}

/// A program that is about to be started, with every place it was looked for.
pub struct Started {
    since: u64,
    program: Option<(Held, Info)>,
}

impl Started {
    pub unsafe fn new(name: *const c_char) -> Self {
        load();
        let mut program = None;
        if head().is_some() && !name.is_null() {
            quietly(|| {
                program = Held::new().and_then(|mut room| {
                    find(&mut room, name)?;
                    if active() {
                        if *name != b'/' as c_char && elsewhere() {
                            escape(c"started a relative path in another folder");
                        }
                        room.note(READ);
                        interpreters(&room.path);
                    }
                    let info = room.look();
                    Some((room, info))
                });
            });
        }
        Self {
            since: next(),
            program,
        }
    }

    /// Zero stands for a child whose process is not known.
    pub fn log(&self, pid: c_int) -> Option<usize> {
        let (room, info) = self.program.as_ref()?;
        let (path, real) = (room.path.bytes(), room.real.bytes());
        append(STARTED, pid, self.since, info, path, real).map(|(_, at)| at)
    }
}

pub fn cancel(entry: Option<usize>) {
    if let (Some(at), Some(head)) = (entry, head()) {
        // SAFETY: the entry was appended at this offset.
        let entry = unsafe { &*ptr::from_ref(head).cast::<u8>().add(at).cast::<Entry>() };
        entry.kind.store(CANCELLED, Release);
    }
}

/// The first line of a script names the program that runs it, which can be a script too.
unsafe fn interpreters(script: &Text) {
    with(|room| {
        room.path.cut(0);
        room.path.push(script.bytes())?;
        for _ in 0..5 {
            let Room { path, rest, .. } = &mut *room;
            let line = &mut rest[0];
            // Opening anything but a file could wait or have an effect.
            if system::look(path.as_ptr(), true).mode as libc::mode_t & libc::S_IFMT
                != libc::S_IFREG
            {
                break;
            }
            let file = system::open(
                path.as_ptr(),
                libc::O_RDONLY | libc::O_CLOEXEC | libc::O_NONBLOCK,
            );
            if file < 0 {
                break;
            }
            let read = libc::read(file, line.whole().as_mut_ptr().cast(), 512);
            libc::close(file);
            line.cut(read.max(0) as usize);
            let name = line.bytes().strip_prefix(b"#!")?;
            let mut words = name.split(|c| b" \t\r\n\0".contains(c));
            path.at(HERE, words.find(|word| !word.is_empty())?)?;
            room.note(READ);
        }
        Some(())
    });
}

/// Search as the C library does. A program added to an earlier folder would run instead.
pub unsafe fn find(room: &mut Room, name: *const c_char) -> Option<()> {
    let own = libc::getenv(c"PATH".as_ptr());
    if !bytes(name).contains(&b'/') && !own.is_null() && along(room, HERE, own, name, |_| ()) {
        return Some(());
    }
    room.path.at(HERE, bytes(name))
}

/// Look for a program in each of the places, from a folder. Each path is shown before the next is tried.
pub unsafe fn along(
    room: &mut Room,
    folder: c_int,
    places: *const c_char,
    name: *const c_char,
    mut look: impl FnMut(&[u8]),
) -> bool {
    let places = std::slice::from_raw_parts(places.cast::<u8>(), libc::strlen(places));
    for place in places.split(|&c| c == b':') {
        let path = &mut room.path;
        let place = if place.is_empty() { b"." } else { place };
        let fits = path.at(folder, place).and_then(|()| path.push(b"/"));
        if fits.and_then(|()| path.push(bytes(name))).is_none() {
            continue;
        }
        look(path.bytes());
        if system::runs(path.as_ptr()) {
            return true;
        }
        if active() {
            room.note(ASKED);
        }
    }
    false
}
