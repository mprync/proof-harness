//! macOS takes this library away from its own programs, so nothing that they do can be watched. Some only start another
//! program: `env NAME`, a script whose first line names `env`, and a shell with one plain command. This finds the program
//! that they would start, with the same arguments and environment, so that it is started without them.
//!
//! Nothing here allocates, because it also runs between fork and exec. Anything that is not certain is left alone.
use crate::{files, shared, system};
use libc::{c_char, c_int};
use std::ptr;

type Args = *const *const c_char;

const MOST: usize = 4096;
const ENV: &[u8] = b"/usr/bin/env";
const SHELLS: [&[u8]; 3] = [b"/bin/sh", b"/bin/bash", b"/bin/dash"];
/// What a shell does itself, or reads as part of its language.
const BUILT_IN: &[u8] =
    b" . : [ [[ ]] alias bg bind break builtin caller case cd command compgen complete compopt \
continue coproc declare dirs disown do done echo elif else enable esac eval exec exit export false fc fg fi for function \
getopts hash help history if in jobs kill let local logout mapfile popd printf pushd pwd read readarray readonly return \
select set shift shopt source suspend test then time times trap true type typeset ulimit umask unalias unset until wait \
while ";

/// A program to start. The caller's own words are referred to, and new ones are kept in `text`. Every place that was
/// looked at on the way is in `seen`, one after the other, each with a zero at its end.
#[repr(C)]
pub struct Direct {
    pub path: [c_char; system::PATH],
    pub argv: [*const c_char; MOST],
    pub env: [*const c_char; MOST],
    seen: [u8; 1 << 16],
    looked: usize,
    folder: c_int,
    argc: usize,
    envc: usize,
    text: [u8; 1 << 15],
    used: usize,
    words: [*const c_char; 256],
    count: usize,
}

unsafe fn size(mut list: Args) -> usize {
    let mut size = 0;
    while !(*list).is_null() {
        list = list.add(1);
        size += 1;
    }
    size
}

impl Direct {
    /// Fill an empty place, which is all zero. False if the program is to be started as it is. A name without a folder is
    /// looked for in the given places.
    pub unsafe fn fill(
        &mut self,
        folder: c_int,
        name: *const c_char,
        places: Option<*const c_char>,
        argv: Args,
        env: Args,
    ) -> bool {
        self.folder = folder;
        self.start(name, places, argv, env).is_some()
    }

    unsafe fn start(
        &mut self,
        name: *const c_char,
        places: Option<*const c_char>,
        argv: Args,
        env: Args,
    ) -> Option<()> {
        if name.is_null() || argv.is_null() || env.is_null() || (*argv).is_null() {
            return None;
        }
        let places = places.filter(|_| !files::bytes(name).contains(&b'/'));
        match places {
            Some(places) => self.find(places, name)?,
            None => self.at(name)?,
        }
        let mut head = [0; 512];
        if !self.wraps() && !self.script(&mut head) {
            return None;
        }
        (self.argc, self.envc) = (size(argv), size(env));
        if self.argc >= MOST - self.words.len() || self.envc >= MOST - 1 {
            return None;
        }
        ptr::copy_nonoverlapping(argv, self.argv.as_mut_ptr(), self.argc);
        ptr::copy_nonoverlapping(env, self.env.as_mut_ptr(), self.envc);
        let (mut spelled, mut found) = (name, false);
        if places.is_some() {
            spelled = self.keep_path()?;
        }
        // The system follows a chain of scripts only so far.
        for _ in 0..5 {
            if self.wraps() {
                spelled = if files::bytes(self.path.as_ptr()) == ENV {
                    self.env()?
                } else {
                    self.shell()?
                };
                found = true;
            } else if self.script(&mut head) {
                spelled = self.interpreter(&head, spelled)?;
            } else {
                break;
            }
        }
        found.then_some(())
    }

    fn wraps(&self) -> bool {
        // SAFETY: the path always ends with a zero.
        let path = unsafe { files::bytes(self.path.as_ptr()) };
        path == ENV || SHELLS.contains(&path)
    }

    /// Whether the path is a script, whose first line is then read.
    unsafe fn script(&self, head: &mut [u8; 512]) -> bool {
        let regular = u32::from(libc::S_IFREG);
        if system::look(self.path.as_ptr(), true).mode & u32::from(libc::S_IFMT) != regular {
            return false;
        }
        let file = libc::open(self.path.as_ptr(), libc::O_RDONLY | libc::O_CLOEXEC);
        let size = libc::read(file, head.as_mut_ptr().cast(), head.len());
        libc::close(file);
        head[size.max(0) as usize..].fill(0);
        head.starts_with(b"#!") && head.contains(&b'\n')
    }

