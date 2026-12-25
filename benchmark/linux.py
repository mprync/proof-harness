"""The same tests on Linux: Debian and Alpine, and Debian on an emulated x86-64 processor.

The engine and its clock library are compiled here, linked with the libraries of the container's image, and tested in
throwaway containers without a network. A test that a container skips is an error, unless it needs a tool that the
image leaves out on purpose. This machine runs those tests itself.
"""
from dataclasses import dataclass
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import shutil
import subprocess
import tarfile

from . import report
from .keeper import PREFIX, remove

DEBIAN = "node:24-trixie-slim@sha256:fc3d17e5f2086c620cceb5410af6a7b1e44e6e3079865fbd991101784c896fe6"
ALPINE = "alpine:3@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e"
FILE = "benchmark/linux.Dockerfile"
PART = Path("/part")
MEMORY = 500  # Megabytes for one container.
# Everything that a linker takes from the image.
LIBRARIES = r"""find -L $(ls -d lib lib64 usr/lib 2>/dev/null) -type f \( -name '*crt*.o' -o -name 'crt*.o' -o -name 'ld-*' -o -name 'libgcc*' \
    -o -name 'libc.*' -o -name 'libc_nonshared.a' -o -name 'libm.*' -o -name 'libm-*' -o -name 'libmvec*' \
    -o -name 'libdl*' -o -name 'libpthread*' -o -name 'librt*' -o -name 'libutil*' \) | tar -chf - -T -"""
# The applications must not see the project through a shared folder, which keeps other times and numbers of files.
START = f'mkdir /gate && cp -R {PART}/project /gate/ && cp {PART}/cargo /usr/local/bin/ && cd /gate/project && exec python3 -B benchmark/unit.py "$@" < /dev/null'
# What depends on the system, directly or through a language. An emulated processor runs only this, because it is five
# times slower.
OWN = ("agent/test_clock.py", "agent/test_direct.py", "agent/test_memory.py", "agent/test_outside.py",
       *(f"engine/test/check{name}.py" for name in ("", "_batch", "_cancel", "_deadline", "_exchange", "_inventory", "_json",
                                                    "_layout", "_overlap", "_stale", "_threads")))
# Rosetta emulates no ptrace, so it cannot move time.
TRACED = "agent/test_late.py", "agent/test_waits.py"
LANGUAGES = "agent/test_late_languages.py", "agent/test_threads_languages.py"
TESTS = (*OWN, *TRACED, "benchmark/test_keeper.py", *(f"agent/test_{name}.py" for name in (
    "beside", "call", "callers", "cancel", "challenge", "checkpoint", "http", "kept", "load", "object", "once", "project", "prove",
    "python_reload", "replay", "rich", "schedules", "shared", "state", "threads", "together", "values")))
LEFT_OUT = re.compile("requires (Go|a JDK|Java|Kotlin|Swift|rustc|Rust|Cargo|.NET SDK|macOS)|only macOS|Go and clang|this Ruby has BigDecimal|Apple's emulator")


@dataclass(frozen=True)
class System:
    platform: str
    base: str
    target: str   # As Rust names it, and as the C compiler does.
    triple: str
    image: str
    tests: tuple = TESTS
    without: tuple = ()  # Classes that cannot run there.
    stage: str = "usual"  # In the file that builds the image.
    engine: str = ""  # The system that has the same C library, whose engine it runs.


SYSTEMS = {
    "linux": System("linux/arm64", DEBIAN, "aarch64-unknown-linux-gnu", "aarch64-linux-gnu", "proof-harness-gate-linux"),
    "linux x86-64": System("linux/amd64", DEBIAN, "x86_64-unknown-linux-gnu", "x86_64-linux-gnu", "proof-harness-gate-x86-64", OWN),
    "alpine": System("linux/arm64", ALPINE, "aarch64-unknown-linux-musl", "aarch64-alpine-linux-musl", "proof-harness-gate-alpine",
                     without=("agent.test_threads.Compiled",)),  # musl has no race detector.
    "linux languages": System("linux/arm64", DEBIAN, "aarch64-unknown-linux-gnu", "aarch64-linux-gnu", "proof-harness-gate-languages",
                              LANGUAGES, stage="languages", engine="linux"),
}


def docker(place, *command, input=""):
    code, out, err = place.run(["docker", *command], cwd=place.tree, within=900, input=input)
    if code:
        raise ValueError(f"docker {command[0]}: {(err.strip().splitlines() or [f'exit {code}'])[-1]}")
    return out.strip()


def picture(place, system):
    """Build the image. Docker does nothing if it has one from the same file. What names it."""
    docker(place, "build", "-q", "--platform", system.platform, "--target", system.stage, "--build-arg", f"BASE={system.base}",
           "-t", system.image, "-", input=(place.tree / FILE).read_text())
    return docker(place, "image", "inspect", "--format", "{{.Id}}", system.image)


