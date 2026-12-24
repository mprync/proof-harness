"""What an answer came from, by the log that engine/clock keeps. A pass is stored only without doubt.

Every program of the application is followed to each file it asks about and each place it connects to."""
from collections import Counter
import errno
from functools import cache
from glob import escape
from hashlib import file_digest, sha256
from ipaddress import ip_address
import json
from mmap import PROT_READ, mmap
import os
from pathlib import Path
import plistlib
import re
import stat
from struct import Struct
import sys

from .manifest import language

SIZE, HEAD = 64 << 20, 64
# kind, size, pid, parent, since, time; then dev, ino, size, mtime, ctime, mode, error; then the lengths of two paths.
ENTRY = Struct("<IIiiQqQQQqqIiII")
# The name of the format, the end, two counts of changed links, whether something was lost and whether no engine is in the log.
HEADER, FORMAT = Struct("<8sQQQQQ"), b"RFFILES2"
SAME = 2**32 - 1
LOADED, STARTED, CANCELLED, ASKED, READ, LISTED, SIZED, CONNECTED, DOUBT, MOVED, REMOVED, ATTRIBUTES, SPELLED, REACHED, ESCAPED, BOUND, JOINED, PREFERRED, TIMED = range(1, 20)
# How to look at a path again. Each later letter tells more about it.
LEADS, HOW = "w", {ASKED: "a", CONNECTED: "a", READ: "r", MOVED: "r", LISTED: "l", SIZED: "s", ATTRIBUTES: "x", SPELLED: "n"}
FULL = "f"  # A folder whose size counts what is in it.
PREFERENCES = "p"  # What macOS keeps for the application of this name, or without a name for all.
# macOS itself notes in the shared preferences what it did last. These never tell an application how to behave.
NOTED = re.compile(r"_?AK|ACD|PKF|com\.apple\.gms\.|NSLinguistic|NSSpell|NSPreferredSpell|cloud\.")
# What a path that gave an error holds instead of its mode.
NAME_THERE, PLACE_THERE = 1, 2
# What the system keeps in memory, or macOS seals.
SYSTEM = ("/dev", "/System", "/usr/lib", "/usr/libexec", "/usr/share") if sys.platform == "darwin" else ("/dev", "/proc", "/sys")
# Python keeps installed packages in a folder of its own library.
PACKAGES = "site-packages", "dist-packages"
# The programs that ask for the time as they start, what they read by then that is no code, and code in their own folder.
LANGUAGE = re.compile(r"(?i)(?:python|node|nodejs|ruby|java|php|perl|deno|bun)[\d.]*t?$")
NO_CODE = re.compile(r"\.(?:dylib|bundle|plist|cnf|conf|cfg|pem|crt)$|\.so(?:\.[\d.]+)?$|/hsperfdata_[^/]+/\d+$"
                     r"|^(?:/private)?/(?:etc|var/db/timezone|usr/share/(?:zoneinfo|locale|icu)|usr/lib/locale)/")
PACKAGE = re.compile(r"/(?:site-packages|dist-packages|node_modules|gems/[^/]+/gems)/")
# Python and Proof Harness add these beside the source.
UNLISTED = {"__pycache__", ".proof-harness", ".DS_Store"}
OTHERS = re.compile(r"/hsperfdata_[^/]+(/\d+)?$")  # Every Java on this machine keeps a file here for tools that watch it.
NAMED = "/dev/shm/"  # Shared memory and semaphores. The library names them so on macOS too.
TICK = 2 * 10**7 if sys.platform == "linux" else 0  # Nanoseconds that one time of a file can cover.
ERRORS = {"/dev/fd/2", "/dev/stderr", "/proc/self/fd/2"}  # Where the person sent the messages, such as a log that grows.
SHARED = NAMED.rstrip("/"), "/System/Volumes/Data"  # The user's own files in a folder of the system.
GONE = {errno.ENOENT, errno.ENOTDIR}
SHELL = "/bin/sh"
# What tells of it, also in a program without symbols.
DIRECT = {"Go": b"\xff Go buildinf:", "the Rust library rustix": b"/src/backend/linux_raw/"}
# macOS looks up names through this socket. The library logs each name itself.
RESOLVER = {"/var/run/mDNSResponder", "/private/var/run/mDNSResponder"} if sys.platform == "darwin" else set()


