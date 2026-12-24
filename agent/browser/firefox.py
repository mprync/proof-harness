"""Firefox over WebDriver BiDi, which it offers on a port of this machine only."""
from base64 import b64decode, b64encode
from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import subprocess
from threading import Thread
from urllib.parse import urlsplit

from .case import TOOLS, WATCH, WORLD, Busy, Case, Gone, Kept, Moved, Tab, require, script, unasked
from .transport import Connection, Program, Refused, Silent, Socket, announced, executable

PREFERENCES = {
    "remote.active-protocols": 1, "app.update.enabled": False, "app.update.service.enabled": False,
    "app.update.disabledForTesting": True, "app.normandy.enabled": False, "browser.shell.checkDefaultBrowser": False,
    "browser.startup.page": 0, "browser.startup.homepage": "about:blank", "browser.newtabpage.enabled": False,
    "browser.safebrowsing.malware.enabled": False, "browser.safebrowsing.phishing.enabled": False,
    "browser.safebrowsing.downloads.enabled": False, "browser.search.update": False, "browser.region.network.url": "",
    "browser.region.update.enabled": False, "browser.contentblocking.report.hide_vpn_banner": True,
    "browser.tabs.warnOnClose": False, "browser.translations.enable": False, "datareporting.healthreport.uploadEnabled": False,
    "datareporting.policy.dataSubmissionEnabled": False, "toolkit.telemetry.enabled": False,
    "toolkit.telemetry.server": "", "extensions.update.enabled": False, "extensions.getAddons.cache.enabled": False,
    "extensions.systemAddon.update.enabled": False, "extensions.blocklist.enabled": False, "media.gmp-manager.url": "",
    "media.peerconnection.enabled": False, "network.captive-portal-service.enabled": False,
    "network.connectivity-service.enabled": False, "network.dns.disablePrefetch": True, "network.prefetch-next": False,
    "network.http.speculative-parallel-limit": 0, "network.trr.mode": 5, "services.settings.server": "http://127.0.0.1:1",
    "signon.rememberSignons": False, "signon.autofillForms": False, "dom.push.enabled": False,
    "dom.max_script_run_time": 0, "dom.min_background_timeout_value": 0, "dom.timeout.enable_budget_timer_throttling": False,
    "dom.security.https_first": False, "dom.input_events.security.minNumTicks": 0, "gfx.color_management.mode": 0,
    "ui.systemUsesDarkTheme": 0, "ui.prefersReducedMotion": 0, "layout.css.devPixelsPerPx": "1.0",
    # A page kept in memory comes back as another page, whose events cannot be told apart. Going back loads it again.
    "browser.sessionhistory.max_total_viewers": 0, "fission.bfcacheInParent": False,
    "accessibility.tabfocus": 7, "accessibility.mouse_focuses_formcontrol": 1, "ui.caretBlinkTime": 0,
    "layout.frame_rate": 240, "layout.throttled_frame_rate": 240,
    # Everything but this machine goes to a port that nobody can listen on.
    "network.proxy.type": 1, "network.proxy.http": "127.0.0.1", "network.proxy.http_port": 1, "network.proxy.ssl": "127.0.0.1",
    "network.proxy.ssl_port": 1, "network.proxy.no_proxies_on": "127.0.0.1, localhost, .localhost",
    "network.proxy.failover_direct": False, "network.proxy.allow_bypass": False,
}
KEYS = {"Enter": "\ue007", "Tab": "\ue004", "Escape": "\ue00c", "Backspace": "\ue003", "Delete": "\ue017", "Space": " ",
        "ArrowLeft": "\ue012", "ArrowUp": "\ue013", "ArrowRight": "\ue014", "ArrowDown": "\ue015", "End": "\ue010",
        "Home": "\ue011", "PageUp": "\ue00e", "PageDown": "\ue00f", "Insert": "\ue016", "Shift": "\ue008",
        "Control": "\ue009", "Alt": "\ue00a", "Meta": "\ue03d", **{f"F{n}": chr(0xe030 + n) for n in range(1, 13)}}
