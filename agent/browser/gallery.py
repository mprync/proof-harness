"""The approved pictures beside a scenario. Only a person who asks for it changes them, and never the outcome."""
from hashlib import sha256
import os
from pathlib import Path
import platform
import re
import sys

from .case import require
from .picture import Picture, boxes, differences, drawn, stacked, write

SYSTEM = {"darwin": "macos", "linux": "linux", "win32": "windows"}.get(sys.platform, sys.platform)
SEEN = Path(".proof-harness/pictures")  # What was drawn instead, below the project's folder.


def made(whole, parts):
    """Names the pictures that one was put together from, and only as long as nobody changes it."""
    return sha256(b"".join(sha256(part).digest() for part in (whole, *parts))).hexdigest()


class Gallery:
    def __init__(self, home):
        self.home = home / "pictures"
        # The application under test never learns of it.
        self.approving = bool(os.environ.pop("PROOF_HARNESS_APPROVE", ""))
        self.approved, self.drawn = [], {}

    def compare(self, title, data, browser, size, allow):
        """How many pixels differ from the approved picture. None if its size does. Several are drawn below each other."""
        require(re.fullmatch(r"[\w.-]+", title) and title[0] != ".", '"as" names the picture with letters, digits, dots and dashes')
        about = {"Browser": browser.version, "System": f"{platform.system()} {platform.machine()}", "Window": size}
        place = self.home / f"{title}-{browser.name}-{SYSTEM}-{size}.png"
        old = Picture(place.read_bytes()) if place.is_file() else None
        if old and len(data) > 1 and not self.approving and old.about.get("Parts") == made(old.packed, data):
            return 0  # This picture was put together from the same ones.
        new = Picture(data[0])
        if len(data) > 1:
            new = Picture(write(stacked([Picture(part) for part in data]), {}))
            about["Parts"] = made(new.packed, data)
        new = Picture(new.labelled(about))
        if self.approving:
            return self.approve(place, new)
        if not old:
            raise ValueError(f"there is no approved picture {place.name}. Look at {self.keep(place.name, new.data)}, "
                             "then approve it with: ph prove --approve ...")
        runs = differences(old, new)
        pixels = None if runs is None else sum(last - first + 1 for _, first, last in runs)
        if pixels is None or pixels > allow:
            self.explain(place.name, old, new, runs, pixels, browser.version)
        return pixels

    def approve(self, place, new):
        if place in self.drawn:
            require(differences(self.drawn[place], new) == [], f"two cases draw {place.name} differently. Name a picture for each")
        elif not place.is_file() or differences(Picture(place.read_bytes()), new) != []:
            place.parent.mkdir(exist_ok=True)
            place.write_bytes(new.data)
            self.approved.append(place.name)
        self.drawn[place] = new
        return 0

    @staticmethod
    def keep(name, data):
        SEEN.mkdir(parents=True, exist_ok=True)
        (SEEN / name).write_bytes(data)
        return SEEN / name

    def explain(self, name, old, new, runs, pixels, version):
        if runs is None:
            what = f"is {new.width} by {new.height} pixels instead of {old.width} by {old.height}"
        else:
            areas = boxes(runs)
            first = areas[0]
            what = f"differs in {pixels} pixels in {len(areas)} areas, the first at {first[0]},{first[1]} to {first[2]},{first[3]}"
        before = old.about.get("Browser", "an unknown browser")
        if before != version:
            what += f". It was approved with {before} and this is {version}"
        self.keep(name, new.data)
        shown = self.keep(name.removesuffix(".png") + "-difference.png", write(drawn(old, new, runs), {}))
        print(f"{name} {what}. Compare them in {shown}: approved, now and what differs", file=sys.stderr, flush=True)

    def conclude(self):
        """Pictures nobody has looked at yet prove nothing."""
        if self.approved:
            raise ValueError(f"approved {len(self.approved)} new pictures in {self.home}: {', '.join(self.approved)}. "
                             "Look at them, then prove again without --approve")
