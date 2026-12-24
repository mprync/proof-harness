"""Local, per-manifest records of completed exhaustive proofs. No worker commands on disk."""
from collections import Counter
from contextlib import closing, contextmanager
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from struct import Struct
import sys
import time
import zlib

from .manifest import MAX_ROWS, parse, require
from .tracking import TICK, Look, Unsure

# Input fingerprint, check count, the three traces needed to reproduce the receipt, and the length of what else the result said.
RECORD = Struct("<32sQ32s32s32sI")
VERSION = b"proof-harness/checkpoint/v10\0"
BULK = 1024
TIMED = 'the application asked for the time of day. A stored pass does not notice a date that changes an answer: set "clock" to prove that'


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def context():
    # No environment values are persisted. A changed environment costs a rerun.
    return sha256(encode([sys.version, sys.platform, dict(os.environ)])).digest()


def content(path):
    with open(path, "rb") as source:
        return file_digest(source, "sha256").digest()


def location(manifest):
    name = sha256(os.fsencode(manifest.name)).hexdigest()[:24]
    return manifest.parent / ".proof-harness" / (name + ".sqlite3")


def connect(path):
    require(not path.parent.is_symlink() and not path.is_symlink(), "checkpoint cannot be a symlink")
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700, exist_ok=True)
        time.sleep(TICK / 10**9)  # The first proof would find that the project's folder has just changed.
    if path.exists():
        require(path.is_file() and path.stat().st_nlink == 1, "expected a private checkpoint")
    for attempt in range(2):
        db = sqlite3.connect(path, timeout=5)
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            # Retain the writer lock between invalidation and publication.
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("BEGIN EXCLUSIVE")
            db.execute("CREATE TABLE IF NOT EXISTS passes(id TEXT PRIMARY KEY, record BLOB NOT NULL) WITHOUT ROWID")
            return db
        except sqlite3.Error as exc:
            db.close()
            if (attempt or getattr(exc, "sqlite_errorcode", None) not in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT)
                    or any(path.parent.glob(path.name + "-*"))):
                raise
            # Preserve a damaged database for diagnosis. Never replace a live journal.
            path.rename(path.with_suffix(".damaged-" + os.urandom(8).hex()))


@contextmanager
def open_ledger(manifest):
    path = location(manifest)
    try:
        with closing(connect(path)) as db:
            yield db
    except sqlite3.Error as exc:
        raise ValueError(f"checkpoint unavailable at {path}: {exc}") from exc


def invalidate(db, ids):
    db.executemany("DELETE FROM passes WHERE id=?", ((k,) for k in ids))
    # An interrupted or unsuccessful refresh must never uncover an old pass.
    db.commit()


def pack_probes(probes):
    return zlib.compress(encode(probes), 1)


def pack(key, fingerprint, report, notes=None, probes=b""):
    said = {name: value for name, value in (("kept", report.get("kept")), ("notes", notes)) if value}
    said = encode(said) if said else b""
    payload = RECORD.pack(fingerprint, report["checks"], *(
        bytes.fromhex(report[k]) for k in ("worker", "inputs", "observations")), len(said)) + said + probes
    return payload + sha256(VERSION + key.encode() + b"\0" + payload).digest()


def probed(record):
    """What the application asked about its files, beyond the inputs in the manifest, as stored and as read."""
    probes = record[RECORD.size + RECORD.unpack_from(record)[-1]:-32]
    return probes, json.loads(zlib.decompress(probes)) if probes else []


def match(key, record, fingerprint, count, look):
    if not isinstance(record, bytes) or len(record) < RECORD.size + 32:
        return "damaged"
    payload = record[:-32]
    if sha256(VERSION + key.encode() + b"\0" + payload).digest() != record[-32:]:
        return "damaged"
    if payload[:32] != fingerprint:
        return "changed"
    if RECORD.unpack_from(payload)[1] < count:
        return "damaged"
    return "unchanged" if look.settled(*probed(record)) else "changed"


