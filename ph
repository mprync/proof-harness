#!/usr/bin/env python3
"""Run the locked source build or an explicitly packaged engine from the caller's directory."""
from contextlib import ExitStack, contextmanager
from functools import cache
import json
import os
from pathlib import Path
from stat import S_ISREG
import subprocess
import sys


PACKAGED = False


def listed(folder):
    """The entries of a folder, or none when there is no folder."""
    try:
        with os.scandir(folder) as entries:
            return list(entries)
    except (FileNotFoundError, NotADirectoryError):
        return []


def plugin_files(folder):
    # Plain names, because every start walks this and path objects cost more than the walk.
    for entry in listed(HERE / folder):
        name = f"{folder}/{entry.name}"
        if entry.name == "__pycache__":
            continue
        if entry.is_dir(follow_symlinks=False):
            yield from plugin_files(name)
        elif entry.name != ".DS_Store" and entry.is_file():
            yield name


# Every database engine is a file of its own, so adding one changes no list.
HERE = Path(__file__).resolve().parent
ENGINES = tuple(sorted([f"agent/{e.name}" for e in listed(HERE / "agent") if e.name.startswith("db_") and e.name.endswith(".py")]
                       + [f"agent/products/{e.name}" for e in listed(HERE / "agent/products") if e.name.endswith(".json")]))
PLUGINS = tuple(sorted(plugin_files("plugins")))
RUNTIME = ("ph", "engine/proof-harness", "agent/__init__.py", "agent/manifest.py",
           "agent/project.py", "agent/checkpoint.py", "agent/tracking.py", "agent/trees.py", "agent/mcp_server.py", "agent/http_steps.py", "agent/client.py",
           "agent/observe.py", "agent/outside.py", "agent/services.py", "agent/watch.py", "agent/clock.py", "engine/clock", "agent/folders.py",
           "agent/databases.py", "agent/load.py", "agent/engines.py", *ENGINES, "agent/together.py", "agent/callers.py", "agent/inside.py", "agent/steps.py",
           "agent/call.cjs", "agent/call.py", "agent/caller.py", "agent/kept.py", "agent/kept.cjs", "agent/kept.rb",
           "agent/branches.py", "agent/branches.cjs", "agent/branches.rb", "agent/inputs.py",
           "agent/schedules.py", "agent/awaits.py", "agent/schedules.rb", "agent/schedules.cjs", "agent/call.rb", "agent/hooks.py", "agent/hook_sources.py",
           "agent/challenge.py", "agent/mutate.py", "agent/plugins.py", "agent/plugged.py", "agent/step_plugin.py",
           "agent/plugin/__init__.py", "agent/plugin/command.py", "agent/plugin/checks.py", "agent/plugin/fetch.py",
           *(f"agent/adopt/{name}" for name in ("__init__.py", "adoption.py", "brief.py", "command.py", "examples.json", "functions.py",
                                                "judge.py", "plan.py", "reading.py", "runners.py", "server.py", "settle.py", "store.py", "suites.py", "survey.py", "traffic.py",
                                                "watch/private.json", "watch/proof_harness_stops.py", "watch/proof_harness_stops.rb", "watch/proof_harness_watch.py", "watch/sitecustomize.py", "watch/watch.cjs", "watch/watch.rb")),
           "benchmark/__init__.py", "benchmark/cases.py", "benchmark/needs.py", "benchmark/keeper.py", "proof.lock", *PLUGINS,
           "agent/browser/__init__.py", "agent/browser/pages.py", "agent/browser/case.py", "agent/browser/chrome.py",
           "agent/browser/firefox.py", "agent/browser/transport.py", "agent/browser/gallery.py", "agent/browser/picture.py",
           "agent/browser/audit.py", "agent/browser/audit.js", "agent/browser/tools.js", "agent/browser/watch.js",
           "agent/hook.cs.in", "agent/hook.go.in", "agent/threads.c.in", "agent/threads.go.in", "agent/threads.swift.in", "agent/threads.java.in", "agent/threads.rs.in", "agent/threads.cs.in", "agent/points.cs.in", "agent/points.go.in", "agent/points-9.java.in", "agent/points-24.java.in", "agent/hook.rs.in", "agent/hook.java.in",
           "agent/hook.c.in", "agent/hook.cpp.in", "agent/hook.swift.in")
CACHES = "agent/__pycache__", "agent/browser/__pycache__", "agent/plugin/__pycache__", "agent/adopt/__pycache__", "agent/adopt/watch/__pycache__"


