import hashlib

import pytest

from conftest import make_zip, read_fixture
from railmind.ingest.zip_reader import GtfsValidationError, inspect_zip, sha256_file


def test_sha256_streaming_matches_hashlib(fixture_zip):
    assert sha256_file(fixture_zip, chunk_size=1024) == hashlib.sha256(fixture_zip.read_bytes()).hexdigest()


def test_valid_fixture(fixture_zip):
    info = inspect_zip(fixture_zip)
    assert set(info.headers) == {"agency.txt", "stops.txt", "routes.txt", "trips.txt", "stop_times.txt",
                                 "calendar.txt", "calendar_dates.txt", "feed_info.txt", "attributions.txt"}
    assert info.headers["stop_times.txt"][:3] == ["trip_id", "arrival_time", "departure_time"]
    assert info.ignored_files == [] and info.extra_columns == {}


def test_missing_required_file(tmp_path):
    with pytest.raises(GtfsValidationError, match="stops.txt"):
        inspect_zip(make_zip(tmp_path / "z.zip", drop=("stops.txt",)))


def test_missing_both_calendars(tmp_path):
    with pytest.raises(GtfsValidationError, match="calendar"):
        inspect_zip(make_zip(tmp_path / "z.zip", drop=("calendar.txt", "calendar_dates.txt")))


def test_calendar_dates_alone_is_enough(tmp_path):
    inspect_zip(make_zip(tmp_path / "z.zip", drop=("calendar.txt",)))


def test_missing_required_column(tmp_path):
    header, rows = read_fixture("stop_times.txt")
    i = header.index("departure_time")
    bad = ([c for j, c in enumerate(header) if j != i], [[v for j, v in enumerate(r) if j != i] for r in rows])
    with pytest.raises(GtfsValidationError, match="departure_time"):
        inspect_zip(make_zip(tmp_path / "z.zip", {"stop_times.txt": bad}))


@pytest.mark.parametrize("member", ["../evil.txt", "sub/stops.txt", "..\\evil.txt", ".hidden"])
def test_rejects_unsafe_member_names(tmp_path, member):
    with pytest.raises(GtfsValidationError, match="unsafe"):
        inspect_zip(make_zip(tmp_path / "z.zip", raw_members={member: b"x"}))


def test_rejects_oversize(fixture_zip):
    with pytest.raises(GtfsValidationError, match="exceeds limit"):
        inspect_zip(fixture_zip, max_uncompressed=1000)


def test_rejects_non_zip(tmp_path):
    p = tmp_path / "x.zip"
    p.write_bytes(b"not a zip")
    with pytest.raises(GtfsValidationError, match="not a ZIP"):
        inspect_zip(p)


def test_records_ignored_files_and_extra_columns(tmp_path):
    header, rows = read_fixture("trips.txt")
    extra = (header + ["trip_headsign"], [r + [""] for r in rows])
    info = inspect_zip(make_zip(tmp_path / "z.zip", {"trips.txt": extra},
                                raw_members={"transfers.txt": b"from_stop_id,to_stop_id,transfer_type\n"}))
    assert info.ignored_files == ["transfers.txt"]
    assert info.extra_columns == {"trips.txt": ["trip_headsign"]}


def test_rejects_injection_in_column_name(tmp_path):
    header, rows = read_fixture("agency.txt")
    bad = (header + ['x" text); DROP TABLE gtfs.stops; --'], [r + [""] for r in rows])
    with pytest.raises(GtfsValidationError, match="invalid or duplicate column"):
        inspect_zip(make_zip(tmp_path / "z.zip", {"agency.txt": bad}))
