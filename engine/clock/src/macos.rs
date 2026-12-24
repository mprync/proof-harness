//! dyld replaces each listed function in every image except this one, so calls here reach the system.
use crate::{
    deadline,
    direct::{instead, Direct},
    files::{self, Info, ASKED, HERE, LISTED, READ, SIZED, SPELLED},
    hook::Call,
    nanos, shared, show_time, show_timeval, shown, spec,
};
use libc::{c_char, c_int, c_void, clockid_t, pid_t, time_t, timespec, timeval};
use std::{ffi::CStr, ptr, sync::atomic::Ordering::*};

#[path = "wait_macos.rs"]
mod wait;
pub use wait::*;

pub const PATH: usize = 1024;
/// Opening a folder does not list it. Every way to list one ends in a call that is watched.
pub const FOLDER: u32 = ASKED;

type Args = *const *const c_char;
type Spawn = unsafe extern "C" fn(
    *mut pid_t,
    *const c_char,
    *const c_void,
    *const c_void,
    Args,
    Args,
) -> c_int;

unsafe extern "C" {
    fn clock_gettime_nsec_np(clock: clockid_t) -> u64;
    fn timespec_get(out: *mut timespec, base: c_int) -> c_int;
    /// The variant .NET links. It takes the same arguments.
    #[link_name = "pthread_cond_timedwait$NOCANCEL"]
    fn timedwait_nocancel(
        cond: *mut libc::pthread_cond_t,
        lock: *mut libc::pthread_mutex_t,
        at: *const timespec,
    ) -> c_int;
    fn execvP(program: *const c_char, path: *const c_char, argv: Args) -> c_int;
    fn posix_spawn(
        pid: *mut pid_t,
        path: *const c_char,
        files: *const c_void,
        attr: *const c_void,
        argv: Args,
        env: Args,
    ) -> c_int;
    fn posix_spawnp(
        pid: *mut pid_t,
        path: *const c_char,
        files: *const c_void,
        attr: *const c_void,
        argv: Args,
        env: Args,
    ) -> c_int;
    fn _NSGetEnviron() -> *mut Args;
    fn _NSGetExecutablePath(buffer: *mut c_char, size: *mut u32) -> c_int;
}

pub fn real(clock: clockid_t) -> timespec {
    let mut out = spec(0);
    // SAFETY: writes one timespec.
    unsafe { libc::clock_gettime(clock, &mut out) };
    out
}

pub fn program(buffer: &mut [u8]) {
    let mut size = buffer.len() as u32;
    // SAFETY: the size is that of the buffer. A longer path leaves it empty.
    unsafe { _NSGetExecutablePath(buffer.as_mut_ptr().cast(), &mut size) };
}

pub unsafe fn errno() -> *mut c_int {
    libc::__error()
}

/// The process at the other end of a local socket, or 0.
pub unsafe fn peer(file: c_int) -> pid_t {
    files::option(file, libc::SOL_LOCAL, libc::LOCAL_PEERPID).unwrap_or(0)
}

pub unsafe fn open(path: *const c_char, flags: c_int) -> c_int {
    libc::open(path, flags)
}

pub unsafe fn readlink(path: *const c_char, out: &mut [u8]) -> isize {
    libc::readlink(path, out.as_mut_ptr().cast(), out.len() - 1)
}

/// The C library's getcwd would call the functions replaced here.
pub unsafe fn folder(file: c_int, out: *mut c_char) -> bool {
    if file != HERE {
        return libc::fcntl(file, libc::F_GETPATH, out) == 0;
    }
    let here = libc::open(c".".as_ptr(), libc::O_EVTONLY | libc::O_CLOEXEC);
    let found = here >= 0 && libc::fcntl(here, libc::F_GETPATH, out) == 0;
    libc::close(here);
    found
}

/// The kind of what has this name, or zero.
pub unsafe fn kind(dir: c_int, path: *const c_char) -> libc::mode_t {
    let mut at: libc::stat = std::mem::zeroed();
    if libc::fstatat(dir, path, &mut at, libc::AT_SYMLINK_NOFOLLOW) != 0 {
        return 0;
    }
    at.st_mode & libc::S_IFMT
}

