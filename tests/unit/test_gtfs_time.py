import pytest

from railmind.ingest.gtfs_time import format_gtfs_time, parse_gtfs_time


@pytest.mark.parametrize("text, seconds", [
    ("08:27:00", 30420),
    ("8:27:00", 30420),
    ("00:00:00", 0),
    ("24:00:00", 86400),
    ("24:02:00", 86520),        # real value from trip 10033 in the snapshot
    ("30:02:00", 108120),       # maximum time in the snapshot
])
def test_parse(text, seconds):
    assert parse_gtfs_time(text) == seconds


@pytest.mark.parametrize("seconds", [0, 30420, 86399, 86400, 86520, 108120])
def test_round_trip(seconds):
    assert parse_gtfs_time(format_gtfs_time(seconds)) == seconds


def test_format_zero_pads():
    assert format_gtfs_time(30420) == "08:27:00"
    assert format_gtfs_time(108120) == "30:02:00"


@pytest.mark.parametrize("bad", ["25:61:00", "8:27", "", " 08:27:00", "08:27:60", "1234:00:00", "-1:00:00", "aa:bb:cc"])
def test_rejects_invalid(bad):
    with pytest.raises(ValueError):
        parse_gtfs_time(bad)


def test_format_rejects_negative():
    with pytest.raises(ValueError):
        format_gtfs_time(-1)
