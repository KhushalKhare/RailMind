"""CLI rendering and modes (baseline on the corridor fixture; agent mode without a key)."""
import datetime as dt

import psycopg
import pytest

import railmind.cli as cli
from conftest import make_zip
from railmind.baseline import BaselineRequest, run_baseline
from railmind.config import Settings
from railmind.ingest.loader import ingest
from railmind.tools.timetable import _load

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def url(migrated_db, tmp_path_factory):
    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("TRUNCATE railmind.dataset_version, railmind.ingestion_run, railmind.active_dataset "
                     "RESTART IDENTITY CASCADE")
    _load.cache_clear()
    ingest(make_zip(tmp_path_factory.mktemp("z") / "c.zip"), migrated_db)
    yield migrated_db
    _load.cache_clear()


def test_render_baseline_has_all_sections_and_labels(url):
    ans = run_baseline(url, BaselineRequest(service_date=dt.date(2027, 1, 7), origin="Peine",
                                            destination="Wolfsburg Hbf", departure_time="07:23",
                                            disruption_kind="delay", delay_min=30))
    text = cli.render(ans)
    for part in ("status: RECOMMENDED", "Disruption [SIMULATED", "Affected connections [DERIVED",
                 "Strategies [SIMULATED", "SYNTHETIC", "Recommendation: strategy B", "verification PASS",
                 "Assumptions", "Data labels", "REAL", "Run metrics (measured)", "08:43", "nothing is executed"):
        assert part in text, part


def test_cli_baseline_main(url, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda: Settings(database_url=url))
    assert cli.main(["--baseline", "--origin", "Peine", "--destination", "Wolfsburg Hbf",
                     "--departure", "07:23", "--cancel"]) == 0
    assert "strategy C" not in capsys.readouterr().out.split("Recommendation")[-1][:40]


def test_cli_agent_mode_without_key(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda: Settings(database_url="postgresql://unused"))
    assert cli.main(["A train from Peine is delayed"]) == 2
    assert "GROQ_API_KEY is not set" in capsys.readouterr().err
