"""Build a platform-local copy of Proof Harness in a new directory."""
import argparse
from pathlib import Path
import py_compile
from runpy import run_path
import shutil
import sys

from .project import clock_library

ROOT = Path(__file__).resolve().parents[1]


def create(dest):
    dest.mkdir(mode=0o700)
    try:
        launcher = ROOT / "ph"
        runtime = run_path(str(launcher))
        with runtime["alone"]():
            engine = Path(runtime["build"]())
            built = {"engine/proof-harness": engine, "engine/clock": Path(clock_library(engine))}
            for name in runtime["RUNTIME"]:
                source = built.get(name) or ROOT / name
                target = dest / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.open("rb") as src, target.open("xb") as out:
                    if source == launcher:
                        data = src.read()
                        if data.count(b"PACKAGED = False") != 1:
                            raise ValueError("expected the source launcher")
                        out.write(data.replace(b"PACKAGED = False", b"PACKAGED = True"))
                    else:
                        shutil.copyfileobj(src, out)
                if name in ("ph", "engine/proof-harness"):
                    target.chmod(0o755)
        for source in sorted((dest / "agent").rglob("*.py")):
            # Paths inside the bytecode are relative, so a release does not name the folder it was built in.
            py_compile.compile(source, dfile=source.relative_to(dest).as_posix(), doraise=True, optimize=0,
                               cfile=source.parent / f"__pycache__/{source.stem}.{sys.implementation.cache_tag}.pyc",
                               invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        # Write the index last so a partial copy cannot launch.
        with (dest / "bundle.json").open("xb") as index:
            index.write(runtime["bundle_index"](dest))
    except BaseException:
        shutil.rmtree(dest)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, metavar="DIR")
    try:
        create(parser.parse_args().directory)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
