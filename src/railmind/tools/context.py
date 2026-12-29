"""Read-only database access and the per-request execution context.

The dataset version is pinned once per request (RunContext.dataset_id); every
tool query takes it as a parameter. Connections are read-only at the server
(default_transaction_read_only) and have a statement timeout.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

import psycopg

READ_ONLY_OPTIONS = "-c default_transaction_read_only=on -c statement_timeout=5000"

# Corridor scope (documented assumption, ADR-003): bounding box that contains the
# five pilot stations plus plausible detour stations (Celle, Gifhorn, Hildesheim, Salzgitter).
DEFAULT_BBOX = (51.9, 52.7, 9.3, 11.2)   # lat_min, lat_max, lon_min, lon_max
PILOT_STATIONS = {"23r3": "Hannover Hbf", "csdf": "Lehrte", "e3z": "Peine",
                  "4wxw": "Braunschweig Hbf", "bui6": "Wolfsburg Hbf"}


class InvalidServiceDate(ValueError):
    pass


def ro_connect(url: str) -> psycopg.Connection:
    return psycopg.connect(url, options=READ_ONLY_OPTIONS, autocommit=True)


@dataclass(frozen=True)
class RunContext:
    url: str
    dataset_id: int
    service_date: dt.date
    validity_start: dt.date
    validity_end: dt.date
    min_transfer_sec: int = 180
    bbox: tuple[float, float, float, float] = DEFAULT_BBOX
    assumptions: tuple[str, ...] = field(default=())

    @classmethod
    def create(cls, url: str, service_date: dt.date, *, dataset_id: int | None = None,
               min_transfer_min: int = 3) -> "RunContext":
        with ro_connect(url) as conn:
            if dataset_id is None:
                row = conn.execute("SELECT dataset_id FROM railmind.active_dataset").fetchone()
                if row is None:
                    raise RuntimeError("no active dataset; ingest a GTFS snapshot first")
                dataset_id = row[0]
            row = conn.execute("SELECT validity_start, validity_end FROM railmind.dataset_version "
                               "WHERE dataset_id = %s", (dataset_id,)).fetchone()
        if row is None:
            raise RuntimeError(f"dataset_id {dataset_id} does not exist")
        lo, hi = row
        if not (lo <= service_date <= hi):
            raise InvalidServiceDate(f"service date {service_date} is outside the timetable validity "
                                     f"{lo} .. {hi} of dataset {dataset_id}")
        return cls(url=url, dataset_id=dataset_id, service_date=service_date, validity_start=lo,
                   validity_end=hi, min_transfer_sec=min_transfer_min * 60,
                   assumptions=(f"minimum transfer time {min_transfer_min} min at any station "
                                "(ASSUMPTION: the feed has no transfer data)",))

    def connect(self) -> psycopg.Connection:
        return ro_connect(self.url)
