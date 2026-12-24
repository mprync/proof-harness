"""Work that an application does after its answer, found without waiting for it."""
from itertools import product
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from . import clock, outside, watch
from .project import clock_library
from .test_clock import JDK, PROJECT
from .test_outside import SERVER, Outside
from .test_values import ROOT

GO = shutil.which("go") or next(map(str, ROOT.glob(".tools/go/bin/go")), None)

# Each application takes a payment, writes it to a file and tells the bank. FAULT and DELAY add work that is late,
# which waits SLEEPS times for DELAY seconds.
# Each also has a heartbeat every second and a guard that ends the program when the heartbeat stops for 30 seconds.
# Neither may matter.
PYTHON = '''import json, os, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
folder, fault = sys.argv[1], os.environ.get("FAULT")
delay, sleeps = float(os.environ.get("DELAY", 0)), int(os.environ.get("SLEEPS", 1))
def save(text):
    with open(os.path.join(folder, "paid.txt"), "w") as out: out.write(text)
def bank(amount):
    urllib.request.urlopen(urllib.request.Request(os.environ["BANK_URL"] + "/charge", str(amount).encode()), timeout=5).read()
def late(amount):
    if fault == "file": save("late")
    if fault == "bank": bank(amount)
    if fault == "crash": os._exit(3)
beat = time.monotonic()
def guard():
    while True:
        time.sleep(10)
        if time.monotonic() - beat > 30: os._exit(4)
def heartbeat():
    global beat
    while True:
        time.sleep(1); beat = time.monotonic()
def later(amount):
    START
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *_): pass
    def do_POST(self):
        amount = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        save(str(amount)); bank(amount)
        if fault: later(amount)
        self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()
server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
server.daemon_threads = True
threading.Thread(target=guard, daemon=True).start()
threading.Thread(target=heartbeat, daemon=True).start()
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
'''
THREADS = PYTHON.replace("START", """def wait():
        for _ in range(sleeps): time.sleep(delay)
        late(amount)
    threading.Thread(target=wait, daemon=True).start()""")
