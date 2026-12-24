"""Chrome, Edge and Chromium over the DevTools protocol, through a pipe that no other program can open."""
from base64 import b64decode
from contextlib import suppress
from functools import partial
import os
import subprocess
import sys

from .case import TOOLS, WATCH, WORLD, Busy, Case, Gone, Kept, Moved, Tab, require, script, unasked
from .transport import NOWHERE, Connection, Pipe, Program, Refused, Silent, executable

LOCAL = "127.0.0.1;localhost;*.localhost"
FLAGS = [
    "--headless=new", "--remote-debugging-pipe", "--no-first-run", "--no-default-browser-check", "--no-startup-window",
    "--no-service-autorun", "--use-mock-keychain", "--password-store=basic", "--disable-background-networking",
    "--disable-component-update", "--disable-component-extensions-with-background-pages", "--disable-default-apps",
    "--disable-domain-reliability", "--disable-extensions", "--disable-sync", "--disable-breakpad", "--disable-crash-reporter",
    "--disable-client-side-phishing-detection", "--disable-search-engine-choice-screen", "--metrics-recording-only",
    "--disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication,CertificateTransparencyComponentUpdater,"
    "InterestFeedContentSuggestions,DialMediaRouteProvider,HttpsUpgrades,HttpsFirstBalancedModeAutoEnable,"
    "IsolateOrigins,site-per-process,PaintHolding",
    # The same machine-independent page each time, drawn without waiting for a screen.
    "--disable-site-isolation-trials", "--force-color-profile=srgb", "--lang=en-US", "--mute-audio", "--hide-scrollbars",
    "--disable-frame-rate-limit", "--disable-gpu-vsync", "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding", "--disable-backgrounding-occluded-windows", "--disable-ipc-flooding-protection",
    "--disable-hang-monitor", "--disable-prompt-on-repost", "--disable-dev-shm-usage",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp", f"--proxy-server=http://{NOWHERE}", f"--proxy-bypass-list={LOCAL}",
    "--host-resolver-rules=MAP *.localhost 127.0.0.1, MAP localhost 127.0.0.1, MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"]
# The shell gives the browser its two pipes as descriptors 3 and 4.
START = 'exec "$0" "$@" 3<&0 4>&1 0</dev/null 1>&2'
GONE = ("Cannot find context", "context was destroyed", "uniqueContextId not found", "Promise was collected",
        "Inspected target navigated", "Could not find object", "Cannot find object", "Cannot find default execution",
        "Could not find node", "No node with given id", "Node with given id does not belong", "Object reference chain")
KEYS = {"Enter": 13, "Tab": 9, "Escape": 27, "Backspace": 8, "Delete": 46, "Space": 32, "ArrowLeft": 37, "ArrowUp": 38,
        "ArrowRight": 39, "ArrowDown": 40, "End": 35, "Home": 36, "PageUp": 33, "PageDown": 34, "Insert": 45,
        **{f"F{n}": 111 + n for n in range(1, 13)}, "Alt": 18, "Control": 17, "Meta": 91, "Shift": 16}
HELD = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}
SPOKEN = {"Enter": "\r", "Space": " "}