def bundle_index(root):
    from hashlib import sha256

    # A release also holds its modules' bytecode, which Python checks against the source again.
    stored = [f"{folder}/{entry.name}" for folder in CACHES for entry in listed(root / folder)]
    base, files = f"{root}{os.sep}", {}
    for name in (*RUNTIME, *stored):
        path = base + name
        try:
            regular = S_ISREG(os.lstat(path).st_mode)  # A link is not a regular file.
        except OSError:
            regular = False
        if not regular:
            raise ValueError(f"missing or invalid bundle file: {name}")
        with open(path, "rb", buffering=0) as source:
            files[name] = sha256(source.read()).hexdigest()
    return (json.dumps({"files": files}, indent=2, sort_keys=True) + "\n").encode()


@cache
def bundled_engine():
    # Verify the fixed inventory before importing any project modules.
    root = Path(__file__).resolve().parent
    directories = {""}
    for name in RUNTIME:
        parts = name.split("/")[:-1]
        directories.update("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))
    allowed = {*RUNTIME, *directories, "bundle.json", *CACHES}
    for subdir in sorted(directories, key=lambda name: (name.count("/"), name != "")):
        with os.scandir(root / subdir) as entries:
            for entry in entries:
                name = f"{subdir}/{entry.name}" if subdir else entry.name
                if entry.is_symlink() or name not in allowed:
                    raise ValueError(f"unexpected bundle entry: {root / name}")
    index = root / "bundle.json"
    if not index.is_file() or index.read_bytes() != bundle_index(root):
        raise ValueError("bundle is incomplete or changed")
    engine = root / "engine/proof-harness"
    if not os.access(engine, os.X_OK):
        raise ValueError("bundled engine is not executable")
    return str(engine)


def build():
    if PACKAGED:
        return bundled_engine()
    from agent.project import _Child, cancellation

    # Packaging and MCP also call build() without entering the CLI.
    with cancellation(), _Child(
        ["cargo", "build", "--release", "--locked", "-p", "proof-harness", "-p", "proof-harness-clock",
         "--message-format=json-render-diagnostics"],
        cwd=Path(__file__).resolve().parent, build=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=os.name == "posix",
    ) as proc:
        stdout, _ = proc.communicate()
    if proc.returncode:
        raise SystemExit(proc.returncode)
    for line in stdout.splitlines():
        item = json.loads(line)
        if (item["reason"] == "compiler-artifact" and item.get("executable")
                and item["target"]["name"] == "proof-harness"):
            return item["executable"]
    raise SystemExit("Cargo did not report a Proof Harness executable")


@contextmanager
def alone():
    """Let one launcher at a time build and take the engine. Cargo replaces the file, and its own lock ends with it."""
    from agent.project import cancellation

    with cancellation():
        if PACKAGED or os.name != "posix":
            yield
            return
        import fcntl
        folder = Path(__file__).resolve().parent / os.environ.get("CARGO_TARGET_DIR", "")
        folder.mkdir(parents=True, exist_ok=True)
        held = os.open(folder, os.O_RDONLY)
        try:
            fcntl.flock(held, fcntl.LOCK_EX)
            yield
        finally:
            os.close(held)


@contextmanager
def session_engine():
    from agent.project import cancellation, nearby

    with cancellation(), ExitStack() as cleanup:
        with alone():
            engine = build()
            if not PACKAGED:
                import shutil
                directory = cleanup.enter_context(nearby(engine))
                keep_clock(engine, directory)
                engine = shutil.copy(engine, directory)
        yield engine


def keep_clock(source, directory):
    """Link this session to a copy of the clock library named by its content, which Cargo never replaces."""
    from hashlib import sha256
    from agent.project import clock_library

    data = Path(clock_library(source)).read_bytes()
    kept = Path(source).with_name(f"clock-{sha256(data).hexdigest()[:16]}").resolve()
    if not kept.exists():
        (directory / "new").write_bytes(data)
        try:
            os.link(directory / "new", kept)
        except FileExistsError:
            pass  # Another session has just made the same copy.
        # Another session would take the end of this name for a change of the library.
        (directory / "new").unlink()
    (directory / "clock").symlink_to(kept)


def check_error(reason):
    print(json.dumps({"status": "error", "reason": str(reason)}, separators=(",", ":")))
    return 2


def validate_checkpoint(reply, enabled, fresh):
    cp = reply.get("checkpoint")
    keys = ("executed", "reused", "executed_rows", "executed_checks")
    if not isinstance(cp, dict) or not all(type(cp.get(k)) is int for k in keys):
        raise ValueError("missing proof checkpoint counters")
    ran, reused, rows, checks = (cp[k] for k in keys)
    reasons = cp.get("reasons")
    allowed = {"new", "changed", "damaged", "unchanged", "forced", "always"}
    if (not isinstance(reasons, dict) or not reasons.keys() <= allowed
            or not all(type(n) is int and n > 0 for n in reasons.values())
            or sum(reasons.values()) != reply["flows"]
            or reasons.get("unchanged", 0) != reused
            or reasons.get("always", 0) != reply["flows"] - enabled
            or reasons.get("forced", 0) != (enabled if fresh else 0)
            or reply.get("fresh") is not (reused == 0)
            or ran + reused != reply["flows"]):
        raise ValueError("inconsistent proof checkpoint")
    unstored = cp.get("unstored", {})
    if (not isinstance(unstored, dict) or len(unstored) > ran
            or not all(isinstance(text, str) and text for item in unstored.items() for text in item)):
        raise ValueError("inconsistent proof checkpoint")
    for flows, covered, observed in ((ran, rows, checks),
                                     (reused, reply["rows"]-rows, reply["checks"]-checks)):
        if not 0 <= flows <= covered <= observed or (flows == 0 and covered):
            raise ValueError("inconsistent proof checkpoint totals")


def check(args, op="check"):
    try:
        if op == "prove" and args[:1] == ["--approve"]:
            args = args[1:]
            os.environ["PROOF_HARNESS_APPROVE"] = "1"
        if not args:
            raise ValueError(f"usage: ph {op} MANIFEST")
        direct = op == "prove" and len(args) >= 2 and args[1] in ("--call", "--hook", "--jsonl", "--json-batch", "--http")
        fresh = op == "prove" and not direct and "--fresh" in args
        if fresh:
            args = list(args)
            args.remove("--fresh")
        if (not direct and len(args) != 1) or args[0].startswith("--"):
            raise ValueError(f"usage: ph {op} MANIFEST" + (" [--fresh]" if op == "prove" else ""))
        with session_engine() as engine, ExitStack() as cleanup:
            from agent.project import Project, close
            if direct:
                from agent.manifest import single
                contract = Path(args[0])
                from agent.project import scratch
                folder = cleanup.enter_context(scratch()) if args[1] == "--hook" else None
                project = Project(engine, contract, inline=single(contract, *args[1:]), hook_dir=folder)
            else:
                project = Project(engine, Path(args[0]))
            try:
                request = {"op": op, "summary": True}
                if fresh:
                    request["fresh"] = True
                reply = project.dispatch(request)
            finally:
                for host in project.hosts.values():
                    cleanup.callback(close, host)
        status = reply["status"]
        if status != "error" and (status not in ("pass", "fail") or
                                  reply.get("full") is not True or reply.get("final") is not True):
            raise ValueError("incomplete project verification")
        measured = reply.get("measured") and reply.get("machine") and "measured"
        if op == "check" and status == "pass" and reply.get("coverage") != (measured or "sampled"):
            raise ValueError("a check covers only a sample")
        if op == "prove" and status == "pass":
            digest = reply.get("proof_sha256")
            # Only what callers do to each other may be a sample when every row ran, and the result says why.
            sampled = reply.get("sampled") and ("schedules" in reply or "notes" in reply) and "sampled"
            weaker = digest is None and (measured or sampled)
            if (reply.get("coverage") != (weaker or "exhaustive") or reply.get("reports") != {}
                    or not weaker and (not isinstance(digest, str) or len(digest) != 64
                                        or any(c not in "0123456789abcdef" for c in digest))
                    or not all(type(reply.get(k)) is int for k in ("flows", "rows", "checks"))
                    or not 0 < reply["flows"] <= reply["rows"] <= reply["checks"]
                    or reply["flows"] != len(project.flows)):
                raise ValueError("incomplete exhaustive verification")
            if project.checkpoints or "checkpoint" in reply or "fresh" in reply:
                validate_checkpoint(reply, len(project.checkpoints), fresh)
        if direct:
            reply.update(scope="rule", full=False)
        code = {"pass": 0, "fail": 1, "error": 2}[status]
        line = json.dumps(reply, separators=(",", ":"), allow_nan=False)
    except (Exception, SystemExit) as exc:
        # build() raises SystemExit, whose code must never signal a mismatch.
        return check_error(f"engine build failed ({exc})" if isinstance(exc, SystemExit) else exc)
    print(line)
    return code


def adopt(args):
    from agent.adopt.command import main
    return main(args, session_engine)


def challenge(args):
    try:
        from agent.challenge import challenge as run, options
        manifest, raw, *settings = options(args)
        with session_engine() as engine:
            reply = run(engine, manifest, raw, *settings)
        line = json.dumps(reply, separators=(",", ":"))
    except (Exception, SystemExit) as exc:
        return check_error(f"engine build failed ({exc})" if isinstance(exc, SystemExit) else exc)
    print(line)
    return {"pass": 0, "fail": 1, "error": 2}[reply["status"]]


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    if PACKAGED:
        sys.pycache_prefix = None
    elif sys.pycache_prefix or (Path(__file__).resolve().parent / "agent/__pycache__").exists():
        sys.pycache_prefix = str(Path(__file__).resolve())
    args = sys.argv[1:]
    if sys.version_info < (3, 11):
        reason = "Proof Harness needs Python 3.11+"
        raise SystemExit(check_error(reason) if args and args[0] in ("check", "prove", "challenge", "adopt") else reason)
    if not args or args in (["--help"], ["-h"], ["prove", "--help"]):
        print("""Proof Harness
  prove RULE.rf --call MODULE:EXPORT
  prove RULE.rf --call MODULE:INIT:METHOD
  prove RULE.rf --hook PROJECT:METHOD
  prove RULE.rf --hook LIBRARY.csproj:TYPE.METHOD
  prove RULE.rf --hook FILE:FACTORY:METHOD
  prove RULE.rf --hook CLASSES[,JAR]...:TYPE.METHOD
  prove RULE.rf --jsonl PROGRAM [ARGS...]
  prove RULE.rf --json-batch PROGRAM [ARGS...]
  prove RULE.rf --http SCENARIO PROGRAM [ARGS...]
  prove MANIFEST [--fresh]    Prove every declared input
  prove --approve ...         Also save the pictures that a scenario's look steps draw, for you to look at
  check MANIFEST              Check the declared sample
  challenge MANIFEST|RULE.rf  Plant small bugs in a copy of the source and list those no rule notices
                              [--source FILE]... [--limit N] [--jobs N] [--call MODULE:EXPORT | ...]
  adopt [--tests COMMAND...]  Plan how the tests of the product in this folder move to rules, one piece at a time
  adopt next|check|question|answer|leave|tests|status
  plugin new NAME PART        Start a plugin: a database, service, step or language of your own
  plugin check [PLUGIN]       Run the checks that every plugin has to pass, and its own cases
  plugin add SOURCE           Install a plugin from a folder, an archive or a Git address
  plugin list                 Show the plugins that rules here can use
  project MANIFEST            Open a resident JSON session
  exchange RULE.rf            Verify an external runner's observations
  inspect RULE.rf             Show the compiled rule""")
        print("  --hook builds a private caller for a .csproj, .go, .java, .rs, .c, .cpp or .swift file,")
        print("  a Cargo.toml library, or built Java and Kotlin classes.")
        if not PACKAGED:
            print("  gate [--help]               Check every capability of Proof Harness itself")
            print("  bench [--help]              Measure the packaged release or audit a report")
        print("  help                        List all native commands")
        raise SystemExit(0)
    if PACKAGED:
        try:
            bundled_engine()  # Nothing else in the release runs before this.
        except (OSError, ValueError) as exc:
            raise SystemExit(check_error(exc))
    if args[0] in ("check", "prove"):
        raise SystemExit(check(args[1:], args[0]))
    if args[0] == "challenge":
        raise SystemExit(challenge(args[1:]))
    if args[0] == "adopt":
        raise SystemExit(adopt(args[1:]))
    if args[0] == "plugin":
        from agent.plugin.command import main
        raise SystemExit(main(args[1:], Path(__file__).resolve()))
    if args[0] == "gate" and not PACKAGED:
        from benchmark.gate import main
        raise SystemExit(main(args[1:]))
    if args[0] == "bench" and not PACKAGED:
        from benchmark.bench import main
        raise SystemExit(main(args[1:]))
    if args[:1] == ["project"] and len(args) != 2:
        raise SystemExit("usage: ph project MANIFEST")
    try:
        if args[:1] == ["project"]:
            with session_engine() as engine:
                from agent.project import serve
                raise SystemExit(serve(engine, Path(args[1])))
        with alone():
            engine = build()
            os.execv(engine, [engine, *args])
    except (OSError, ValueError) as exc:
        raise SystemExit(check_error(exc))