pub unsafe fn look(path: *const c_char, follow: bool) -> Info {
    let mut at: libc::stat = std::mem::zeroed();
    let failed = if follow {
        libc::stat(path, &mut at)
    } else {
        libc::lstat(path, &mut at)
    };
    if failed != 0 {
        return Info {
            error: *errno(),
            ..Info::default()
        };
    }
    Info {
        dev: at.st_dev as u64,
        ino: at.st_ino,
        size: at.st_size as u64,
        mtime: at.st_mtime * 1_000_000_000 + at.st_mtime_nsec,
        ctime: at.st_ctime * 1_000_000_000 + at.st_ctime_nsec,
        mode: u32::from(at.st_mode),
        error: 0,
    }
}

pub unsafe fn runs(path: *const c_char) -> bool {
    libc::access(path, libc::X_OK) == 0
        && look(path, true).mode & u32::from(libc::S_IFMT) == u32::from(libc::S_IFREG)
}

unsafe extern "C" {
    fn _dyld_register_func_for_add_image(call: extern "C" fn(*const u32, isize));
    fn _dyld_image_count() -> u32;
    fn _dyld_get_image_header(index: u32) -> *const u32;
    fn _dyld_get_image_name(index: u32) -> *const c_char;
}

const NEED: [u32; 5] = [0xc, 0x20, 0x8000_0018, 0x8000_001f, 0x8000_0023];
const RPATH: [u32; 1] = [0x8000_001c];

/// macOS keeps its own libraries together, and most of them are not on the disk.
unsafe fn own(header: *const u32) -> bool {
    const FLAGS: usize = 6;
    const IN_SYSTEM_CACHE: u32 = 0x8000_0000;
    *header.add(FLAGS) & IN_SYSTEM_CACHE != 0
}

/// Visit each text that a library gives in commands of these kinds.
unsafe fn commands(header: *const u32, kinds: &[u32], mut visit: impl FnMut(&[u8])) {
    const HEADER: usize = 8;
    let mut at = header.add(HEADER);
    for _ in 0..*header.add(4) {
        let (kind, size) = (*at, *at.add(1));
        if kinds.contains(&kind) {
            visit(files::bytes(at.cast::<c_char>().add(*at.add(2) as usize)));
        }
        at = at.byte_add(size as usize);
    }
}

/// Log every library this process has loaded and will load, except those of the system.
pub unsafe fn images() {
    extern "C" fn loaded(header: *const u32, _: isize) {
        // SAFETY: dyld passes the header of a mapped image.
        unsafe {
            let mut about: libc::Dl_info = std::mem::zeroed();
            if own(header)
                || !files::active()
                || libc::dladdr(header.cast(), &mut about) == 0
                || about.dli_fname.is_null()
            {
                return;
            }
            files::quietly(|| {
                files::image(files::bytes(about.dli_fname), |from| {
                    commands(header, &NEED, |name| search(from, name));
                });
                if files::WANTS.load(Acquire) {
                    let info = look(about.dli_fname, true);
                    files::arrived(None, |wanted, _| {
                        (wanted.dev, wanted.ino) == (info.dev, info.ino)
                    });
                }
            });
        }
    }
    _dyld_register_func_for_add_image(loaded);
    let others = [
        c"DYLD_FRAMEWORK_PATH",
        c"DYLD_FALLBACK_FRAMEWORK_PATH",
        c"DYLD_VERSIONED_LIBRARY_PATH",
        c"DYLD_VERSIONED_FRAMEWORK_PATH",
        c"DYLD_ROOT_PATH",
        c"DYLD_IMAGE_SUFFIX",
    ];
    if others
        .iter()
        .any(|name| !libc::getenv(name.as_ptr()).is_null())
    {
        files::tell(c"looked for a library in a way that Proof Harness cannot follow");
    }
    // The C library has other names for these functions there.
    if cfg!(target_arch = "x86_64") {
        files::escape(c"ran on an Intel Mac, where Proof Harness does not follow files");
    }
}

/// Note each place where dyld looks for a library that the one at `from` names.
unsafe fn search(from: &[u8], name: &[u8]) {
    if name.starts_with(b"/usr/lib/") || name.starts_with(b"/System/") {
        return;
    }
    let short = name.rsplit(|&c| c == b'/').next().unwrap_or(name);
    files::note_along(libc::getenv(c"DYLD_LIBRARY_PATH".as_ptr()), from, short);
    let found = match name.strip_prefix(b"@rpath/") {
        // Each library that led here can add places, so all of them count.
        Some(rest) => {
            for index in 0.._dyld_image_count() {
                let header = _dyld_get_image_header(index);
                if header.is_null() || own(header) {
                    continue;
                }
                let owner = files::bytes(_dyld_get_image_name(index));
                commands(header, &RPATH, |place| {
                    beside(place, owner, rest);
                });
            }
            false
        }
        None => beside(name, from, b""),
    };
    if !found {
        fall_back(from, short);
    }
}

