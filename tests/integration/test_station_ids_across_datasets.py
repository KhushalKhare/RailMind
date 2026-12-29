"""BUG-008: station ids are validated against the *pinned* dataset, not against any dataset in the DB."""
import datetime as dt

import pytest

from conftest import make_zip, read_fixture
from railmind.ingest.loader import ingest
from railmind.tools.base import UnknownStation
from railmind.tools.context import RunContext
from railmind.tools.routing import find_alternative_routes
from railmind.tools.stations import check_station_ids
from railmind.tools.timetable import _load

pytestmark = pytest.mark.integration
D = dt.date(2027, 1, 7)
NEW = "zz_test_only_station"        # TEST INPUT (synthetic stop), not railway data


def test_station_from_other_dataset_is_unknown(db, tmp_path):
    _load.cache_clear()
    a = ingest(make_zip(tmp_path / "a.zip"), db)
    header, rows = read_fixture("stops.txt")
    extra = dict.fromkeys(header, "")
    extra.update(stop_name="Synthetic test station", stop_id=NEW, stop_lat="52.3", stop_lon="10.2", location_type="1")
    b = ingest(make_zip(tmp_path / "b.zip", {"stops.txt": (header, rows + [[extra[h] for h in header]])}), db)
    assert a.dataset_id != b.dataset_id

    ctx_a = RunContext.create(db, D, dataset_id=a.dataset_id)
    ctx_b = RunContext.create(db, D, dataset_id=b.dataset_id)
    check_station_ids(ctx_b, destination_station_id=NEW)            # exists in B
    with pytest.raises(UnknownStation, match=f"not a station in dataset {a.dataset_id}"):
        check_station_ids(ctx_a, destination_station_id=NEW)
    r = find_alternative_routes(ctx_a, "e3z", NEW, "07:53")
    assert r.status == "UNKNOWN_STATION"
    _load.cache_clear()
