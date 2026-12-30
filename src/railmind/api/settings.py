"""API settings from environment variables (and the project .env, real env vars take precedence)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from railmind.config import PROJECT_ROOT, _read_env_file, load_settings

CORS_ORIGINS = ("http://127.0.0.1:5173", "http://localhost:5173", "http://127.0.0.1:8080", "http://localhost:8080")


class SettingsError(RuntimeError):
    pass


@dataclass(frozen=True)
class ApiSettings:
    database_url: str
    api_key: str = field(repr=False)
    llm_mode: str = "mock"                      # mock (offline, scripted, labelled) | groq
    groq_api_key: str | None = field(default=None, repr=False)
    groq_model: str = "openai/gpt-oss-120b"
    groq_timeout_s: float = 30.0
    max_concurrent_runs: int = 2
    max_open_runs: int = 20                     # queued + running; more is refused with 429 (cost and DoS bound)
    host: str = "127.0.0.1"
    port: int = 8000
    metrics_dir: str | None = "data/metrics/store/api"     # None = persistent metrics off
    tracing: bool = True
    run_log_path: Path = PROJECT_ROOT / "logs" / "api_runs.jsonl"
    max_body_bytes: int = 16 * 1024
    bootstrap_retry_s: float = 5.0

    def __post_init__(self):
        if not self.api_key:
            raise SettingsError("RAILMIND_API_KEY is not set: the API refuses to start without it")
        if len(self.api_key) < 16:
            raise SettingsError("RAILMIND_API_KEY must be at least 16 characters")
        if not self.database_url:
            raise SettingsError("DATABASE_URL is not set")
        if self.llm_mode not in ("mock", "groq"):
            raise SettingsError("RAILMIND_LLM_MODE must be 'mock' or 'groq'")
        if self.llm_mode == "groq" and not self.groq_api_key:
            raise SettingsError("RAILMIND_LLM_MODE=groq needs GROQ_API_KEY")
        if not 1 <= self.max_concurrent_runs <= 16:
            raise SettingsError("RAILMIND_API_MAX_CONCURRENT_RUNS must be 1..16")
        if not self.max_concurrent_runs <= self.max_open_runs <= 1000:
            raise SettingsError("RAILMIND_API_MAX_OPEN_RUNS must be between the concurrency limit and 1000")

    @classmethod
    def from_env(cls) -> "ApiSettings":
        base = load_settings()
        env = {**_read_env_file(PROJECT_ROOT / ".env"), **__import__("os").environ}
        metrics = env.get("RAILMIND_METRICS_DIR_API") or env.get("RAILMIND_API_METRICS_DIR") \
            or "data/metrics/store/api"
        try:
            return cls(
                database_url=base.database_url,
                api_key=env.get("RAILMIND_API_KEY", ""),
                llm_mode=env.get("RAILMIND_LLM_MODE", "mock").strip().lower() or "mock",
                groq_api_key=base.groq_api_key.get_secret_value() if base.groq_api_key else None,
                groq_model=base.groq_model, groq_timeout_s=base.groq_timeout_s,
                max_concurrent_runs=int(env.get("RAILMIND_API_MAX_CONCURRENT_RUNS", "2")),
                max_open_runs=int(env.get("RAILMIND_API_MAX_OPEN_RUNS", "20")),
                host=env.get("RAILMIND_API_HOST", "127.0.0.1"),
                port=int(env.get("RAILMIND_API_PORT", "8000")),
                metrics_dir=None if metrics.lower() == "off" else metrics,
                tracing=env.get("RAILMIND_TRACING", "on").lower() != "off",
                run_log_path=Path(env["RAILMIND_API_RUN_LOG"]) if env.get("RAILMIND_API_RUN_LOG")
                else PROJECT_ROOT / "logs" / "api_runs.jsonl",
            )
        except ValueError as exc:          # int()/float() parse errors; SettingsError propagates as is
            raise SettingsError(f"invalid API setting: {type(exc).__name__}") from None