class Unsure(Exception):
    """The proof stands, but nothing proves what its answers came from."""


class Launches:
    """Follow each engine process that a session starts for the same flows. The last one gave the answers."""

    def __init__(self, folder, kind):
        self.folder, self.kind, self.count, self.last = folder, kind, 0, None

    def __call__(self, engine):
        from .project import clock_library

        library = clock_library(engine) if sys.platform in ("darwin", "linux") else None
        self.count += 1
        self.last = self.kind(self.folder / str(self.count), library)
        return self.last.environment()


class Launch:
    """One log and one folder for one engine process and everything it starts."""
    timed = False  # Whether the application asked for the real time of day.
    outside = False  # Whether the application is started by a driver that is not in the log.

    def __init__(self, folder, library):
        self.log, self.installed, self.library = folder / "files", folder / "installed", library
        self.installed.mkdir(parents=True)
        with open(self.log, "xb") as file:
            file.write(HEADER.pack(FORMAT, HEAD, 0, 0, 0, self.outside))
            file.truncate(SIZE)

    def environment(self):
        if not self.library:
            return None
        name = "DYLD_INSERT_LIBRARIES" if sys.platform == "darwin" else "LD_PRELOAD"
        others = [part for part in os.environ.get(name, "").split(":") if part]
        libraries = ":".join([self.library, *others])
        # The shell that starts the caller of a plugin is protected on macOS, so it passes the library on by another name.
        return dict(os.environ, PROOF_HARNESS_FILES=str(self.log), PROOF_HARNESS_INSTALLED=str(self.installed),
                    PROOF_HARNESS_LIBRARY=libraries, **{name: libraries})

    def entries(self):
        with open(self.log, "rb") as file:
            _, end, _, _, lost, _ = HEADER.unpack(file.read(HEADER.size))
            if lost:
                raise Unsure("it left Proof Harness no memory to follow it")
            if end > SIZE:
                raise Unsure("it asked about too many files")
            file.seek(0)
            data = file.read(end)
        at = HEAD
        while at < end:
            kind, size, pid, parent, since, time, *info, path, real = ENTRY.unpack_from(data, at)
            if not kind or size < ENTRY.size:
                raise Unsure("a process stopped while Proof Harness followed it")
            text = at + ENTRY.size
            name = os.fsdecode(data[text:text + path])
            leads = name if real == SAME else os.fsdecode(data[text + path:text + path + real])
            yield at, kind, pid, parent, since, time, tuple(info), name, leads
            at += size

    def answers(self, project, flow):
        """What to look at again before this pass is used, or a reason why that would not be enough."""
        if not self.library:
            raise Unsure("following an application needs macOS or Linux")
        entries = list(self.entries())
        places = self.started(project, flow, entries)
        # With a declared clock only the driver that shows it asks.
        own = None if self.outside else entries[0][2]  # The engine.
        self.timed = "clock" not in flow and timed([entry for entry in entries if entry[2] != own],
                                                   {*places, self.library, os.path.realpath(self.library)})
        # Every private folder of this run is new and empty at its start.
        run = self.log.parents[2]
        private = {str(run), os.path.realpath(run)}
        processes = {str(pid) for _, _, pid, *_ in entries}
        for _, kind, *_, name, about in entries:
            if kind in (DOUBT, ESCAPED):
                raise Unsure(f"it {name} {about}".rstrip())
            if kind == BOUND and name.startswith("/") and not within(name, private):
                raise Unsure(f"it opened {name}, where any program can send it something")
            if kind == JOINED and name not in processes:
                raise Unsure("a program that Proof Harness does not follow connected to it")
        places |= private
        folder = Path(project.root, flow["cwd"])
        files = [file for word in flow["worker"][1:] if (file := folder / word).is_file()]
        roots = {str(project.root), str(folder), *(str(file.parent) for file in files)}
        roots |= {*map(os.path.realpath, roots), *(os.path.dirname(os.path.realpath(file)) for file in files)}
        return probes(entries, tuple(places), roots, project.hashes)

    def started(self, project, flow, entries):
        """Require that the whole application was followed and used no network. The folders whose files need no look."""
        shell, clock = "call" in flow and language(flow["worker"][-1]).plugin is not None, "clock" in flow
        identity = os.stat(project.engine)
        if not entries or entries[0][1] != LOADED or entries[0][6][:2] != (identity.st_dev, identity.st_ino):
            raise Unsure("the preload library did not load")
        # Only Proof Harness's own steps between the engine and the application may be protected programs.
        steps = {(at.st_dev, at.st_ino) for at in map(os.stat, [SHELL] * shell + [sys.executable] * clock)}
        followed(entries, steps)
        if any(kind == REACHED for _, kind, *_ in entries):
            raise Unsure("it opened a network connection")
        if any(kind == BOUND and not name.startswith("/") for _, kind, *_, name, _ in entries):
            raise Unsure("it opened a network port, where any program can send it something")
        places = {str(Path(__file__).resolve().parent)}
        if clock:
            places.add(os.path.dirname(os.path.realpath(os.__file__)))
        for file in self.installed.iterdir():
            places.update(map(os.path.realpath, file.read_text(encoding="utf-8").splitlines()))
        return places


