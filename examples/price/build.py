"""Build a declared Rust worker with locked Cargo and one private target per name."""
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


def lock(file):
    if os.name == "nt":
        import msvcrt
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX)


def digest(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def current(published, worker):
    try:
        info = published.lstat()
    except FileNotFoundError:
        return False
    # Never publish a link into Cargo's private target, even with matching bytes.
    return (info.st_nlink == 1 and info.st_mode == worker.stat().st_mode
            and digest(published) == digest(worker))


def sources(manifest):
    context = os.environ.get("PROOF_HARNESS_BUILD_INPUTS")
    if not context:
        return None  # Standalone invocations and older launchers always start clean.
    paths = set(map(Path, json.loads(Path(context).read_bytes())))
    if not paths:
        return None
    stamps = []
    for path in sorted(paths | {manifest, Path(__file__)}):
        info = path.stat()
        stamps.append((str(path), info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, digest(path)))
    return stamps


def receipt(initial, directory):
    # Cargo may consider a changed source fresh when its modification time is preserved.
    products = []
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("unexpected symlink in private Cargo output")
        if path.is_file():
            products.append((str(path.relative_to(directory)), path.stat().st_mode, digest(path)))
    return sha256(json.dumps([initial, products]).encode()).digest()


def compile_worker(manifest, kind, name, directory, reuse):
    result = subprocess.run(
        ["cargo", "build", "--locked", "--release", "--manifest-path", manifest, kind, name,
         "--target-dir", directory, "--message-format=json-render-diagnostics"],
        env=dict(os.environ, CARGO_BUILD_BUILD_DIR=str(directory)), stdout=subprocess.PIPE,
    )
    if result.returncode:
        raise SystemExit(result.returncode)
    workers = [
        item for item in map(json.loads, result.stdout.splitlines())
        if item["reason"] == "compiler-artifact" and item.get("executable")
        and item["target"]["name"] == name and kind[2:] in item["target"]["kind"]
    ]
    if len(workers) != 1 or (not reuse and workers[0]["fresh"]):
        raise SystemExit("expected one current worker from Cargo")
    worker = Path(workers[0]["executable"]).resolve()
    if not worker.is_relative_to(directory):
        raise SystemExit("worker outside private Cargo directory")
    if os.environ.get("PROOF_HARNESS_CARGO_TRACE") == "1":
        print("proof-harness-cargo", json.dumps({"cache": reuse, "fresh": workers[0]["fresh"]}), file=sys.stderr)
    return worker


def build(manifest, kind, name):
    if kind not in ("--example", "--bin") or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise SystemExit("expected --example NAME or --bin NAME")
    target = Path.cwd() / "target"
    cache = target / (".proof-harness-" + name)
    cache.mkdir(parents=True, exist_ok=True)
    directory, marker = cache / "build", cache / "receipt"
    gate, product = cache / "lock", cache / "pending"
    published = target / (name + ".exe")
    if target.is_symlink() or cache.is_symlink() or gate.is_symlink() or directory.is_symlink():
        raise SystemExit("expected private local target directories")
    if directory.exists() and not gate.is_file():
        raise SystemExit("refusing to replace an unowned build directory")
    with gate.open("a+b") as file:
        lock(file)
        initial = sources(manifest)
        reuse = (initial is not None and marker.is_file() and not marker.is_symlink()
                 and marker.read_bytes() == receipt(initial, directory))
        # An interrupted or failed build must never be reused, including after an agent restart.
        marker.unlink(missing_ok=True)
        product.unlink(missing_ok=True)
        if not reuse and directory.exists():
            shutil.rmtree(directory)
        worker = compile_worker(manifest, kind, name, directory, reuse)
        if initial != sources(manifest):
            raise SystemExit("inputs changed during Cargo build")
        # Preserve a live session's file identity when a sibling builds identical bytes.
        if not current(published, worker):
            shutil.copy(worker, product)
            os.replace(product, published)
        if initial is not None:
            marker.write_bytes(receipt(initial, directory))


if __name__ == "__main__":
    manifest, kind, name = sys.argv[1:]
    build(Path(manifest).absolute(), kind, name)
