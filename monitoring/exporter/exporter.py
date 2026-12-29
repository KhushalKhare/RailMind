"""RailMind persistent metrics exporter (long-running; scraped by Prometheus).

Short-lived RailMind processes run prometheus_client in multiprocess mode: each one accumulates its
metrics in `<type>_<pid>.db` files in the metrics store (see src/railmind/observability.py). This
exporter sums all files on every scrape and serves the result on /metrics.

Lifecycle semantics:
- Files are cumulative state, not events: reading an unchanged store twice yields identical values,
  so nothing is ever ingested twice and no file needs to be "consumed" or deleted.
- Counters and histograms only grow while the store exists. A restart of the exporter, Prometheus or
  Docker changes nothing. Deleting the store directory is the only reset, and Prometheus' rate() and
  increase() handle such a reset as a normal counter reset.
- Concurrent processes write separate files (distinct pids). A later process that reuses a pid
  continues that file's values, so totals stay monotonic. Processes from different pid namespaces
  (host vs. containers) must use different sub-directories of the store; all are summed.
- All-or-nothing: if any file cannot be read (e.g. while it is being extended), no RailMind series
  are served for that scrape, never a partial sum, which would look like a counter reset.
  `railmind_metrics_store_read_ok` reports this.

Depends only on prometheus_client (pinned in the image), so it also works next to a future service.
"""
from __future__ import annotations

import glob
import os
import struct
import time

from prometheus_client import CollectorRegistry, start_http_server
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.multiprocess import MultiProcessCollector


def _check_header(path: str) -> None:
    """The first 4 bytes give the used length of the file; it must lie within the file."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(4)
    used = struct.unpack("i", head)[0] if len(head) == 4 else -1
    if not 8 <= used <= size:
        raise ValueError(f"corrupt metrics file {os.path.basename(path)}")


class StoreCollector:
    def __init__(self, path: str):
        self.path = path
        self.read_errors = 0

    def collect(self):
        # one sub-directory per process namespace (host CLI at the root, API container in api/), so
        # equal pids in different namespaces never share a file
        files = sorted(glob.glob(os.path.join(self.path, "**", "*.db"), recursive=True))
        try:
            for f in files:
                _check_header(f)
            families = list(MultiProcessCollector.merge(files, accumulate=True))
            ok = 1
        except Exception:              # all-or-nothing: never serve a partial (decreasing) sum
            families, ok = [], 0
            self.read_errors += 1
        yield from families
        yield GaugeMetricFamily("railmind_metrics_store_files", "Process files in the persistent metrics store",
                                value=len(files))
        yield GaugeMetricFamily("railmind_metrics_store_read_ok", "1 if the last read of the store succeeded",
                                value=ok)
        yield CounterMetricFamily("railmind_metrics_store_read_errors", "Failed reads of the metrics store",
                                  value=self.read_errors)


def build_registry(path: str) -> CollectorRegistry:
    registry = CollectorRegistry()
    registry.register(StoreCollector(path))
    return registry


def serve(path: str, port: int, addr: str = "0.0.0.0"):
    """Starts the HTTP server in a daemon thread; returns (server, thread)."""
    return start_http_server(port, addr=addr, registry=build_registry(path))


if __name__ == "__main__":
    store = os.environ.get("RAILMIND_METRICS_STORE", "/metrics")
    serve(store, int(os.environ.get("RAILMIND_EXPORTER_PORT", "9464")))
    while True:
        time.sleep(3600)
