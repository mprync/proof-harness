"""Every kind of step that has a module of its own, by name. To add one, write its module and name its class here, or
write a plugin.

A kind is one class, made once for a whole run. `Kind` below holds what most kinds share and describes
each part. It supplies actions and observations, never verdicts.
"""
from collections import namedtuple
from importlib import import_module
import sys

if __package__:
    from .manifest import require
else:
    from manifest import require


# A named tuple of collections, because typing costs every start more than all of these modules.
class Entry(namedtuple("Entry", "module files can beside", defaults=((), ()))):
    """What a proof must know about a kind before it runs. `can` lists its optional abilities:

    - exact: the same inputs always give the same observations. A result that rests on any other step is "measured".
    - repeat: nothing outside the declared files changes them either, so a stopped proof can continue from a checkpoint.

    `beside` names folders next to the scenario whose files decide what a pass means, such as approved pictures."""

    __slots__ = ()


KINDS = {
    "browser": Entry("browser.Kind", tuple("browser/" + name for name in (
        "__init__.py", "pages.py", "case.py", "chrome.py", "firefox.py", "transport.py", "gallery.py", "picture.py",
        "audit.py", "audit.js", "tools.js", "watch.js")), can=("exact",), beside=("pictures",)),
    "load": Entry("load.Kind", ("load.py",)),
}
# The words of a scenario that no other step may use as its name.
TAKEN = {"run", "service", "clock", "http", "read", "together", "take", "until", "within", "id", "error", "schema", "reset",
         "steps", "actions", "reuse", "listen", "services", "env", "files", "database", "quiet", "late"}
FILES = tuple(file for entry in KINDS.values() for file in entry.files)


class Kind:
    serves = True  # Whether it needs the application to be listening.
    app = False  # Whether it starts the application's program itself.
    clocked = False  # Whether something asked for the case's time.

    def __init__(self, settings, world):
        self.settings, self.world = settings, world

    @staticmethod
    def check(settings):
        """The scenario's settings under this kind's name, before anything starts."""
        require(False, "this step has no settings")

    def expect(self, rows):
        """The inputs of the cases that come next, so that whatever is slow to start can start early."""

    def changes(self, step):
        """Whether the step can change what the application holds, so earlier readings are out of date."""
        return True

    def step(self, step, inputs, replies):
        """Perform the step and return what it takes. Whatever cannot be observed is an error."""
        raise NotImplementedError

    def forget(self, reads=False):
        """The application is about to change state, or is only asked for something if this step just `reads`."""

    def moved(self, ahead):
        """The case's clock moved: by some seconds, or to another time."""

    def finish(self, again=False):
        """The case is over and the application still runs. `again` if it had this case before."""

    def last(self, again=False):
        """The application has done its late work and still runs."""

    def settled(self):
        """The case and its late work are over. The application may have stopped, and its folder is still there."""

    def conclude(self):
        """Every case ended well. What still keeps the run from being a proof is an error here."""

    def close(self):
        """The run is over."""


def kind(name):
    """The class of a kind. Its module is only loaded when a scenario uses it."""
    module, _, member = KINDS[name].module.partition(".")
    return getattr(import_module(f".{module}", __package__) if __package__ else import_module(module), member)


def used(steps):
    """The kinds that some steps belong to."""
    return sorted(KINDS.keys() & {key for step in steps for key in step})


def beside(steps, home):
    """The files next to a scenario that decide what a pass of these steps means."""
    return sorted(file for name in used(steps) for folder in KINDS[name].beside for file in (home / folder).glob("*") if file.is_file())


def machine():
    """What a measurement depends on besides the application, without a name that identifies the machine."""
    import os
    import platform
    import subprocess

    name = platform.processor() or platform.machine()
    if sys.platform == "darwin":
        name = subprocess.run(["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip() or name
    elif os.path.exists("/proc/cpuinfo"):
        with open("/proc/cpuinfo", encoding="utf-8") as file:
            name = next((line.partition(":")[2].strip() for line in file if line.startswith("model name")), name)
    return {"system": f"{platform.system()} {platform.release()}", "processor": name, "cores": os.cpu_count()}


def refused(steps, ability):
    """The first kind in these steps that lacks an ability, or None."""
    return next((name for name in used(steps) if ability not in KINDS[name].can), None)