class Driven(Launch):
    """The programs of a scenario. Its driver notes beside the log what it started and provided."""
    outside = True

    def environment(self):
        return dict(os.environ, PROOF_HARNESS_LOG=str(self.log), PROOF_HARNESS_LIBRARY=self.library) if self.library else None

    def started(self, project, flow, entries):
        notes = noted(self.log)
        loaded = Counter(pid for _, kind, pid, *_ in entries if kind == LOADED)
        for note in notes:
            if "pid" in note:
                if not loaded[note["pid"]]:
                    raise Unsure(f"it started {note['program']}, which Proof Harness cannot follow")
                loaded[note["pid"]] -= 1
        followed(entries, ())
        places = {(ip_address(note["place"][0]), note["place"][1]) for note in notes if "place" in note}
        hosts = {note["host"] for note in notes if "host" in note}
        ports = {0, *(port for _, port in places)}  # Nobody else can know a port that the system chose.
        for _, kind, *_, name, _ in entries:
            if kind == REACHED and name not in hosts:
                stranger(name, places)
            if kind == BOUND and not name.startswith("/") and (port := int(name.rpartition(":")[2])) not in ports:
                raise Unsure(f"it opened port {port}, where any program can send it something")
        entries[:] = [entry for entry in entries if entry[1] != CONNECTED or entry[7] not in RESOLVER]
        for note in notes:
            if "looked" in note:
                time, info, *paths = note["looked"]
                entries.append((0, LISTED if stat.S_ISDIR(info[5]) else READ, 0, 0, 0, time, tuple(info), *paths))
        return set()


def noted(log):
    """What the driver of a scenario said, one JSON object on each line."""
    try:
        with open(f"{log}.notes", encoding="utf-8") as file:
            return list(map(json.loads, file))
    except FileNotFoundError:
        return []


def stranger(name, places):
    """Refuse a place that the scenario did not provide. A result never shows an address."""
    host, _, port = name.rpartition(":")
    if not port.isdecimal():
        raise Unsure("it looked up a host name that its scenario did not provide" if name != "?" else
                     "it used the network in a way that Proof Harness cannot follow")
    host = ip_address(host.strip("[]"))
    if (host, int(port)) not in places:
        raise Unsure(f"it connected to port {port} of {'this' if host.is_loopback else 'another'} computer, "
                     "which its scenario did not provide")


def gone(info, there):
    """True if nothing was at a path. A link that leads nowhere is still there."""
    return info[6] in GONE and not info[5] & there


def followed(entries, steps):
    """Require every program that was started to have loaded the library too."""
    loads = [(at, pid, parent, info[:2], name) for at, kind, pid, parent, _, _, info, name, _ in entries if kind == LOADED]
    # The engine starts the application, or a driver that shows it a clock does.
    engine = entries[0][2]
    own = {engine, *(pid for _, kind, pid, writer, _, _, info, *_ in entries
                     if kind == STARTED and writer == engine and info[:2] in steps)}
    unnamed = {}
    for _, kind, pid, writer, since, _, info, name, _ in entries:
        if kind != STARTED:
            continue
        wanted = {info[:2], interpreter(name)}
        if pid:
            found = any(at >= since and load == pid and program in wanted for at, load, _, program, _ in loads)
        else:
            # The C library started it without saying which process it is. Each one needs its own.
            taken = unnamed.setdefault(writer, set())
            found = next((load for at, load, parent, program, _ in loads
                          if at >= since and parent == writer and program in wanted and load not in taken), None)
            taken.add(found)
        if not found and info[:2] in steps:
            # A fork of the driver can also replace itself with the shell, and then with the caller.
            found = any(at >= since and pid in (load, parent) and (writer in own or load == writer and parent in own)
                        for at, load, parent, *_ in loads)
        if not found:
            raise Unsure(f"it started {name}, which Proof Harness cannot follow")
    if sys.platform == "linux":
        for name, info in dict.fromkeys((leads or name, info) for _, kind, *_, info, name, leads in entries if kind in (LOADED, READ)):
            if not info[6] and stat.S_ISREG(info[5]) and not within(name, SYSTEM) and (code := direct(name, info)):
                raise Unsure(f"it uses {name}, which Proof Harness cannot follow on Linux: {code} calls the kernel itself")