class ResidentPass:
    """One verified full summary. Never persist or exchange filesystem identities."""
    def __init__(self, ledger, result):
        from .project import stamp

        self.database = stamp(location(ledger.project.manifest))
        self.environment = ledger.environment
        self.extra = ledger.extra
        self.tools = ledger.tools
        self.files = ledger.stamps
        self.probes = dict(map(probed, (*ledger.hits.values(), *ledger.writes.values())))
        self.counts = {k: result[k] for k in ("flows", "rows", "checks", "pairs", "kept", "proof_sha256", "notes", "coverage", "sampled")
                       if k in result}

    def reuse(self, ledger):
        from .project import stamp, unchanged

        project = ledger.project
        # The ledger is exclusively locked. Require the complete local POSIX
        # identity, including inode and ctime, on both sides of the check.
        if context() != self.environment or stamp(location(project.manifest)) != self.database:
            return None
        try:
            unchanged(self.extra)
            ledger.verify_tools(self.tools)
            unchanged(self.files)
            project.release_files(expected=self.files)
            ledger.verify_tools(self.tools)
            unchanged(self.extra)
        except (OSError, ValueError):
            return None
        look = Look(project.hashes)
        if not all(look.settled(*item) for item in self.probes.items()):
            return None
        project.guard_manifest()
        require(context() == self.environment, "environment changed during proof")
        n = self.counts["flows"]
        return dict(self.counts, status="pass", full=True, final=True,
                    fallback=False, fresh=False, reports={},
                    checkpoint=dict(executed=0, reused=n, executed_rows=0, executed_checks=0,
                                    reasons={"unchanged":n}))


