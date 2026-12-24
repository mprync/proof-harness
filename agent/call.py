"""Start caller.py for an application's own Python.

Python never stores the bytecode of a script it is given, so the caller itself is a module.
"""
import importlib.util
import os
import sys

if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    # The application must not find Proof Harness's modules in place of its own.
    if sys.path and os.path.abspath(sys.path[0]) == here:
        del sys.path[0]
    setting = sys.dont_write_bytecode, sys.pycache_prefix
    # Only a release has bytecode that was checked against its source.
    packaged = os.path.isfile(os.path.join(os.path.dirname(here), "bundle.json"))
    sys.dont_write_bytecode, sys.pycache_prefix = True, None if packaged else os.path.abspath(__file__)

    def load(name):
        spec = importlib.util.spec_from_file_location("_proof_harness_" + name, os.path.join(here, name + ".py"))
        module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    caller, watcher = load("caller"), load("kept")
    args = sys.argv[1:]
    if args[0] == "--branches":
        del args[0]
        watcher = load("branches")
    sys.dont_write_bytecode, sys.pycache_prefix = setting
    caller.run(watcher, *args)