@cache
def direct(name, info):
    """The code in a program or library that asks the kernel without the C library, so a loaded library does not see it."""
    try:
        with open(name, "rb") as file:
            if file.read(4) == b"\x7fELF":
                with mmap(file.fileno(), 0, prot=PROT_READ) as image:
                    return next((code for code, mark in DIRECT.items() if image.find(mark) >= 0), None)
    except OSError:
        pass  # A file that is gone or changed is refused by itself.


def interpreter(name):
    """The program that runs this script."""
    try:
        if not os.path.isfile(name):
            return  # Opening a pipe would wait.
        with open(name, "rb") as file:
            line = file.readline(1024)
        if line.startswith(b"#!"):
            at = os.stat(line[2:].split()[0])
            return at.st_dev, at.st_ino
    except (OSError, IndexError):
        pass


def within(path, places):
    return any(path == place or path.startswith(place + os.sep) for place in places)


def timed(entries, places):
    """True if the application asked for the real time of day. Most languages also do so as they start, before they have read any
    code. Only that is left out, so code that is no file, such as after `python -c`, counts from the start."""
    programs, early = {}, set()
    for _, kind, pid, _, _, _, info, name, leads in entries:
        if kind == LOADED:
            programs[pid] = leads if LANGUAGE.match(os.path.basename(leads)) else None
        elif kind == TIMED:
            if not programs.get(pid):
                return True
            early.add(pid)
        elif kind == READ and not info[6] and (program := programs.get(pid)) and leads != program and not NO_CODE.search(leads):
            own = [os.path.join(os.path.dirname(os.path.dirname(program)), part) for part in ("lib", "conf")]
            if PACKAGE.search(leads) or not within(leads, (*SYSTEM, *places, *own)) or within(leads, SHARED):
                programs[pid] = None
                early.discard(pid)
    return bool(early)


