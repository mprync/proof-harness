"""The tools, browsers and servers that a part of the gate needs, and which of them this machine has."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
from functools import cache
import os
from pathlib import Path
import platform
import re
from secrets import token_hex
import shutil
import subprocess
import sys
from tempfile import TemporaryFile, gettempdir
import time

from .keeper import PREFIX, remove

GRADLE = "/.gradle/wrapper/dists/*/*/*/lib/kotlin-compiler-embeddable-*.jar"
SCARCE = 25  # Gigabytes. With less, the gate also removes the images that it fetched.
# What each name stands for: programs that must all answer, each with the arguments that print its version.
TOOLS = {
    "python": (["python3", "-VV"],), "node": (["node", "--version"],), "ruby": (["ruby", "--version"],), "perl": (["perl", "-v"],),
    "php": (["php", "--version"],), "dotnet": (["dotnet", "--version"],), "go": (["go", "version"],),
    "rust": (["rustc", "-Vv"], ["cargo", "-V"]), "java": (["java", "-version"], ["javac", "-version"]),
    "kotlin": (["kotlinc", "-version"],), "c": (["cc", "--version"],), "c++": (["c++", "--version"],),
    "swift": (["swiftc", "--version"],), "jq": (["jq", "--version"],), "docker": (["docker", "version"],),
    "chrome": (["chrome", "--version"],), "firefox": (["firefox", "--version"],),
}
BROWSERS = {
    "chrome": ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "google-chrome", "google-chrome-stable",
               "chromium", "chromium-browser", "/Applications/Chromium.app/Contents/MacOS/Chromium",
               "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "microsoft-edge"),
    "firefox": ("/Applications/Firefox.app/Contents/MacOS/firefox", "firefox"),
}
PLATFORMS = {"macos": "darwin", "linux": "linux"}
# For each server image: its port, its settings, its address, the memory in megabytes it needs and any arguments.
SERVERS = {
    "postgres": (5432, {"POSTGRES_PASSWORD": "{password}"}, "postgres://postgres:{password}@{host}:{port}", 300),
    "mysql": (3306, {"MYSQL_ROOT_PASSWORD": "{password}"}, "mysql://root:{password}@{host}:{port}", 700),
    "mariadb": (3306, {"MARIADB_ROOT_PASSWORD": "{password}"}, "mariadb://root:{password}@{host}:{port}", 400),
    "mcr.microsoft.com/mssql/server": (
        1433, {"MSSQL_SA_PASSWORD": "{password}", "ACCEPT_EULA": "Y", "MSSQL_MEMORY_LIMIT_MB": "1200"},
        "sqlserver://sa:{password}@{host}:{port}", 2000),
    "gvenzl/oracle-free": (
        1521, {"ORACLE_PASSWORD": "{password}"}, "oracle://system:{password}@{host}:{port}/FREEPDB1", 2600),
    # Only a replica set has transactions.
    "mongo": (27017, {}, "mongodb://{host}:{port}", 500, ["bash", "-c",
              "mongod --replSet one --bind_ip_all --wiredTigerCacheSizeGB 0.25 & until mongosh --quiet --eval "
              "'rs.initiate({_id: \"one\", members: [{_id: 0, host: \"localhost\"}]})'; do sleep 0.3; done; wait"]),
    "redis": (6379, {}, "redis://{host}:{port}", 100),
    "valkey/valkey": (6379, {}, "redis://{host}:{port}", 100),
    "memcached": (11211, {}, "memcached://{host}:{port}", 100),
    "cassandra": (9042, {"MAX_HEAP_SIZE": "300M", "HEAP_NEWSIZE": "80M", "CASSANDRA_SNITCH": "SimpleSnitch",
                         "JVM_EXTRA_OPTS": "-Dcassandra.skip_wait_for_gossip_to_settle=0 -Dcassandra.initial_token=0 "
                                           "-Dcassandra.ring_delay_ms=0"}, "cassandra://{host}:{port}", 1200),
    "scylladb/scylla": (9042, {}, "cassandra://{host}:{port}", 600, [
        "--smp", "1", "--memory", "400M", "--overprovisioned", "1", "--developer-mode", "1",
        "--skip-wait-for-gossip-to-settle", "0"]),
    "clickhouse/clickhouse-server": (8123, {"CLICKHOUSE_PASSWORD": "{password}"}, "http://default:{password}@{host}:{port}", 900),
    "couchdb": (5984, {"COUCHDB_USER": "admin", "COUCHDB_PASSWORD": "{password}"}, "http://admin:{password}@{host}:{port}", 300),
    "amazon/dynamodb-local": (8000, {}, "http://{host}:{port}", 300, ["-jar", "DynamoDBLocal.jar", "-inMemory", "-sharedDb"]),
    "qdrant/qdrant": (6333, {"QDRANT__SERVICE__API_KEY": "{password}"}, "http://:{password}@{host}:{port}", 200),
    "arangodb": (8529, {"ARANGO_ROOT_PASSWORD": "{password}"}, "http://root:{password}@{host}:{port}", 500,
                 ["arangod", "--server.maximal-threads", "8"]),
    "influxdb": (8086, {"DOCKER_INFLUXDB_INIT_MODE": "setup", "DOCKER_INFLUXDB_INIT_USERNAME": "admin",
                        "DOCKER_INFLUXDB_INIT_PASSWORD": "{password}", "DOCKER_INFLUXDB_INIT_ORG": "proof-harness",
                        "DOCKER_INFLUXDB_INIT_BUCKET": "unused", "DOCKER_INFLUXDB_INIT_ADMIN_TOKEN": "{password}"},
                 "http://:{password}@{host}:{port}", 300),
    # Version 3 shares only its name with version 2.
    "influxdb:3-core": (8181, {}, "http://{host}:{port}", 400, [
        "influxdb3", "serve", "--node-id", "a", "--object-store", "memory", "--without-auth"]),
    "neo4j": (7474, {"NEO4J_AUTH": "neo4j/{password}", "NEO4J_server_memory_heap_initial__size": "200m",
                     "NEO4J_server_memory_heap_max__size": "200m", "NEO4J_server_memory_pagecache_size": "32m"},
              "http://neo4j:{password}@{host}:{port}", 700),
    "elasticsearch": (9200, {"discovery.type": "single-node", "xpack.security.enabled": "false", "xpack.ml.enabled": "false",
                             "ingest.geoip.downloader.enabled": "false", "ES_JAVA_OPTS": "-Xms200m -Xmx200m",
                             "cluster.routing.allocation.disk.threshold_enabled": "false"}, "http://{host}:{port}", 900),
    "opensearchproject/opensearch": (
        9200, {"discovery.type": "single-node", "DISABLE_SECURITY_PLUGIN": "true", "DISABLE_INSTALL_DEMO_CONFIG": "true",
               "OPENSEARCH_JAVA_OPTS": "-Xms200m -Xmx200m", "cluster.routing.allocation.disk.threshold_enabled": "false"},
        "http://{host}:{port}", 900),
}
# Only one server above this size runs at a time.
HEAVY = 700
# Homebrew keeps these versions off the PATH. The first number is the oldest that the cases and tests can use.
KEGS = {"go": ((1, 21), ["go", "version"], ("go@*",)), "java": ((17,), ["java", "-version"], ("openjdk@*", "openjdk"))}
HOMEBREW = Path("/opt/homebrew/opt" if platform.machine() == "arm64" else "/usr/local/opt")
# Settings of the tools themselves. Nothing else of the caller's environment reaches a part.
KEPT = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "JAVA_HOME", "GOROOT",
        "GOPATH", "GOCACHE", "GOMODCACHE", "GOTOOLCHAIN", "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN",
        "DOTNET_ROOT", "NUGET_PACKAGES", "DEVELOPER_DIR", "SDKROOT", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")
# These say where things are, which the versions below already settle.
PLACES = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR")


def room():
    """Free space on the disk, in gigabytes."""
    return shutil.disk_usage(os.getcwd()).free / 10**9


def number(command, path):
    """The version a tool reports, such as (1, 22, 12), or () when it does not answer."""
    program = shutil.which(command[0], path=path)
    if program is None:
        return ()
    done = subprocess.run([program, *command[1:]], capture_output=True, text=True, timeout=60)
    found = re.search(r"\d+(\.\d+)*", done.stdout + done.stderr)
    return tuple(map(int, found[0].split("."))) if found and not done.returncode else ()


def kegs(path, homebrew):
    """Where to find each tool that the PATH lacks or has only in a version that is too old."""
    found = []
    for oldest, command, names in KEGS.values():
        if number(command, path) >= oldest:
            continue
        for name in names:
            places = {number(command, str(keg / "bin")): str(keg / "bin") for keg in homebrew.glob(name)}
            if places and max(places) >= oldest:
                found.append(places[max(places)])
                break
    return found


@cache
def environment():
    """What a part gets of the caller's environment. Nothing changes it while a gate runs."""
    kept = {name: os.environ[name] for name in KEPT if name in os.environ}
    kept["PATH"] = os.pathsep.join([*kegs(kept["PATH"], HOMEBREW), kept["PATH"]])
    return kept