ASYNCIO = PYTHON.replace("START", "asyncio.run_coroutine_threadsafe(after(amount), loop)").replace("def heartbeat", '''import asyncio
loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()
async def after(amount):
    for _ in range(sleeps): await asyncio.sleep(delay)
    late(amount)
def heartbeat''')
NODE = '''const http = require("node:http"), fs = require("node:fs"), { FAULT, DELAY, SLEEPS, BANK_URL } = process.env
const agent = new http.Agent({ keepAlive: true })
const save = text => fs.writeFileSync(process.argv[2] + "/paid.txt", text)
const bank = amount => new Promise((done, fail) => http.request(BANK_URL + "/charge", { method: "POST", agent }, r => r.resume().on("end", done)).on("error", fail).end(amount))
const late = amount => ({ file: () => save("late"), bank: () => bank(amount), crash: () => process.exit(3) })[FAULT]()
let beat = performance.now()
setInterval(() => { if (performance.now() - beat > 30000) process.exit(4) }, 10000)
setInterval(() => { beat = performance.now() }, 1000)
http.createServer(async (request, response) => {
  let amount = ""; for await (const part of request) amount += part
  save(amount); await bank(amount)
  let left = SLEEPS ?? 1
  const wait = () => left-- > 0 ? setTimeout(wait, DELAY * 1000) : late(amount)
  if (FAULT) wait()
  response.end()
}).listen(0, "127.0.0.1", function () { console.log("http://127.0.0.1:" + this.address().port) })
'''
RUBY = '''require "socket"
$stdout.sync = true
FOLDER, FAULT, DELAY = ARGV[0], ENV["FAULT"], ENV["DELAY"].to_f
def save(text) = File.write(FOLDER + "/paid.txt", text)
def bank(amount)
  s = TCPSocket.new("127.0.0.1", ENV["BANK_URL"][/\\d+$/].to_i)
  s.write("POST /charge HTTP/1.1\\r\\nHost: bank\\r\\nConnection: close\\r\\nContent-Length: #{amount.size}\\r\\n\\r\\n#{amount}")
  s.read
  s.close
end
def late(amount) = { "file" => -> { save("late") }, "bank" => -> { bank(amount) }, "crash" => -> { exit!(3) } }[FAULT].call
def now = Process.clock_gettime(Process::CLOCK_MONOTONIC)
$beat = now
Thread.new { loop { sleep 10; exit!(4) if now - $beat > 30 } }
Thread.new { loop { sleep 1; $beat = now } }
server = TCPServer.new("127.0.0.1", 0)
puts "http://127.0.0.1:#{server.addr[1]}"
loop do
  Thread.new(server.accept) do |s|
    size = 0
    while (line = s.gets) && line != "\\r\\n" do size = line[/\\d+/].to_i if line =~ /^content-length/i end
    amount = s.read(size)
    save(amount); bank(amount)
    Thread.new { ENV.fetch("SLEEPS", 1).to_i.times { sleep DELAY }; late(amount) } if FAULT
    s.write("HTTP/1.1 200 OK\\r\\nConnection: close\\r\\nContent-Length: 0\\r\\n\\r\\n")
    s.close
  end
end
'''
JAVA = '''import com.sun.net.httpserver.*; import java.net.*; import java.net.http.*; import java.nio.file.*; import java.util.concurrent.*;
public class Pay {
  static final String FAULT = System.getenv("FAULT");
  static final HttpClient CLIENT = HttpClient.newHttpClient();
  static volatile long beat = System.nanoTime();
  static void save(String folder, String text) throws Exception { Files.writeString(Path.of(folder, "paid.txt"), text); }
  static void bank(String amount) throws Exception {
    CLIENT.send(HttpRequest.newBuilder(URI.create(System.getenv("BANK_URL") + "/charge")).POST(HttpRequest.BodyPublishers.ofString(amount)).build(), HttpResponse.BodyHandlers.discarding());
  }
  static Void late(String folder, String amount) throws Exception {
    switch (FAULT) { case "file" -> save(folder, "late"); case "bank" -> bank(amount); default -> Runtime.getRuntime().halt(3); }
    return null;
  }
  static Void wait(ScheduledExecutorService pool, String folder, String amount, int sleeps) throws Exception {
    if (sleeps == 0) return late(folder, amount);
    pool.schedule(() -> wait(pool, folder, amount, sleeps - 1), (long) (Double.parseDouble(System.getenv("DELAY")) * 1000), TimeUnit.MILLISECONDS);
    return null;
  }
  public static void main(String[] args) throws Exception {
    var pool = Executors.newScheduledThreadPool(2);
    pool.scheduleAtFixedRate(() -> { if (System.nanoTime() - beat > 30_000_000_000L) Runtime.getRuntime().halt(4); }, 10, 10, TimeUnit.SECONDS);
    pool.scheduleAtFixedRate(() -> beat = System.nanoTime(), 1, 1, TimeUnit.SECONDS);
    var server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
    server.createContext("/", exchange -> {
      try {
        var amount = new String(exchange.getRequestBody().readAllBytes());
        save(args[0], amount); bank(amount);
        if (FAULT != null) wait(pool, args[0], amount, Integer.parseInt(System.getenv().getOrDefault("SLEEPS", "1")));
        exchange.sendResponseHeaders(200, -1); exchange.close();
      } catch (Exception e) { e.printStackTrace(); }
    });
    server.start();
    System.out.println("http://127.0.0.1:" + server.getAddress().getPort());
  }
}
'''
GO_SERVER = '''package main
import ("bytes"; "fmt"; "io"; "net"; "net/http"; "os"; "strconv"; "sync/atomic"; "time")
func save(text string) { os.WriteFile(os.Args[1]+"/paid.txt", []byte(text), 0o644) }
func bank(amount []byte) { r, err := http.Post(os.Getenv("BANK_URL")+"/charge", "text/plain", bytes.NewReader(amount)); if err != nil { panic(err) }; io.Copy(io.Discard, r.Body); r.Body.Close() }
func late(amount []byte) { switch os.Getenv("FAULT") { case "file": save("late"); case "bank": bank(amount); case "crash": os.Exit(3) } }
func main() {
	start := time.Now()
	var beat atomic.Int64
	go func() { for range time.Tick(10 * time.Second) { if int64(time.Since(start)) - beat.Load() > int64(30 * time.Second) { os.Exit(4) } } }()
	go func() { for range time.Tick(time.Second) { beat.Store(int64(time.Since(start))) } }()
	delay, _ := strconv.ParseFloat(os.Getenv("DELAY"), 64)
	sleeps, _ := strconv.Atoi(os.Getenv("SLEEPS"))
	listener, _ := net.Listen("tcp", "127.0.0.1:0")
	fmt.Printf("http://%s\\n", listener.Addr())
	http.Serve(listener, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		amount, _ := io.ReadAll(r.Body)
		save(string(amount)); bank(amount)
		if os.Getenv("FAULT") != "" { go func() { for range max(sleeps, 1) { time.Sleep(time.Duration(delay*float64(time.Second))) }; late(amount) }() }
	}))
}
'''
NET = '''using System.Net;
var fault = Environment.GetEnvironmentVariable("FAULT");
var client = new HttpClient();
void Save(string text) => File.WriteAllText(Path.Combine(args[0], "paid.txt"), text);
async Task Bank(string amount) => (await client.PostAsync(Environment.GetEnvironmentVariable("BANK_URL") + "/charge", new StringContent(amount))).EnsureSuccessStatusCode();
async Task Late(string amount) {
    for (var left = int.Parse(Environment.GetEnvironmentVariable("SLEEPS") ?? "1"); left > 0; left--)
        await Task.Delay(TimeSpan.FromSeconds(double.Parse(Environment.GetEnvironmentVariable("DELAY")!)));
    if (fault == "file") Save("late"); else if (fault == "bank") await Bank(amount); else Environment.Exit(3);
}
long beat = Environment.TickCount64;
using var guard = new Timer(_ => { if (Environment.TickCount64 - beat > 30000) Environment.Exit(4); }, null, 10000, 10000);
using var heart = new Timer(_ => beat = Environment.TickCount64, null, 1000, 1000);
var socket = new System.Net.Sockets.TcpListener(IPAddress.Loopback, 0); socket.Start();
var port = ((IPEndPoint)socket.LocalEndpoint).Port; socket.Stop();
var server = new HttpListener(); server.Prefixes.Add($"http://127.0.0.1:{port}/"); server.Start();
Console.WriteLine($"http://127.0.0.1:{port}");
while (true) {
    var call = await server.GetContextAsync();
    var amount = await new StreamReader(call.Request.InputStream).ReadToEndAsync();
    Save(amount); await Bank(amount);
    if (fault != null) _ = Late(amount);
    call.Response.Close();
}
'''
RULE = """flow pay
in amount 1..2
out status = 200
out paid = amount
out bank = 1
"""
PLAN = {
    "reuse": True,
    "services": {"bank": {"env": "BANK_URL", "replies": [{"on": "POST /charge"}]}},
    "steps": [{"http": "POST /pay", "json": "$0", "take": ["status"]}, {"file": "paid.txt", "take": [""]},
              {"service": "bank", "take": ["count"]}],
}