def probes(entries, places, roots, hashes):
    def kept_out(folder, root, place):
        return (within(folder, [place]) and not within(root, [place]) and
                (place in SYSTEM or not any(within(folder, [os.path.join(place, name)]) for name in PACKAGES)))

    @cache
    def local(folder):
        """False for a folder that belongs to the system or to the language's own library, unless the project is in there."""
        root = max((root for root in roots if within(folder, [root])), key=len, default="")
        return within(folder, SHARED) or not any(kept_out(folder, root, place) for place in (*SYSTEM, *places))

    first, asked, made, folders, kept = {}, {}, set(), set(), set()
    for _, kind, _, _, _, time, info, name, leads in entries:
        if name.startswith(NAMED) and kind in (READ, REMOVED):
            kept.add(name) if kind == READ else kept.discard(name)
        if kind not in HOW or kind == ASKED and name in ERRORS:
            continue
        if not leads:
            raise Unsure(f"{name} leads nowhere that Proof Harness can name")
        # A folder on the way is missing, but the way leads back out of it.
        astray = name != leads and info[6] in GONE and info[5] == PLACE_THERE
        for path in (name,) if name == leads or astray else (name, leads):
            if path in places or OTHERS.search(path) or not local(os.path.dirname(path)):
                continue
            how = HOW[kind] if path == leads or astray else LEADS
            if kind == CONNECTED and how != LEADS and path not in made and not (gone(info, PLACE_THERE) or owned(path, made)):
                raise Unsure(f"it connected to {path}, which it did not open")
            folder = info[6] == 0 and stat.S_ISDIR(info[5])
            if folder and kind == MOVED and path not in made and not owned(path, made):
                raise Unsure(f"it moved or copied the folder {path}")
            if (path, how) not in first:
                first[path, how] = info, leads, time
                if path not in asked:
                    asked[path] = set()
                    if not astray and gone(info, PLACE_THERE if path == leads else NAME_THERE):
                        made.add(path)
                    elif path.startswith(NAMED):
                        raise Unsure(f"it opened {path.removeprefix(NAMED)}, shared memory or a semaphore that was already there")
                    if folder:
                        folders.add(path)
                asked[path].add(how)
    found = {}
    look = Look(hashes)
    for _, kind, _, _, _, time, _, name, _ in entries:
        if kind == PREFERRED and (name, PREFERENCES) not in found:
            if name and any(os.stat(path).st_ctime_ns > time - TICK for path in preferences(name)):
                raise Unsure(f"the preferences of {name} changed while the proof ran")
            found[name, PREFERENCES] = look.at(name, PREFERENCES)
    busy = {os.path.dirname(path) for path in made}
    # SQLite makes this index from the log beside it.
    indexes = {path for path in asked if path.endswith("-shm") and path.removesuffix("shm") + "wal" in asked}
    # A file that changed explains more than its folder.
    for path, hows in sorted(asked.items(), key=lambda item: item[0] in folders):
        if path in indexes:
            continue
        if path in made:
            if path in kept if path.startswith(NAMED) and sys.platform == "darwin" else os.path.lexists(path):
                raise Unsure(f"it left {path} behind")
            if LEADS not in hows:
                path = absent(path)
            for how in hows & {LEADS} or "a":
                found[path, how] = look.at(path, how)
        elif not owned(path, made):
            for how in hows:
                info, leads, time = first[path, how]
                if how != LEADS:
                    steady(path, how, info, time, indexes if path in busy else None)
                if look.real(path) != leads:
                    raise Unsure(f"{path} led elsewhere while the proof ran")
            how = LEADS if hows == {LEADS} else "".join(sorted(hows - {LEADS}))
            # Proof Harness and Python keep files of their own in the folders that hold the application.
            if path in folders and how != LEADS and within(path, roots) and not any(within(root, [path]) for root in roots):
                how += FULL
            found[path, how] = look.at(path, how)
    return sorted([path, how, state] for (path, how), state in found.items())


def owned(path, made):
    """True for a path in a folder that was not there before the application made it."""
    while (path := os.path.dirname(path)) != os.sep:
        if path in made:
            return True
    return False


def absent(path):
    """The first folder on the way that is missing. Nothing below it can answer before it is there."""
    while (parent := os.path.dirname(path)) != path and not os.path.lexists(parent):
        path = parent
    return path


def steady(path, how, before, time, indexes):
    """Require a path to be what it was when the application first asked. A folder where it made names of its own has
    a new date, so there look at the date of each other name. Its own are gone."""
    dev, ino, size, mtime, ctime, mode, failed = before
    try:
        at = os.stat(path)
    except OSError as exc:
        if failed == exc.errno:
            return
        raise Unsure(f"{path} changed while the proof ran") from None
    same = not failed and (dev, ino, mode) == (at.st_dev & 2**64 - 1, at.st_ino, at.st_mode)
    if stat.S_ISREG(mode) or how in "lsx":
        # A change in the same tick of the file system's clock would leave no trace.
        tick = 2 * 10**9 if ctime % 10**6 == 0 else TICK
        if indexes is not None and stat.S_ISDIR(mode) and how != "x":
            with os.scandir(path) as entries:
                same = same and all(entry.stat(follow_symlinks=False).st_ctime_ns <= time - tick
                                    for entry in entries if entry.name not in UNLISTED and entry.path not in indexes)
        else:
            same = same and (mtime, ctime) == (at.st_mtime_ns, at.st_ctime_ns) and ctime <= time - tick
            same = same and (size == at.st_size or not stat.S_ISREG(mode))
    elif how == "r" and not stat.S_ISDIR(mode):
        raise Unsure(f"it read {path}, which is not a file")
    if not same:
        raise Unsure(f"{path} changed while the proof ran")


