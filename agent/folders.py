"""The private folder of a run, which holds every other folder of the run and ends with it, however it ends.

Its owner and every engine and driver that the owner starts hold a lock on one file inside it. If they were all killed,
nobody holds the lock, so the next run can take it, and only then does it remove the folder."""
from contextlib import suppress
from functools import cache
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import weakref

if os.name == "posix":
    import fcntl

LOCK = "lock"
FOLDER = "PROOF_HARNESS_FOLDER"  # Names the folder of one engine to its drivers.


def place():
    """Where a driver puts its own folders. One that was started by hand uses the temporary folder."""
    return os.environ.get(FOLDER) or tempfile.gettempdir()


def shared():
    """Where one person's runs have their folders, so that a run looks at nothing else. It stays, empty. Its name is
    short, because an application may open a socket in its folder, whose address has room for about 100 characters."""
    return Path(tempfile.gettempdir(), f"rf-{os.getuid()}" if os.name == "posix" else "rf")


class Run:
    def __init__(self, home=None):
        home, self.locks = home or shared(), ()
        home.mkdir(mode=0o700, exist_ok=True)
        guard(home)
        sweep(home)
        while True:
            self.path = Path(tempfile.mkdtemp(prefix="", dir=home))
            if os.name != "posix":
                break
            lock = os.open(self.path / LOCK, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            if (self.path / LOCK).exists():
                self.locks = lock,  # What a process of this run inherits.
                break
            os.close(lock)  # Another run found the folder in the moment before it was locked.
        self.remove = weakref.finalize(self, end, self.path, self.locks)


def end(path, locks):
    remove(path)
    for lock in locks:
        os.close(lock)


def guard(home):
    """In a temporary folder that several people share, anyone could have made this one."""
    info = os.lstat(home)
    if not stat.S_ISDIR(info.st_mode) or os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o022):
        raise OSError(f"{home} is not a private folder of this person")


def sweep(home):
    """Remove the folders of the runs that are gone. One without a lock file is not, or not yet, a run's."""
    if os.name != "posix":
        return
    with os.scandir(home) as entries:
        found = [entry.path for entry in entries if entry.is_dir(follow_symlinks=False)]
    for path in found:
        with suppress(OSError):  # Another run is removing it.
            lock = os.open(os.path.join(path, LOCK), os.O_RDWR | os.O_NOFOLLOW)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                remove(path)
            finally:
                os.close(lock)


def remove(path):
    """Remove a folder in which a killed process can still be writing for a moment. Its lock file goes last, so that the
    next run can finish a removal that was itself stopped."""
    for wait in (0, 0.01, 0.05, 0.2, 0.5, 1):
        time.sleep(wait)
        with os.scandir(path) as entries:
            found = [entry for entry in entries if entry.name != LOCK]
        if not found:
            return shutil.rmtree(path)
        for entry in found:
            if entry.is_dir(follow_symlinks=False):
                unlock(entry.path)
                shutil.rmtree(entry.path, ignore_errors=True)
            else:
                with suppress(OSError):
                    os.unlink(entry.path)
    raise OSError(f"cannot remove the private folder {path}")


def unlock(path):
    """Let the owner of a folder remove what an application has made read-only."""
    for folder, names, _ in os.walk(path):
        for place in (folder, *(os.path.join(folder, name) for name in names)):
            if not os.path.islink(place) and not os.access(place, os.W_OK | os.X_OK):
                with suppress(OSError):
                    os.chmod(place, 0o700)


APPLE_JAVA, JAVAS = "/usr/bin/java", "/Library/Java/JavaVirtualMachines"


def behind(program):
    """The program that this one only stands for. macOS keeps every library out of its own `java`."""
    if program != APPLE_JAVA or sys.platform != "darwin":
        return program
    with suppress(OSError):
        return java(os.environ.get("JAVA_HOME"), os.stat(JAVAS).st_mtime_ns)
    return program


@cache
def java(home, _):
    for home in filter(None, (home, subprocess.run(["/usr/libexec/java_home"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                   text=True).stdout.strip())):
        if os.access(program := os.path.join(home, "bin/java"), os.X_OK):
            return program
    return APPLE_JAVA
