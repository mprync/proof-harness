"""Remove what a gate started, however the gate ended.

This runs as a separate process. The gate names each container, process group and folder before it
exists and again when it is gone. When the gate's end of the pipe closes, everything still named goes.
"""
from collections import namedtuple
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryFile
from threading import Lock
import time

PREFIX = "proof-harness-gate-"
INTERPRETER = re.compile(r"(python|node|ruby|perl|php|java|dotnet|bash|dash|zsh|sh)[\d.]*", re.IGNORECASE)
Process = namedtuple("Process", "parent user args places")


def processes():
    """Every process by its number. The system tells the places of this user's own ones: the program and the working folder."""
    table = {}
    if sys.platform != "darwin":
        for entry in Path("/proc").glob("[0-9]*"):
            with suppress(OSError):
                parent = int((entry / "stat").read_text(errors="replace").rpartition(")")[2].split()[1])
                args = [os.fsdecode(word) for word in (entry / "cmdline").read_bytes().split(b"\0")[:-1]]
                process = table[int(entry.name)] = Process(parent, entry.stat().st_uid, args, [])
                for place in "cwd", "exe":
                    process.places.append(os.readlink(entry / place))
        return table
    for line in subprocess.run(["/bin/ps", "-axwwo", "pid=,ppid=,uid=,args="], capture_output=True, text=True, errors="replace").stdout.splitlines():
        pid, parent, user, *args = line.split()
        table[int(pid)] = Process(int(parent), int(user), args, [])
    # The working folder comes first, then the program and the libraries that it loaded.
    listed = subprocess.run(["/usr/sbin/lsof", "-wnP", "-a", "-u", str(os.getuid()), "-d", "cwd,txt", "-Fpn"],
                            capture_output=True, text=True, errors="replace").stdout
    places = []
    for line in listed.splitlines():
        if line[0] == "p":
            places = table[int(line[1:])].places if int(line[1:]) in table else []
        elif line[0] == "n" and len(places) < 2:
            places.append(line[1:])
    return table


def script(args):
    """The file that an interpreter was told to run."""
    if args and INTERPRETER.fullmatch(os.path.basename(args[0])):
        for word in args[1:]:
            if word in ("-c", "-e", "-m", "-p", "-r"):
                return None
            if not word.startswith("-"):
                return word
    return None


def running(folder):
    """This user's processes that run from the folder: their program, script or working folder is inside.

    Never this process or one that started it. A process that only mentions the folder does not count.
    """
    table, spared, pid = processes(), {0, 1, os.getpid(), os.getppid()}, os.getpid()
    while pid in table and (pid := table[pid].parent) not in spared:
        spared.add(pid)

    def inside(process):
        places = list(process.places)
        if file := script(process.args):
            places.append(os.path.join(places[0] if places else "/", file))
        return any(Path(os.path.realpath(place)).is_relative_to(folder) for place in places)
    return [pid for pid, process in table.items() if pid > 1 and pid not in spared and process.user == os.getuid() and inside(process)]


def stop(send, number):
    """End one process or group by its exact number. 0, 1 and -1 would reach every process of this account."""
    if type(number) is not int or number <= 1 or number in (os.getpid(), os.getpgrp()):
        raise ValueError(f"refused to stop {number!r}")
    with suppress(ProcessLookupError, PermissionError):  # Nothing of it is left.
        send(number, signal.SIGKILL)


def remove(kind, name):
    if kind == "group":
        stop(os.killpg, name)
    elif kind == "folder":
        folder = Path(name).resolve()
        if not (os.path.isabs(name) and folder.name.startswith(PREFIX)):
            raise ValueError(f"refused to remove {name!r}")
        # A program that left its group still runs from this folder. It may start another before it ends.
        for _ in range(3):
            if not (found := running(folder)):
                break
            for pid in found:
                stop(os.kill, pid)
        shutil.rmtree(folder, ignore_errors=True)
    elif kind == "container" and name.startswith(PREFIX):
        return subprocess.run(["docker", "rm", "-fv", name], capture_output=True, timeout=60).returncode == 0
    return True


def note(held, word, item):
    if word == "hold":
        held.append(item)
    elif item in held:
        held.remove(item)


def clear(held):
    # Processes first: a client that is still starting a container must not finish after its removal.
    order, refused = ("group", "container", "folder"), None
    for kind, name in sorted(held, key=lambda item: order.index(item[0])):
        try:
            if not remove(kind, name):
                # Docker may still be creating what the gate asked for a moment ago.
                time.sleep(3)
                remove(kind, name)
        except ValueError as error:
            refused = error
    if refused:
        raise refused


class Keeper:
    def __init__(self):
        # Its own session survives the signal that ends the gate.
        self.process = subprocess.Popen([sys.executable, "-B", __file__], stdin=subprocess.PIPE, text=True,
                                        start_new_session=True)
        self.lock = Lock()
        self.held = []

    def tell(self, word, kind, name):
        with self.lock:
            if self.process.stdin.closed:
                if word == "release":
                    return
                raise ValueError("the gate was stopped")
            try:
                print(json.dumps([word, kind, name]), file=self.process.stdin, flush=True)
            except BrokenPipeError:
                if word == "hold":
                    raise ValueError("the process that clears up after the gate was killed") from None
            note(self.held, word, [kind, name])

    def hold(self, kind, name):
        self.tell("hold", kind, name)

    def release(self, kind, name):
        self.tell("release", kind, name)

    def close(self):
        with self.lock, suppress(BrokenPipeError):
            self.process.stdin.close()
        if self.process.wait():
            clear(self.held)


@contextmanager
def group(keeper, command, env, **options):
    """One program in its own process group, which always ends here."""
    process = subprocess.Popen(list(map(str, command)), env=env, start_new_session=True, **options)
    try:
        keeper.hold("group", process.pid)
        yield process
    finally:
        stop(os.killpg, process.pid)
        process.wait()
        for pipe in filter(None, (process.stdin, process.stdout)):
            with suppress(BrokenPipeError):
                pipe.close()
        keeper.release("group", process.pid)


def run_program(command, cwd, within, keeper, env, input=""):
    """Run one program to its end: its exit code, its output and its errors."""
    with TemporaryFile("w+b") as given, TemporaryFile("w+b") as out, TemporaryFile("w+b") as err:
        given.write(input.encode())
        given.seek(0)
        late = ""
        with group(keeper, command, env, cwd=cwd, stdin=given, stdout=out, stderr=err) as process:
            try:
                process.wait(within)
            except subprocess.TimeoutExpired:
                late = f"\nit did not finish within {within} seconds"
        texts = []
        for file in (out, err):
            file.seek(0)
            texts.append(file.read().decode(errors="replace"))
        return process.returncode, texts[0], texts[1] + late


def main():
    held = []
    for line in sys.stdin:
        word, *item = json.loads(line)
        note(held, word, item)
    clear(held)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    main()