def write(folder, name, source):
    path = folder / name
    path.write_text(source)
    return str(path)


def java(folder):
    """The commands that start each of these servers, once they are compiled."""
    write(folder, "Pay.java", JAVA)
    subprocess.run([Path(JDK).with_name("javac"), "Pay.java"], cwd=folder, check=True)
    return JDK, "-cp", str(folder), "Pay"


def go(folder):
    write(folder, "pay.go", GO_SERVER)
    # The own linker of Go 1.22 leaves out what macOS 26 needs to start a program that uses the network.
    flags = ["-ldflags=-linkmode=external"] if sys.platform == "darwin" else []
    subprocess.run([GO, "build", *flags, "-o", "pay", "pay.go"], cwd=folder, check=True)
    return str(folder / "pay"),


def dotnet(folder):
    app = folder / "app"
    app.mkdir()
    (app / "pay.csproj").write_text(PROJECT)
    (app / "Program.cs").write_text(NET)
    subprocess.run(["dotnet", "build", "-c", "Release", "-o", "out", "-v", "q", "--nologo", "-nodeReuse:false"], cwd=app,
                   check=True, stdout=subprocess.DEVNULL)
    return shutil.which("dotnet"), str(app / "out/pay.dll")


# What the driver says about each fault, however late it is.
FAULTS = {"file": "paid.txt changed after the last observation", "bank": "service bank|unexpected call",
          "crash": "the application stopped (.* seconds after the last observation|by itself with exit 3)"}


