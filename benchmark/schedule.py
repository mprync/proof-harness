"""Run the parts at the same time within limits for processors, memory and things only one may use."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import os
import subprocess
import sys

from . import needs

ROOM = 10     # Gigabytes. With less, programs fail for reasons of their own.
CROWDED = 15  # Programs that want each processor. With more, time limits stop programs that work.
QUIET = 3     # The same for measuring speed. The shortest times still repeat here.


def processors():
    """Leave the machine's other work its share, but never use less than a quarter."""
    count = os.cpu_count() or 1
    return max(1, count // 4, round(min(count - 1, count - os.getloadavg()[0])))


def crowded(most):
    """Why this machine is too busy, if more programs than this want each processor."""
    count, load = os.cpu_count() or 1, os.getloadavg()[0]
    return f"{load:.0f} programs want {count} processors" if load > most * count else None


def unfit():
    """Why nothing that fails on this machine now can be trusted."""
    if (free := needs.room()) < ROOM:
        return f"the disk is too full: {free:.0f} GB are free, and the gate needs {ROOM}"
    busy = crowded(CROWDED)
    return busy and f"the machine is too busy: {busy}, and the gate accepts {CROWDED} for each"


def memory():
    """Half of what is available now, in megabytes."""
    if sys.platform == "darwin":
        text = subprocess.run(["vm_stat"], capture_output=True, text=True, check=True).stdout
        size = int(text.split("page size of ")[1].split()[0])
        pages = {line.split(":")[0]: int(line.split(":")[1].strip(" .")) for line in text.splitlines()[1:] if ":" in line}
        free = size * sum(pages[f"Pages {kind}"] for kind in ("free", "inactive", "purgeable", "speculative"))
    else:
        with open("/proc/meminfo") as file:
            free = next(int(line.split()[1]) * 1024 for line in file if line.startswith("MemAvailable"))
    return max(1024, free // 2 >> 20)


def run(jobs, execute, limits, finished, abort):
    """Call execute for every job in this order. A job larger than a limit runs when nothing else uses it."""
    waiting, running, used = list(jobs), {}, dict.fromkeys(limits, 0)

    def fits(job):
        busy = {name for other in running.values() for name in other.holds}
        return busy.isdisjoint(job.holds) and all(
            used[k] + min(job.size[k], limits[k]) <= limits[k] for k in limits)

    with ThreadPoolExecutor(max(1, limits["cores"])) as pool:
        try:
            while waiting or running:
                for job in list(waiting):
                    if fits(job):
                        waiting.remove(job)
                        for k in limits:
                            used[k] += min(job.size[k], limits[k])
                        running[pool.submit(execute, job)] = job
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    job = running.pop(future)
                    for k in limits:
                        used[k] -= min(job.size[k], limits[k])
                    finished(job, future.result())
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            abort()
            raise
