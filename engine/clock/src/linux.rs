//! The dynamic linker finds these names before those of the C library.
//!
//! The names defined here also catch this library's own calls, so it asks the kernel instead.
use crate::{
    deadline,
    files::{self, Info, ASKED, ATTRIBUTES, HERE, LISTED, READ},
    hook::Call,
    nanos,
    shared::{self, Shown},
    show_time, show_timeval, shown, spec, wall, SECOND,
};
use libc::{c_char, c_int, c_long, c_void, clockid_t, pid_t, sem_t, time_t, timespec, timeval};
use proof_harness_time::linux;
use std::{
    arch::asm,
    ffi::CStr,
    mem::transmute,
    ptr,
    sync::{
        atomic::{AtomicI32, AtomicPtr, Ordering::*},
        OnceLock,
    },
};

pub const PATH: usize = 4096;
/// The C library lists an open folder without a call that can be watched.
pub const FOLDER: u32 = LISTED;

type Args = *const *const c_char;
type Gettime = unsafe extern "C" fn(clockid_t, *mut timespec) -> c_int;
type Timedwait = unsafe extern "C" fn(
    *mut libc::pthread_cond_t,
    *mut libc::pthread_mutex_t,
    *const timespec,
) -> c_int;
type Timedlock = unsafe extern "C" fn(*mut libc::pthread_mutex_t, *const timespec) -> c_int;
type Semwait = unsafe extern "C" fn(*mut sem_t, *const timespec) -> c_int;
type Execve = unsafe extern "C" fn(*const c_char, Args, Args) -> c_int;
type Execv = unsafe extern "C" fn(*const c_char, Args) -> c_int;
type Fexecve = unsafe extern "C" fn(c_int, Args, Args) -> c_int;
type Spawn = unsafe extern "C" fn(
    *mut pid_t,
    *const c_char,
    *const c_void,
    *const c_void,
    Args,
    Args,
) -> c_int;

const ENOSYS: c_int = libc::ENOSYS;
/// The kernel ignores this argument. It lets the call pass if another process answers those of this one.
const UNSEEN: usize = linux::REAL as usize;

/// Every next function, found before any program code can fork.
struct Next {
    gettime: Option<Gettime>,
    timedwait: Option<Timedwait>,
    timedlock: Option<Timedlock>,
    semwait: Option<Semwait>,
    execve: Option<Execve>,
    execv: Option<Execv>,
    execvp: Option<Execv>,
    execvpe: Option<Execve>,
    fexecve: Option<Fexecve>,
    spawn: Option<Spawn>,
    spawnp: Option<Spawn>,
}

static NEXT: OnceLock<Next> = OnceLock::new();

fn next() -> &'static Next {
    // SAFETY: each name is looked up with the type the C library declares for it.
    NEXT.get_or_init(|| unsafe {
        let find = |name: &CStr| libc::dlsym(libc::RTLD_NEXT, name.as_ptr());
        // glibc on x86-64 keeps an older, incompatible condition variable under the same name.
        #[cfg(target_env = "gnu")]
        let wait = {
            let current = libc::dlvsym(
                libc::RTLD_NEXT,
                c"pthread_cond_timedwait".as_ptr(),
                c"GLIBC_2.3.2".as_ptr(),
            );
            if current.is_null() {
                find(c"pthread_cond_timedwait")
            } else {
                current
            }
        };
        #[cfg(not(target_env = "gnu"))]
        let wait = find(c"pthread_cond_timedwait");
        Next {
            gettime: transmute::<*mut c_void, Option<Gettime>>(find(c"clock_gettime")),
            timedwait: transmute::<*mut c_void, Option<Timedwait>>(wait),
            timedlock: transmute::<*mut c_void, Option<Timedlock>>(find(
                c"pthread_mutex_timedlock",
            )),
            semwait: transmute::<*mut c_void, Option<Semwait>>(find(c"sem_timedwait")),
            execve: transmute::<*mut c_void, Option<Execve>>(find(c"execve")),
            execv: transmute::<*mut c_void, Option<Execv>>(find(c"execv")),
            execvp: transmute::<*mut c_void, Option<Execv>>(find(c"execvp")),
            execvpe: transmute::<*mut c_void, Option<Execve>>(find(c"execvpe")),
            fexecve: transmute::<*mut c_void, Option<Fexecve>>(find(c"fexecve")),
            spawn: transmute::<*mut c_void, Option<Spawn>>(find(c"posix_spawn")),
            spawnp: transmute::<*mut c_void, Option<Spawn>>(find(c"posix_spawnp")),
        }
    })
}

pub fn real(clock: clockid_t) -> timespec {
    let mut out = spec(0);
    // SAFETY: both forms write one timespec. The system call also works before the linker has finished.
    unsafe {
        match NEXT.get().and_then(|next| next.gettime) {
            Some(gettime) if shared::traced().is_none() => gettime(clock, &mut out) as isize,
            _ => {
                let out = (&raw mut out) as usize;
                kernel(libc::SYS_clock_gettime, clock as usize, out, UNSEEN, 0)
            }
        }
    };
    out
}

