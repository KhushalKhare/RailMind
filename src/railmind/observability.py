"""Persistent Prometheus metrics for short-lived RailMind processes (CLI today, a service later).

`enable_persistent_metrics` must run before prometheus_client is first imported, because the client
chooses its value storage at import time. It switches prometheus_client to multiprocess mode: each
process accumulates its metrics in `<type>_<pid>.db` files under the metrics directory, which outlive
the process. The exporter (monitoring/exporter/exporter.py) sums those files on every scrape.

The same mechanism serves a future multi-worker FastAPI service unchanged (one directory, one exporter
or a /metrics route using MultiProcessCollector).
"""
from __future__ import annotations

import logging
import os
import sys
import uuid
from pathlib import Path

log = logging.getLogger(__name__)


def enable_persistent_metrics(directory: str | os.PathLike | None) -> bool:
    """Returns True if persistence is active. Never raises: metrics are best-effort."""
    if not directory:
        return False
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        return Path(os.environ["PROMETHEUS_MULTIPROC_DIR"]).resolve() == Path(directory).resolve()
    if "prometheus_client" in sys.modules:
        log.warning("persistent metrics not enabled: prometheus_client was already imported")
        return False
    try:
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        probe = d / f".probe-{uuid.uuid4().hex}"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        log.warning("persistent metrics not enabled (%s): metrics stay in-process only", type(exc).__name__)
        return False
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = str(d.resolve())
    return True