    /// The first line gives a program and its first arguments. The script's own path comes next.
    unsafe fn interpreter(&mut self, head: &[u8], script: *const c_char) -> Option<*const c_char> {
        let line = head[2..].split(|c| b"\n#".contains(c)).next()?;
        self.count = 0;
        for word in line.split(|c| b" \t\r".contains(c)) {
            if !word.is_empty() {
                let word = self.keep(word)?;
                self.word(word)?;
            }
        }
        self.word(script)?;
        self.put(1)?;
        self.at(self.argv[0])?;
        Some(self.argv[0])
    }

    unsafe fn env(&mut self) -> Option<*const c_char> {
        if self.argc > 2 && files::bytes(self.argv[1]) == b"-S" {
            let line = files::bytes(self.argv[2]);
            if line.len() == system::PATH || line.iter().any(|c| b"\\'\"$#".contains(c)) {
                return None;
            }
            self.count = 0;
            self.word(self.argv[0])?;
            for word in line.split(|c| b" \t\r\n".contains(c)) {
                if !word.is_empty() {
                    let word = self.keep(word)?;
                    self.word(word)?;
                }
            }
            self.put(3)?;
        }
        let mut at = 1;
        while at < self.argc && files::bytes(self.argv[at]).contains(&b'=') {
            self.set(self.argv[at])?;
            at += 1;
        }
        if at == self.argc || *self.argv[at] == b'-' as c_char {
            return None;
        }
        self.count = 0;
        self.put(at)?;
        self.named()
    }

    unsafe fn shell(&mut self) -> Option<*const c_char> {
        if self.argc < 3 || files::bytes(self.argv[1]) != b"-c" {
            return None;
        }
        let special = |text: *const c_char| {
            let text = files::bytes(text);
            text.starts_with(b"BASH") || text.starts_with(b"SHELLOPTS=")
        };
        if self.env[..self.envc].iter().any(|text| special(*text)) {
            return None;
        }
        let line = std::slice::from_raw_parts(
            self.argv[2].cast::<u8>(),
            libc::strnlen(self.argv[2], self.text.len()),
        );
        self.count = 0;
        let mut at = 0;
        while let Some(more) = line[at..].iter().position(|c| !b" \t".contains(c)) {
            let start = at + more;
            let (word, end) = self.quoted(line, start)?;
            at = end;
            let raw = &line[start..end];
            let name = raw.split(|&c| c == b'=').next()?;
            let plain = name.iter().all(|c| c.is_ascii_alphanumeric() || *c == b'_');
            if self.count > 0 || name.len() == raw.len() || !plain || name.is_empty() {
                self.word(word)?;
            } else if name[0].is_ascii_digit()
                || name.starts_with(b"BASH")
                || [&b"UID"[..], b"EUID", b"PPID", b"SHELLOPTS"].contains(&name)
            {
                return None;
            } else {
                self.set(word)?;
            }
        }
        if self.count == 0 {
            return None;
        }
        let first = files::bytes(self.words[0]);
        if first.is_empty() || BUILT_IN.split(|&c| c == b' ').any(|word| word == first) {
            return None;
        }
        self.put(self.argc)?;
        self.named()
    }

    /// One word of a shell's line, without its quotes, and where it ends. None if the shell would do anything with it.
    unsafe fn quoted(&mut self, line: &[u8], start: usize) -> Option<(*const c_char, usize)> {
        let (from, mut at, mut quote) = (self.used, start, 0);
        while at < line.len() {
            let c = line[at];
            at += 1;
            if quote != 0 {
                if c == quote {
                    quote = 0;
                    continue;
                }
                if quote == b'"' && b"\\$`".contains(&c) {
                    return None;
                }
            } else if b"'\"".contains(&c) {
                quote = c;
                continue;
            } else if b" \t".contains(&c) {
                at -= 1;
                break;
            } else if b"\\$`|&;<>()*?[]{}~!#\r\n".contains(&c) {
                return None;
            }
            *self.text.get_mut(self.used)? = c;
            self.used += 1;
        }
        *self.text.get_mut(self.used)? = 0;
        self.used += 1;
        (quote == 0).then(|| (self.text.as_ptr().add(from).cast(), at))
    }

    fn keep(&mut self, word: &[u8]) -> Option<*const c_char> {
        let place = self.text.get_mut(self.used..self.used + word.len() + 1)?;
        place[..word.len()].copy_from_slice(word);
        place[word.len()] = 0;
        self.used += word.len() + 1;
        Some(place.as_ptr().cast())
    }

    unsafe fn keep_path(&mut self) -> Option<*const c_char> {
        let path = self.path;
        self.keep(files::bytes(path.as_ptr()))
    }

    fn word(&mut self, word: *const c_char) -> Option<()> {
        *self.words.get_mut(self.count)? = word;
        self.count += 1;
        Some(())
    }

