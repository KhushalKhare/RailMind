"""Minimal forward-only SQL migration runner.

Applies db/migrations/NNNN_*.sql in filename order, one transaction per file,
and records filename + SHA-256 in railmind.schema_migrations. Refuses to run if
an already-applied migration file was edited or deleted.

Usage: python -m railmind.db.migrate [--database-url URL]
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

import psycopg

from railmind.config import PROJECT_ROOT, load_settings

MIGRATIONS_DIR = PROJECT_ROOT / "db" / "migrations"
_LOCK_KEY = 7_201_001  # arbitrary constant: serializes concurrent migration runs


class MigrationError(RuntimeError):
    pass


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def migrate(conninfo: str, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations. Returns the filenames applied by this call."""
    files = sorted(migrations_dir.glob("[0-9][0-9][0-9][0-9]_*.sql"))
    applied_now: list[str] = []
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))
        try:
            conn.execute("CREATE SCHEMA IF NOT EXISTS railmind")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS railmind.schema_migrations (
                       filename   text PRIMARY KEY,
                       sha256     char(64) NOT NULL,
                       applied_at timestamptz NOT NULL DEFAULT now())"""
            )
            applied = dict(conn.execute("SELECT filename, sha256 FROM railmind.schema_migrations").fetchall())

            on_disk = {f.name for f in files}
            missing = sorted(set(applied) - on_disk)
            if missing:
                raise MigrationError(f"applied migrations missing on disk: {missing}")

            for f in files:
                digest = _sha256(f)
                if f.name in applied:
                    if applied[f.name] != digest:
                        raise MigrationError(
                            f"{f.name} was modified after being applied "
                            f"(recorded {applied[f.name]}, on disk {digest}); add a new migration instead"
                        )
                    continue
                with conn.transaction():
                    conn.execute(f.read_text(encoding="utf-8"))
                    conn.execute(
                        "INSERT INTO railmind.schema_migrations (filename, sha256) VALUES (%s, %s)",
                        (f.name, digest),
                    )
                applied_now.append(f.name)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))
    return applied_now


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply RailMind SQL migrations")
    parser.add_argument("--database-url", default=None)
    args = parser.parse_args(argv)
    url = args.database_url or load_settings().database_url
    if not url:
        print("DATABASE_URL is not set (see .env.example)", file=sys.stderr)
        return 2
    try:
        applied = migrate(url)
    except MigrationError as exc:
        print(f"migration error: {exc}", file=sys.stderr)
        return 1
    print(f"applied {len(applied)} migration(s): {applied}" if applied else "schema up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