/// Look in a place that can start from this library or from the program.
unsafe fn beside(place: &[u8], from: &[u8], name: &[u8]) -> bool {
    if !place.starts_with(b"@executable_path") {
        return files::note_library(place, from, name);
    }
    files::with(|room| {
        program(room.path.whole());
        room.path.measure();
        files::note_library(place, room.path.bytes(), name)
    })
    .unwrap_or(false)
}

/// dyld looks here for what it did not find.
unsafe fn fall_back(from: &[u8], name: &[u8]) {
    let own = libc::getenv(c"DYLD_FALLBACK_LIBRARY_PATH".as_ptr());
    let places = if own.is_null() {
        c"/usr/local/lib".as_ptr()
    } else {
        own
    };
    files::note_along(places, from, name);
}

/// Note where dyld looks for a library. One that is found is logged when it is loaded.
unsafe fn library(path: *const c_char, flags: c_int) {
    if path.is_null() {
        return;
    }
    if *path == b'@' as c_char {
        return files::tell(c"looked for a library beside another one");
    }
    let name = files::bytes(path);
    search(b"", name);
    if !name.contains(&b'/') {
        // Newer systems also look in the places that the loaded libraries name.
        files::with(|room| {
            let rest = [&b"@rpath/"[..], name];
            if rest.iter().all(|part| room.path.push(part).is_some()) {
                search(b"", room.path.bytes());
            }
        });
    }
    // This one is there, so a failure has another cause. dyld does not tell about one that was loaded before.
    let info = look(path, true);
    if info.error != 0 || flags & libc::RTLD_NOLOAD != 0 {
        return;
    }
    let before = libc::dlopen(path, libc::RTLD_NOLOAD | libc::RTLD_LAZY);
    if before.is_null() {
        files::want(0, name, &info);
    } else {
        libc::dlclose(before);
    }
}

/// macOS shares its own memory with every program.
unsafe fn shared_memory(name: *const c_char, flags: c_int) {
    let system = |start: &CStr| libc::strncmp(name, start.as_ptr(), start.to_bytes().len()) == 0;
    if !name.is_null() && !system(c"apple.") && !system(c"com.apple.") {
        let found = libc::shm_open(name, libc::O_RDONLY);
        files::share(c"", name, flags, found >= 0 || *errno() != libc::ENOENT);
        libc::close(found);
    }
}

extern "C" {
    fn xpc_connection_get_name(connection: *const c_void) -> *const c_char;
    fn xpc_dictionary_get_array(message: *const c_void, key: *const c_char) -> *const c_void;
    fn xpc_dictionary_get_string(message: *const c_void, key: *const c_char) -> *const c_char;
    fn xpc_dictionary_get_bool(message: *const c_void, key: *const c_char) -> bool;
    fn xpc_array_get_count(array: *const c_void) -> usize;
    fn xpc_array_get_dictionary(array: *const c_void, index: usize) -> *const c_void;
}

/// Preferences come from a service of the system. Each question to it names an application.
unsafe fn preferences(connection: *const c_void, message: *const c_void) {
    let service = xpc_connection_get_name(connection);
    if service.is_null() || libc::strncmp(service, c"com.apple.cfprefsd.".as_ptr(), 19) != 0 {
        return;
    }
    let all = xpc_dictionary_get_array(message, c"CFPreferencesMessages".as_ptr());
    if all.is_null() {
        return preferred(message);
    }
    for index in 0..xpc_array_get_count(all) {
        let one = xpc_array_get_dictionary(all, index);
        if !one.is_null() {
            preferred(one);
        }
    }
}

