"""python -m railmind.api : run the API with uvicorn (host/port from RAILMIND_API_HOST/PORT)."""
from __future__ import annotations

import sys


def main() -> int:
    from railmind.api.settings import ApiSettings, SettingsError
    from railmind.config import PROJECT_ROOT
    from railmind.observability import enable_persistent_metrics
    try:
        settings = ApiSettings.from_env()
    except SettingsError as exc:
        print(f"RailMind API refuses to start: {exc}", file=sys.stderr)
        return 2
    # persistent metrics must be enabled before prometheus_client is imported anywhere
    enable_persistent_metrics(PROJECT_ROOT / settings.metrics_dir if settings.metrics_dir else None)
    import uvicorn

    from railmind.api.app import create_app
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
