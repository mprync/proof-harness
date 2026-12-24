"""Talk with a plugin: one JSON request on a line, one JSON answer on a line, and nothing else.

Everything a plugin says is checked here against docs/plugins.md, whichever way it was loaded.
"""
from base64 import b64decode
from decimal import Decimal
from importlib import import_module, util
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
from secrets import token_hex
import subprocess
import sys
from threading import Lock, Thread

if __package__:
    from .manifest import parse_value, require
    from .observe import LIMIT, Absent, Body, Number, pointer
    from .outside import LOG, note, tell
else:
    from manifest import parse_value, require
    from observe import LIMIT, Absent, Body, Number, pointer
    from outside import LOG, note, tell

LONGEST = 4 << 20
CLOSING = 10  # Seconds a plugin has to stop once its input has ended.
VERDICTS = {"pass", "passed", "fail", "failed", "status", "verdict", "result", "expected", "coverage", "checked", "proof", "proved"}
GIVEN = re.compile("PATH|HOME|TMPDIR|LANG|LC_ALL|USER|LOGNAME|SYSTEMROOT|DOCKER_.*")
ANY = object()
_open = []
leaked = set()  # The plugins that put a password into a message. Nobody saw it, and `plugin check` refuses them.


class Broken(ValueError):
    """The plugin itself went wrong. It did not say what is wrong with a request."""


def is_text(value):
    return isinstance(value, str)


def is_bytes(value):
    if not is_text(value) or len(value) > 2 * LIMIT:
        return False
    try:
        return len(b64decode(value, validate=True)) <= LIMIT
    except ValueError:
        return False


def is_size(value):
    return value is None or type(value) is int and 0 < value <= 1 << 30


def is_flag(value):
    return type(value) is bool


def is_headers(value):
    return isinstance(value, dict) and all(name == name.lower() and (is_text(item) or isinstance(item, list) and item and all(map(is_text, item)))
                                           for name, item in value.items())


# Every answer, and what each of its fields holds. A name that ends with ? may be left out.
NOTHING = [{}]
SEEN = [{"value": ANY}, {"base64": lambda value: value is None or is_bytes(value)}]
ANSWERS = {
    "database": {
        "open": [{"engine": is_text, "version?": is_text}], "create": NOTHING, "load": NOTHING, "reset": NOTHING, "drop": NOTHING,
        "read": [{"value": ANY, "one?": is_flag}, SEEN[1]], "waiting": [{"count": lambda value: type(value) is int and value >= 0}],
        "asked": [{"size": is_size, "kind": lambda value: value is None or is_text(value), "several?": is_flag}],
        "told": [{"size": is_size, "refused": is_flag, "open": is_flag}]},
    "service": {"start": [{"address": lambda value: is_text(value) and value.isprintable() and value}]},
    "step": {"begin": NOTHING, "act": SEEN, "look": SEEN, "end": NOTHING},
}
# What a service asks of Proof Harness.
ASKED = {"arrived": {"method": lambda value: is_text(value) and re.fullmatch("[A-Z]+", value),
                     "path": lambda value: is_text(value) and value.startswith("/"), "headers": is_headers, "base64": is_bytes},
         "fault": {"reason": is_text}}


def problem(given, shapes):
    """Why these fields are none of the allowed shapes, or None."""
    if not isinstance(given, dict):
        return "it is not an object"
    first = None
    for shape in shapes:
        fields = {name.removesuffix("?"): (test, name.endswith("?")) for name, test in shape.items()}
        extra = sorted(given.keys() - fields.keys())
        missing = sorted(name for name, (_, optional) in fields.items() if not optional and name not in given)
        wrong = sorted(name for name, (test, _) in fields.items() if name in given and test is not ANY and not test(given[name]))
        if not extra and not missing and not wrong:
            return None
        if verdict := next((name for name in extra if name.lower() in VERDICTS), None):
            return f"it says {verdict!r}, and a plugin cannot report a verdict"
        first = first or (f"unknown field {extra[0]!r}" if extra else f"{missing[0]!r} is missing" if missing
                          else f"{wrong[0]!r} has a value of the wrong type")
    return first