def libraries(place, system):
    """A folder with the image's own C library. Its name changes with the image, so Cargo links again."""
    identity = picture(place, system)
    folder = place.tree.parent / "linux" / f"{system.target}-{sha256((identity + LIBRARIES).encode()).hexdigest()[:12]}"
    if not folder.exists():
        for old in folder.parent.glob(f"{system.target}-*"):
            shutil.rmtree(old)
        done = subprocess.run(["docker", "run", "--rm", "--platform", system.platform, "--network", "none", system.image,
                               "sh", "-c", LIBRARIES], capture_output=True, timeout=300)
        if done.returncode:
            raise ValueError(f"the C library of {system.image} cannot be read: {done.stderr.decode(errors='replace').strip()}")
        part = folder.with_name(f"part-{system.target}")
        shutil.rmtree(part, ignore_errors=True)
        with tarfile.open(fileobj=io.BytesIO(done.stdout)) as archive:
            archive.extractall(part, filter="data")
        part.rename(folder)
    return folder


def build(place, system):
    """The engine and the clock library for this system."""
    code, out, err = place.run(["rustc", "--print", "target-libdir", "--target", system.target], cwd=place.tree, within=60)
    if code or not os.path.isdir(out.strip()):
        raise LookupError(f"needs the Rust target: rustup target add {system.target}")
    root = libraries(place, system)
    code, tools, _ = place.run(["rustc", "--print", "sysroot"], cwd=place.tree, within=60)
    found = list(Path(tools.strip()).glob("lib/rustlib/*/bin/gcc-ld/ld.lld"))
    if not found:
        raise LookupError("needs the linker that rustup installs with Rust")
    flags = [f"-Clink-arg=--target={system.triple}", f"-Clink-arg=--sysroot={root}", f"-Clink-arg=-fuse-ld={found[0]}"]
    if "musl" in system.target:
        flags += ["-Ctarget-feature=-crt-static", "-Clink-self-contained=no"]
    variable = "CARGO_TARGET_" + system.target.upper().replace("-", "_") + "_LINKER"
    with place.gate.compiled(f"{system.target}/release", *flags) as same:
        code, _, err = (0, "", "") if same else place.run(
            ["cargo", "build", "--release", "--locked", "--target", system.target, "-p", "proof-harness", "-p", "proof-harness-clock"],
            cwd=place.tree, within=1200, env={variable: "clang", "CARGO_ENCODED_RUSTFLAGS": "\x1f".join(flags)})
        if code:
            raise ValueError(f"the engine does not build for {system.target}:\n{err.strip()[-3000:]}")
    return place.tree / "target" / system.target / "release"


def verdict(code, out, err):
    """The result of benchmark/unit.py. The image has every tool that a test may use, apart from those in LEFT_OUT."""
    try:
        reply = json.loads(out.splitlines()[-1])
    except (IndexError, ValueError):
        return dict(status="error", reason=(err.strip().splitlines() or [f"exit {code}"])[-1], output=err)
    lost = {reason for reason in reply["skipped"].values() if not LEFT_OUT.search(reason)}
    if reply["failed"] or lost:
        return dict(status="fail", output=err, reason=", ".join(
            [report.failures(reply["failed"])] * bool(reply["failed"]) + [f"skipped: {reason}" for reason in sorted(lost)]))
    return dict(status="pass", counts=f"{len(reply['ran'])} tests", system="linux", ran=reply["ran"], skipped=reply["skipped"])


def unit(name, command):
    """Run benchmark/unit.py with these arguments in a container of this system."""
    system = SYSTEMS[name]
    other = system.engine or name

    def work(place):
        try:
            built = place.gate.once(other, lambda: build(place, SYSTEMS[other]))
            if other != name:
                place.gate.once(name, lambda: picture(place, system))
        except LookupError as exc:
            return dict(status="missing", reason=str(exc))
        target = place.project / "target/release"
        target.mkdir(parents=True)
        for file in "proof-harness", "libproof_harness_clock.so":
            shutil.copy(built / file, target)
        shutil.copy(place.gate.bin / "cargo", place.folder)  # It answers with the engine above.
        container = PREFIX + token_hex(8)
        place.gate.keeper.hold("container", container)
        try:
            code, out, err = place.run(
                ["docker", "run", "--rm", "--init", "--name", container, "--platform", system.platform, "--network", "none",
                 "--memory", f"{MEMORY}m", "-v", f"{place.folder}:{PART}", "-e", "PROOF_HARNESS_BIN=/gate/project/target/release/proof-harness",
                 "-e", "PROOF_HARNESS_CLOCK_LIBRARY=/gate/project/target/release/libproof_harness_clock.so",
                 system.image, "sh", "-c", START, "sh", *command], cwd=place.project, within=900)
        finally:
            remove("container", container)
            place.gate.keeper.release("container", container)
        return verdict(code, out, err)
    return work
