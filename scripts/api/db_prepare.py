"""Apply pending migrations to the main database, taking a verified pg_dump backup first.

    python scripts/api/db_prepare.py            # backup (only if something is pending) + migrate
    python scripts/api/db_prepare.py --check    # list pending migrations, change nothing

The backup is `pg_dump -Fc` run inside the compose postgres container into data/backups/ (git-ignored)
and is verified with `pg_restore --list` before any migration runs. Never drops or resets anything.
"""
from __future__ import annotations

import datetime as dt
import subprocess
import sys

import psycopg

from railmind.config import PROJECT_ROOT, load_settings
from railmind.db.migrate import MIGRATIONS_DIR, migrate

CONTAINER = "railmind-postgres-1"


def pending(url: str) -> list[str]:
    with psycopg.connect(url) as conn:
        exists = conn.execute("SELECT to_regclass('railmind.schema_migrations')").fetchone()[0]
        applied = {r[0] for r in conn.execute("SELECT filename FROM railmind.schema_migrations")} if exists else set()
    return sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql") if p.name not in applied)


def backup() -> str:
    out = PROJECT_ROOT / "data" / "backups" / f"railmind_pre_migrate_{dt.datetime.now():%Y%m%d-%H%M%S}.dump"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "wb") as f:
        subprocess.run(["docker", "exec", CONTAINER, "sh", "-c", 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc'],
                       stdout=f, check=True)
    with open(out, "rb") as f:
        listing = subprocess.run(["docker", "exec", "-i", CONTAINER, "pg_restore", "--list"], stdin=f,
                                 capture_output=True, check=True, text=True).stdout
    if out.stat().st_size < 1024 or "TABLE DATA" not in listing:
        raise SystemExit(f"backup {out} failed verification; no migration applied")
    return str(out.relative_to(PROJECT_ROOT))


def main() -> int:
    url = load_settings().database_url
    todo = pending(url)
    if "--check" in sys.argv or not todo:
        print(f"pending migrations: {todo or 'none'}")
        return 0
    print(f"backup verified: {backup()}")
    print(f"applied: {migrate(url)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
