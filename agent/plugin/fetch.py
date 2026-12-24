"""Bring a plugin from the address that a person typed. Nothing of it runs here."""
from contextlib import contextmanager
import io
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
from urllib.request import build_opener
from urllib.parse import urlsplit
import zipfile

from ..manifest import require
from ..project import scratch

FILES, BYTES = 2000, 64 << 20


def members(data):
    """The name, size and content of every file in an archive. What is neither a file nor a folder is refused."""
    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for item in archive.infolist():
                kind = item.external_attr >> 28
                require(kind in (0, 4, 8), f"the archive holds something else than files: {item.filename!r}")
                if not item.is_dir():
                    with archive.open(item) as file:
                        yield item.filename, item.external_attr >> 16 & 0o100, file
        return
    try:
        # As a stream, so that no more than the limit is ever unpacked.
        with tarfile.open(fileobj=io.BytesIO(data), mode="r|*") as archive:
            for item in archive:
                require(item.isfile() or item.isdir(), f"the archive holds something else than files: {item.name!r}")
                if item.isfile():
                    yield item.name, item.mode & 0o100, archive.extractfile(item)
    except tarfile.TarError as exc:
        raise ValueError(f"this is not a zip or tar archive: {exc}") from None


def unpack(data, folder):
    """Write the files of an archive below a new folder. None can lead out of it."""
    left, count = BYTES, 0
    for name, run, file in members(data):
        path = PurePosixPath(name)
        require("\\" not in name and "\0" not in name and not path.is_absolute() and ".." not in path.parts and path.parts
                and not re.match("[A-Za-z]:", name), f"the archive leads out of its folder: {name!r}")
        count += 1
        require(count <= FILES, f"the archive holds more than {FILES:,} files")
        content = file.read(left + 1)
        left -= len(content)
        require(left >= 0, f"the archive holds more than {BYTES >> 20} MiB")
        target = folder.joinpath(*path.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as out:  # A name that comes twice is an error.
            out.write(content)
        target.chmod(0o755 if run else 0o644)


def download(address):
    with build_opener().open(address, timeout=60) as reply:
        require(urlsplit(reply.url).scheme in ("https", urlsplit(address).scheme), "the address leads to one without encryption")
        data = reply.read(BYTES + 1)
    require(len(data) <= BYTES, f"the archive is larger than {BYTES >> 20} MiB")
    return data


def clone(address, folder):
    """The newest files of a repository, byte for byte, without its hooks, submodules or filters."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
    done = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never",
                           "-c", "core.autocrlf=false", "-c", "core.attributesFile=/dev/null", "clone", "--quiet", "--depth", "1", "--no-tags", "--", address, str(folder)], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=300)
    require(done.returncode == 0, f"git could not fetch it: {done.stderr.replace(address, bare(address)).strip()[-300:]}")
    shutil.rmtree(folder / ".git")


def bare(address):
    """An address without its user and password, for the lock file."""
    parts = urlsplit(address)
    return parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl() if parts.scheme else address


@contextmanager
def fetched(source):
    """The folder that holds plugin.json, from a folder, an archive or a repository."""
    with scratch() as place:
        place = place.resolve() / "plugin"
        file = Path(source)
        remote = re.match(r"[a-z+]+://|[\w.-]+@[\w.-]+:", source)
        if file.is_dir() and not (file / ".git").exists() and not source.endswith(".git"):
            place = file.resolve()
        elif re.search(r"\.(zip|tar|tgz|tar\.\w+)$", urlsplit(source).path if remote else source):
            place.mkdir()
            unpack(download(source) if remote else file.read_bytes(), place)
        else:
            require(remote or file.exists(), f"there is no {source}")
            clone(source, place)
        inside = [path for path in place.iterdir() if path.is_dir()] if place.is_dir() else []
        if not (place / "plugin.json").is_file() and len(inside) == 1:
            place = inside[0]  # An archive often holds one folder with everything in it.
        require((place / "plugin.json").is_file(), f"{bare(source)} holds no plugin.json")
        yield place
