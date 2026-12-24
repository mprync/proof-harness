"""Start a browser with a private profile and exchange its protocol's messages. The person's own browser is never used."""
from base64 import b64encode
from hashlib import sha1
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Condition, Thread
import time

if __package__ == "browser":
    from folders import place
    from manifest import require
else:
    from ..folders import place
    from ..manifest import require

STARTUP = 60
MOST = 256 << 20  # One message, such as a picture of a very long page.
# The outside world does not exist for a browser under test: every name and address but this machine's own goes to a
# port that nobody can listen on.
NOWHERE = "127.0.0.1:1"
PLACES = {
    "chrome": (["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"], ["google-chrome", "google-chrome-stable"]),
    "edge": (["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"], ["microsoft-edge", "microsoft-edge-stable"]),
    "chromium": (["/Applications/Chromium.app/Contents/MacOS/Chromium"], ["chromium", "chromium-browser"]),
    "firefox": (["/Applications/Firefox.app/Contents/MacOS/firefox"], ["firefox", "firefox-esr"]),
}
# The browser outlives a driver that is killed, so a shell waits for the driver's end and cleans up after it.
GUARD = 'read -r _; kill -9 "$1" 2>/dev/null; sleep 1; rm -rf -- "$2"'


def executable(name):
    """An installed browser. PROOF_HARNESS_CHROME and the like name one in another place."""
    require(name in PLACES, f"unknown browser {name!r}. Choose one of {', '.join(PLACES)}")
    variable = f"PROOF_HARNESS_{name.upper()}"
    if place := os.environ.get(variable):
        require(os.access(place, os.X_OK), f"{variable} names no program")
        return place
    apps, commands = PLACES[name]
    found = next((place for place in apps if sys.platform == "darwin" and os.access(place, os.X_OK)), None) or next(
        filter(None, map(shutil.which, commands)), None)
    require(found, f"{name} is not installed. Install it or set {variable}")
    return found


class Program:
    """A browser process with its own empty profile, home and environment."""

    def __init__(self, argv, **streams):
        # Chrome on Linux opens a socket below this folder, whose whole address has room for 107 characters.
        # One in /tmp instead is not in the folder of the run, and the guard below removes it.
        parent = "/tmp" if sys.platform == "linux" and len(os.fsencode(place())) > 43 else place()
        self.folder = Path(tempfile.mkdtemp(prefix="browser-", dir=parent)).resolve()
        try:
            for name in ("home", "profile", "downloads"):
                (self.folder / name).mkdir()
            env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(self.folder / "home"), "TZ": "UTC",
                   "TMPDIR": str(self.folder), "LANG": "en_US.UTF-8", "MOZ_CRASHREPORTER_DISABLE": "1"}
            self.log = open(self.folder / "log", "wb+")
            self.process = subprocess.Popen(argv(self.folder), env=env, cwd=self.folder, stderr=self.log, **streams)
            self.guard = subprocess.Popen(["/bin/sh", "-c", GUARD, "guard", str(self.process.pid), str(self.folder)],
                                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          start_new_session=True)
        except BaseException:
            if hasattr(self, "process"):
                self.process.kill()
                self.process.wait()
            shutil.rmtree(self.folder, ignore_errors=True)
            raise

    def said(self):
        """The end of what the browser printed, for an error about a failed start."""
        return (self.folder / "log").read_bytes()[-600:].decode(errors="replace").strip()

    def close(self):
        self.process.kill()
        self.process.wait()
        self.guard.kill()
        self.guard.wait()
        self.guard.stdin.close()
        for stream in (self.process.stdin, self.process.stdout, self.log):
            if stream:
                stream.close()
        # Its helpers can still be writing for a moment.
        for _ in range(50):
            shutil.rmtree(self.folder, ignore_errors=True)
            if not self.folder.exists():
                return
            time.sleep(0.05)
        raise ValueError(f"cannot delete the browser's private folder {self.folder}")


class Pipe:
    """Chrome's protocol: JSON messages that end with a zero byte."""

    def __init__(self, process):
        self.source, self.sink = process.stdout, process.stdin

    def send(self, data):
        self.sink.write(data + b"\0")
        self.sink.flush()

    def receive(self):
        kept = bytearray()
        while part := self.source.read1(1 << 20):
            start = len(kept)
            kept += part
            require(len(kept) <= MOST, "the browser sent too large a message")
            while (end := kept.find(b"\0", start)) >= 0:
                yield bytes(kept[:end])
                del kept[:end + 1]
                start = 0

    def close(self):
        pass  # The program closes its own streams.