def preferences(name):
    """The files in which macOS keeps the preferences of an application."""
    from pwd import getpwuid

    user = getpwuid(os.getuid())
    name, own = name or ".GlobalPreferences", Path(user.pw_dir, "Library/Preferences")
    managed = Path("/Library/Managed Preferences")
    return [path for path in (own / f"{name}.plist", *sorted(own.glob(f"ByHost/{escape(name)}.*.plist")), Path("/Library/Preferences", f"{name}.plist"),
                              managed / f"{name}.plist", managed / user.pw_name / f"{name}.plist") if os.path.exists(path)]


def digest(path):
    with open(path, "rb") as file:
        return file_digest(file, "sha256").hexdigest()


def spelled(path):
    """The path as the disk has it. macOS finds a file under any mix of capital and small letters."""
    from fcntl import F_GETPATH, fcntl

    file = os.open(path, os.O_EVTONLY | os.O_NONBLOCK)
    try:
        return os.fsdecode(fcntl(file, F_GETPATH, bytes(1024)).rstrip(b"\0"))
    finally:
        os.close(file)


class Look:
    """The state of each path now. One proof looks at each path once."""

    def __init__(self, hashes):
        self.hashes, self.folders, self.seen, self.records = hashes, {}, {}, {}

    def at(self, path, how):
        key = path, how
        if key not in self.seen:
            try:
                self.seen[key] = self.describe(path, how)
            except OSError as exc:
                self.seen[key] = "missing" if exc.errno in GONE else f"error {exc.errno}"
        return self.seen[key]

    def describe(self, path, how):
        if how == LEADS:
            link = [os.readlink(path)] if os.path.islink(path) else []
            return [*link, self.real(path)]
        if how == PREFERENCES:
            held = [[str(file), sorted((key, repr(value)) for key, value in plistlib.loads(file.read_bytes()).items()
                                       if path or not NOTED.match(key))] for file in preferences(path)]
            return sha256(json.dumps(held).encode()).hexdigest()
        info = os.stat(path)
        # An access list and a lock show in what is allowed.
        state = [info.st_mode, sum(os.access(path, right) and right for right in (os.R_OK, os.W_OK, os.X_OK)), getattr(info, "st_flags", 0)]
        if (real := self.real(path)) != path:
            state.append(real)
        if stat.S_ISREG(info.st_mode):
            state.append(info.st_size)
            if info.st_nlink > 1:
                state.append([info.st_nlink, info.st_ino])  # Two names can be one file.
            if state[1] & os.R_OK:
                state.append(self.content(path))  # Also when only its date was asked for. That can choose a compiled copy.
        elif stat.S_ISDIR(info.st_mode) and ("l" in how or "s" in how):
            with os.scandir(path) as entries:
                names = sorted((entry.name, stat.S_IFMT(entry.stat(follow_symlinks=False).st_mode),
                                entry.stat(follow_symlinks=False).st_size if "s" in how else 0)
                               for entry in entries if entry.name not in UNLISTED)
            state.append(sha256(json.dumps(names).encode()).hexdigest())
        if FULL in how and sys.platform == "darwin" and os.path.basename(path) not in UNLISTED:
            # Every name adds 32 bytes to a folder.
            state.append(info.st_size - 32 * sum(os.path.lexists(os.path.join(path, name)) for name in UNLISTED))
        if "n" in how:
            state.append(spelled(path))
        if "x" in how:
            state.append({name: sha256(os.getxattr(path, name)).hexdigest() for name in sorted(os.listxattr(path))})
        return state

    def real(self, path):
        """Follow every link, but each folder only once."""
        if path == os.sep or os.path.normpath(path) != path or os.path.islink(path):
            return os.path.realpath(path)
        folder, name = os.path.split(path)
        if folder not in self.folders:
            self.folders[folder] = self.real(folder)
        return os.path.join(self.folders[folder], name)

    def content(self, path):
        from .project import stamp

        identity = stamp(path)
        known = self.hashes.get(path)
        if not known or known[0] != identity:
            known = identity, digest(path)
            if stamp(path) != identity:
                raise Unsure(f"{path} changed while Proof Harness read it")
            if len(self.hashes) >= 1 << 16:
                self.hashes.clear()
            self.hashes[path] = known
        return known[1]

    def settled(self, record, probes):
        """True if every answer is still the same. Flows of one application often share a record."""
        if record not in self.records:
            try:
                self.records[record] = all(self.at(path, how) == state for path, how, state in probes)
            except (Unsure, ValueError):
                self.records[record] = False
        return self.records[record]