GONE = ("no such frame", "no such node", "stale element", "no such handle", "no such script", "AbortError", "actor", "Inactive")
CALL = """async (json, ...kept) => {
    const args = JSON.parse(json).map(part => "at" in part ? kept[part.at] : part.is);
    return JSON.stringify(await (%s)(...args)) ?? "null";
}"""
# Firefox reports a new worker a moment late, perhaps after the case has ended. The page says so at once.
STARTS = """(say, ...kinds) => {
    for (const [name, kind] of kinds) {
        if (globalThis[name]) globalThis[name] = new Proxy(globalThis[name], {construct(target, args, self) {
            say(kind);
            return Reflect.construct(target, args, self);
        }});
    }
    const shared = globalThis.ServiceWorkerContainer?.prototype;
    if (shared) shared.register = new Proxy(shared.register, {apply(target, self, args) {
        say("service-worker");
        return Reflect.apply(target, self, args);
    }});
}"""
KEEP = """async (json, ...kept) => {
    const args = JSON.parse(json).map(part => "at" in part ? kept[part.at] : part.is);
    return await (%s)(...args);
}"""


class Firefox:
    flat = True  # Its pictures have no backdrop-filter.

    def __init__(self, name):
        place = executable(name)
        self.name = name

        def argv(folder):
            lines = (f"user_pref({json.dumps(key)}, {json.dumps(value)});\n" for key, value in PREFERENCES.items())
            (folder / "profile/user.js").write_text("".join(lines))
            return [place, "--headless", "--no-remote", "--profile", str(folder / "profile"),
                    "--remote-debugging-port", "0", "about:blank"]

        self.program = Program(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        self.tabs, self.cases, self.case, self.socket = {}, {}, None, None
        try:
            port = announced(self.program, rb"WebDriver BiDi listening on ws://127\.0\.0\.1:(\d+)")
            self.socket = Socket(int(port[1]), "/session")
            self.connection = Connection(name, self.socket, self.event)
            call = self.connection.call
            found = call("session.new", {"capabilities": {"alwaysMatch": {"unhandledPromptBehavior": {"default": "ignore"}}}},
                         within=60)["capabilities"]
            self.version = f"Firefox/{found['browserVersion']}"
            call("session.subscribe", {"events": ["browsingContext", "network", "log.entryAdded", "script.realmCreated", "script.message"]})
            call("network.addIntercept", {"phases": ["beforeRequestSent"]})
            call("network.addDataCollector", {"dataTypes": ["request"], "maxEncodedDataSize": 1 << 20})
            self.spare = self.prepare()
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.socket:
            self.socket.close()
        self.program.close()

    def prepare(self):
        case = Case()
        case.key = None

        def made(result, error):
            require(error is None, f"no private window: {error}")
            case.key = result["userContext"]
            self.cases[case.key] = case
            mine = {"userContexts": [case.key]}
            for method, params in (
                    ("script.addPreloadScript", {"functionDeclaration": TOOLS, "sandbox": WORLD, **mine}),
                    ("browser.setDownloadBehavior", {"downloadBehavior": {
                        "type": "allowed", "destinationFolder": str(self.program.folder / "downloads")}, **mine}),
                    ("emulation.setTimezoneOverride", {"timezone": "UTC", **mine}),
                    ("emulation.setLocaleOverride", {"locale": "en-US", **mine})):
                self.connection.post(method, params, then=self.done)
            self.another(case)

        self.connection.post("browser.createUserContext", then=made)
        return case

    def another(self, case):
        self.connection.post("browsingContext.create", {"type": "tab", "userContext": case.key, "background": True}, then=self.done)

    @staticmethod
    def done(_, error):
        require(error is None, error)

    def begin(self, **settings):
        case, self.spare = self.spare, None
        self.case = case
        self.connection.wait(lambda: case.tabs, 30, lambda: "no page opened")
        with self.connection.changed:
            vars(case).update(settings)
        case.watch = None
        self.watch(case)
        self.view(case)
        case.tabs[0].size = case.size
        self.spare = self.prepare()
        case.tabs[0].front()
        return case

    def view(self, case):
        width, height = case.size
        self.connection.call("browsingContext.setViewport", {
            "userContexts": [case.key], "viewport": {"width": width, "height": height}, "devicePixelRatio": 1})

    def watch(self, case):
        """The clock for pages that open from now on."""
        if case.watch:
            self.connection.call("script.removePreloadScript", {"script": case.watch})
        case.watch = self.connection.call("script.addPreloadScript", {
            "functionDeclaration": f"say => {{ {script(WATCH, case.time)}; ({STARTS})(say, ['Worker', 'dedicated-worker'], ['SharedWorker', 'shared-worker']); }}",
            "arguments": [{"type": "channel", "value": {"channel": WORLD}}], "userContexts": [case.key]})["script"]

    def tell(self, case, _):
        self.watch(case)

    @staticmethod
    def beside(_):
        return {}

    @staticmethod
    def pass_time(*_):
        """Firefox has no clock of its own to move."""

    def end(self, case):
        for tab in case.tabs:
            tab.closed = True
        self.connection.call("browser.removeUserContext", {"userContext": case.key})
        with self.connection.changed:
            del self.cases[case.key]

    def cookies(self, case):
        found = self.connection.call("storage.getCookies", {"partition": {"type": "storageKey", "userContext": case.key}})["cookies"]
        kinds = {"strict": "Strict", "lax": "Lax", "none": "None"}
        return [dict(name=c["name"], value=self.bytes(c["value"]), domain=c["domain"], path=c["path"], secure=c["secure"],
                     httpOnly=c["httpOnly"], sameSite=kinds.get(c["sameSite"], "unset"), session="expiry" not in c,
                     **({"expires": c["expiry"]} if "expiry" in c else {})) for c in found]

    @staticmethod
    def bytes(value):
        return value["value"] if value["type"] == "string" else b64decode(value["value"]).decode()

    # Everything below runs in the listening thread, which never waits for an answer.
    def event(self, method, params, _):
        if method == "browsingContext.contextCreated":
            return self.created(params)
        key = params.get("context") or params.get("source", {}).get("context")
        tab = self.tabs.get(key)
        if method == "script.message":
            if tab and params["channel"] == WORLD:
                self.started(tab.case, params["data"]["value"])
        elif method.startswith("network."):
            # A worker names no page. Only the case under way has any.
            self.request(tab.case if tab else self.case, tab, method, params)
        elif tab:
            if handler := getattr(tab, "on_" + method.replace(".", "_"), None):
                handler(params)
        elif self.case and method == "script.realmCreated" and "worker" in params["type"]:
            self.started(self.case, params["type"])
        return None

    @staticmethod
    def started(case, kind):
        if kind != "dedicated-worker":
            # Firefox reports nothing of what such a worker asks for.
            case.saw("other", type=kind)
        else:
            case.unmoved()

    def created(self, params):
        case = self.cases.get(params.get("userContext"))
        if case is None:
            return
        if params.get("parent"):
            tab = self.tabs.get(params["parent"])
            if tab:
                tab.frames[params["context"]] = params["parent"]
        else:
            popup = bool(case.tabs)
            tab = FirefoxTab(self, case, params["context"])
            if popup:
                case.saw("opened", tab=tab)
        if tab:
            self.tabs[params["context"]] = tab

    def request(self, case, owner, method, params):
        """Follow a request to its end, and let it go only where the case allows."""
        request = params["request"]
        key = request["request"]
        if method == "network.beforeRequestSent":
            accepts = [self.bytes(h["value"]) for h in request["headers"] if h["name"].lower() == "accept"]
            case.started(key, owner, request["method"], request["url"], accepts == ["text/event-stream"])
            if params.get("isBlocked"):
                self.paused(case, request)
        elif method == "network.responseCompleted":
            case.answered(key, params["response"]["status"])
            case.refreshed |= bool(params.get("navigation")) and any(h["name"].lower() == "refresh" for h in params["response"]["headers"])
            case.ended(key)
        elif method == "network.fetchError":
            # The page's own cancelling and a page that is replaced are no failures.
            given_up = params["errorText"] in ("NS_BINDING_ABORTED", "NS_BINDING_REDIRECTED", "NS_ERROR_ABORT")
            case.ended(key, None if given_up else params["errorText"])

    def paused(self, case, request):
        url = request["url"]
        route = case.route(url)
        if route is None or unasked(url):
            if route is None:
                case.saw("refused", url=url)
            self.connection.post("network.failRequest", {"request": request["request"]})
        elif route == url:
            self.connection.post("network.continueRequest", {"request": request["request"]})
        elif request["bodySize"]:
            self.connection.post("network.getData", {"dataType": "request", "request": request["request"]},
                                 then=lambda found, error: self.stand_in(request, route, None if error else found["bytes"]))
        else:
            self.stand_in(request, route, {"type": "string", "value": ""})

    def stand_in(self, request, route, body):
        """Answer another site's request with what the service in its place says. Firefox loses the body if it follows."""
        def fetch():
            key, parts = {"request": request["request"]}, urlsplit(route)
            try:
                require(body is not None, "the request's body cannot be read")
                data = b64decode(body["value"]) if body["type"] == "base64" else body["value"].encode()
                headers = {h["name"]: self.bytes(h["value"]) for h in request["headers"] if h["name"].lower() not in ("host", "accept-encoding")}
                with closing(HTTPConnection(parts.hostname, parts.port, timeout=600)) as client:
                    client.request(request["method"], f"{parts.path}?{parts.query}" if parts.query else parts.path, data or None, headers)
                    reply = client.getresponse()
                    self.connection.post("network.provideResponse", {
                        **key, "statusCode": reply.status, "reasonPhrase": reply.reason,
                        "headers": [{"name": k, "value": {"type": "string", "value": v}} for k, v in reply.getheaders()],
                        "body": {"type": "base64", "value": b64encode(reply.read()).decode()}})
            except (ValueError, OSError, HTTPException):
                self.connection.post("network.failRequest", key)

        Thread(target=fetch, daemon=True).start()


class FirefoxTab(Tab):
    def __init__(self, browser, case, context):
        super().__init__(case)
        self.browser, self.context, self.frames = browser, context, {}

    def call(self, method, params=None, within=30):
        if self.closed:
            raise Gone("the page is closed")
        within = self.patience(within)
        try:
            return self.browser.connection.call(method, params, within=within, gone=lambda: self.closed)
        except Refused as exc:
            if self.closed:
                raise Gone("the page is closed") from None
            if any(words in str(exc) for words in GONE):
                raise Moved(str(exc)) from None
            raise
        except Silent:
            raise Busy("the page did not answer in time: a script keeps it busy, or this computer is") from None

    def resize(self, width, height):
        self.case.size = width, height
        self.browser.view(self.case)

    def on_browsingContext_contextDestroyed(self, params):
        self.browser.tabs.pop(params["context"], None)
        self.frames.pop(params["context"], None)
        self.loading.discard(params["context"])
        if params["context"] == self.context:
            self.gone()

    def on_browsingContext_navigationStarted(self, params):
        self.loading.add(params["context"])

    def on_browsingContext_load(self, params):
        self.loading.discard(params["context"])

    on_browsingContext_fragmentNavigated = on_browsingContext_historyUpdated = on_browsingContext_load
    on_browsingContext_navigationFailed = on_browsingContext_navigationAborted = on_browsingContext_load

    def on_browsingContext_userPromptOpened(self, params):
        accept, text = self.case.asked(params["type"], params["message"])
        self.browser.connection.post("browsingContext.handleUserPrompt", {
            "context": params["context"], "accept": accept, **({"userText": text} if text is not None else {})})

    def on_browsingContext_downloadWillBegin(self, params):
        self.loading.discard(params["context"])
        self.case.saw("download", key=params["navigation"], name=params["suggestedFilename"], file=None)

    def on_browsingContext_downloadEnd(self, params):
        for item in self.case.events:
            if item["kind"] == "download" and item["key"] == params["navigation"]:
                item["file"] = Path(params["filepath"]) if params["status"] == "complete" else False

    def on_log_entryAdded(self, params):
        if params["type"] == "javascript" and params["level"] == "error":
            self.case.saw("script", message=params["text"])
        elif params["type"] == "console" and params["method"] in ("error", "assert"):
            self.case.saw("logged", message=(params["text"] or "").split("\n")[0])

    # What a step asks of the page.
    def raw(self, form, source, values, frame, main):
        kept = [v for v in values if isinstance(v, Kept)]
        parts, at = [], 0
        for value in values:
            parts.append({"at": at} if isinstance(value, Kept) else {"is": value})
            at += isinstance(value, Kept)
        reply = self.call("script.callFunction", {
            "functionDeclaration": form % source, "awaitPromise": True, "resultOwnership": "root",
            "target": {"context": frame or self.context, **({} if main else {"sandbox": WORLD})},
            "serializationOptions": {"maxDomDepth": 0, "maxObjectDepth": 1},
            "arguments": [{"type": "string", "value": json.dumps(parts)}, *kept]})
        if reply["type"] == "exception":
            text = reply["exceptionDetails"]["text"]
            raise Moved(text) if "rf is not defined" in text or "rf is undefined" in text else ValueError(text)
        return reply["result"]

    def run(self, source, *values, frame=None, main=False, kept=False):
        """Call a function in the page, beside its scripts unless `main`. Values are JSON or kept elements."""
        result = self.raw(KEEP if kept else CALL, source, values, frame, main)
        if kept:
            return Kept({key: result[key] for key in ("sharedId", "handle") if key in result})
        return json.loads(result["value"])

    def named(self, role, name, frame=None):
        """The elements the browser itself gives this role and name, as assistive technology would find them."""
        # The browser looks into a shadow tree only when it is asked to start there.
        roots = self.raw(KEEP, "() => rf.shadows()", (), frame, False)["value"]
        value = {**({"role": role} if role else {}), **({"name": name} if name is not None else {})}
        found = self.call("browsingContext.locateNodes", {
            "context": frame or self.context, "locator": {"type": "accessibility", "value": value},
            "startNodes": [{"sharedId": node["sharedId"]} for node in roots]})["nodes"]
        return [Kept(sharedId=key) for key in dict.fromkeys(node["sharedId"] for node in found)]

    def frame(self, element, frame):
        """The page inside a frame element."""
        window = self.raw(KEEP, "element => element.contentWindow", (element,), frame, False)
        require(window["type"] == "window", "the element is no frame")
        return window["value"]["context"]

    def go(self, url):
        try:
            self.call("browsingContext.navigate", {"context": self.context, "url": url, "wait": "none"})
        except Refused as exc:
            return str(exc)
        return None

    def travel(self, steps):
        # Within one document no event tells its end, so the command's own answer does.
        self.call("browsingContext.traverseHistory", {"context": self.context, "delta": steps})

    def reload(self):
        self.call("browsingContext.reload", {"context": self.context, "wait": "none"})

    def front(self):
        self.call("browsingContext.activate", {"context": self.context})
        # Otherwise the focus stays where an earlier case left it, such as in the browser's own toolbar.
        self.run("() => window.focus()")

    def pages(self):
        return [None, *self.frames]

    def act(self, kind, actions, **more):
        self.call("input.performActions", {"context": self.context, "actions": [
            {"type": kind, "id": kind, "actions": actions, **more}]})

    def point(self, x, y, clicks):
        press = [{"type": "pointerDown", "button": 0}, {"type": "pointerUp", "button": 0}]
        self.act("pointer", [{"type": "pointerMove", "x": round(x), "y": round(y)}, *press * clicks], parameters={"pointerType": "mouse"})

    def key(self, key, held=()):
        value = KEYS.get(key, key)
        self.act("key", [*({"type": "keyDown", "value": KEYS[name]} for name in held),
                         {"type": "keyDown", "value": value}, {"type": "keyUp", "value": value},
                         *({"type": "keyUp", "value": KEYS[name]} for name in reversed(held))])

    def type(self, text):
        keys = [KEYS["Enter"] if letter == "\n" else letter for letter in text]
        self.act("key", [{"type": kind, "value": key} for key in keys for kind in ("keyDown", "keyUp")])

    def attach(self, element, files):
        self.call("input.setFiles", {"context": self.context, "element": dict(element), "files": files})

    def glance(self, area):
        """A quick picture of a place in the window, as text."""
        x, y, width, height = area
        return self.call("browsingContext.captureScreenshot", {"context": self.context, "origin": "viewport", "clip": {
            "type": "box", "x": x, "y": y, "width": width, "height": height}})["data"]

    def picture(self, area):
        x, y, width, height = area
        return b64decode(self.call("browsingContext.captureScreenshot", {"context": self.context, "origin": "document", "clip": {
            "type": "box", "x": x, "y": y, "width": width, "height": height}})["data"])
