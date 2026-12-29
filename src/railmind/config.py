"""Settings from environment variables, with an optional project-root .env file.

Real environment variables take precedence over .env values. Secrets are never
hard-coded; see .env.example.
"""
from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, SecretStr

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseModel):
    database_url: str
    test_database_url: str | None = None
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-120b"
    groq_timeout_s: float = 30.0
    # ASSUMPTION (no transfers.txt in the feed): minimum transfer time at a station.
    min_transfer_min: int = 3
    # Persistent Prometheus metrics store of CLI agent runs (relative to the project); "off" disables it.
    metrics_dir: str = "data/metrics/store"


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def load_settings(env_file: Path = PROJECT_ROOT / ".env") -> Settings:
    merged = {**_read_env_file(env_file), **os.environ}
    optional = {
        "groq_model": merged.get("GROQ_MODEL"),
        "groq_timeout_s": merged.get("GROQ_TIMEOUT_S"),
        "min_transfer_min": merged.get("RAILMIND_MIN_TRANSFER_MIN"),
        "metrics_dir": merged.get("RAILMIND_METRICS_DIR"),
    }
    return Settings(
        database_url=merged.get("DATABASE_URL", ""),
        test_database_url=merged.get("TEST_DATABASE_URL"),
        groq_api_key=merged.get("GROQ_API_KEY") or None,
        **{k: v for k, v in optional.items() if v},
    )