unsafe fn preferred(question: *const c_void) {
    let name = xpc_dictionary_get_string(question, c"CFPreferencesDomain".as_ptr());
    if name.is_null() {
        return;
    }
    let name = CStr::from_ptr(name);
    if name == c"kCFPreferencesAnyApplication" {
        files::prefer(c"");
    } else if xpc_dictionary_get_bool(question, c"CFPreferencesCurrentApplicationDomain".as_ptr()) {
        files::prefer(name);
    } else if name != c"com.apple.SystemConfiguration" {
        // The other name is what Java asks for at every start: how to reach other computers.
        let mut reason = [0; 256];
        let form = c"read the preferences of %s from macOS";
        libc::snprintf(
            reason.as_mut_ptr(),
            reason.len(),
            form.as_ptr(),
            name.as_ptr(),
        );
        files::tell(CStr::from_ptr(reason.as_ptr()));
    }
}

unsafe fn semaphore(name: *const c_char, flags: c_int) {
    if name.is_null() {
        return;
    }
    let found = libc::sem_open(name, 0);
    files::share(
        c"sem.",
        name,
        flags,
        found != libc::SEM_FAILED || *errno() != libc::ENOENT,
    );
    if found != libc::SEM_FAILED {
        libc::sem_close(found);
    }
}

unsafe extern "C" fn my_clock_gettime(clock: clockid_t, out: *mut timespec) -> c_int {
    if clock != libc::CLOCK_REALTIME || out.is_null() {
        let result = libc::clock_gettime(clock, out);
        // The others are made of the clocks replaced in wait_macos.rs, also within the system's own libraries.
        if clock == libc::CLOCK_MONOTONIC && result == 0 {
            *out = spec(nanos(&*out) + skew());
        }
        return result;
    }
    *out = spec(shown());
    0
}

unsafe extern "C" fn my_clock_gettime_nsec_np(clock: clockid_t) -> u64 {
    if clock == libc::CLOCK_REALTIME {
        return shown() as u64;
    }
    let skew = if clock == libc::CLOCK_MONOTONIC {
        skew()
    } else {
        0
    };
    clock_gettime_nsec_np(clock) + skew as u64
}

unsafe extern "C" fn my_gettimeofday(out: *mut timeval, zone: *mut c_void) -> c_int {
    if !zone.is_null() {
        libc::gettimeofday(ptr::null_mut(), zone);
    }
    show_timeval(out)
}

unsafe extern "C" fn my_time(out: *mut time_t) -> time_t {
    show_time(out)
}

unsafe extern "C" fn my_timespec_get(out: *mut timespec, base: c_int) -> c_int {
    if base != 1 {
        return timespec_get(out, base);
    }
    *out = spec(shown());
    base
}

/// The C library asks the kernel for the time at the start of a wait until a fixed moment.
fn asks_time() {
    if let Some(page) = crate::wait::page() {
        page.asks_time();
    }
}

unsafe extern "C" fn my_timedwait(
    cond: *mut libc::pthread_cond_t,
    lock: *mut libc::pthread_mutex_t,
    at: *const timespec,
) -> c_int {
    asks_time();
    match deadline(at) {
        Some(real) => libc::pthread_cond_timedwait(cond, lock, &real),
        None => libc::pthread_cond_timedwait(cond, lock, at),
    }
}

unsafe extern "C" fn my_timedwait_nocancel(
    cond: *mut libc::pthread_cond_t,
    lock: *mut libc::pthread_mutex_t,
    at: *const timespec,
) -> c_int {
    asks_time();
    match deadline(at) {
        Some(real) => timedwait_nocancel(cond, lock, &real),
        None => timedwait_nocancel(cond, lock, at),
    }
}

/// dyld ends a program for another processor when it cannot load this library. False for such a program.
unsafe fn fits(path: *const c_char, script: bool) -> bool {
    const ARM: bool = cfg!(target_arch = "aarch64");
    const OWN: (u32, u32) = if ARM {
        (0x0100_000c, 0)
    } else {
        (0x0100_0007, 3)
    };
    let mut data = [0_u8; 1024];
    let file = libc::open(path, libc::O_RDONLY | libc::O_CLOEXEC | libc::O_NONBLOCK);
    let size = libc::read(file, data.as_mut_ptr().cast(), data.len() - 1);
    libc::close(file);
    if size < 12 {
        return true;
    }
    let word = |at: usize| [data[at], data[at + 1], data[at + 2], data[at + 3]];
    let own = |kind: u32, part: u32| (kind, part & 0xff_ffff) == OWN;
    let step = match word(0) {
        [b'#', b'!', ..] if !script => {
            let line = &data[2..];
            let start = 2 + line.iter().take_while(|c| b" \t".contains(c)).count();
            let end = data[start..].iter().position(|c| b" \t\r\n\0".contains(c));
            data[start + end.unwrap_or(0)] = 0;
            return fits(data.as_ptr().add(start).cast(), true);
        }
        [0xcf, 0xfa, 0xed, 0xfe] => {
            return own(u32::from_le_bytes(word(4)), u32::from_le_bytes(word(8)));
        }
        [0xca, 0xfe, 0xba, 0xbe] => 20,
        [0xca, 0xfe, 0xba, 0xbf] => 32,
        _ => return true,
    };
    (0..u32::from_be_bytes(word(4)) as usize)
        .map(|index| 8 + index * step)
        .take_while(|at| at + 8 <= data.len())
        .any(|at| {
            own(
                u32::from_be_bytes(word(at)),
                u32::from_be_bytes(word(at + 4)),
            )
        })
}