/// A system call, with errno as the C library sets it.
unsafe fn kernel(number: c_long, a: usize, b: usize, c: usize, d: usize) -> isize {
    let result: isize;
    #[cfg(target_arch = "x86_64")]
    asm!("syscall", inlateout("rax") number as isize => result, in("rdi") a, in("rsi") b, in("rdx") c, in("r10") d,
        lateout("rcx") _, lateout("r11") _, options(nostack));
    #[cfg(target_arch = "aarch64")]
    asm!("svc 0", in("x8") number, inlateout("x0") a as isize => result, in("x1") b, in("x2") c, in("x3") d,
        options(nostack));
    if (-4095..0).contains(&result) {
        *errno() = -result as c_int;
        return -1;
    }
    result
}

pub unsafe fn errno() -> *mut c_int {
    libc::__errno_location()
}

/// The process at the other end of a local socket, or 0.
pub unsafe fn peer(file: c_int) -> pid_t {
    files::option(file, libc::SOL_SOCKET, libc::SO_PEERCRED).unwrap_or(0)
}

pub unsafe fn open(path: *const c_char, flags: c_int) -> c_int {
    kernel(
        libc::SYS_openat,
        HERE as usize,
        path as usize,
        flags as usize,
        0,
    ) as c_int
}

pub unsafe fn readlink(path: *const c_char, out: &mut [u8]) -> isize {
    let to = out.as_mut_ptr() as usize;
    kernel(
        libc::SYS_readlinkat,
        HERE as usize,
        path as usize,
        to,
        out.len() - 1,
    )
}

/// The kernel still names a folder that has gone, so the name must lead back to it.
pub unsafe fn folder(file: c_int, out: *mut c_char) -> bool {
    if file == HERE {
        return kernel(libc::SYS_getcwd, out as usize, PATH, 0, 0) > 0;
    }
    let (mut link, mut digits, mut left) = (*b"/proc/self/fd/\0\0\0\0\0\0\0\0\0\0\0", 1, file);
    if file < 0 {
        return false;
    }
    while left > 9 {
        (digits, left) = (digits + 1, left / 10);
    }
    left = file;
    for at in (14..14 + digits).rev() {
        link[at] = b'0' + (left % 10) as u8;
        left /= 10;
    }
    let size = readlink(
        link.as_ptr().cast(),
        std::slice::from_raw_parts_mut(out.cast(), PATH),
    );
    if size < 0 {
        return false;
    }
    *out.add(size as usize) = 0;
    let (named, open) = (look(out, true), look(link.as_ptr().cast(), true));
    (named.dev, named.ino) == (open.dev, open.ino)
}

unsafe fn stat(dir: c_int, path: *const c_char, follow: bool) -> Option<libc::stat> {
    let mut at: libc::stat = std::mem::zeroed();
    let flags = if follow { 0 } else { libc::AT_SYMLINK_NOFOLLOW };
    let failed = kernel(
        libc::SYS_newfstatat,
        dir as usize,
        path as usize,
        &raw mut at as usize,
        flags as usize,
    );
    (failed == 0).then_some(at)
}

/// The kind of what has this name, or zero.
pub unsafe fn kind(dir: c_int, path: *const c_char) -> libc::mode_t {
    stat(dir, path, false).map_or(0, |at| at.st_mode & libc::S_IFMT)
}

pub unsafe fn look(path: *const c_char, follow: bool) -> Info {
    let Some(at) = stat(HERE, path, follow) else {
        return Info {
            error: *errno(),
            ..Info::default()
        };
    };
    Info {
        dev: at.st_dev,
        ino: at.st_ino,
        size: at.st_size as u64,
        mtime: at.st_mtime * SECOND + at.st_mtime_nsec,
        ctime: at.st_ctime * SECOND + at.st_ctime_nsec,
        mode: at.st_mode,
        error: 0,
    }
}

pub unsafe fn runs(path: *const c_char) -> bool {
    kernel(
        libc::SYS_faccessat,
        HERE as usize,
        path as usize,
        libc::X_OK as usize,
        0,
    ) == 0
        && look(path, true).mode & libc::S_IFMT == libc::S_IFREG
}

pub fn program(buffer: &mut [u8]) {
    // SAFETY: the size leaves room for a zero byte.
    let size = unsafe { readlink(c"/proc/self/exe".as_ptr(), buffer) };
    buffer[size.max(0) as usize] = 0;
}

/// What a library says about the others it needs.
#[repr(C)]
struct Need {
    tag: i64,
    value: usize,
}
const NEEDED: i64 = 1;
const STRINGS: i64 = 5;
const RPATH: i64 = 15;
const RUNPATH: i64 = 29;

type Object = *const libc::dl_phdr_info;

/// Visit each loaded library, and the program first. Its own name is empty.
unsafe fn objects(mut visit: impl FnMut(Object)) {
    unsafe extern "C" fn each<F: FnMut(Object)>(
        info: *mut libc::dl_phdr_info,
        _: usize,
        visit: *mut c_void,
    ) -> c_int {
        (*visit.cast::<F>())(info);
        0
    }
    fn start<F: FnMut(Object)>(
        _: &F,
    ) -> unsafe extern "C" fn(*mut libc::dl_phdr_info, usize, *mut c_void) -> c_int {
        each::<F>
    }
    libc::dl_iterate_phdr(Some(start(&visit)), (&raw mut visit).cast());
}

