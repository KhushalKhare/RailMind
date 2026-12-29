"""CLI: python -m railmind.ingest {ingest <zip> [--no-activate] | activate <dataset_id> | list}"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import psycopg

from railmind.config import load_settings
from railmind.ingest.loader import activate, ingest


def _list(conninfo: str) -> None:
    with psycopg.connect(conninfo) as conn:
        active = conn.execute("SELECT dataset_id FROM railmind.active_dataset").fetchone()
        rows = conn.execute(
            """SELECT dataset_id, left(sha256, 12), feed_version, validity_start, validity_end,
                      (row_counts->>'stop_times')::bigint, ingested_at
                 FROM railmind.dataset_version ORDER BY dataset_id""").fetchall()
    print("id  active  sha256[:12]   feed_version              validity                 stop_times  ingested_at")
    for ds, sha, fv, lo, hi, n, at in rows:
        mark = "*" if active and active[0] == ds else " "
        print(f"{ds:<3} {mark:^6}  {sha}  {fv or '-':<24}  {lo} .. {hi}  {n or 0:>10,}  {at:%Y-%m-%d %H:%M:%S}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="railmind.ingest", description="Versioned GTFS ingestion")
    p.add_argument("--database-url", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("ingest", help="ingest a GTFS ZIP as a new dataset version")
    pi.add_argument("zip", type=Path)
    pi.add_argument("--no-activate", action="store_true", help="publish without making it active")
    pa = sub.add_parser("activate", help="make an existing dataset version active")
    pa.add_argument("dataset_id", type=int)
    sub.add_parser("list", help="list dataset versions")
    args = p.parse_args(argv)

    url = args.database_url or load_settings().database_url
    if not url:
        print("DATABASE_URL is not set (see .env.example)", file=sys.stderr)
        return 2
    try:
        if args.cmd == "ingest":
            r = ingest(args.zip, url, activate_dataset=not args.no_activate)
            print(json.dumps({"outcome": r.outcome, "dataset_id": r.dataset_id, "sha256": r.sha256,
                              "run_id": r.run_id, "duration_s": r.duration_s,
                              "row_counts": r.row_counts, "warnings": r.warnings}, indent=1))
        elif args.cmd == "activate":
            activate(url, args.dataset_id)
            print(f"active dataset: {args.dataset_id}")
        else:
            _list(url)
    except Exception as exc:  # report and exit non-zero; details are in railmind.ingestion_run
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