class Pays(Outside):
    """A correct server passes, and each fault is found whether it waits once or many times."""
    LATE, DELAYS = None, ((0.3, 1), (30, 1), (1800, 1), (0.1, 18000), (1, 1800))

    def plan(self, *worker, late=None, **env):
        plan = dict(PLAN, env=env) if late is None else dict(PLAN, env=env, late=late)
        self.rule.write_text(RULE)
        (self.root / "steps.json").write_text(json.dumps(plan))
        return self.project(dict(worker=[*worker, "{dir}"], scenario="steps.json"))

    def check(self, *worker):
        self.assertEqual(self.prove(self.plan(*worker, late=self.LATE))["coverage"], "exhaustive")
        for fault, (delay, sleeps) in product(FAULTS, self.DELAYS):
            with self.subTest(fault, delay=delay, sleeps=sleeps):
                late = self.plan(*worker, late=self.LATE, FAULT=fault, DELAY=str(delay), SLEEPS=str(sleeps))
                self.assertRegex(self.said(late), FAULTS[fault])


class Late(Pays):
    def test_python_threads(self):
        self.check(sys.executable, write(self.root, "pay.py", THREADS))

    def test_python_asyncio(self):
        self.check(sys.executable, write(self.root, "pay.py", ASYNCIO))

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_node(self):
        self.check(shutil.which("node"), write(self.root, "pay.js", NODE))

    @unittest.skipUnless(shutil.which("ruby"), "requires Ruby")
    def test_ruby(self):
        self.check(shutil.which("ruby"), write(self.root, "pay.rb", RUBY))

    @unittest.skipUnless(JDK, "requires Java")
    def test_java(self):
        self.check(*java(self.root))

    @unittest.skipUnless(GO, "requires Go")
    def test_go(self):
        self.check(*go(self.root))

    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_dotnet(self):
        self.check(*dotnet(self.root))


# A job that ends half an hour after it began, on a clock that the application may read in either way.
JOBS = {"node": """const { createServer } = require("node:http"); let done = false
setInterval(() => {}, 250)
createServer((request, response) => {
  if (request.method === "POST") { done = false; setTimeout(() => { done = true }, (1800 LATER) * 1000) }
  response.end(JSON.stringify({ done }))
}).listen(0, "127.0.0.1", function () { console.log("http://127.0.0.1:" + this.address().port) })
""", "python3": """import json, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
until = [0]
class Handler(BaseHTTPRequestHandler):
    protocol_version, timeout = "HTTP/1.1", 60
    def log_message(self, *_): pass
    def do_POST(self): until[0] = time.monotonic() + 1800 LATER; self.do_GET()
    def do_GET(self):
        body = json.dumps({"done": time.monotonic() >= until[0]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
server.daemon_threads = True
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
"""}
LEDGER = """import sqlite3, sys, threading, os, socket
from http.server import BaseHTTPRequestHandler, HTTPServer
def ask():
    with socket.create_connection(("127.0.0.1", int(os.environ["SILENT"]))) as store: store.sendall(b"wait"); store.recv(1)
def pay(amount):
    db = sqlite3.connect(sys.argv[1], isolation_level=None); db.execute("INSERT INTO paid VALUES (?)", [amount]); db.close()
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_POST(self):
        amount = self.rfile.read(int(self.headers["Content-Length"])).decode(); pay(amount)
        if "SILENT" in os.environ: threading.Thread(target=ask, daemon=True).start()
        if delay := os.environ.get("DELAY"): threading.Timer(float(delay), pay, [amount]).start()
        self.send_response(200); self.end_headers()
server = HTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
"""


class Time(Outside):
    def test_the_timers_of_the_passed_time_fire(self):
        rule = "flow job\nin after 1798..1801\nout before bool = false\nout done bool = after >= 1800\n"
        steps = [{"http": "POST /job", "take": ["/done"]}, {"clock": {"plus": "$0"}}, {"http": "GET /job", "take": ["/done"]}]
        for program, code in JOBS.items():
            worker = sys.executable if program == "python3" else shutil.which(program)
            for later, status in ("", "pass"), ("+ 1", "fail"):
                with self.subTest(program, later=later):
                    if worker:
                        self.app.write_text(code.replace("LATER", later))
                        project = self.project(dict(worker=[worker, "server.py"], scenario="steps.json"))
                        self.rule.write_text(rule)
                        # Each case leaves a timer behind, which must not come in the next one.
                        (self.root / "steps.json").write_text(json.dumps(dict(steps=steps, reuse=True, late=dict(seconds=5))))
                        self.prove(project, status)

    def test_a_late_database_write_is_found(self):
        self.app.write_text(LEDGER)
        rule = "flow pay\nin amount 1..2\nout status = 200\nout rows = 1\n"
        plan = dict(schema=["CREATE TABLE paid(amount INTEGER)"], reset=[["DELETE FROM paid"]], reuse=True, steps=[
            {"http": "POST /pay", "json": "$0", "take": ["status"]}, {"read": "SELECT count(*) FROM paid"}])
        self.prove(self.flow(rule, "server.py", "{db}", **plan))
        for delay in "0.3", "30", "1800":
            with self.subTest(delay):
                self.assertIn("committed state changed after the last observation",
                              self.said(self.flow(rule, "server.py", "{db}", env={"DELAY": delay}, **plan)))


