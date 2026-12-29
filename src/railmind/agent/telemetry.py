"""Structured run logs (JSON lines). Secrets are redacted; message contents are not logged.
Each record carries the trace_id of the active trace (None when tracing is off) for log correlation."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from railmind import tracing
from railmind.config import PROJECT_ROOT

LOG_PATH = PROJECT_ROOT / "logs" / "agent_runs.jsonl"


def _redact(text: str, secrets: list[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "[REDACTED]")
    return text


def log_run(record: dict, *, secrets: list[str] = (), path: Path = LOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"trace_id": tracing.current_trace_id(), **record}
    line = json.dumps({"ts": dt.datetime.now(dt.timezone.utc).isoformat(), **record}, default=str,
                      ensure_ascii=False)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(_redact(line, list(secrets)) + "\n")
