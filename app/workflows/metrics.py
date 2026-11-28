"""Process-local counters for the workflow runtime.

The live pipeline must never block on observability, so every update is a
lock-protected in-memory operation and snapshots are plain dicts.  The numbers
are intentionally per-process: the API merges the values reported by the
analysis workers, which is enough to tell whether a lane is backing up.
"""

from collections import Counter, deque
import math
import threading
import time

_WINDOW = 512


class Metrics:
    def __init__(self, window=_WINDOW):
        self._lock = threading.Lock()
        self._counters = Counter()
        self._gauges = {}
        self._hist = {}
        self._window = window
        self._started = time.time()

    def inc(self, name, value=1):
        with self._lock:
            self._counters[name] += value

    def gauge(self, name, value):
        with self._lock:
            self._gauges[name] = value

    def observe(self, name, value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return
        if not math.isfinite(number):
            return
        with self._lock:
            bucket = self._hist.get(name)
            if bucket is None:
                bucket = self._hist[name] = deque(maxlen=self._window)
            bucket.append(number)

    def snapshot(self):
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            hist = {name: sorted(values) for name, values in self._hist.items() if values}
        summary = {}
        for name, values in hist.items():
            count = len(values)
            summary[name] = {
                "count": count,
                "avg": round(sum(values) / count, 3),
                "p50": round(values[int(count * 0.5) - 1] if count else 0, 3),
                "p95": round(values[min(count - 1, int(count * 0.95))], 3),
                "max": round(values[-1], 3),
            }
        return {
            "uptime_sec": round(time.time() - self._started, 1),
            "counters": counters,
            "gauges": gauges,
            "timings": summary,
        }

    def reset(self):
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._hist.clear()


METRICS = Metrics()


def inc(name, value=1):
    METRICS.inc(name, value)


def gauge(name, value):
    METRICS.gauge(name, value)


def observe(name, value):
    METRICS.observe(name, value)


def snapshot():
    return METRICS.snapshot()
