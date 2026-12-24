"""Python runs this before a program. It starts what Proof Harness asked for: the watch of a recorded test run, or the stops of two
callers at once."""
import os
import sys


def chain():
    """Run the file that this one stands in front of."""
    here = os.path.dirname(os.path.abspath(__file__))
    for folder in sys.path:
        file = os.path.join(folder or os.curdir, "sitecustomize.py")
        if os.path.abspath(folder or os.curdir) != here and os.path.isfile(file):
            with open(file, "rb") as source:
                exec(compile(source.read(), file, "exec"), {"__name__": "sitecustomize", "__file__": file})
            return


if "PROOF_HARNESS_ADOPT" in os.environ:
    import proof_harness_watch
    proof_harness_watch.start()
if "PROOF_HARNESS_STOPS" in os.environ:
    import proof_harness_stops
    proof_harness_stops.start(os.environ["PROOF_HARNESS_STOPS"])
chain()