/// Visit each text that a library gives under this tag.
unsafe fn needs(object: Object, tag: i64, mut visit: impl FnMut(*const c_char)) {
    let (base, count) = ((*object).dlpi_addr as usize, (*object).dlpi_phnum);
    let mut parts = std::slice::from_raw_parts((*object).dlpi_phdr, count.into()).iter();
    let Some(part) = parts.find(|part| part.p_type == libc::PT_DYNAMIC) else {
        return;
    };
    let first = (base + part.p_vaddr as usize) as *const Need;
    let all = || {
        (0..)
            .map(|at| &*first.add(at))
            .take_while(|need| need.tag != 0)
    };
    let Some(strings) = all().find(|need| need.tag == STRINGS) else {
        return;
    };
    // The linker of glibc turns this offset into an address. Others leave it.
    let strings = strings.value + if strings.value < base { base } else { 0 };
    for need in all().filter(|need| need.tag == tag) {
        visit((strings + need.value) as *const c_char);
    }
}

/// Look for a library as the linker does for the one at `from`.
unsafe fn along(object: Object, from: &[u8], name: &[u8]) {
    for tag in [RPATH, RUNPATH] {
        needs(object, tag, |places| files::note_along(places, from, name));
    }
    // musl keeps no list of the libraries that need no folder. It looks in these each time.
    #[cfg(target_env = "musl")]
    files::note_along(c"/lib:/usr/local/lib:/usr/lib".as_ptr(), from, name);
}

/// Work with the path of a loaded library or program.
unsafe fn named(object: Object, first: bool, work: impl FnOnce(&[u8])) {
    let name = (*object).dlpi_name;
    if !name.is_null() && !libc::strchr(name, c_int::from(b'/')).is_null() {
        work(files::bytes(name));
    } else if first {
        files::with(|room| {
            program(room.path.whole());
            room.path.measure();
            work(room.path.bytes());
        });
    }
}

/// Log every library that is loaded now, and each place where another one would have been found before it.
pub unsafe fn images() {
    // This lists the libraries that need no folder. A new one comes with a new list.
    files::ask(c"/etc/ld.so.preload".as_ptr());
    files::note(READ, HERE, c"/etc/ld.so.cache".as_ptr());
    #[cfg(target_env = "musl")]
    {
        let places = if cfg!(target_arch = "x86_64") {
            c"/etc/ld-musl-x86_64.path"
        } else {
            c"/etc/ld-musl-aarch64.path"
        };
        files::ask(places.as_ptr());
        if look(places.as_ptr(), true).error == 0 {
            files::tell(c"used a list of folders for libraries");
        }
    }
    let mut first = true;
    objects(|object| {
        named(object, first, |name| {
            files::image(name, |from| {
                needs(object, NEEDED, |need| search(object, from, need))
            });
        });
        first = false;
    });
}

unsafe fn search(object: Object, from: &[u8], need: *const c_char) {
    let name = files::bytes(need);
    if name.contains(&b'/') {
        files::note_library(name, from, b"");
        return;
    }
    files::note_along(libc::getenv(c"LD_LIBRARY_PATH".as_ptr()), from, name);
    along(object, from, name);
    // An old kind of list also counts for all that its owner loads.
    let mut first = true;
    objects(|other| {
        let mut new = other == object;
        needs(other, RUNPATH, |_| new = true);
        if !new {
            needs(other, RPATH, |places| {
                named(other, first, |from| files::note_along(places, from, name));
            });
        }
        first = false;
    });
}

/// The process that ran this library's start.
static HOME: AtomicI32 = AtomicI32::new(0);

unsafe fn thread() -> u32 {
    kernel(libc::SYS_gettid, 0, 0, 0, 0) as u32
}

/// Note where the linker looks for a library. It searches from the caller, so what it found is only known later.
unsafe fn library(path: *const c_char, flags: c_int) {
    if path.is_null() || *path == 0 {
        return;
    }
    let name = files::bytes(path);
    if !libc::strstr(path, c"libc.so".as_ptr()).is_null() {
        // Its functions would then be called by address.
        return files::escape(c"opened the C library itself");
    }
    let mut info = Info::default();
    if name.contains(&b'/') {
        if !files::note_library(name, b"", b"") {
            return;
        }
        info = look(path, true);
    } else {
        files::note_along(libc::getenv(c"LD_LIBRARY_PATH".as_ptr()), b"", name);
        let mut first = true;
        objects(|object| {
            named(object, first, |from| along(object, from, name));
            first = false;
        });
    }
    if flags & libc::RTLD_NOLOAD == 0 {
        files::want(thread(), name, &info);
    }
}

/// True if this library is loaded. One without a folder is known by its name alone.
unsafe fn loaded(info: &Info, name: &[u8]) -> bool {
    let last = |path: &[u8]| {
        let start = path.iter().rposition(|&c| c == b'/').map_or(0, |at| at + 1);
        path.len() - start
    };
    let short = &name[name.len() - last(name)..];
    let mut found = false;
    for quick in [true, false] {
        objects(|object| {
            let own = (*object).dlpi_name;
            if found || own.is_null() || *own == 0 {
                return;
            }
            let path = files::bytes(own);
            let same = &path[path.len() - last(path)..] == short;
            if info.ino == 0 {
                found = same;
            } else if same == quick {
                let at = look(own, true);
                found = (at.dev, at.ino) == (info.dev, info.ino);
            }
        });
    }
    found
}

/// Load a library and see at once whether that worked. The process may never make another call.
unsafe extern "C" fn load(path: *const c_char, flags: c_int) -> *mut c_void {
    let run: unsafe extern "C" fn(*const c_char, c_int) -> *mut c_void =
        transmute(original(Id::dlopen as usize));
    let library = run(path, flags);
    if files::active() {
        files::quietly(|| settle(false));
    }
    library
}