class Socket:
    """A WebSocket client for Firefox, which offers no pipe. Only this machine can reach its port."""

    def __init__(self, port, path):
        self.stream = socket.create_connection(("127.0.0.1", port), 10)
        self.stream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        key = b64encode(os.urandom(16)).decode()
        self.stream.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        self.source = self.stream.makefile("rb")
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            line = self.source.readline(8192)
            require(line, "the browser refused the connection")
            head += line
        proof = b64encode(sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        require(head.startswith(b"HTTP/1.1 101") and proof in head, "the browser refused the connection")
        self.stream.settimeout(None)

    def frame(self, kind, data):
        size = len(data)
        head = bytes([0x80 | kind]) + (bytes([0x80 | size]) if size < 126 else
                                       b"\xfe" + size.to_bytes(2, "big") if size < 65536 else
                                       b"\xff" + size.to_bytes(8, "big"))
        # A client must mask what it sends. Firefox refuses a mask of zeros.
        mask = os.urandom(3) + b"\x01"
        mixed = int.from_bytes(data, "big") ^ int.from_bytes((mask * (size // 4 + 1))[:size], "big")
        self.stream.sendall(head + mask + mixed.to_bytes(size, "big"))

    def send(self, data):
        self.frame(1, data)

    def exactly(self, size):
        require(size <= MOST, "the browser sent too large a message")
        data = self.source.read(size)
        if len(data) != size:
            raise EOFError
        return data

    def receive(self):
        kept = bytearray()
        try:
            while True:
                first, second = self.exactly(2)
                size = second & 0x7f
                if size > 125:
                    size = int.from_bytes(self.exactly(2 if size == 126 else 8), "big")
                data, kind = self.exactly(size), first & 0x0f
                if kind == 8:
                    return
                if kind == 9:
                    self.frame(10, data)
                elif kind < 3:
                    kept += data
                    if first & 0x80:
                        yield bytes(kept)
                        kept.clear()
        except (EOFError, OSError):
            return

    def close(self):
        self.stream.close()


class Refused(ValueError):
    """The browser answered a command with an error."""


class Silent(ValueError):
    """The browser did not answer a command in time."""


class Connection:
    """Commands and events. A thread of its own answers what the browser waits for, such as a paused request."""

    def __init__(self, name, channel, handle):
        self.name, self.channel, self.handle = name, channel, handle
        # Handlers and steps share the browser's state under this one lock.
        self.changed = Condition()
        self.last, self.waiting, self.answers = 0, {}, {}
        self.closed, self.broken = False, None
        Thread(target=self.listen, daemon=True).start()

    def listen(self):
        try:
            for data in self.channel.receive():
                message = json.loads(data)
                with self.changed:
                    if "id" in message and message["id"] is not None:
                        self.answered(message)
                    elif "method" in message:
                        self.handle(message["method"], message.get("params", {}), message.get("sessionId"))
                    self.changed.notify_all()
        except Exception as exc:
            self.broken = exc
        with self.changed:
            self.closed = True
            self.changed.notify_all()

    def answered(self, message):
        then = self.waiting.pop(message["id"], None)
        error = message.get("error")
        if isinstance(error, dict):
            error = error.get("message", "")
        elif error is not None:
            error = f"{error}: {message.get('message', '')}"
        if then is None:
            self.answers[message["id"]] = message.get("result", {}), error
        elif then:
            then(message.get("result", {}), error)

    def post(self, method, params=None, session=None, then=False):
        """Send a command. `then` receives its result and error. False ignores both and None keeps them for `take`."""
        with self.changed:
            self.last += 1
            number = self.last
            self.waiting[number] = then
            message = {"id": number, "method": method, "params": params or {}}
            if session:
                message["sessionId"] = session
            try:
                self.channel.send(json.dumps(message).encode())
            except (OSError, ValueError):
                self.closed = True
                raise ValueError(f"{self.name} stopped") from None
            return number

    def call(self, method, params=None, session=None, within=30, gone=bool):
        number = self.post(method, params, session, None)
        try:
            self.wait(lambda: number in self.answers or gone(), within, lambda: f"{self.name} did not answer {method}", Silent)
            result, error = self.answers.pop(number, (None, "the page is closed"))
        except BaseException:
            with self.changed:
                self.waiting[number] = False
                self.answers.pop(number, None)
            raise
        if error is not None:
            raise Refused(f"{method}: {error}")
        return result

    def wait(self, done, within, reason, kind=ValueError):
        """Wait for a state that events bring about."""
        end = time.monotonic() + within
        with self.changed:
            while not (result := done()):
                require(not self.closed, f"{self.name} stopped" + (f": {self.broken}" if self.broken else ""))
                left = end - time.monotonic()
                if left <= 0:
                    raise kind(reason())
                self.changed.wait(left)
            return result


def announced(program, pattern):
    """Read what a starting browser prints until the pattern appears."""
    end = time.monotonic() + STARTUP
    while time.monotonic() < end:
        if found := re.search(pattern, (program.folder / "log").read_bytes()):
            return found
        require(program.process.poll() is None, f"the browser ended while starting: {program.said()}")
        time.sleep(0.01)
    raise ValueError(f"the browser did not start: {program.said()}")