def program(name):
    for candidate in BROWSERS.get(name, (name,)):
        if found := shutil.which(candidate, path=environment()["PATH"]):
            return found
    return None


def version(tool):
    """What the tool says about itself, or None when it is missing or does not work."""
    lines = []
    for name, *args in TOOLS[tool]:
        path = program(name)
        if path is None and tool == "kotlin":
            jars = sorted(Path.home().glob(GRADLE.removeprefix("/")))
            return jars[-1].name if jars else None
        if path is None:
            return None
        try:
            done = subprocess.run([path, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=60, env=environment())
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode:
            return None
        lines.append(done.stdout.decode(errors="replace").strip())
    return "\n".join(lines)


class Machine:
    """Everything outside the project that a result may depend on."""

    def __init__(self, images):
        with ThreadPoolExecutor(16) as pool:
            tools = pool.map(version, TOOLS)
            docker = pool.submit(self.docker) if images else None
            self.versions = dict(zip(TOOLS, tools))
            self.memory = docker.result() if docker else 0
            self.images = dict(zip(images, pool.map(self.image, images))) if self.memory else {}
        self.fetched = set()
        self.identity = {f"{name} version": text for name, text in self.versions.items()}
        self.identity["platform"] = platform.platform()
        settings = environment()
        self.identity.update({f"${name}": settings.get(name) for name in KEPT if name not in PLACES})

    @staticmethod
    def docker():
        """The memory of the Docker server in megabytes, or 0 when none answers."""
        try:
            done = subprocess.run(["docker", "info", "--format", "{{.MemTotal}}"], capture_output=True, text=True, timeout=20)
            return int(done.stdout) >> 20 if done.returncode == 0 else 0
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return 0

    @staticmethod
    def image(name):
        done = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", name], capture_output=True, text=True)
        return done.stdout.strip() if done.returncode == 0 else None

    def fetch(self, image):
        """Fetch a server's image when the first part needs it, and remember that the gate did."""
        if self.image(image) is None:
            done = subprocess.run(["docker", "pull", "-q", image], capture_output=True, text=True, timeout=900)
            if done.returncode:
                raise ValueError(f"{image} cannot be fetched: {(done.stderr.strip().splitlines() or ['no reason given'])[-1]}")
            self.fetched.add(image)

    def tidy(self, image):
        """Give the space of an image back when the disk is getting full, if the gate fetched it."""
        if image in self.fetched and room() < SCARCE:
            subprocess.run(["docker", "image", "rm", image], capture_output=True, timeout=120)
            self.fetched.remove(image)

    def missing(self, needs):
        absent = []
        for need in needs:
            if need.startswith("docker:"):
                if not self.memory:
                    absent.append("docker")
            elif need in PLATFORMS:
                if sys.platform != PLATFORMS[need]:
                    absent.append(need)
            elif self.versions[need] is None:
                absent.append(need)
        return sorted(set(absent))

    def inputs(self, needs):
        found = dict(self.identity)
        for need in needs:
            if need.startswith("docker:"):
                # An image that is not here yet has no identity, so nothing it answered can be stored.
                found[need] = self.images.get(need.removeprefix("docker:"))
        return found


def known(need):
    return need in TOOLS or need in PLATFORMS or bool(re.fullmatch(r"docker:[a-z0-9][\w./:@-]*", need))


def settings(image, own=None):
    """The port, variables, address and memory of a server, from the case or from the table above."""
    name = re.sub(r":[^:/]*$", "", image.split("@")[0])
    port, env, address, memory, *args = SERVERS.get(image) or SERVERS.get(name, (None, {}, None, HEAVY))
    own = own or {}
    port, env, address = own.get("port", port), own.get("env", env), own.get("address", address)
    if port is None or address is None:
        raise ValueError(f"say how to reach {image}: \"server\" needs a port and an address")
    return port, env, address, memory, own.get("args", *args or [[]])


READY = """from contextlib import closing
import re, subprocess, sys, time, urllib.request, urllib.error
from agent import plugged, plugins
from agent.databases import connect
plugins.install(plugins.project())
address, reason = sys.stdin.read(), "no answer"
open_to_all = re.sub("//.*@", "//", address)  # urllib cannot sign in.
until = time.monotonic() + float(sys.argv[1])
while time.monotonic() < until:
    try:
        if sys.argv[2:]:
            done = subprocess.run(sys.argv[2:], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            if done.returncode: raise OSError(done.stderr.strip()[-200:])
        elif address.startswith(("http:", "https:")):
            try:
                urllib.request.urlopen(open_to_all, timeout=5).close()
            except urllib.error.HTTPError as exc:
                if exc.code >= 500: raise
        else:
            with closing(connect(address)) as server:
                server.names()  # Some servers say nothing when a connection opens.
            plugged.finish()
        sys.exit(0)
    except (ValueError, OSError, LookupError, subprocess.TimeoutExpired) as exc:
        reason = type(exc).__name__ + ": " + str(exc)
        time.sleep(0.2)
sys.exit(reason)
"""


@contextmanager
def alone(memory):
    """One large server at a time, also when several checkouts run their gates at once."""
    if memory <= HEAVY:
        yield
        return
    with (Path(gettempdir()) / (PREFIX + "heavy-server.lock")).open("w") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


@contextmanager
def running(command, **options):
    """A program that is stopped at the end, if it still runs."""
    with subprocess.Popen(command, **options) as process:
        try:
            yield process
        finally:
            process.kill()


@contextmanager
def server(image, own, memory, keeper, project, within=180):
    """Start a throwaway server and yield its address once it has answered a real connection."""
    port, env, address, _, args = settings(image, own)
    # It must please every server's rules for a password and need no escaping in an address.
    password = "Rf1-" + token_hex(12)
    env = {name: text.replace("{password}", password) for name, text in env.items()}
    name = PREFIX + token_hex(8)
    keeper.hold("container", name)
    try:
        # A variable named without its value is read from the client's environment, never from a command line.
        named = [part for key in env for part in ("-e", key)]
        started = subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "--memory", f"{memory}m",
                                  "-p", f"127.0.0.1::{port}", *named, image, *args],
                                 env=os.environ | env, capture_output=True, text=True, timeout=900)
        if started.returncode:
            raise ValueError(f"{image} did not start: {started.stderr.strip().splitlines()[-1]}")
        published = subprocess.run(["docker", "port", name, str(port)], capture_output=True, text=True, timeout=30)
        if published.returncode:
            raise ValueError(f"{image} stopped while it was starting")
        address = address.format(password=password, host="127.0.0.1", port=published.stdout.split()[0].rsplit(":", 1)[1],
                                 container=name)
        check = ["docker", "exec", name, *own["ready"]] if own and "ready" in own else []
        with TemporaryFile() as said, TemporaryFile("w+") as asked, TemporaryFile() as problem:
            asked.write(address)
            asked.seek(0)
            # The log ends when the server does.
            with (running(["docker", "logs", "-f", name], stdout=said, stderr=said) as log,
                  running([sys.executable, "-B", "-c", READY, str(within), *check], stdin=asked, stderr=problem, cwd=project) as ready):
                until, stopped = time.monotonic() + within + 60, False
                while ready.poll() is None and not stopped and time.monotonic() < until:
                    time.sleep(0.05)
                    stopped = log.poll() is not None
            if ready.returncode:
                file = said if stopped else problem
                file.seek(0)
                reason = (file.read().decode(errors="replace").strip().splitlines() or ["no reason given"])[-1].replace(password, "***")
                raise ValueError(f"{image} " + ("stopped while it was starting" if stopped else f"was not ready within {within} seconds")
                                 + f": {reason}")
        yield address
    finally:
        remove("container", name)
        keeper.release("container", name)