const MOST: usize = 4096;

/// Start such a program without this library. The runner then finds that nothing followed it.
unsafe fn fitted(
    name: *const c_char,
    env: Args,
    run: impl FnOnce(*const c_char, Args) -> c_int,
) -> Option<c_int> {
    if env.is_null() {
        return None;
    }
    let mut own = ptr::null_mut::<*const c_char>();
    let program = files::with(|room| {
        files::quietly(|| {
            if files::find(room, name).is_some() && !fits(room.path.as_ptr(), false) {
                own = shared::memory(MOST * size_of::<*const c_char>()).cast();
            }
        });
        if own.is_null() {
            return None;
        }
        // A child that shares its parent's memory would never give the room back.
        let end = own.add(MOST).cast::<u8>().sub(PATH);
        let path = room.path.bytes();
        ptr::copy_nonoverlapping(path.as_ptr(), end, path.len());
        Some(end.cast::<c_char>())
    })??;
    let (mut at, mut size) = (env, 0);
    while !(*at).is_null() {
        if size + 1 + PATH / size_of::<*const c_char>() == MOST {
            return None;
        }
        let inserted = c"DYLD_INSERT_LIBRARIES=";
        if libc::strncmp(*at, inserted.as_ptr(), inserted.to_bytes().len()) != 0 {
            *own.add(size) = *at;
            size += 1;
        }
        at = at.add(1);
    }
    let result = run(program, own);
    libc::munmap(own.cast(), MOST * size_of::<*const c_char>());
    Some(result)
}

unsafe fn replace(
    name: *const c_char,
    argv: Args,
    env: Args,
    places: Option<*const c_char>,
    run: impl FnOnce() -> c_int,
) -> c_int {
    instead(name, places, argv, env, |direct| {
        if let Some(found) = direct {
            let (path, argv, env) = asked(name, found);
            return shared::replace(path, || {
                fitted(path, env, |path, env| libc::execve(path, argv, env))
                    .unwrap_or_else(|| libc::execve(path, argv, env))
            });
        }
        shared::replace(name, || {
            fitted(name, env, |path, env| libc::execve(path, argv, env)).unwrap_or_else(run)
        })
    })
}

fn own_path() -> *const c_char {
    // SAFETY: the name ends with a zero.
    unsafe { libc::getenv(c"PATH".as_ptr()) }
}

/// The application asked for the program that would have started this one, and for what that reads.
unsafe fn asked(name: *const c_char, found: &Direct) -> (*const c_char, Args, Args) {
    if files::active() {
        files::Started::new(name);
    }
    (found.path.as_ptr(), found.argv.as_ptr(), found.env.as_ptr())
}

unsafe extern "C" fn my_execve(path: *const c_char, argv: Args, env: Args) -> c_int {
    replace(path, argv, env, None, || libc::execve(path, argv, env))
}

unsafe extern "C" fn my_execv(path: *const c_char, argv: Args) -> c_int {
    replace(path, argv, *_NSGetEnviron(), None, || {
        libc::execv(path, argv)
    })
}

unsafe extern "C" fn my_execvp(name: *const c_char, argv: Args) -> c_int {
    replace(name, argv, *_NSGetEnviron(), Some(own_path()), || {
        libc::execvp(name, argv)
    })
}

unsafe extern "C" fn my_execvp_in(name: *const c_char, path: *const c_char, argv: Args) -> c_int {
    if files::active() && !files::bytes(name).contains(&b'/') {
        files::quietly(|| files::escape(c"looked for a program in folders of its own"));
    }
    replace(name, argv, *_NSGetEnviron(), Some(path), || {
        execvP(name, path, argv)
    })
}