/// The function to call in place of the real one. Without a full path glibc searches from the library that calls.
pub unsafe fn replacement(index: usize, a: Call) -> Option<*const c_void> {
    let path = a.text(0);
    (index == Id::dlopen as usize && !path.is_null() && *path == b'/' as c_char)
        .then_some(load as *const c_void)
}

/// Log what this thread has loaded since, or every thread when the process ends.
pub unsafe fn settle(all: bool) {
    if !files::WANTS.load(Acquire) {
        return;
    }
    let own = thread();
    let mut new = false;
    files::arrived((!all).then_some(own), |info, name| {
        if !new {
            images();
            new = true;
        }
        loaded(info, name)
    });
    // A signal can come while the linker is at work. A process that was forked could wait for it for ever.
    if all && !new && HOME.load(Acquire) == libc::getpid() {
        images();
    }
}

/// The deadline for the kernel. One that another process of Proof Harness sees on its way needs no change.
unsafe fn moved(at: *const timespec) -> Option<timespec> {
    shared::traced().map_or_else(|| deadline(at), |_| None)
}

/// A deadline on the monotonic clock is far nearer to that clock than to the declared time.
unsafe fn shown_deadline(at: *const timespec) -> Option<timespec> {
    let wanted = nanos(at.as_ref()?);
    let gap = |clock: i64| wanted.saturating_sub(clock).saturating_abs();
    let shown = match shared::peek()? {
        Shown::Fixed(at) => at,
        Shown::Moved(by) => wall() + by,
    };
    if gap(nanos(&real(libc::CLOCK_MONOTONIC))) < gap(shown) {
        return None;
    }
    moved(at)
}