def exact(value, decimal):
    """The same value with every number that has a fraction as the rule or the application wrote it."""
    if isinstance(value, dict):
        return {name: exact(item, decimal) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [exact(item, decimal) for item in value]
    if type(value) in (Number, Decimal):
        return decimal(str(value) if type(value) is Number else format(value, "f"))
    return decimal(repr(value)) if type(value) is float else value


def line(message):
    """One line of JSON in which a decimal keeps all its digits, which json alone would round."""
    mark = token_hex(8)
    text = json.dumps(exact(message, lambda digits: f"{mark}{digits}"), separators=(",", ":"), allow_nan=False)
    return re.sub(f'"{mark}([^"]*)"', r"\1", text).encode() + b"\n"


class Conversation:
    """What both kinds of plugin have in common: names, secrets and the check of every answer."""

    def __init__(self, plugin, part, serve=None):
        self.plugin, self.part, self.serve = plugin, part, serve
        self.secrets, self.broken, self.ended, self.lock = set(), None, False, Lock()

    def alive(self):
        return not self.broken and not self.ended

    def error(self, text):
        for secret in sorted(filter(None, self.secrets), key=len, reverse=True):
            if secret in text:
                leaked.add(self.plugin.name)
                text = text.replace(secret, "***")
        return ValueError(f"plugin {self.plugin.name}: {text}")

    def need(self, condition, text):
        if not condition:
            raise self.error(text)

    def answered(self, do, answer):
        wrong = problem(answer, ANSWERS[self.part][do]) if do != "place" else (
            None if isinstance(answer, dict) and answer and all(map(is_text, answer.values())) else "it must hold texts for env")
        self.need(not wrong, f"its answer to {do!r} is not valid: {wrong}")
        return answer

    def asked(self, message):
        """Answer what a service asks."""
        do = message.get("do")
        self.need(self.serve and do in ASKED, f"it asked for {str(do)[:60]!r}, which Proof Harness does not answer")
        fields = {name: value for name, value in message.items() if name not in ("id", "do")}
        wrong = problem(fields, [ASKED[do]])
        self.need(not wrong, f"its request {do!r} is not valid: {wrong}")
        return self.serve(do, fields)


class Direct(Conversation):
    """A Python plugin that came with Proof Harness, in this process. Its module has `answer(request)`, and one that plays
    a service also has `ask`, which it calls with its own requests."""

    def __init__(self, plugin, part, serve=None):
        super().__init__(plugin, part, serve)
        file = plugin.folder / plugin.run[1]
        spec = util.spec_from_file_location(f"plugin_{plugin.name.replace('-', '_')}", file)
        self.module = util.module_from_spec(spec)
        sys.argv, before = [str(file), part], sys.argv
        sys.dont_write_bytecode = True  # Nothing may end up in its folder, now or with a later import.
        sys.path.insert(0, str(plugin.folder))
        known = set(sys.modules)
        try:
            spec.loader.exec_module(self.module)
        finally:
            sys.argv = before
            sys.path.remove(str(plugin.folder))
            for name in sys.modules.keys() - known:  # Another plugin may have a file of the same name.
                if str(getattr(sys.modules[name], "__file__", "")).startswith(f"{plugin.folder}{os.sep}"):
                    del sys.modules[name]
        self.module.ask = self.heard

    def heard(self, message):
        answer = self.asked(message)
        return answer() if callable(answer) else answer

    def ask(self, do, **fields):
        try:
            answer = self.module.answer({"do": do, **exact(fields, Decimal)})
        except Exception as exc:
            raise self.error(f"{do}: {exc}") from None
        return self.answered(do, answer)

    def close(self):
        self.ended = True
        if stop := getattr(self.module, "stop", None):
            stop()


class Process(Conversation):
    """A plugin in a process of its own, which ends when its input does."""

    def __init__(self, plugin, part, serve=None):
        super().__init__(plugin, part, serve)
        program, *rest = plugin.run
        env = {name: value for name, value in os.environ.items() if GIVEN.fullmatch(name)}
        # Nothing it compiles may end up in its folder, where it would change the hash.
        env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONPYCACHEPREFIX=str(Path(__file__).resolve()))
        argv = [sys.executable if program == "python3" else self.place(program), *map(self.place, rest), part]
        start, started = followed(argv, env, plugin.folder)
        try:
            self.process = subprocess.Popen(**start, cwd=plugin.folder, stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            raise self.error(f"cannot start {program}: {exc.strerror}") from None
        started(self.process.pid)
        self.answers, self.number, self.waiting, self.last = SimpleQueue(), 0, None, 0
        self.writing, self.complaint = Lock(), b""
        self.threads = [Thread(target=work, daemon=True) for work in (self.listen, self.drain)]
        for thread in self.threads:
            thread.start()

    def place(self, word):
        file = self.plugin.folder / word
        return str(file) if file.is_file() else word

    def drain(self):
        for text in self.process.stderr:
            self.complaint = (self.complaint + text)[-2000:]

    def listen(self):
        """Read every line for as long as the plugin runs, so nothing it says goes unnoticed."""
        try:
            while text := self.process.stdout.readline(LONGEST + 1):
                self.need(len(text) <= LONGEST and text.endswith(b"\n"), "it sent a line that is too long or not complete")
                self.heard(text)
            self.need(self.ended, "it ended too early")
        except ValueError as exc:
            self.break_off(exc)

    def heard(self, text):
        try:
            message = parse_value(text, Decimal)
        except (ValueError, RecursionError):
            message = None
        self.need(isinstance(message, dict), f"it sent a line that is not a JSON object: {text[:80].decode(errors='replace')!r}")
        number, waiting = message.get("id"), self.waiting
        known = "do" not in message and type(number) is int and 0 < number <= self.number
        self.need(not known or number == waiting, "it answered twice")
        self.need(not self.ended, "it said something after the end")
        if "do" in message:
            self.last += 1
            self.need(message.get("id") == self.last and type(message["id"]) is int, "it did not number its requests from 1")
            answer = self.asked(message)
            if callable(answer):  # One that takes its time must not keep the next request waiting.
                Thread(target=lambda number=self.last: self.reply(number, answer()), daemon=True).start()
            else:
                self.reply(self.last, answer)
            return
        self.need(known, "it answered a request that nobody made")
        wrong = problem({name: value for name, value in message.items() if name != "id"}, [{"ok": ANY}, {"error": is_text}])
        self.need(not wrong, f"its answer is not valid: {wrong}")
        self.waiting = None
        self.answers.put(message)

    def reply(self, number, answer):
        self.send({"id": number, "ok": answer})

    def send(self, message):
        try:
            with self.writing:
                self.process.stdin.write(line(message))
                self.process.stdin.flush()
        except (OSError, ValueError):
            pass  # The reader says why it ended.

    def break_off(self, exc):
        if self.broken is None:
            self.broken = exc
        if self.process.poll() is None:
            self.process.kill()
        self.answers.put(None)

    def ask(self, do, **fields):
        with self.lock:
            if self.broken:
                raise self.told()
            self.number += 1
            self.waiting = self.number
            self.send({"id": self.number, "do": do, **fields})
            try:
                message = self.answers.get(timeout=self.plugin.seconds)
            except Empty:
                self.break_off(self.error(f"no answer to {do!r} within {self.plugin.seconds:g} seconds"))
                message = None
            if message is None:
                raise self.told()
        if "error" in message:
            raise self.error(f"{do}: {message['error'][:1000]}")
        return self.answered(do, message["ok"])

    def told(self):
        """Why it stopped, with what it wrote for a person."""
        self.threads[1].join(1)
        complaint = self.complaint.decode(errors="replace").strip()
        return Broken(self.error(str(self.broken).partition(": ")[2] + (f": {complaint}" if complaint else "")))

    def close(self):
        """End it, and require that it had nothing left to say."""
        if self.ended:
            return
        self.ended = True
        try:
            with self.writing:
                self.process.stdin.close()
        except OSError:
            pass
        try:
            code = self.process.wait(CLOSING)
        except subprocess.TimeoutExpired:
            self.break_off(self.error(f"it still ran {CLOSING} seconds after its input ended"))
            self.process.wait()
            code = None
        self.threads[0].join(CLOSING)
        if self.broken:
            raise self.told()
        self.need(code == 0, f"it ended with exit {code}")
        if self.threads[0].is_alive():
            note(f"the plugin {self.plugin.name} ended, but left a program running that holds its output")


def followed(argv, env, folder):
    """How to start a plugin, and what to do once it runs. A stored pass needs to know what the plugin read too."""
    log = os.environ.get(LOG)
    if not log:
        return dict(args=argv, env=env), lambda pid: None
    clock = import_module(f"{__package__}.clock" if __package__ else "clock")
    library = os.environ["PROOF_HARNESS_LIBRARY"]
    env = {**env, **clock.preload(library, env), "PROOF_HARNESS_FILES": log}
    return clock.start(library, argv, env, folder), lambda pid: tell(pid=pid, program=argv[0])


def converse(plugin, part, serve=None):
    """Start a plugin for one of its parts."""
    direct = plugin.own and plugin.run[0] == "python3"
    _open.append((Direct if direct else Process)(plugin, part, serve))
    return _open[-1]


def finish():
    """The run is over. A plugin that still had something to say, or did not end well, is an error."""
    while _open:
        talk = _open.pop()
        if not talk.ended:
            talk.close()


def abandon():
    """Something else failed first, so nothing more is asked of the plugins."""
    while _open:
        talk = _open.pop()
        if isinstance(talk, Process) and talk.process.poll() is None:
            talk.process.kill()
            talk.process.wait()


class Seen:
    """What a plugin saw, read as `take` reads an HTTP reply."""
    headers = None

    def __init__(self, answer):
        self.answer, self.body = answer, None
        if answer.get("base64") is not None:
            self.body = Body(b64decode(answer["base64"]))

    def observe(self, key):
        if "value" in self.answer:
            return pointer(self.answer["value"], key)
        if self.body:
            return self.body.observe(key)
        if key in ("text", "raw"):
            return None
        raise Absent("there is nothing to read")