unsafe fn spawn(
    (start, places): (Spawn, Option<*const c_char>),
    pid: *mut pid_t,
    path: *const c_char,
    files: *const c_void,
    attr: *const c_void,
    argv: Args,
    env: Args,
) -> c_int {
    let mut flags = 0;
    if !attr.is_null() {
        libc::posix_spawnattr_getflags(attr.cast(), &mut flags);
    }
    instead(path, places, argv, env, |direct| {
        let (path, argv, env) = direct.map_or((path, argv, env), |found| asked(path, found));
        let run = |child| {
            fitted(path, env, |_, env| {
                start(child, path, files, attr, argv, env)
            })
            .unwrap_or_else(|| start(child, path, files, attr, argv, env))
        };
        if flags as c_int & libc::POSIX_SPAWN_SETEXEC != 0 {
            return shared::replace(path, || run(pid));
        }
        shared::spawn(pid, path, run)
    })
}

unsafe extern "C" fn my_posix_spawn(
    pid: *mut pid_t,
    path: *const c_char,
    files: *const c_void,
    attr: *const c_void,
    argv: Args,
    env: Args,
) -> c_int {
    spawn((posix_spawn, None), pid, path, files, attr, argv, env)
}

unsafe extern "C" fn my_posix_spawnp(
    pid: *mut pid_t,
    path: *const c_char,
    files: *const c_void,
    attr: *const c_void,
    argv: Args,
    env: Args,
) -> c_int {
    spawn(
        (posix_spawnp, Some(own_path())),
        pid,
        path,
        files,
        attr,
        argv,
        env,
    )
}

#[repr(C)]
struct Replace(*const c_void, *const c_void);
// SAFETY: dyld only reads these addresses.
unsafe impl Sync for Replace {}

unsafe extern "C" fn my_accept(
    file: c_int,
    address: *mut libc::sockaddr,
    size: *mut libc::socklen_t,
) -> c_int {
    let new = crate::wait::idly(|| libc::accept(file, address, size));
    if files::active() {
        files::quietly(|| files::accepted(new));
    }
    new
}

macro_rules! replace {
    ($($new:path => $old:path),* $(,)?) => {
        [$(Replace($new as *const c_void, $old as *const c_void)),*]
    };
}

#[used]
#[link_section = "__DATA,__interpose"]
static REPLACED: [Replace; 14] = replace![
    my_clock_gettime => libc::clock_gettime,
    my_clock_gettime_nsec_np => clock_gettime_nsec_np,
    my_gettimeofday => libc::gettimeofday,
    my_time => libc::time,
    my_timespec_get => timespec_get,
    my_timedwait => libc::pthread_cond_timedwait,
    my_timedwait_nocancel => timedwait_nocancel,
    my_execve => libc::execve,
    my_execv => libc::execv,
    my_execvp => libc::execvp,
    my_execvp_in => execvP,
    my_posix_spawn => posix_spawn,
    my_posix_spawnp => posix_spawnp,
    my_accept => libc::accept,
];

