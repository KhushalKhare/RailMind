"""Pre-flight inspection of a GTFS ZIP. No database access, nothing extracted to disk.

The ZIP is untrusted input: member names are checked for path traversal, the
total uncompressed size is capped, required files and columns must be present.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

MAX_UNCOMPRESSED_BYTES = 500 * 1024 * 1024

# Files RailMind loads -> (required columns, optional columns it also loads).
LOADED_FILES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "agency.txt": (("agency_id", "agency_name", "agency_url", "agency_timezone"), ("agency_lang",)),
    "stops.txt": (("stop_id", "stop_name", "stop_lat", "stop_lon"), ("location_type", "parent_station")),
    "routes.txt": (("route_id", "agency_id", "route_type"), ("route_short_name", "route_long_name")),
    "trips.txt": (("route_id", "service_id", "trip_id"), ()),
    "stop_times.txt": (
        ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"),
        ("pickup_type", "drop_off_type"),
    ),
    "calendar.txt": (
        ("service_id", "monday", "tuesday", "wednesday", "thursday", "friday",
         "saturday", "sunday", "start_date", "end_date"),
        (),
    ),
    "calendar_dates.txt": (("service_id", "date", "exception_type"), ()),
    "feed_info.txt": (
        ("feed_publisher_name", "feed_publisher_url", "feed_lang"),
        ("feed_version", "feed_contact_email", "feed_contact_url", "feed_start_date", "feed_end_date"),
    ),
    "attributions.txt": (
        ("attribution_id", "organization_name"),
        ("is_producer", "attribution_url", "attribution_email"),
    ),
}
REQUIRED_FILES = ("agency.txt", "stops.txt", "routes.txt", "trips.txt", "stop_times.txt")
_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


class GtfsValidationError(ValueError):
    """The ZIP is not an acceptable GTFS feed. Raised before any database work."""


@dataclass
class GtfsZipInfo:
    path: Path
    sha256: str
    size_bytes: int
    headers: dict[str, list[str]]            # loaded file -> header columns in file order
    ignored_files: list[str] = field(default_factory=list)
    extra_columns: dict[str, list[str]] = field(default_factory=dict)


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def _read_header(zf: zipfile.ZipFile, name: str) -> list[str]:
    with zf.open(name) as raw:
        first = raw.readline(64 * 1024).decode("utf-8-sig")
    row = next(csv.reader(io.StringIO(first)), [])
    return [c.strip() for c in row]


def inspect_zip(path: Path, max_uncompressed: int = MAX_UNCOMPRESSED_BYTES) -> GtfsZipInfo:
    path = Path(path)
    if not zipfile.is_zipfile(path):
        raise GtfsValidationError(f"not a ZIP file: {path.name}")
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        for info in infos:
            n = info.filename
            if info.is_dir() or "/" in n or "\\" in n or n.startswith(".") or ".." in n or ":" in n:
                raise GtfsValidationError(f"unsafe or nested ZIP member: {n!r}")
        names = [i.filename for i in infos]
        if len(set(names)) != len(names):
            raise GtfsValidationError("duplicate ZIP member names")
        total = sum(i.file_size for i in infos)
        if total > max_uncompressed:
            raise GtfsValidationError(f"uncompressed size {total} exceeds limit {max_uncompressed}")

        missing = [f for f in REQUIRED_FILES if f not in names]
        if "calendar.txt" not in names and "calendar_dates.txt" not in names:
            missing.append("calendar.txt or calendar_dates.txt")
        if missing:
            raise GtfsValidationError(f"missing required file(s): {missing}")

        headers: dict[str, list[str]] = {}
        extra: dict[str, list[str]] = {}
        for name in names:
            if name not in LOADED_FILES:
                continue
            cols = _read_header(zf, name)
            bad = [c for c in cols if not _IDENT_RE.match(c)]
            if bad or len(set(cols)) != len(cols):
                raise GtfsValidationError(f"{name}: invalid or duplicate column names {bad or cols}")
            required, optional = LOADED_FILES[name]
            lacking = [c for c in required if c not in cols]
            if lacking:
                raise GtfsValidationError(f"{name}: missing required column(s) {lacking}")
            unknown = [c for c in cols if c not in required and c not in optional]
            if unknown:
                extra[name] = unknown
            headers[name] = cols

    return GtfsZipInfo(
        path=path,
        sha256=sha256_file(path),
        size_bytes=path.stat().st_size,
        headers=headers,
        ignored_files=sorted(n for n in names if n not in LOADED_FILES),
        extra_columns=extra,
    )
