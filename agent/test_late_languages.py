"""Late work of Go, Java and .NET on Linux, where their timers reach the kernel in other ways than on macOS."""
import shutil
import sys
import unittest

from . import test_late
from .test_clock import JDK

only_linux = unittest.skipUnless(sys.platform == "linux", "only Linux runs this here, and test_late.py runs it on macOS")


class Languages(test_late.Pays):
    """Two minutes instead of an hour, because every timer costs more here. The guard ends a server after 30 seconds."""
    LATE, DELAYS = 120, ((100, 1), (0.1, 1000))


@only_linux
class Go(Languages):
    @unittest.skipUnless(test_late.GO, "requires Go")
    def test_late_work(self):
        self.check(*test_late.go(self.root))


@only_linux
class Java(Languages):
    @unittest.skipUnless(JDK, "requires Java")
    def test_late_work(self):
        self.check(*test_late.java(self.root))


@only_linux
class Dotnet(Languages):
    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_late_work(self):
        self.check(*test_late.dotnet(self.root))


if __name__ == "__main__":
    unittest.main()