class Chrome:
    flat = False  # Its pictures have everything that a style draws.

    def __init__(self, name):
        place, root = executable(name), sys.platform == "linux" and os.geteuid() == 0
        self.name = name

        def argv(folder):
            # Chrome refuses its sandbox to root, which is who runs in a container.
            return ["/bin/sh", "-c", START, place, *FLAGS, *(["--no-sandbox"] if root else []),
                    f"--user-data-dir={folder / 'profile'}", "about:blank"]

        self.program = Program(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.sessions, self.cases, self.workers, self.files = {}, {}, {}, {}
        self.timeless = set()
        try:
            self.connection = Connection(name, Pipe(self.program.process), self.event)
            try:
                self.version = self.connection.call("Browser.getVersion", within=60)["product"].replace("Headless", "")
            except ValueError as exc:
                raise ValueError(f"{exc}. {self.program.said()}") from None
            self.watching = {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}
            self.connection.call("Target.setAutoAttach", self.watching)
            self.spare = self.prepare()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.program.close()

    # A new private context takes longer than most cases, so the next one is made while this one runs.
    def prepare(self):
        case = Case()
        case.key = None

        def made(result, error):
            require(error is None, f"no private window: {error}")
            case.key = result["browserContextId"]
            self.cases[case.key] = case
            self.connection.post("Browser.setDownloadBehavior", {
                "behavior": "allowAndName", "browserContextId": case.key, "eventsEnabled": True,
                "downloadPath": str(self.program.folder / "downloads")}, then=self.done)
            self.another(case)

        self.connection.post("Target.createBrowserContext", then=made)
        return case

    def another(self, case):
        self.connection.post("Target.createTarget", {"url": "about:blank", "browserContextId": case.key}, then=self.done)

    @staticmethod
    def done(_, error):
        # Raised in the listening thread, this stops the connection and names the reason.
        require(error is None, error)

    def begin(self, **settings):
        case, self.spare = self.spare, None
        self.connection.wait(lambda: case.tabs and case.tabs[0].worlds, 30, lambda: "no page opened")
        with self.connection.changed:
            vars(case).update(settings)
        self.spare = self.prepare()
        tab, = case.tabs
        tab.resize(*case.size)
        tab.set_time(case.time)
        return case

    def end(self, case):
        for tab in case.tabs:
            tab.closed = True
        self.connection.call("Target.disposeBrowserContext", {"browserContextId": case.key})
        with self.connection.changed:
            del self.cases[case.key]

    def tell(self, case, time):
        """Show this time to the pages that the case opens from now on."""
        for tab in case.tabs:
            if not tab.closed:
                tab.set_time(time)

    def beside(self, case):
        """What runs a function in each worker of the case, by its session."""
        with self.connection.changed:
            return {session: partial(self.inside, session) for session, owner in self.workers.items()
                    if owner is case and session not in self.timeless}

    def pass_time(self, case, span):
        """Move Chrome's own clock, for whatever waits for time in a way that watch.js does not know. Returns why it could not.

        It cannot do the whole work: workers stand still under it, an hour has two frames, and an ending animation that
        starts the next one is seen as often as chance has it."""
        for tab in case.tabs:
            if tab.closed:
                continue
            tab.passed = False
            with suppress(Gone):
                tab.call("Emulation.setVirtualTimePolicy", {"policy": "advance", "budget": span, "maxVirtualTimeTaskStarvationCount": 1000})
                try:
                    self.connection.wait(lambda: tab.passed or tab.closed, 5, str)
                except ValueError:
                    return "a page kept Chrome's own clock from moving"
                # The time stands still now, and nothing on the page would ever be ready.
                tab.call("Emulation.setVirtualTimePolicy", {"policy": "advance"})
        return None

    def inside(self, session, source, *values):
        try:
            reply = self.connection.call("Runtime.evaluate", {
                "expression": script(source, *values), "awaitPromise": True, "returnByValue": True}, session)
        except Refused as exc:
            if session in self.workers:
                raise
            raise Gone(str(exc)) from None
        if details := reply.get("exceptionDetails"):
            raise ValueError(thrown(details))
        return reply["result"].get("value")

    def cookies(self, case):
        found = self.connection.call("Storage.getCookies", {"browserContextId": case.key})["cookies"]
        return [dict(name=c["name"], value=c["value"], domain=c["domain"], path=c["path"], secure=c["secure"],
                     httpOnly=c["httpOnly"], sameSite=c.get("sameSite", "unset"), session=c["session"],
                     **({} if c["session"] else {"expires": int(c["expires"])})) for c in found]

    # Everything below runs in the listening thread, which never waits for an answer.
    def event(self, method, params, session):
        if method == "Target.attachedToTarget":
            return self.attached(params["sessionId"], params["targetInfo"], session)
        if method == "Target.detachedFromTarget":
            if tab := self.sessions.pop(params["sessionId"], None):
                tab.gone()
            if case := self.workers.pop(params["sessionId"], None):
                case.dropped(params["sessionId"])
            return None
        if method == "Browser.downloadWillBegin":
            tab = next((t for t in self.sessions.values() if params["frameId"] in t.frames), None)
            if tab:
                self.files[params["guid"]] = tab.case, params["suggestedFilename"]
                tab.case.saw("download", key=params["guid"], name=params["suggestedFilename"], file=None)
            return None
        if method == "Browser.downloadProgress" and params["state"] != "inProgress":
            if held := self.files.pop(params["guid"], None):
                file = self.program.folder / "downloads" / params["guid"] if params["state"] == "completed" else False
                for item in held[0].events:
                    if item["kind"] == "download" and item["key"] == params["guid"]:
                        item["file"] = file
            return None
        if tab := self.sessions.get(session):
            tab.event(method.replace(".", "_"), params)
        elif case := self.workers.get(session):
            self.worker_event(case, method, params, session)
        return None

    def attached(self, session, target, parent):
        case = self.cases.get(target.get("browserContextId"))
        if case is None:
            # Chrome's own pages and workers belong to no case.
            self.connection.post("Runtime.runIfWaitingForDebugger", session=session)
            self.connection.post("Target.detachFromTarget", {"sessionId": session})
        elif target["type"] == "page":
            popup = bool(case.tabs)
            self.sessions[session] = tab = ChromeTab(self, case, session, target["targetId"])
            tab.prepare()
            if popup:
                case.saw("opened", tab=tab)
        elif "worker" in target["type"]:
            self.workers[session] = case
            post = self.connection.post
            post("Runtime.enable", session=session)
            post("Network.enable", session=session)
            post("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}, session)
            key = "clock", session
            case.pending[key] = "the clock of", target["url"], session

            def shown(reply, error):
                case.pending.pop(key, None)
                # Some versions stop a worker before it has the functions that a clock replaces.
                if session in self.workers and (error or "exceptionDetails" in reply):
                    self.timeless.add(session)
                    case.unmoved()

            post("Runtime.evaluate", {"expression": script(WATCH, case.time)}, session, shown)
            post("Target.setAutoAttach", self.watching, session)
            post("Runtime.runIfWaitingForDebugger", session=session)
        else:
            if not target["url"].startswith("chrome"):
                case.saw("other", type=target["type"])
            self.connection.post("Runtime.runIfWaitingForDebugger", session=session)

    def worker_event(self, case, method, params, session):
        if method == "Fetch.requestPaused":
            self.paused(case, params, session)
        elif method.startswith("Network.") and "requestId" in params:
            self.request(case, session, method, params)
        elif method == "Runtime.exceptionThrown":
            case.saw("script", message=thrown(params["exceptionDetails"]))
        elif method == "Runtime.consoleAPICalled":
            logged(case, params)

    @staticmethod
    def request(case, owner, method, params):
        """Follow a request to its end. A worker's own script is asked for by the page and answered to the worker."""
        key = params["requestId"]
        if method == "Network.requestWillBeSent":
            if before := params.get("redirectResponse"):
                case.answered(key, before["status"])
            request = params["request"]
            case.started(key, owner, request["method"], request["url"], params.get("type") == "EventSource")
        elif method == "Network.responseReceived":
            case.answered(key, params["response"]["status"])
        elif method == "Network.loadingFinished":
            case.ended(key)
        elif method == "Network.loadingFailed":
            case.ended(key, None if params.get("canceled") else params.get("blockedReason") or params["errorText"])
        elif method == "Network.webSocketCreated" and case.route(params["url"]) is None:
            case.saw("refused", url=params["url"])

    def paused(self, case, params, session):
        url = params["request"]["url"]
        route = case.route(url)
        if route is None or unasked(url):
            if route is None:
                case.saw("refused", url=url)
            self.connection.post("Fetch.failRequest", {"requestId": params["requestId"], "errorReason": "BlockedByClient"}, session)
        else:
            self.connection.post("Fetch.continueRequest", {"requestId": params["requestId"],
                                                           **({} if route == url else {"url": route})}, session)


def thrown(details):
    """The first line of an uncaught error, as a person reads it in the console."""
    exception = details.get("exception", {})
    text = exception.get("description") or str(exception.get("value", details.get("text", "error")))
    return text.split("\n")[0]


def logged(case, params):
    if params["type"] in ("error", "assert"):
        case.saw("logged", message=" ".join(str(a.get("value", a.get("description", a["type"]))) for a in params["args"]).split("\n")[0])


class ChromeTab(Tab):
    def __init__(self, browser, case, session, target):
        super().__init__(case)
        self.browser, self.session, self.target = browser, session, target
        self.worlds, self.frames, self.watch, self.passed = {}, {target: None}, None, False

    def post(self, method, params=None):
        self.browser.connection.post(method, params, self.session, self.set_up)

    def set_up(self, _, error):
        # A page that closes at once refuses its settings, which nobody needs then.
        require(error is None or self.closed or "session" in error.lower(), error)

    def call(self, method, params=None, within=30):
        if self.closed:
            raise Gone("the page is closed")
        within = self.patience(within)
        try:
            return self.browser.connection.call(method, params, self.session, within, lambda: self.closed)
        except Refused as exc:
            if self.closed:
                raise Gone("the page is closed") from None
            if any(words in str(exc) for words in GONE):
                raise Moved(str(exc)) from None
            raise
        except Silent:
            raise Busy("the page did not answer in time: a script keeps it busy, or this computer is") from None

    def prepare(self):
        for method in ("Page.enable", "Runtime.enable", "Network.enable"):
            self.post(method)
        self.post("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})
        self.post("Emulation.setFocusEmulationEnabled", {"enabled": True})
        self.metrics(*self.case.size)
        self.post("Page.addScriptToEvaluateOnNewDocument", {"source": script(TOOLS), "worldName": WORLD, "runImmediately": True})

        def kept(result, error):
            self.set_up(result, error)
            self.watch = result.get("identifier")

        self.browser.connection.post("Page.addScriptToEvaluateOnNewDocument", {
            "source": script(WATCH, self.case.time), "runImmediately": True}, self.session, kept)
        self.post("Target.setAutoAttach", self.browser.watching)
        self.post("Runtime.runIfWaitingForDebugger")

    def metrics(self, width, height):
        self.post("Emulation.setDeviceMetricsOverride", {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})

    def resize(self, width, height):
        if (width, height) != self.size:
            self.metrics(width, height)
        self.size = width, height

    def set_time(self, time):
        """The clock for pages this tab opens from now on."""
        if time is None:
            return
        self.browser.connection.wait(lambda: self.watch, 10, lambda: "the page's clock is missing")
        self.call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": self.watch})
        self.watch = self.call("Page.addScriptToEvaluateOnNewDocument", {"source": script(WATCH, time)})["identifier"]

    def event(self, method, params):
        if handler := getattr(self, "on_" + method, None):
            handler(params)
        elif method.startswith("Network_") and "requestId" in params:
            self.browser.request(self.case, self, method.replace("_", "."), params)

    def on_Emulation_virtualTimeBudgetExpired(self, _):
        self.passed = True

    def on_Fetch_requestPaused(self, params):
        self.browser.paused(self.case, params, self.session)

    def on_Runtime_exceptionThrown(self, params):
        self.case.saw("script", message=thrown(params["exceptionDetails"]))

    def on_Runtime_consoleAPICalled(self, params):
        logged(self.case, params)

    def on_Runtime_executionContextCreated(self, params):
        context = params["context"]
        frame, default = context["auxData"].get("frameId"), context["auxData"].get("isDefault")
        if frame and (default or context["name"] == WORLD):
            self.worlds[frame, not default] = context["uniqueId"], context["id"]

    def on_Runtime_executionContextDestroyed(self, params):
        self.worlds = {k: v for k, v in self.worlds.items() if v[0] != params.get("executionContextUniqueId")}

    def on_Runtime_executionContextsCleared(self, _):
        self.worlds.clear()

    def on_Page_frameAttached(self, params):
        self.frames[params["frameId"]] = params["parentFrameId"]

    def on_Page_frameDetached(self, params):
        if params.get("reason") != "swap":
            self.frames.pop(params["frameId"], None)
            self.loading.discard(params["frameId"])

    def on_Page_frameStartedLoading(self, params):
        self.loading.add(params["frameId"])

    def on_Page_frameStoppedLoading(self, params):
        self.loading.discard(params["frameId"])

    def on_Page_frameRequestedNavigation(self, params):
        if params["disposition"] == "currentTab":
            self.loading.add(params["frameId"])

    def on_Page_frameNavigated(self, params):
        # A page restored from the browser's memory loads nothing.
        if params.get("type") == "BackForwardCacheRestore":
            self.loading.discard(params["frame"]["id"])

    on_Page_navigatedWithinDocument = on_Page_frameStoppedLoading

    def on_Page_javascriptDialogOpening(self, params):
        accept, text = self.case.asked(params["type"], params["message"])
        self.post("Page.handleJavaScriptDialog", {"accept": accept, **({"promptText": text} if text is not None else {})})

    def on_Inspector_targetCrashed(self, _):
        self.case.saw("script", message="the page crashed")

    # What a step asks of the page.
    def run(self, source, *values, frame=None, main=False, kept=False):
        """Call a function in the page, beside its scripts unless `main`. Values are JSON or kept elements."""
        world = self.worlds.get((frame or self.target, not main))
        if world is None:
            raise Moved("the page is still loading")
        reply = self.call("Runtime.callFunctionOn", {
            "functionDeclaration": source, "uniqueContextId": world[0], "awaitPromise": True, "returnByValue": not kept,
            "arguments": [v if isinstance(v, Kept) else {"value": v} for v in values]})
        if details := reply.get("exceptionDetails"):
            text = thrown(details)
            raise Moved(text) if any(words in text for words in GONE) else ValueError(text)
        result = reply["result"]
        return Kept(objectId=result["objectId"]) if kept else result.get("value")

    def named(self, role, name, frame=None):
        """The elements the browser itself gives this role and name, as assistive technology would find them."""
        root = self.run("() => document", frame=frame, kept=True)
        found = self.call("Accessibility.queryAXTree", {**root, **({"role": role} if role else {}),
                                                        **({"accessibleName": name} if name is not None else {})})["nodes"]
        world = self.worlds.get((frame or self.target, True))
        if world is None:
            raise Moved("the page is still loading")
        numbers = dict.fromkeys(n["backendDOMNodeId"] for n in found if not n["ignored"] and "backendDOMNodeId" in n)
        return [Kept(objectId=self.call("DOM.resolveNode", {"backendNodeId": number, "executionContextId": world[1]})
                     ["object"]["objectId"]) for number in numbers]

    def frame(self, element, _):
        """The page inside a frame element."""
        node = self.call("DOM.describeNode", element)["node"]
        require("frameId" in node, "the element is no frame")
        return node["frameId"]

    def go(self, url):
        return self.call("Page.navigate", {"url": url}).get("errorText")

    def travel(self, steps):
        history = self.call("Page.getNavigationHistory")
        at = history["currentIndex"] + steps
        entries = history["entries"]
        # The empty page the tab began with is not part of its history.
        require(0 <= at < len(entries) and entries[at]["url"] != "about:blank", "there is no page to go to")
        with self.browser.connection.changed:
            self.loading.add(self.target)
        self.call("Page.navigateToHistoryEntry", {"entryId": entries[at]["id"]})

    def reload(self):
        with self.browser.connection.changed:
            self.loading.add(self.target)
        self.call("Page.reload")

    def front(self):
        self.call("Page.bringToFront")

    def pages(self):
        return [None, *(frame for frame in self.frames if frame != self.target)]

    def point(self, x, y, clicks):
        event = {"x": x, "y": y, "button": "left"}
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        for count in range(1, clicks + 1):
            for kind, held in (("mousePressed", 1), ("mouseReleased", 0)):
                self.call("Input.dispatchMouseEvent", dict(event, type=kind, buttons=held, clickCount=count))

    def key(self, key, held=()):
        """Press and release one key while others are held."""
        bits, down = 0, []
        for name in held:
            bits |= HELD[name]
            down.append(name)
            self.call("Input.dispatchKeyEvent", dict(type="rawKeyDown", key=name, code=name + "Left",
                                                     windowsVirtualKeyCode=KEYS[name], modifiers=bits))
        text = SPOKEN.get(key, key if len(key) == 1 else "")
        if bits & ~HELD["Shift"]:
            text = ""  # A shortcut types nothing.
        shown = " " if key == "Space" else key
        code = "Key" + key.upper() if key.isascii() and key.isalpha() and len(key) == 1 else \
            "Digit" + key if key.isascii() and key.isdigit() else key if len(key) > 1 else ""
        number = KEYS.get(key) or (ord(key.upper()) if key.isascii() and key.isalnum() and len(key) == 1 else 0)
        event = dict(key=shown, code=code, windowsVirtualKeyCode=number, modifiers=bits)
        self.call("Input.dispatchKeyEvent", dict(event, type="keyDown" if text else "rawKeyDown", **({"text": text} if text else {})))
        self.call("Input.dispatchKeyEvent", dict(event, type="keyUp"))
        for name in reversed(down):
            bits &= ~HELD[name]
            self.call("Input.dispatchKeyEvent", dict(type="keyUp", key=name, code=name + "Left",
                                                     windowsVirtualKeyCode=KEYS[name], modifiers=bits))

    def type(self, text):
        for letter in text:
            self.key("Enter" if letter == "\n" else letter)

    def attach(self, element, files):
        self.call("DOM.setFileInputFiles", {**element, "files": files})

    def glance(self, area):
        """A quick picture of a place in the window, as text."""
        x, y, width, height = area
        view = self.call("Page.getLayoutMetrics")["cssVisualViewport"]
        return self.call("Page.captureScreenshot", {"format": "png", "optimizeForSpeed": True, "clip": {
            "x": x + view["pageX"], "y": y + view["pageY"], "width": width, "height": height, "scale": 1}})["data"]

    def picture(self, area):
        x, y, width, height = area
        return b64decode(self.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True, "clip": {
            "x": x, "y": y, "width": width, "height": height, "scale": 1}})["data"])
