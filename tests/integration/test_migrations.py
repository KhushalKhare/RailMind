import shutil
import uuid

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from railmind.db.migrate import MIGRATIONS_DIR, MigrationError, migrate

pytestmark = pytest.mark.integration


@pytest.fixture
def scratch_db(test_db_url):
    """A throw-away database, so migration tests never touch the shared test schema."""
    name = f"railmind_migtest_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    yield make_conninfo(test_db_url, dbname=name)
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def test_apply_then_noop(scratch_db):
    assert migrate(scratch_db) == ["0001_metadata.sql", "0002_gtfs_core.sql",
                                   "0003_indexes_functions_views.sql", "0004_cascade_gtfs_fks.sql",
                                   "0005_ops_api.sql"]
    assert migrate(scratch_db) == []


def test_refuses_edited_migration(scratch_db, tmp_path):
    mdir = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, mdir)
    migrate(scratch_db, mdir)
    f = mdir / "0002_gtfs_core.sql"
    f.write_text(f.read_text(encoding="utf-8") + "\n-- edited\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="modified after being applied"):
        migrate(scratch_db, mdir)


def test_refuses_deleted_migration(scratch_db, tmp_path):
    mdir = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, mdir)
    migrate(scratch_db, mdir)
    (mdir / "0003_indexes_functions_views.sql").unlink()
    with pytest.raises(MigrationError, match="missing on disk"):
        migrate(scratch_db, mdir)