SLEEPER = "import subprocess\nsubprocess.Popen(['/bin/sleep', '9'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"


TOKENS = '''import json, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
issued = {}

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_POST(self):
        issued["t"] = time.time()
        self.answer(201, {"at": time.strftime("%H:%M", time.localtime())})
    def do_GET(self):
        self.answer(200 if time.time() - issued["t"] < 3600 else 401, {})
    def answer(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
'''


class Servers(Outside):
    RULE = '''flow token
in hour "00" "12" "23"
in age 3599..3600
out created = 201
out valid = if(age < 3600, 200, 401)
'''
    PLAN = dict(clock=["2024-02-29T", "$0", ":30:00+01:00"], steps=[
        {"http": "POST /token", "take": ["status"]}, {"clock": {"plus": "$1"}},
        {"http": "GET /me", "take": ["status"]}])

    def test_one_server_shows_each_case_its_own_time(self):
        self.app.write_text(TOKENS)
        rule = self.RULE + 'out at = if(hour == "00", "23:30", if(hour == "12", "11:30", "22:30"))\n'
        steps = [*self.PLAN["steps"], {"clock": self.PLAN["clock"]}, {"http": "POST /token", "take": ["/at"]}]
        for reuse in (True, False):
            with self.subTest(reuse):
                self.prove(self.flow(rule, reuse=reuse, **{**self.PLAN, "steps": steps}))
        self.edit(self.app, "< 3600", "<= 3600")
        first = self.first(self.flow(rule, reuse=True, **{**self.PLAN, "steps": steps}))
        self.assertEqual((first["field"], first["values"]["input"]["age"]), ("valid", 3600))


PLAIN = """import os, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
due = []
def stop(): os._exit(3)
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_GET(self):
        amount = int(self.path[1:])
        if amount == int(os.environ.get("BAD", 0)):
            if os.environ["HOW"] == "timer": threading.Timer(1800, stop).start()
            if os.environ["HOW"] == "loop": due.append(time.monotonic() + 1800)
            if os.environ["HOW"] == "count": threading.Thread(target=count, daemon=True).start()
            if os.environ["HOW"] == "short": threading.Thread(target=short, daemon=True).start()
        self.send_response(200); self.end_headers(); self.wfile.write(str(amount * 2).encode())
def count():
    for _ in range(3600): time.sleep(0.5)
    stop()
def short():
    # The time of some of these waits is up before they begin.
    for at in range(1800): time.sleep(at % 40 / 1e5); time.sleep(1)
    stop()
class Server(HTTPServer):
    def service_actions(self):
        if due and time.monotonic() > due[0]: stop()
        if os.environ.get("HOW") == "post":
            queue.control([select.kevent(1, -10, fflags=0x01000000)], 0)
            queue.control([], 1, 0)
if os.environ.get("HOW") == "post":
    import select
    queue = select.kqueue()
    queue.control([select.kevent(1, -10, select.KQ_EV_ADD | select.KQ_EV_CLEAR)], 0)
server = Server(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
"""


