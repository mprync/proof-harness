"""Types into the application in a terminal and tells what its screen shows. macOS and Linux."""
import codecs
import fcntl
import json
import os
import select
import signal
import struct
import sys
import termios
import time

from screen import Screen

PATIENCE = 15  # seconds, less than the limit that Proof Harness sets for an answer
SILENCE = 0.01


def need(condition, problem):
    if not condition:
        raise ValueError(problem)


class Session:
    """The application in a terminal of its own, from the first step of a case to its end."""

    def __init__(self, app, folder, size):
        self.screen, self.exit = Screen(*size), None
        self.text = codecs.getincrementaldecoder("utf-8")()
        self.terminal, inside = os.openpty()
        self.name = os.ttyname(inside)
        fcntl.ioctl(inside, termios.TIOCSWINSZ, struct.pack("HHHH", size[1], size[0], 0, 0))
        self.child = os.fork()
        if not self.child:
            try:
                os.close(self.terminal)
                os.login_tty(inside)
                os.chdir(folder)
                os.execvpe(app["args"][0], app["args"], {**app["env"], "TERM": "vt100"})
            except OSError as problem:
                os.write(1, str(problem).encode())
            finally:
                os._exit(127)
        os.close(inside)

    def read(self, seconds):
        """Whatever the application prints within this time. False once it can print no more."""
        if not select.select([self.terminal], [], [], max(seconds, 0))[0]:
            return True
        try:
            data = os.read(self.terminal, 1 << 16)
        except OSError:  # Linux says it this way.
            data = b""
        self.screen.write(self.text.decode(data, final=not data))
        return bool(data)

    def ready(self, wait):
        """The application read everything, printed something since, and left the cursor behind the text."""
        if not (self.screen.wrote and self.screen.before().endswith(wait)):
            return False
        inside = os.open(self.name, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            left = struct.unpack("i", fcntl.ioctl(inside, termios.FIONREAD, b"\0" * 4))[0]
        finally:
            os.close(inside)
        # What it wrote before it read is here by now. A little silence tells the end of its answer.
        return not left and not select.select([self.terminal], [], [], SILENCE)[0]

    def end(self):
        """The application closed the terminal, so it is about to end."""
        until = time.monotonic() + PATIENCE
        while self.exit is None:
            done, status = os.waitpid(self.child, os.WNOHANG)
            if done:
                self.exit = os.waitstatus_to_exitcode(status)
            else:
                need(time.monotonic() < until, "the application closed the terminal and did not end")
                time.sleep(0.002)

    def type(self, text, wait):
        need(self.exit is None, "the application has ended")
        self.screen.wrote = False
        data, until = text.encode(), time.monotonic() + PATIENCE
        while data:
            need(time.monotonic() < until, "the application does not read what was typed")
            if select.select([], [self.terminal], [], 0.05)[1]:
                data = data[os.write(self.terminal, data[:512]):]
            self.read(0)
        while wait is None or not self.ready(wait):
            if not self.read(min(until - time.monotonic(), 0.05)):
                self.end()
                need(wait is None, f"the application ended with exit {self.exit} and never asked {wait!r}. Last on the screen: "
                                      f"{''.join(self.screen.shown()[-1:])[:200]!r}")
                return
            need(time.monotonic() < until, f"the application did not {'end' if wait is None else f'ask {wait!r}'} in {PATIENCE} seconds")

    def value(self):
        while self.exit is None and select.select([self.terminal], [], [], 0)[0]:
            if not self.read(0):
                self.end()
        return {"screen": self.screen.shown(), "cursor": [self.screen.row, self.screen.column], "exit": self.exit}

    def close(self):
        if self.exit is None:
            os.killpg(self.child, signal.SIGKILL)
            os.waitpid(self.child, 0)
        os.close(self.terminal)


class Terminal:
    session = None

    def begin(self, request):
        self.end(request)
        size = request["settings"].get("size", [80, 24])
        need(isinstance(size, list) and len(size) == 2 and all(type(side) is int and 2 <= side <= 500 for side in size),
             "size is columns and rows, such as [80, 24]")
        self.begun = request["app"], request["dir"], size
        return {}

    def act(self, request):
        step = request["step"]
        need("wait" in step, "a terminal step needs wait: the text that the cursor stands behind when the application is ready, or null for its end")
        text, wait = ("".join(map(str, part)) if isinstance(part, list) else part for part in (step["terminal"], step["wait"]))
        need(isinstance(text, str) and (wait is None or isinstance(wait, str) and wait), "a terminal step types text and waits for text")
        self.session = self.session or Session(*self.begun)
        self.session.type(text, wait)
        return self.look(request)

    def look(self, request):
        need(self.session, "nothing was typed yet")
        return {"value": self.session.value()}

    def end(self, request):
        if self.session:
            self.session.close()
            self.session = None
        return {}


if __name__ == "__main__":
    terminal = Terminal()
    try:
        for line in sys.stdin:
            request = json.loads(line)
            try:
                need(request["do"] in ("begin", "act", "look", "end"), f"unknown request {request['do']}")
                told = {"ok": getattr(terminal, request["do"])(request)}
            except Exception as problem:
                told = {"error": str(problem)}
            print(json.dumps({"id": request["id"], **told}), flush=True)
    finally:
        terminal.end(None)
