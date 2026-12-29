"""Write the served OpenAPI document to docs/openapi.json (no database or network needed).

    python scripts/api/export_openapi.py          # write
    python scripts/api/export_openapi.py --check  # exit 1 if docs/openapi.json is stale
"""
from __future__ import annotations

import json
import sys

from railmind.api import create_app
from railmind.api.settings import ApiSettings
from railmind.config import PROJECT_ROOT

OUT = PROJECT_ROOT / "docs" / "openapi.json"


def main() -> int:
    s = ApiSettings(database_url="postgresql://export@localhost/none", api_key="x" * 32,
                    metrics_dir=None, tracing=False)
    text = json.dumps(create_app(s).openapi(), indent=2, sort_keys=True) + "\n"
    if "--check" in sys.argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if json.loads(current or "{}") != json.loads(text):
            print(f"{OUT} is stale; run scripts/api/export_openapi.py")
            return 1
        print("openapi.json up to date")
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