class Polls(Outside):
    """What a thread did in earlier cases says nothing about a later one."""

    RULE = "flow double\nin amount 1..8\nout text = amount * 2\n"
    STEPS = [{"http": ["GET /", "$0"], "take": [""]}]

    def test_every_case_of_a_small_proof_is_watched(self):
        self.app.write_text(PLAIN)
        for reuse in True, False:
            with self.subTest(reuse=reuse):
                reply = self.prove(self.flow(self.RULE, steps=self.STEPS, reuse=reuse))
                self.assertEqual(reply["coverage"], "exhaustive")
                # Only a reused application gets rows again.
                self.assertEqual([note.partition(", and after ")[0] for note in reply.get("notes", {}).get("F0", [])],
                                 ["late work was watched after every case"] * reuse)

    def test_a_large_proof_says_which_cases_were_watched_and_is_stored_with_that(self):
        self.app.write_text(PLAIN)
        self.flow(self.RULE.replace("8", "70"), steps=self.STEPS, reuse=True)
        project = self.project(dict(worker=[sys.executable, "server.py"], scenario="steps.json", checkpoint=True))
        for executed in 1, 0, 0:
            reply = self.prove(project)
            self.assertEqual((reply["checkpoint"]["executed"], reply["coverage"], reply["sampled"]), (executed, "sampled", ["F0"]))
            self.assertNotIn("proof_sha256", reply)
            self.assertRegex(reply["notes"]["F0"][0], "^late work was watched after 6[0-9] of 70 cases: the first, the last")

    @unittest.skipUnless(sys.platform == "darwin", "only macOS has such queues")
    def test_an_event_that_a_loop_posts_to_itself_is_no_work(self):
        self.app.write_text(PLAIN)
        self.assertEqual(self.prove(self.flow(self.RULE, steps=self.STEPS, reuse=True, env=dict(HOW="post")))["coverage"], "exhaustive")

    def test_late_work_of_a_later_case_is_found(self):
        self.app.write_text(PLAIN)
        for reuse, how in product((True, False), ("timer", "loop", "count", "short")):
            with self.subTest(reuse=reuse, how=how):
                self.assertIn("the application stopped", self.said(self.flow(
                    self.RULE, steps=self.STEPS, reuse=reuse, env=dict(BAD="7", HOW=how))))