class Checkpoint:
    def __init__(self, db, project, selected, force):
        self.db = db
        self.project = project
        self.force = force
        self.build_keys = {}
        for key in selected:
            if key in project.build_for:
                self.build_keys.setdefault(project.build_for[key], []).append(key)
        self.hits = {}
        self.misses = {}
        self.writes = {}
        self.reasons = {}
        self.probes = {}
        self.unstored = {}
        self.servers = {}  # What each database server is, or why that is not known.
        if force:
            project.hashes.clear()
        self.look = Look(project.hashes)
        self.ran_rows = self.ran_checks = 0
        self.files = {}
        self.drivers = {}
        self.builds = {}
        self.trees = {}
        self.groups = {}
        self.plans = {}
        self.incompatible = set()
        if force:
            if len(selected) == len(project.flows):
                project.rule_plans.clear()
            invalidate(db, (k for k in selected if k in project.checkpoints))

    def file(self, file):
        name = os.fspath(file)
        if name not in self.files:
            metadata = os.stat(name)
            info = encode([name, os.path.realpath(name), metadata.st_mode])
            if os.name == "posix" and metadata.st_size >= 256 * 1024:
                # The session keeps the hash of a large binary, and a direct call shares it. A new process or a forced
                # request must read the actual bytes.
                try:
                    data = bytes.fromhex(self.look.content(os.path.realpath(name)))
                except Unsure:
                    raise ValueError(f"file changed while hashing: {name}") from None
                self.files[name] = sha256(info + data).digest()
            else:
                self.files[name] = sha256(info + content(name)).digest()
        return self.files[name]

    def inputs(self, paths):
        result = sha256()
        for path in paths:
            result.update(self.file(path))
        return result.digest()

    def layout(self, group, widths):
        previous = self.groups.setdefault(group, widths)
        if previous != widths:
            self.incompatible.add(group)
            return widths
        return previous

    def restore_rule(self, key):
        if self.force or key not in self.project.rule_plans:
            return False
        flow = self.project.flows[key]
        stamp, digest, count, widths, _ = self.project.rule_plans[key]
        if self.stamps[os.path.join(self.project.root, flow["contract"])] != stamp:
            return False
        if "group" in flow:
            self.layout(flow["group"], widths)
        self.project.proof[key] = digest, count, None
        return True

    def inventory(self):
        from .project import _run_engine

        project = self.project
        if (self.force or len(project.proof) < BULK or project.rule_plans
                or not self.db.execute("SELECT 1 FROM passes LIMIT 1").fetchone()):
            return False
        # Start a new project from content, never from the last session's timestamps.
        keys = list(project.proof)
        for start in range(0, len(keys), 4096):
            batch = keys[start:start+4096]
            paths = [project.flows[k]["contract"] for k in batch]
            process = _run_engine([project.engine, "inventory"], project.root, encode(paths))
            data = parse(process.stdout)
            require(process.returncode == 0, data.get("reason", "inventory failed"))
            items = data.get("contracts")
            require(set(data) == {"contracts"} and isinstance(items, list) and len(items) == len(batch),
                    "incomplete contract inventory")
            for key, path, item in zip(batch, paths, items):
                require(isinstance(item, dict) and set(item) == {"path","rows","inputs","outputs","contract"}
                        and item["path"] == path and (item["rows"] is None or type(item["rows"]) is int
                                                       and 0 < item["rows"] <= MAX_ROWS)
                        and isinstance(item["contract"], str) and re.fullmatch("[0-9a-f]{64}", item["contract"])
                        and all(type(item[k]) is int and 1 <= item[k] <= 256 for k in ("inputs","outputs")),
                        f"invalid contract inventory for {key}")
                digest, count = item["contract"], item["rows"]
                if count is None:
                    return False  # The reader names the input that cannot be exhausted.
                project.proof[key] = digest, count, None
                self.note_rule(key, None, digest, count, (item["inputs"], item["outputs"]))
        return True

    def note_rule(self, key, text, digest, count, widths=None):
        from .project import shape
        flow = self.project.flows[key]
        if widths is None and ("group" in flow or "hook" in flow):
            layout = shape(text)
            widths = layout.inputs, len(layout.outputs)
        if "group" in flow:
            widths = self.layout(flow["group"], widths)
        if os.name == "posix" and key in self.project.checkpoints:
            stamp = self.stamps[os.path.join(self.project.root, flow["contract"])]
            self.plans[key] = stamp, digest, count, widths, sha256(encode(flow)).digest()

    def hook_identity(self, task):
        # The generated caller depends on the application, toolchain and context.
        # What the caller was told about its rules is checked separately by the build planner.
        if all(k in self.project.checkpoints for k in self.build_keys[task]):
            return self.base.digest(), self.builds[task]

    def fingerprint(self, key):
        project = self.project
        flow = project.flows[key]
        task = project.build_for.get(key)
        state = self.base.copy()
        plan = self.plans.get(key) or project.rule_plans.get(key)
        state.update(plan[4] if plan else sha256(encode(flow)).digest())
        state.update(bytes.fromhex(project.proof[key][0]))
        state.update(project.proof[key][1].to_bytes(8, "little"))
        if task:
            state.update(self.builds[task])
        else:
            state.update(self.inputs(project.root / n for n in flow.get("sources", ())))
            for name in flow.get("trees", ()):
                if name not in self.trees:
                    files = project.trees.active[name][0]
                    self.trees[name] = self.inputs(project.root / n for n in sorted(files))
                state.update(self.trees[name])
        # A group has identical commands, watches, call plans and working directories.
        group = flow.get("group")
        if group is None:
            state.update(self.inputs(project.worker_files(flow, self.programs)))
        else:
            if group not in self.drivers:
                self.drivers[group] = self.inputs(project.worker_files(flow, self.programs))
            state.update(self.drivers[group])
        if server := project.server(flow):
            state.update(self.server(server)[0])
        return state.digest()

    def server(self, spec, again=False):
        """The digest of what a server is, and why that is not known. Then the digest never matches another."""
        from .databases import identity

        place = encode({name: spec.get(name) for name in ("server", "engine", "remote", "whole")})
        if again or place not in self.servers:
            try:
                found = sha256(encode(identity(spec))).digest(), None
            except ValueError as exc:
                found = os.urandom(32), str(exc)
            if again:
                return found
            self.servers[place] = found
        return self.servers[place]

    def build_files(self, task):
        from .project import worker_program
        cwd, command = task
        folder = self.project.root / cwd
        yield worker_program(folder, command[0])
        for name in command[1:]:
            candidate = folder / name
            if candidate.is_file():
                yield str(candidate)

    def verify_tools(self, tools):
        for task, files in tools.items():
            require(tuple(self.build_files(task)) == files, "build command changed during proof")

    def start(self):
        from .project import snapshot

        project = self.project
        folder = Path(__file__).resolve().parent
        self.tools = {t: tuple(self.build_files(t)) for t, keys in self.build_keys.items()
                      if not project.checkpoints.isdisjoint(keys)}
        self.extra = snapshot([sys.executable, __file__, folder/"project.py", folder/"manifest.py",
                               folder/"trees.py", folder/"tracking.py", folder/"hook_sources.py", folder.parent/"ph"])
        self.environment = context()
        self.programs = {}
        base = sha256(VERSION + self.environment + os.fsencode(project.manifest) + b"\0")
        base.update(project.engine_hash[1])
        base.update(self.inputs(self.extra))
        base.update(self.inputs(project.root / name for name in sorted(project.shared - {project.manifest.name})))
        self.base = base
        for task, tools in self.tools.items():
            self.extra.update(snapshot(tools))
            sources = self.inputs(project.root/n for n in sorted(project.build_sources(task)))
            self.builds[task] = project.manifest_hash + self.inputs(tools) + sources

    def lookup(self, key):
        fingerprint = self.fingerprint(key)
        saved = None if self.force else self.db.execute(
            "SELECT record FROM passes WHERE id=?", (key,)).fetchone()
        reason = self.force or (match(key, saved[0], fingerprint, self.project.proof[key][1], self.look) if saved else "new")
        return fingerprint, saved, reason

    def restore_build(self, task):
        from .project import snapshot

        keys = self.build_keys[task]
        if self.force or any(k not in self.project.checkpoints for k in keys):
            return None
        # Check products before deciding to skip a compiler. A rebuilt product
        # can have identical bytes, so discard any pre-build misses first.
        invalid, restored = [], {}
        try:
            workers = {}
            for key in keys:
                flow = self.project.flows[key]
                workers.setdefault(flow.get("group", (key,)), flow)
            files = snapshot(p for flow in workers.values() for p in self.project.worker_files(flow, self.programs))
            for key in keys:
                _, saved, reason = self.lookup(key)
                if reason == "unchanged":
                    restored[key] = saved[0]
                else:
                    invalid.append(key)
                    self.reasons[key] = reason
            if not invalid:
                # The ledger stays locked and the project rechecks all products before and after execution.
                self.hits.update(restored)
                return files, self.programs
        except FileNotFoundError:
            invalid = keys
        finally:
            self.files.clear()
            self.look = Look(self.project.hashes)
            self.drivers.clear()
            self.programs = {}
        invalidate(self.db, invalid)
        return None

    def plan(self, selected):
        project = self.project
        expired = []
        for key in selected:
            if key in self.hits:
                self.reasons[key] = "unchanged"
                continue
            if not project.flows[key].get("checkpoint"):
                self.reasons[key] = "always"
                continue
            fingerprint, saved, reason = self.lookup(key)
            # A build miss already removed the old record before launching the compiler.
            self.reasons.setdefault(key, reason)
            if reason == "unchanged":
                self.hits[key] = saved[0]
            else:
                self.misses[key] = fingerprint
                if saved:
                    expired.append(key)
        if expired:
            invalidate(self.db, expired)
        project.bind_workers(self.programs)

    def previous(self, key):
        rule, rows, _ = self.project.proof[key]
        _, checks, worker, inputs, observations, size = RECORD.unpack_from(self.hits[key])
        said = self.hits[key][RECORD.size:RECORD.size + size]
        return dict(status="pass", final=True, reused=True, contract=rule, worker=worker.hex(),
                    inputs=inputs.hex(), observations=observations.hex(), rows=rows, checks=checks,
                    **(json.loads(said) if said else {}))

    def observe(self, key, report, notes=None):
        self.ran_rows += report["executed"]
        self.ran_checks += report["checks"]
        fingerprint = self.misses.pop(key, None)
        if not fingerprint or report["status"] != "pass":
            return
        if "schedules" in report:
            self.unstored.setdefault(key, "its schedules run every time")
        elif key in self.probes:
            self.writes[key] = pack(key, fingerprint, report, notes, self.probes.pop(key))
        else:
            self.unstored.setdefault(key, "Proof Harness did not follow it")

    def follow(self, keys, launches):
        """Keep what the answers of these flows came from, or why that is not known."""
        if not keys:
            return
        flow = self.project.flows[keys[0]]
        try:
            found = launches.last.answers(self.project, flow)
        except Unsure as exc:
            self.unstored.update(dict.fromkeys(keys, str(exc)))
        else:
            self.probes.update(dict.fromkeys(keys, pack_probes(found)))
            if launches.last.timed:
                for key in keys:
                    self.project.noted.setdefault(key, {})[TIMED] = True

    def same_servers(self):
        """Keep no pass whose server cannot be described, or was not the same all the time."""
        now = {}
        for key in list(self.writes):
            if spec := self.project.server(self.project.flows[key]):
                digest, reason = self.server(spec)
                if not reason and now.setdefault(digest, self.server(spec, again=True)[0]) != digest:
                    reason = "its database server changed while the proof ran"
                if reason:
                    self.unstored[key] = reason
                    del self.writes[key]

    def finish(self, result):
        from .project import unchanged

        unchanged(self.extra)
        self.verify_tools(self.tools)
        require(self.environment == context(), "environment changed during proof")
        self.same_servers()
        if result["status"] != "error":
            if result["full"]:
                obsolete = [k for k, in self.db.execute("SELECT id FROM passes")
                            if k not in self.project.flows or not self.project.flows[k].get("checkpoint")]
                if obsolete:
                    invalidate(self.db, obsolete)
            self.db.executemany("INSERT OR REPLACE INTO passes VALUES(?,?)", self.writes.items())
            self.db.commit()
            self.project.rule_plans.update(self.plans)
        result["fresh"] = not self.hits
        result["checkpoint"] = dict(executed=len(self.reasons)-len(self.hits), reused=len(self.hits),
                                    executed_rows=self.ran_rows, executed_checks=self.ran_checks,
                                    reasons=dict(Counter(self.reasons.values())))
        if self.unstored:
            result["checkpoint"]["unstored"] = dict(self.unstored)
        for key, report in result["reports"].items():
            report["checkpoint"] = self.reasons[key]