    /// Put the new words in the place of the first arguments.
    unsafe fn put(&mut self, gone: usize) -> Option<()> {
        let left = self.argc - gone;
        if left + self.count >= MOST {
            return None;
        }
        let argv = self.argv.as_mut_ptr();
        ptr::copy(argv.add(gone), argv.add(self.count), left);
        ptr::copy_nonoverlapping(self.words.as_ptr(), argv, self.count);
        self.argc = left + self.count;
        self.argv[self.argc] = ptr::null();
        Some(())
    }

    /// Give the environment a variable, written as NAME=VALUE.
    unsafe fn set(&mut self, text: *const c_char) -> Option<()> {
        let name = files::bytes(text).iter().position(|&c| c == b'=')? + 1;
        if name == 1 {
            return None;
        }
        let same = |old: *const c_char| libc::strncmp(old, text, name) == 0;
        let at = self.env[..self.envc].iter().position(|old| same(*old));
        if at.is_none() {
            if self.envc + 1 == MOST {
                return None;
            }
            self.envc += 1;
        }
        self.env[at.unwrap_or(self.envc - 1)] = text;
        Some(())
    }

    /// Look for the first argument as the program, on the path that the environment gives it.
    unsafe fn named(&mut self) -> Option<*const c_char> {
        let name = self.argv[0];
        if files::bytes(name).contains(&b'/') {
            self.at(name)?;
            return Some(name);
        }
        let path = self.env[..self.envc]
            .iter()
            .find(|text| libc::strncmp(**text, c"PATH=".as_ptr(), 5) == 0);
        self.find(path.map_or(ptr::null(), |text| text.add(5)), name)?;
        self.keep_path()
    }

    unsafe fn find(&mut self, places: *const c_char, name: *const c_char) -> Option<()> {
        let places = if places.is_null() {
            c"/usr/bin:/bin".as_ptr()
        } else {
            places
        };
        let mut each = std::ffi::CStr::from_ptr(places)
            .to_bytes()
            .split(|&c| c == b':');
        if files::elsewhere() && !each.all(|place| place.starts_with(b"/")) {
            return None;
        }
        files::with(|room| {
            let (folder, mut fits) = (self.folder, true);
            let look = |path: &[u8]| fits &= self.see(path).is_some();
            let found = files::along(room, folder, places, name, look);
            (found && fits).then(|| self.take(room))
        })?
    }

    /// The path of a program that is named with its folder.
    unsafe fn at(&mut self, name: *const c_char) -> Option<()> {
        if *name != b'/' as c_char && files::elsewhere() {
            return None;
        }
        files::with(|room| {
            room.path.at(self.folder, files::bytes(name))?;
            self.see(room.path.bytes())?;
            system::runs(room.path.as_ptr()).then(|| self.take(room))
        })?
    }

    /// Remember a place that was looked at.
    fn see(&mut self, path: &[u8]) -> Option<()> {
        let place = self
            .seen
            .get_mut(self.looked..self.looked + path.len() + 1)?;
        place[..path.len()].copy_from_slice(path);
        place[path.len()] = 0;
        self.looked += path.len() + 1;
        Some(())
    }

    fn take(&mut self, room: &files::Room) {
        let path = room.path.bytes();
        self.path.fill(0);
        for (to, from) in self.path.iter_mut().zip(path) {
            *to = *from as c_char;
        }
    }
}

/// Run something with the program that is really meant, if there is one.
pub unsafe fn instead<T>(
    name: *const c_char,
    places: Option<*const c_char>,
    argv: Args,
    env: Args,
    run: impl FnOnce(Option<&Direct>) -> T,
) -> T {
    let room = if shared::page().is_some() || files::active() {
        shared::memory(size_of::<Direct>()).cast::<Direct>()
    } else {
        ptr::null_mut()
    };
    if room.is_null() {
        return run(None);
    }
    let mut found = false;
    files::quietly(|| found = (*room).fill(files::HERE, name, places, argv, env));
    let result = run(found.then(|| &*room));
    files::quietly(|| {
        libc::munmap(room.cast(), size_of::<Direct>());
    });
    result
}

/// The runner starts an application itself, and asks here what to start. The room is all zero.
///
/// # Safety
///
/// The room has `size` writable bytes and suits a pointer. The program will start in the open `folder`. The name and both lists are as `execve` takes them.
#[no_mangle]
pub unsafe extern "C" fn proof_harness_direct(
    room: *mut Direct,
    size: usize,
    folder: c_int,
    name: *const c_char,
    argv: Args,
    env: Args,
) -> c_int {
    if size < size_of::<Direct>() {
        return -1;
    }
    c_int::from((*room).fill(folder, name, None, argv, env))
}