#[no_mangle]
pub unsafe extern "C" fn clock_gettime(clock: clockid_t, out: *mut timespec) -> c_int {
    match clock {
        libc::CLOCK_REALTIME | libc::CLOCK_REALTIME_COARSE if !out.is_null() => {
            *out = spec(shown());
            0
        }
        libc::CLOCK_TAI if !out.is_null() => {
            *out = spec(shown() + 37 * SECOND);
            0
        }
        _ => {
            let steady = linux::clock(clock as u64) == Some(linux::Clock::Steady);
            if let Some(skew) = shared::traced().filter(|_| steady && !out.is_null()) {
                *out = spec(nanos(&real(clock)) + skew);
                return 0;
            }
            match NEXT.get().and_then(|next| next.gettime) {
                Some(gettime) => gettime(clock, out),
                None => libc::syscall(libc::SYS_clock_gettime, clock, out) as c_int,
            }
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn gettimeofday(out: *mut timeval, _: *mut c_void) -> c_int {
    show_timeval(out)
}

#[no_mangle]
pub unsafe extern "C" fn time(out: *mut time_t) -> time_t {
    show_time(out)
}

#[no_mangle]
pub unsafe extern "C" fn timespec_get(out: *mut timespec, base: c_int) -> c_int {
    if base != 1 {
        return 0;
    }
    *out = spec(shown());
    base
}

#[no_mangle]
pub unsafe extern "C" fn pthread_cond_timedwait(
    cond: *mut libc::pthread_cond_t,
    lock: *mut libc::pthread_mutex_t,
    at: *const timespec,
) -> c_int {
    let real = shown_deadline(at);
    next().timedwait.map_or(ENOSYS, |wait| {
        wait(cond, lock, real.as_ref().map_or(at, |t| t))
    })
}

#[no_mangle]
pub unsafe extern "C" fn pthread_mutex_timedlock(
    lock: *mut libc::pthread_mutex_t,
    at: *const timespec,
) -> c_int {
    let real = moved(at);
    next()
        .timedlock
        .map_or(ENOSYS, |wait| wait(lock, real.as_ref().map_or(at, |t| t)))
}

#[no_mangle]
pub unsafe extern "C" fn sem_timedwait(sem: *mut sem_t, at: *const timespec) -> c_int {
    let real = moved(at);
    next()
        .semwait
        .map_or(-1, |wait| wait(sem, real.as_ref().map_or(at, |t| t)))
}

#[no_mangle]
pub unsafe extern "C" fn execve(path: *const c_char, argv: Args, env: Args) -> c_int {
    shared::replace(path, || {
        next().execve.map_or(-1, |run| run(path, argv, env))
    })
}

#[no_mangle]
pub unsafe extern "C" fn execv(path: *const c_char, argv: Args) -> c_int {
    shared::replace(path, || next().execv.map_or(-1, |run| run(path, argv)))
}

#[no_mangle]
pub unsafe extern "C" fn execvp(name: *const c_char, argv: Args) -> c_int {
    shared::replace(name, || next().execvp.map_or(-1, |run| run(name, argv)))
}

#[no_mangle]
pub unsafe extern "C" fn execvpe(name: *const c_char, argv: Args, env: Args) -> c_int {
    shared::replace(name, || {
        next().execvpe.map_or(-1, |run| run(name, argv, env))
    })
}

#[no_mangle]
pub unsafe extern "C" fn fexecve(file: c_int, argv: Args, env: Args) -> c_int {
    shared::replace(c"an open file".as_ptr(), || {
        next().fexecve.map_or(-1, |run| run(file, argv, env))
    })
}

#[no_mangle]
pub unsafe extern "C" fn posix_spawn(
    pid: *mut pid_t,
    path: *const c_char,
    files: *const c_void,
    attr: *const c_void,
    argv: Args,
    env: Args,
) -> c_int {
    shared::spawn(pid, path, |child| {
        next()
            .spawn
            .map_or(ENOSYS, |run| run(child, path, files, attr, argv, env))
    })
}

#[no_mangle]
pub unsafe extern "C" fn posix_spawnp(
    pid: *mut pid_t,
    path: *const c_char,
    files: *const c_void,
    attr: *const c_void,
    argv: Args,
    env: Args,
) -> c_int {
    shared::spawn(pid, path, |child| {
        next()
            .spawnp
            .map_or(ENOSYS, |run| run(child, path, files, attr, argv, env))
    })
}

/// Start a program from inside the C library.
unsafe fn start_later(name: *const c_char, pid: c_int) {
    files::Started::new(name).log(pid);
}

unsafe fn translations(folder: *const c_char) {
    if !folder.is_null() && libc::strncmp(folder, c"/usr/".as_ptr(), 5) != 0 {
        files::tell(c"read translations through the C library");
    }
}

/// The files that the C library reads for itself. They are few, so every program counts as having read them. What it asks
/// other computers is noticed in another way.
pub unsafe fn fixed() {
    for path in [
        c"/etc/localtime",
        c"/etc/passwd",
        c"/etc/group",
        c"/etc/hosts",
        c"/etc/host.conf",
        c"/etc/gai.conf",
        c"/etc/nsswitch.conf",
        c"/etc/services",
        c"/etc/protocols",
        c"/etc/networks",
        c"/usr/lib/locale/locale-archive",
    ] {
        files::note(READ, HERE, path.as_ptr());
    }
    zone();
}

/// The file with the rules of the time zone that TZ names.
unsafe fn zone() {
    let name = libc::getenv(c"TZ".as_ptr());
    if name.is_null() {
        return;
    }
    let name = name.add(usize::from(*name == b':' as c_char));
    if *name == b'/' as c_char {
        return files::note(READ, HERE, name);
    }
    let own = libc::getenv(c"TZDIR".as_ptr());
    let folder = if own.is_null() {
        c"/usr/share/zoneinfo".as_ptr()
    } else {
        own
    };
    files::note_in(folder, name);
}

/// Follow the calls that programs make by number because older C libraries have no name for them.
unsafe fn direct(a: Call) {
    match a.number(0) as c_long {
        libc::SYS_openat => files::open(a.int(1), a.text(2), a.int(3)),
        libc::SYS_openat2 => files::note(READ, a.int(1), a.text(2)),
        libc::SYS_statx
        | libc::SYS_newfstatat
        | libc::SYS_readlinkat
        | libc::SYS_faccessat
        | libc::SYS_faccessat2 => {
            files::note(ASKED, a.int(1), a.text(2));
        }
        libc::SYS_renameat2 | libc::SYS_renameat | libc::SYS_linkat => {
            files::change_unseen(files::transfer(a.int(1), a.text(2), a.int(3), a.text(4)));
        }
        libc::SYS_symlinkat => files::change_unseen(files::link(a.int(2), a.text(3))),
        libc::SYS_unlinkat => files::change_unseen(files::unlink(a.int(1), a.text(2))),
        libc::SYS_getdents64 => files::list(LISTED, a.int(1)),
        libc::SYS_connect => files::connect_to(a.text(2).cast()),
        libc::SYS_bind => files::bind(a.int(1), a.text(2).cast()),
        libc::SYS_listen => files::listen(a.int(1)),
        libc::SYS_accept4 => {
            files::tell(c"took a connection in a way that Proof Harness cannot follow")
        }
        libc::SYS_execve | libc::SYS_execveat => {
            files::escape(c"started a program in a way that Proof Harness cannot follow");
        }
        // Without this ring a program falls back to calls that can be followed.
        libc::SYS_io_uring_setup => a.set(0, usize::MAX),
        #[cfg(target_arch = "x86_64")]
        libc::SYS_open => files::open(HERE, a.text(1), a.int(2)),
        #[cfg(target_arch = "x86_64")]
        libc::SYS_rename | libc::SYS_link => {
            files::change_unseen(files::transfer(HERE, a.text(1), HERE, a.text(2)));
        }
        #[cfg(target_arch = "x86_64")]
        libc::SYS_symlink => files::change_unseen(files::link(HERE, a.text(2))),
        #[cfg(target_arch = "x86_64")]
        libc::SYS_unlink => files::change_unseen(files::unlink(HERE, a.text(1))),
        #[cfg(target_arch = "x86_64")]
        libc::SYS_stat | libc::SYS_lstat | libc::SYS_access | libc::SYS_readlink => {
            files::ask(a.text(1))
        }
        _ => {}
    }
}

unsafe extern "C" fn absent() -> isize {
    *errno() = ENOSYS;
    -1
}

/// The next function with this name. Nothing here waits for a lock, because the lock would call back.
unsafe fn find(name: &CStr, kept: &AtomicPtr<c_void>) -> *mut c_void {
    let mut found = kept.load(Acquire);
    if found.is_null() {
        found = libc::dlsym(libc::RTLD_NEXT, name.as_ptr());
        if found.is_null() {
            libc::dlerror();
            found = absent as *mut c_void;
        }
        kept.store(found, Release);
    }
    found
}

macro_rules! watch {
    ($($name:ident($a:ident) => $note:expr;)*) => {
        #[expect(non_camel_case_types)]
        enum Id { $($name,)* Count }

        #[allow(unknown_lints, invalid_runtime_symbol_definitions)]
        mod ours {
            use super::Id;
            $(#[unsafe(naked)]
            #[no_mangle]
            pub unsafe extern "C" fn $name() {
                crate::hook::jump!(Id::$name as usize)
            })*
        }

        pub static HOOKS: [unsafe fn(Call); Id::Count as usize] = [$({
            unsafe fn look($a: Call) {
                $note;
            }
            look
        }),*];

        static NAMES: [&CStr; Id::Count as usize] =
            [$(match CStr::from_bytes_with_nul(concat!(stringify!($name), "\0").as_bytes()) {
                Ok(name) => name,
                Err(_) => panic!(),
            }),*];
    };
}

static REAL: [AtomicPtr<c_void>; Id::Count as usize] =
    [const { AtomicPtr::new(ptr::null_mut()) }; Id::Count as usize];

pub fn original(index: usize) -> *const c_void {
    // SAFETY: the name is that of the function this one replaces.
    unsafe { find(NAMES[index], &REAL[index]) }
}

watch! {
    open(a) => files::open(HERE, a.text(0), a.int(1));
    open64(a) => files::open(HERE, a.text(0), a.int(1));
    __open(a) => files::open(HERE, a.text(0), a.int(1));
    __open64(a) => files::open(HERE, a.text(0), a.int(1));
    __open_2(a) => files::open(HERE, a.text(0), a.int(1));
    __open64_2(a) => files::open(HERE, a.text(0), a.int(1));
    openat(a) => files::open(a.int(0), a.text(1), a.int(2));
    openat64(a) => files::open(a.int(0), a.text(1), a.int(2));
    __openat64(a) => files::open(a.int(0), a.text(1), a.int(2));
    __openat_2(a) => files::open(a.int(0), a.text(1), a.int(2));
    __openat64_2(a) => files::open(a.int(0), a.text(1), a.int(2));
    creat(a) => files::ask(a.text(0));
    creat64(a) => files::ask(a.text(0));
    fopen(a) => files::stream(a.text(0), a.text(1));
    fopen64(a) => files::stream(a.text(0), a.text(1));
    freopen(a) => files::stream(a.text(0), a.text(1));
    freopen64(a) => files::stream(a.text(0), a.text(1));
    setmntent(a) => files::note(READ, HERE, a.text(0));
    open_by_handle_at(_a) => files::tell(c"opened a file by its number");
    posix_spawn_file_actions_addopen(a) => files::open_later(a.text(2), a.int(3));
    posix_spawn_file_actions_addchdir_np(_a) => files::move_later();
    posix_spawn_file_actions_addfchdir_np(_a) => files::move_later();
    dlopen(a) => library(a.text(0), a.int(1));
    dlclose(_a) => {};
    dlmopen(_a) => files::escape(c"loaded a library with a C library of its own");

    stat(a) => files::ask(a.text(0));
    stat64(a) => files::ask(a.text(0));
    lstat(a) => files::ask(a.text(0));
    lstat64(a) => files::ask(a.text(0));
    access(a) => files::ask(a.text(0));
    eaccess(a) => files::ask(a.text(0));
    euidaccess(a) => files::ask(a.text(0));
    __xstat(a) => files::ask(a.text(1));
    __xstat64(a) => files::ask(a.text(1));
    __lxstat(a) => files::ask(a.text(1));
    __lxstat64(a) => files::ask(a.text(1));
    fstatat(a) => files::note(ASKED, a.int(0), a.text(1));
    fstatat64(a) => files::note(ASKED, a.int(0), a.text(1));
    statx(a) => files::note(ASKED, a.int(0), a.text(1));
    faccessat(a) => files::note(ASKED, a.int(0), a.text(1));
    readlinkat(a) => files::note(ASKED, a.int(0), a.text(1));
    __readlinkat_chk(a) => files::note(ASKED, a.int(0), a.text(1));
    name_to_handle_at(a) => files::note(ASKED, a.int(0), a.text(1));
    __fxstatat(a) => files::note(ASKED, a.int(1), a.text(2));
    __fxstatat64(a) => files::note(ASKED, a.int(1), a.text(2));
    readlink(a) => files::ask(a.text(0));
    __readlink_chk(a) => files::ask(a.text(0));
    realpath(a) => files::ask(a.text(0));
    __realpath_chk(a) => files::ask(a.text(0));
    canonicalize_file_name(a) => files::ask(a.text(0));
    statfs(a) => files::ask(a.text(0));
    statfs64(a) => files::ask(a.text(0));
    statvfs(a) => files::ask(a.text(0));
    statvfs64(a) => files::ask(a.text(0));
    pathconf(a) => files::ask(a.text(0));
    ftok(a) => files::ask(a.text(0));
    chdir(a) => files::ask(a.text(0));
    inotify_add_watch(a) => files::ask(a.text(1));
    getxattr(a) => files::note(ATTRIBUTES, HERE, a.text(0));
    lgetxattr(a) => files::note(ATTRIBUTES, HERE, a.text(0));
    listxattr(a) => files::note(ATTRIBUTES, HERE, a.text(0));
    llistxattr(a) => files::note(ATTRIBUTES, HERE, a.text(0));
    fgetxattr(a) => files::list(ATTRIBUTES, a.int(0));
    flistxattr(a) => files::list(ATTRIBUTES, a.int(0));
    chroot(_a) => files::tell(c"changed the root folder");
    mount(_a) => files::tell(c"changed what is mounted");
    umount(_a) => files::tell(c"changed what is mounted");
    umount2(_a) => files::tell(c"changed what is mounted");
    setns(_a) => files::tell(c"changed what is mounted");

    opendir(a) => files::note(READ, HERE, a.text(0));
    scandir(a) => files::note(READ, HERE, a.text(0));
    scandir64(a) => files::note(READ, HERE, a.text(0));
    scandirat(a) => files::note(READ, a.int(0), a.text(1));
    scandirat64(a) => files::note(READ, a.int(0), a.text(1));
    fdopendir(a) => files::list(LISTED, a.int(0));
    getdents64(a) => files::list(LISTED, a.int(0));
    glob(a) => files::search(a.text(0));
    glob64(a) => files::search(a.text(0));
    ftw(_a) => files::tell(c"searched folders through the C library");
    ftw64(_a) => files::tell(c"searched folders through the C library");
    nftw(_a) => files::tell(c"searched folders through the C library");
    nftw64(_a) => files::tell(c"searched folders through the C library");
    fts_open(_a) => files::tell(c"searched folders through the C library");
    fts64_open(_a) => files::tell(c"searched folders through the C library");
    bindtextdomain(a) => translations(a.text(1));

    mkdir(a) => files::ask(a.text(0));
    rmdir(a) => files::ask(a.text(0));
    mkfifo(a) => files::ask(a.text(0));
    mknod(a) => files::ask(a.text(0));
    chmod(a) => files::ask(a.text(0));
    lchmod(a) => files::ask(a.text(0));
    chown(a) => files::ask(a.text(0));
    lchown(a) => files::ask(a.text(0));
    utime(a) => files::ask(a.text(0));
    utimes(a) => files::ask(a.text(0));
    lutimes(a) => files::ask(a.text(0));
    setxattr(a) => files::ask(a.text(0));
    lsetxattr(a) => files::ask(a.text(0));
    removexattr(a) => files::ask(a.text(0));
    lremovexattr(a) => files::ask(a.text(0));
    mkdirat(a) => files::note(ASKED, a.int(0), a.text(1));
    mkfifoat(a) => files::note(ASKED, a.int(0), a.text(1));
    mknodat(a) => files::note(ASKED, a.int(0), a.text(1));
    fchmodat(a) => files::note(ASKED, a.int(0), a.text(1));
    fchownat(a) => files::note(ASKED, a.int(0), a.text(1));
    futimesat(a) => files::note(ASKED, a.int(0), a.text(1));
    utimensat(a) => files::note(ASKED, a.int(0), a.text(1));
    truncate(a) => files::note(READ, HERE, a.text(0));
    truncate64(a) => files::note(READ, HERE, a.text(0));

    connect(a) => files::connect_to(a.text(1).cast());
    __connect(a) => files::connect_to(a.text(1).cast());
    sendto(a) => files::connect_to(a.text(4).cast());
    sendmsg(a) => files::send(a.text(1).cast());
    sendmmsg(a) => files::send_all(a.text(1).cast(), a.int(2));
    bind(a) => files::bind(a.int(0), a.text(1).cast());
    listen(a) => files::listen(a.int(0));
    getaddrinfo(a) => files::find_host(a.text(0));
    gethostbyname(a) => files::find_host(a.text(0));
    gethostbyname2(a) => files::find_host(a.text(0));
    gethostbyname_r(a) => files::find_host(a.text(0));
    gethostbyname2_r(a) => files::find_host(a.text(0));
    getaddrinfo_a(_a) => files::connect();
    gethostbyaddr(a) => files::find_name_of(a.text(0), a.int(1));
    gethostbyaddr_r(a) => files::find_name_of(a.text(0), a.int(1));
    getnameinfo(a) => if a.int(6) & libc::NI_NUMERICHOST == 0 { files::find_name(a.text(0).cast()) };
    res_query(_a) => files::connect();
    res_search(_a) => files::connect();
    res_nquery(_a) => files::connect();
    res_nsearch(_a) => files::connect();
    __res_query(_a) => files::connect();
    __res_search(_a) => files::connect();
    __res_nquery(_a) => files::connect();
    __res_nsearch(_a) => files::connect();
    shm_open(a) => files::share(c"", a.text(0));
    sem_open(a) => files::share(c"sem.", a.text(0));
    shmget(a) => if a.int(0) != libc::IPC_PRIVATE { files::tell(c"opened shared memory") };
    msgget(a) => if a.int(0) != libc::IPC_PRIVATE { files::tell(c"opened a message queue") };
    semget(a) => if a.int(0) != libc::IPC_PRIVATE { files::tell(c"opened a semaphore") };
    mq_open(_a) => files::tell(c"opened a message queue");

    tzset(_a) => zone();
    localtime(_a) => zone();
    localtime_r(_a) => zone();
    mktime(_a) => zone();
    timelocal(_a) => zone();
    ctime(_a) => zone();
    ctime_r(_a) => zone();
    strftime(_a) => zone();
    strftime_l(_a) => zone();
    wcsftime(_a) => zone();

    system(_a) => start_later(c"/bin/sh".as_ptr(), 0);
    popen(_a) => start_later(c"/bin/sh".as_ptr(), 0);
    execl(a) => start_later(a.text(0), libc::getpid());
    execle(a) => start_later(a.text(0), libc::getpid());
    execlp(a) => start_later(a.text(0), libc::getpid());
    pidfd_spawn(a) => start_later(a.text(1), 0);
    pidfd_spawnp(a) => start_later(a.text(1), 0);
    execveat(_a) => files::escape(c"started a program in a way that Proof Harness cannot follow");
    wordexp(_a) => files::escape(c"started a program in a way that Proof Harness cannot follow");
    _exit(_a) => settle(true);
    _Exit(_a) => settle(true);
    quick_exit(_a) => settle(true);
    syscall(a) => direct(a);
}

/// Functions that are called here, because something must follow the call.
macro_rules! wrapped {
    ($($name:ident)*) => {
        #[expect(non_camel_case_types)]
        #[derive(Clone, Copy)]
        enum Wrapped { $($name,)* }

        impl Wrapped {
            const ALL: &[(Self, &CStr)] =
                &[$((Self::$name, match CStr::from_bytes_with_nul(concat!(stringify!($name), "\0").as_bytes()) {
                    Ok(name) => name,
                    Err(_) => panic!(),
                })),*];
        }
    };
}

wrapped! {
    rename renameat renameat2 link linkat symlink symlinkat unlink unlinkat remove
    accept accept4
    mkdtemp mkstemp mkstemp64 mkstemps mkstemps64 mkostemp mkostemp64 mkostemps mkostemps64
}

impl Wrapped {
    unsafe fn real(self) -> *mut c_void {
        static KEPT: [AtomicPtr<c_void>; Wrapped::ALL.len()] =
            [const { AtomicPtr::new(ptr::null_mut()) }; Wrapped::ALL.len()];
        find(Self::ALL[self as usize].1, &KEPT[self as usize])
    }
}

/// Calls that can change where links lead. They are finished before anything about them is remembered.
macro_rules! change {
    ($($name:ident($($arg:ident: $kind:ty),*) => $note:expr;)*) => {
        $(#[no_mangle]
        pub unsafe extern "C" fn $name($($arg: $kind),*) -> c_int {
            let run: unsafe extern "C" fn($($kind),*) -> c_int = transmute(Wrapped::$name.real());
            let mut moves = false;
            if files::active() {
                files::quietly(|| {
                    settle(false);
                    moves = $note;
                });
            }
            files::change(moves, || run($($arg),*))
        })*
    };
}

type Path = *const c_char;

change! {
    rename(old: Path, new: Path) => files::transfer(HERE, old, HERE, new);
    renameat(from: c_int, old: Path, to: c_int, new: Path) => files::transfer(from, old, to, new);
    renameat2(from: c_int, old: Path, to: c_int, new: Path, flags: libc::c_uint) => files::transfer(from, old, to, new);
    link(old: Path, new: Path) => files::transfer(HERE, old, HERE, new);
    linkat(from: c_int, old: Path, to: c_int, new: Path, flags: c_int) => files::transfer(from, old, to, new);
    symlink(to: Path, new: Path) => files::link(HERE, new);
    symlinkat(to: Path, dir: c_int, new: Path) => files::link(dir, new);
    unlink(old: Path) => files::unlink(HERE, old);
    remove(old: Path) => files::unlink(HERE, old);
    unlinkat(dir: c_int, old: Path, flags: c_int) => files::unlink(dir, old);
}

macro_rules! accept {
    ($($name:ident($($more:ident)?);)*) => {
        $(#[no_mangle]
        pub unsafe extern "C" fn $name(
            file: c_int,
            address: *mut libc::sockaddr,
            size: *mut libc::socklen_t
            $(, $more: c_int)?
        ) -> c_int {
            let run: unsafe extern "C" fn(c_int, *mut libc::sockaddr, *mut libc::socklen_t $(, accept!(@ $more))?) -> c_int =
                transmute(Wrapped::$name.real());
            let new = run(file, address, size $(, $more)?);
            if files::active() {
                files::quietly(|| files::accepted(new));
            }
            new
        })*
    };
    (@ $more:ident) => { c_int };
}

accept! {
    accept();
    accept4(flags);
}

/// The C library makes these files itself, so their names are known only afterwards.
macro_rules! make {
    ($($name:ident($($more:ident),*);)*) => {
        $(#[no_mangle]
        pub unsafe extern "C" fn $name(path: *mut c_char $(, $more: c_int)*) -> usize {
            let run: unsafe extern "C" fn(*mut c_char $(, make!(@ $more))*) -> usize = transmute(Wrapped::$name.real());
            let result = run(path $(, $more)*);
            if files::active() {
                files::quietly(|| files::made(path));
            }
            result
        })*
    };
    (@ $more:ident) => { c_int };
}

make! {
    mkdtemp();
    mkstemp();
    mkstemp64();
    mkstemps(after);
    mkstemps64(after);
    mkostemp(flags);
    mkostemp64(flags);
    mkostemps(after, flags);
    mkostemps64(after, flags);
}

extern "C" fn start() {
    next();
    for index in 0..HOOKS.len() {
        original(index);
    }
    // SAFETY: each name is that of a function defined here.
    unsafe {
        for (function, _) in Wrapped::ALL {
            function.real();
        }
        HOME.store(libc::getpid(), Release);
    }
    shared::load();
    files::load();
}

extern "C" fn stop() {
    if files::active() {
        // SAFETY: the log stays mapped until the process is gone.
        unsafe { files::quietly(|| settle(true)) };
    }
}

#[used]
#[link_section = ".init_array"]
static START: extern "C" fn() = start;

#[used]
#[link_section = ".fini_array"]
static STOP: extern "C" fn() = stop;