class Choices(unittest.TestCase):
    """Which cases are watched depends only on the rule and on what the watched ones cost."""

    def rows(self, count, widths, steps, trips=0, every=False):
        late, found = watch.Late(count, widths, every=every), []
        for row in range(count):
            late.begin(row, False)
            if late.takes():
                late.spent(True, steps, trips)
                found.append(row)
        return found, [value for _, value in late.notes(clock.TIMERS)]

    def test_three_runs_of_a_row_are_watched_when_two_callers_meet(self):
        for every, expected, notes in (False, [0, 8, 64], ["chosen"]), (True, [*range(300)], []):
            with self.subTest(every=every):
                late = watch.Late(2, [2], every=every)
                late.meets = True
                for row in 0, 1:
                    late.begin(row, False)
                    found = []
                    for run in range(300):
                        if late.takes():
                            late.spent(True, 0, 0)
                            found.append(run)
                    self.assertEqual(found, expected)
                self.assertEqual([value for _, value in late.notes(clock.TIMERS)], notes)

    def test_every_case_is_watched_as_long_as_that_is_cheap(self):
        for count, steps, every in (4000, 100, False), (64, 7200, False), (1, 3_000_000, False), (2, 3_000_000, False), (300, 7200, True):
            with self.subTest(count=count, steps=steps):
                self.assertEqual(self.rows(count, [count], steps, every=every), ([*range(count)], []))

    def test_beyond_the_budget_the_choice_is_fixed_and_spread(self):
        found, said = self.rows(10_000, [10, 10, 100], 7199)
        self.assertEqual((found, said), (self.rows(10_000, [10, 10, 100], 7100)[0], ["chosen"]))
        self.assertTrue(50 <= len(found) <= 64)
        self.assertEqual((found[0], found[-1]), (0, 9999))
        self.assertLess(max(after - before for before, after in zip(found, found[1:])), 500)
        for place, (width, step) in enumerate(((10, 1000), (10, 100), (100, 1))):
            values = {row // step % width for row in found[1:-1]}
            self.assertLessEqual({0, width - 1}, values, place)

    def test_the_result_says_that_a_few_timers_more_can_change_the_choice(self):
        few, more = (self.rows(10_000, [10, 10, 100], steps)[0] for steps in (8192, 8193))
        self.assertNotEqual(few, more)
        late = watch.Late(10_000, [10, 10, 100])
        for row in range(10_000):
            late.begin(row, False)
            if late.takes():
                late.spent(True, 8192, 0)
        (said, _), = late.notes(clock.TIMERS)
        self.assertIn("Another run can choose others if the application sets a few timers more or fewer", said)

    def test_a_question_to_a_database_counts_as_many_timers(self):
        self.assertEqual(len(self.rows(1000, [1000], 0, 7200 // watch.TRIP)[0]), len(self.rows(1000, [1000], 7200)[0]))

    def test_one_that_costs_more_than_all_still_has_the_first_and_the_last(self):
        self.assertEqual(self.rows(1000, [1000], 2_000_000)[0], [0, 999])

    def test_a_row_that_runs_in_many_orders_is_watched_in_the_first_and_in_ever_fewer(self):
        late = watch.Late(2, [2])
        late.begin(0, False)
        found = []
        for run in range(1000):
            if late.takes():
                late.spent(True, 7200, 0)
                found.append(run)
        self.assertEqual(found, [*range(32), 32, 64, 128, 256, 512])
        self.assertEqual([value for _, value in late.notes(clock.TIMERS)], ["chosen"])

    def test_the_period_is_seconds_or_every_case(self):
        self.assertEqual([watch.period(value) for value in (60, {"seconds": 60}, {"every": True})], [(60, None), (60, None), (3600, True)])
        for value in {"every": 1}, {"each": True}, 86401, "60":
            with self.subTest(value=value), self.assertRaises(ValueError):
                watch.period(value)


class Limits(Outside):
    """Where late work cannot be watched, the result says so."""

    RULE = "flow pay\nin amount 1..2\nout status = 200\n"
    STEPS = [{"http": "POST /form", "form": {"a": "$0"}, "take": ["status"]}]

    def test_it_can_be_turned_off(self):
        self.assertNotIn("notes", self.prove(self.flow(self.RULE, steps=self.STEPS, late=0)))

    def test_too_many_timers_are_named_in_the_result(self):
        """Firing 3,000,000 timers takes too long here, so the clock only says how it went."""
        with patch.object(outside, "note") as note:
            world = object.__new__(outside.World)
            world.plan, world.kinds, world.late, world.every, world.unwatched, world.pid = {"reuse": True}, {}, 3600, False, None, 1
            world.cases, world.clock = None, Mock(**{"move.return_value": (None, "", True, clock.TIMERS, 0)})
            world.proves(dict(rule="pay", count=3, widths=[3], repeats=0))
            for row in range(3):
                world.cases.begin(row, False)
                self.assertTrue(world.finish())
            world.conclude()
            self.assertEqual(world.clock.move.call_count, 1)
            (said,), how = note.call_args
            self.assertRegex(said, "late work is not proved: .* only 0 of 3 cases were watched for the whole time")
            self.assertEqual(how, dict(stored=False, sampled=True, rule="pay"))

    def test_an_answer_that_does_not_come_is_named_in_the_result(self):
        """A store that takes a call and answers much later, or never. What came before that is still an error."""
        with socket.create_server(("127.0.0.1", 0)) as silent:
            env = {"SILENT": str(silent.getsockname()[1])}
            self.app.write_text(LEDGER)
            plan = dict(schema=["CREATE TABLE paid(amount INTEGER)"], reset=[["DELETE FROM paid"]], reuse=True, steps=[
                {"http": "POST /pay", "json": "$0", "take": ["status"]}, {"read": "SELECT count(*) FROM paid"}])
            flow = "flow pay\nin amount 1..2\nout status = 200\nout rows = 1\n", "server.py", "{db}"
            note, = self.prove(self.flow(*flow, env=env, **plan))["notes"]["F0"]
            self.assertRegex(note, f"^late work is not proved: 127.0.0.1:{env['SILENT']} did not answer the application")
            self.assertIn("committed state changed after the last observation",
                          self.said(self.flow(*flow, env={**env, "DELAY": "30"}, **plan)))

    @unittest.skipUnless(sys.platform == "darwin", "only macOS has programs that cannot be followed")
    def test_a_program_that_cannot_be_followed_is_named_in_the_result(self):
        self.app.write_text(SLEEPER + SERVER)
        reply = self.prove(self.flow(self.RULE, steps=self.STEPS, reuse=True))
        self.assertRegex(reply["notes"]["F0"][0], "watched for a moment only, because it started a program")
        self.assertIn("late work cannot be watched", self.said(self.flow(self.RULE, steps=self.STEPS, reuse=True, late=60)))

    @unittest.skipUnless(sys.platform == "darwin", "only macOS has programs that cannot be followed")
    def test_a_noted_pass_is_not_reused(self):
        self.app.write_text(SLEEPER + SERVER)
        self.flow(self.RULE, steps=self.STEPS, reuse=True)
        project = self.project(dict(worker=[sys.executable, "server.py", "{dir}"], scenario="steps.json", checkpoint=True))
        for _ in range(2):
            checkpoint = self.prove(project)["checkpoint"]
            self.assertEqual(checkpoint["executed"], 1)
            self.assertIn("watched for a moment only", checkpoint["unstored"]["F0"])


@unittest.skipUnless(sys.platform == "linux", "only Linux follows programs without the library")
class Traced(Outside):
    def test_a_program_without_the_library_takes_the_clock(self):
        """A shell line, and a program that was started without the environment that names the library."""
        now = "import subprocess; subprocess.run(['/bin/date', '+%s'], env={})"
        for command in (["/bin/sh", "-c", "true; date +%s"], [sys.executable, "-c", now]):
            with self.subTest(command):
                plan = dict(clock="$0", steps=[{"run": command, "take": ["stdout"]}])
                self.prove(self.flow('flow n\nin at 5..6\nout text = if(at == 5, "5\\n", "6\\n")\n', **plan))


# An engine under a filter that refuses the tracing interface, as some containers do.
REFUSED = """#!{python}
import ctypes, os, platform, struct, sys
number = {{"aarch64": 117, "x86_64": 101}}[platform.machine()]
steps = struct.pack("<" + "HBBI" * 4, 0x20, 0, 0, 0, 0x15, 0, 1, number, 6, 0, 0, 0x00050001, 6, 0, 0, 0x7fff0000)
room = ctypes.create_string_buffer(steps)
program = ctypes.create_string_buffer(struct.pack("<HxxxxxxQ", 4, ctypes.addressof(room)))
library = ctypes.CDLL(None)
assert library.prctl(38, 1, 0, 0, 0) == 0 and library.prctl(22, 2, program, 0, 0) == 0
os.execv({engine!r}, [{engine!r}, *sys.argv[1:]])
"""


@unittest.skipUnless(sys.platform == "linux", "only Linux needs the tracing interface")
class Untraced(Outside):
    """Without the tracing interface, Proof Harness refuses what it cannot control and says what it did not watch."""

    def project(self, *flows, **shared):
        project = super().project(*flows, **shared)
        folder = self.root / "engine"
        folder.mkdir(exist_ok=True)
        (folder / "proof-harness").write_text(REFUSED.format(python=sys.executable, engine=project.engine))
        (folder / "proof-harness").chmod(0o755)
        (folder / "clock").unlink(missing_ok=True)
        (folder / "clock").symlink_to(clock_library(project.engine))
        project.engine = str(folder / "proof-harness")
        return project

    def test_late_work_is_watched_for_a_moment_and_the_result_says_so(self):
        self.app.write_text(SERVER)
        plan = dict(steps=Limits.STEPS, reuse=True)
        reply = self.prove(self.flow(Limits.RULE, **plan))
        self.assertRegex(reply["notes"]["F0"][0], "watched for a moment only, because this system does not let it trace a program")
        self.assertRegex(self.said(self.flow(Limits.RULE, late=60, **plan)), "late work cannot be watched: this system does not let")

    def test_a_program_that_loads_the_library_still_takes_the_clock(self):
        self.app.write_text("import time; print(int(time.time()))")
        plan = dict(clock="$0", steps=[{"run": [sys.executable, str(self.app)], "take": ["stdout"]}])
        self.prove(self.flow('flow n\nin at 5..6\nout text = if(at == 5, "5\\n", "6\\n")\n', **plan))

    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_a_static_program_is_refused(self):
        write(self.root, "now.c", "#include <time.h>\nint main(void) { return time(0) == 0; }\n")
        subprocess.run(["cc", "-static", "-o", "now", "now.c"], cwd=self.root, check=True)
        plan = dict(clock="$0", steps=[{"run": [str(self.root / "now")], "take": ["exit"]}])
        self.assertRegex(self.said(self.flow("flow n\nin at 5..6\nout exit = 0\n", **plan)), "this system does not let it trace a program")


if __name__ == "__main__":
    unittest.main()
