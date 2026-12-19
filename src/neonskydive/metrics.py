"""Resource measurement. Reports the method used so numbers are never over-claimed."""

from __future__ import annotations

import sys


def psutil_available() -> bool:
    try:
        import psutil  # noqa: F401
    except ImportError:
        return False
    return True


def sample_rss_mb() -> tuple[float | None, str]:
    """Current memory of this process and its children (the browser), in MiB.

    With psutil: sum of RSS for this process and all descendants (shared pages are
    double-counted, so it is an upper bound). Without psutil: this process's own
    peak RSS from `resource` (POSIX only; the browser is NOT included).
    """
    try:
        import psutil

        proc = psutil.Process()
        total = proc.memory_info().rss
        for child in proc.children(recursive=True):
            try:
                total += child.memory_info().rss
            except psutil.Error:
                pass
        return total / 2**20, "psutil: self+children RSS sum (upper bound)"
    except ImportError:
        pass
    try:
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        mb = peak / 2**20 if sys.platform == "darwin" else peak / 1024
        return mb, "resource: own peak RSS only (browser not included)"
    except ImportError:  # Windows without psutil
        return None, "unavailable (install neonskydive[metrics])"
