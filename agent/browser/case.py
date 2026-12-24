"""What one case's private pages did. Whatever no step expected is an error."""
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

if __package__ == "browser":
    from manifest import require
else:
    from ..manifest import require

HERE = Path(__file__).parent
WATCH, TOOLS = (HERE.joinpath(name).read_text().split("\n", 1)[1] for name in ("watch.js", "tools.js"))
WORLD = "proof-harness"
SIZE = 1280, 720


class Moved(ValueError):
    """The page was replaced while it was being read, so the reading starts again."""


class Gone(ValueError):
    """The page closed, perhaps because of the action that was under way."""


def local(host):
    """Names that a browser resolves to this machine without asking anyone."""
    return host in ("127.0.0.1", "localhost") or bool(host) and host.endswith(".localhost")


def unasked(url):
    """A browser asks for this picture by itself. No page needs it, so it is refused in silence."""
    return urlsplit(url).path == "/favicon.ico"


class Busy(ValueError):
    """The page did not answer in time."""


class Kept(dict):
    """An element, or a list of them, that stays in the page."""


class Case:
    def __init__(self):
        self.size, self.time, self.ports, self.sites = SIZE, None, set(), {}
        self.tabs, self.events, self.dialog = [], [], None
        self.until = None  # When the step under way must be over.
        self.pending, self.requests, self.still, self.refreshed = {}, 0, False, False

    def route(self, url):
        """The address a request may reach. A declared service stands in for another site. None refuses it."""
        parts = urlsplit(url)
        if parts.scheme in ("data", "blob", "about"):
            return url
        if parts.scheme in ("http", "ws") and local(parts.hostname) and parts.port in self.ports:
            return url
        site = f"{parts.scheme}://{parts.netloc}"
        return self.sites[site] + url[len(site):] if site in self.sites else None

    def saw(self, kind, **detail):
        self.events.append(dict(detail, kind=kind))

    def unmoved(self):
        """A worker has a clock of its own. That is an error under a declared one, and otherwise hides its late work."""
        self.still = True
        if self.time is not None:
            self.saw("worker")

    def asked(self, kind, message):
        """A dialog has opened. The step that causes it says how the person answers."""
        answer = self.dialog
        self.saw("dialog", message=message, expected=answer is not None)
        # A second dialog in the same step must be declared by a step of its own.
        self.dialog = None
        if isinstance(answer, dict):
            return True, answer["answer"]
        return answer == "accept", None


    # Requests of its pages and of their workers.
    def started(self, key, owner, method, url, endless=False):
        if not unasked(url) and not url.startswith(("data:", "blob:", "about:")):
            self.requests += 1
            if not endless:
                self.pending[key] = method, url, owner

    def answered(self, key, status):
        if key in self.pending:
            method, url, _ = self.pending[key]
            self.saw("answer", method=method, url=url, status=status)

    def ended(self, key, reason=None):
        """A request is over. One without an answer has a reason, unless the page itself gave it up."""
        method, url, _ = self.pending.pop(key, (None, None, None))
        if url and reason and self.route(url) is not None:
            self.saw("answer", method=method, url=url, status=None, reason=reason)

    def dropped(self, owner):
        """A page or worker is gone, and its requests with it."""
        self.pending = {key: request for key, request in self.pending.items() if request[2] is not owner}


class Tab:
    """One page. The browser's events keep it up to date under the connection's lock."""

    def __init__(self, case):
        self.case, self.closed, self.loading, self.size = case, False, set(), case.size
        case.tabs.append(self)

    def patience(self, within):
        """How long the page may take to answer, which is no longer than the step."""
        return within if self.case.until is None else max(0.1, min(within, self.case.until - time.monotonic()))

    def gone(self):
        self.closed = True
        self.loading.clear()
        self.case.dropped(self)


def short(url):
    """An address without its query, which can hold a secret."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.netloc else url[:80]


def script(source, *values):
    return f"({source.strip()})({', '.join(map(json.dumps, values))})"