macro_rules! watch {
    ($($name:ident $($symbol:literal)? ($a:ident) => $note:expr;)*) => {
        #[expect(non_camel_case_types)]
        enum Id { $($name,)* Count }

        // Only the addresses are used, never these signatures.
        #[allow(unknown_lints, invalid_runtime_symbol_definitions)]
        mod theirs {
            unsafe extern "C" { $($(#[link_name = $symbol])? pub fn $name();)* }
        }

        mod ours {
            use super::Id;
            $(#[unsafe(naked)]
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

        #[used]
        #[link_section = "__DATA,__interpose"]
        static WATCHED: [Replace; Id::Count as usize] =
            [$(Replace(ours::$name as *const c_void, theirs::$name as *const c_void)),*];
    };
}

pub fn original(index: usize) -> *const c_void {
    WATCHED[index].1
}

/// Open a named pipe, which waits until somebody opens its other end.
unsafe extern "C" fn open_pipe(path: *const c_char, flags: c_int) -> c_int {
    crate::wait::unseen(
        || libc::open(path, flags),
        |&file| file == -1 && *libc::__error() == libc::EINTR,
    )
}

/// The function to call in place of the real one.
pub unsafe fn replacement(index: usize, a: Call) -> Option<*const c_void> {
    let opens = [Id::open as usize, Id::open_nocancel as usize].contains(&index);
    (opens
        && a.int(1) & libc::O_NONBLOCK == 0
        && crate::wait::page().is_some()
        && kind(HERE, a.text(0)) == libc::S_IFIFO)
        .then_some(open_pipe as *const c_void)
}

watch! {
    open(a) => files::open(HERE, a.text(0), a.int(1));
    open_nocancel "open$NOCANCEL" (a) => files::open(HERE, a.text(0), a.int(1));
    openat(a) => files::open(a.int(0), a.text(1), a.int(2));
    openat_nocancel "openat$NOCANCEL" (a) => files::open(a.int(0), a.text(1), a.int(2));
    open_dprotected_np(a) => files::open(HERE, a.text(0), a.int(1));
    guarded_open_np(a) => files::open(HERE, a.text(0), a.int(3));
    guarded_open_dprotected_np(a) => files::open(HERE, a.text(0), a.int(3));
    openbyid_np(_a) => files::tell(c"opened a file by its number");
    creat(a) => files::ask(a.text(0));
    fopen(a) => files::stream(a.text(0), a.text(1));
    fopen_extsn "fopen$DARWIN_EXTSN" (a) => files::stream(a.text(0), a.text(1));
    freopen(a) => files::stream(a.text(0), a.text(1));
    posix_spawn_file_actions_addopen(a) => files::open_later(a.text(2), a.int(3));
    posix_spawn_file_actions_addchdir_np(_a) => files::move_later();
    posix_spawn_file_actions_addfchdir_np(_a) => files::move_later();
    dlopen(a) => library(a.text(0), a.int(1));
    dlopen_preflight(_a) => files::tell(c"tried a library without loading it");

    stat(a) => files::ask(a.text(0));
    lstat(a) => files::ask(a.text(0));
    fstatat(a) => files::note(ASKED, a.int(0), a.text(1));
    access(a) => files::ask(a.text(0));
    faccessat(a) => files::note(ASKED, a.int(0), a.text(1));
    readlink(a) => files::ask(a.text(0));
    readlinkat(a) => files::note(ASKED, a.int(0), a.text(1));
    realpath(a) => files::note(SPELLED, HERE, a.text(0));
    realpath_extsn "realpath$DARWIN_EXTSN" (a) => files::note(SPELLED, HERE, a.text(0));
    statfs(a) => files::ask(a.text(0));
    statvfs(a) => files::ask(a.text(0));
    pathconf(a) => files::ask(a.text(0));
    getattrlist(a) => files::note(SPELLED, HERE, a.text(0));
    getattrlistat(a) => files::note(SPELLED, a.int(0), a.text(1));
    getxattr(_a) => files::tell(c"read an extended attribute");
    listxattr(_a) => files::tell(c"read an extended attribute");
    chdir(a) => files::ask(a.text(0));
    chroot(_a) => files::tell(c"changed the root folder");

    opendir(a) => files::ask(a.text(0));
    getdirentries "__getdirentries64" (a) => files::list(LISTED, a.int(0));
    getattrlistbulk(a) => files::list(SIZED, a.int(0));
    searchfs(_a) => files::tell(c"searched a whole disk");

    mkdir(a) => files::ask(a.text(0));
    mkdirat(a) => files::note(ASKED, a.int(0), a.text(1));
    rmdir(a) => files::ask(a.text(0));
    truncate(a) => files::note(READ, HERE, a.text(0));
    mkfifo(a) => files::ask(a.text(0));
    mknod(a) => files::ask(a.text(0));
    chmod(a) => files::ask(a.text(0));
    lchmod(a) => files::ask(a.text(0));
    fchmodat(a) => files::note(ASKED, a.int(0), a.text(1));
    chown(a) => files::ask(a.text(0));
    lchown(a) => files::ask(a.text(0));
    fchownat(a) => files::note(ASKED, a.int(0), a.text(1));
    chflags(a) => files::ask(a.text(0));
    lchflags(a) => files::ask(a.text(0));
    utimes(a) => files::ask(a.text(0));
    lutimes(a) => files::ask(a.text(0));
    utimensat(a) => files::note(ASKED, a.int(0), a.text(1));
    setattrlist(a) => files::ask(a.text(0));
    setattrlistat(a) => files::note(ASKED, a.int(0), a.text(1));

    bind(a) => files::bind(a.int(0), a.text(1).cast());
    listen(a) => files::listen(a.int(0));
    getaddrinfo(a) => files::find_host(a.text(0));
    gethostbyname(a) => files::find_host(a.text(0));
    gethostbyname2(a) => files::find_host(a.text(0));
    gethostbyaddr(a) => files::find_name_of(a.text(0), a.int(1));
    getnameinfo(a) => if a.int(6) & libc::NI_NUMERICHOST == 0 { files::find_name(a.text(0).cast()) };
    shm_open(a) => shared_memory(a.text(0), a.int(1));
    shm_unlink(a) => files::unshare(c"", a.text(0));
    sem_open(a) => semaphore(a.text(0), a.int(1));
    sem_unlink(a) => files::unshare(c"sem.", a.text(0));
    shmget(a) => if a.int(0) != libc::IPC_PRIVATE as c_int { files::tell(c"opened shared memory") };
    msgget(a) => if a.int(0) != libc::IPC_PRIVATE as c_int { files::tell(c"opened a message queue") };
    semget(a) => if a.int(0) != libc::IPC_PRIVATE as c_int { files::tell(c"opened a semaphore") };
    xpc_connection_send_message(a) => preferences(a.text(0).cast(), a.text(1).cast());
    xpc_connection_send_message_with_reply(a) => preferences(a.text(0).cast(), a.text(1).cast());
    xpc_connection_send_message_with_reply_sync(a) => preferences(a.text(0).cast(), a.text(1).cast());
}

/// Calls that can change where links lead. They are finished before anything about them is remembered.
macro_rules! change {
    ($($name:ident($($arg:ident: $kind:ty),*) => $note:expr;)*) => {
        mod changed {
            use super::*;
            $(pub unsafe extern "C" fn $name($($arg: $kind),*) -> c_int {
                let mut moves = false;
                if files::active() {
                    files::quietly(|| moves = $note);
                }
                files::change(moves, || real::$name($($arg),*))
            })*
        }

        mod real {
            use super::*;
            unsafe extern "C" { $(pub fn $name($($arg: $kind),*) -> c_int;)* }
        }

        #[used]
        #[link_section = "__DATA,__interpose"]
        static CHANGED: [Replace; [$(stringify!($name)),*].len()] =
            [$(Replace(changed::$name as *const c_void, real::$name as *const c_void)),*];
    };
}

type Path = *const c_char;

change! {
    rename(old: Path, new: Path) => files::transfer(HERE, old, HERE, new);
    renamex_np(old: Path, new: Path, flags: u32) => files::transfer(HERE, old, HERE, new);
    renameat(from: c_int, old: Path, to: c_int, new: Path) => files::transfer(from, old, to, new);
    renameatx_np(from: c_int, old: Path, to: c_int, new: Path, flags: u32) => files::transfer(from, old, to, new);
    link(old: Path, new: Path) => files::transfer(HERE, old, HERE, new);
    linkat(from: c_int, old: Path, to: c_int, new: Path, flags: c_int) => files::transfer(from, old, to, new);
    symlink(to: Path, new: Path) => files::link(HERE, new);
    symlinkat(to: Path, dir: c_int, new: Path) => files::link(dir, new);
    unlink(old: Path) => files::unlink(HERE, old);
    unlinkat(dir: c_int, old: Path, flags: c_int) => files::unlink(dir, old);
    remove(old: Path) => files::unlink(HERE, old);
    clonefile(old: Path, new: Path, flags: u32) => files::transfer(HERE, old, HERE, new);
    clonefileat(from: c_int, old: Path, to: c_int, new: Path, flags: u32) => files::transfer(from, old, to, new);
    fclonefileat(from: c_int, to: c_int, new: Path, flags: u32) => copy(from, to, new);
    copyfile(old: Path, new: Path, state: *mut c_void, flags: u32) => files::transfer(HERE, old, HERE, new);
    exchangedata(old: Path, new: Path, flags: u32) => files::transfer(HERE, old, HERE, new);
}

/// Copy what is open. A folder can hold links.
unsafe fn copy(from: c_int, to: c_int, new: Path) -> bool {
    files::list(files::MOVED, from);
    files::note(ASKED, to, new);
    true
}

extern "C" fn start() {
    shared::load();
    // SAFETY: the program has not started yet.
    unsafe { crate::wait::enter() };
    files::load();
}

#[used]
#[link_section = "__DATA,__mod_init_func"]
static START: extern "C" fn() = start;
