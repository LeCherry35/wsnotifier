"""The migrations, run from an empty database: what prod gets, not `create_all`.

The rest of the suite runs on a `create_all`-built database, which never sees a
migration. This builds a throwaway one with `alembic upgrade head` and drops it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

PROJECT_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def migrated(engine):
    from alembic import command
    from alembic.config import Config as AlembicConfig

    url = engine.url.set(database=f"{engine.url.database}_migrate")
    try:
        admin = create_engine(engine.url.set(database="postgres"), isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}"'))
            conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    except OperationalError as exc:
        pytest.skip(f"cannot create a scratch database: {exc}")

    with pytest.MonkeyPatch.context() as mp:
        # env.py reads the URL through config.database_url, which reads this.
        mp.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
        # No ini file, so env.py leaves the test run's logging alone.
        cfg = AlembicConfig()
        cfg.set_main_option("script_location", str(PROJECT_DIR / "alembic"))
        command.upgrade(cfg, "head")

    eng = create_engine(url)
    yield eng
    eng.dispose()
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}"'))
    admin.dispose()


def test_a_migrated_database_takes_a_dedupe_report(migrated):
    with migrated.begin() as conn:
        conn.execute(text("INSERT INTO reports (status, kind) VALUES ('ok', 'dedupe')"))


def test_a_migrated_database_takes_an_audit_report(migrated):
    with migrated.begin() as conn:
        conn.execute(
            text("INSERT INTO reports (status, kind, audit) VALUES ('ok', 'audit', '{\"sportsman_id\": 1}')")
        )


def test_a_migrated_database_holds_one_no_country_rider_per_name(migrated):
    from sqlalchemy.exc import IntegrityError

    insert = text("INSERT INTO sportsmen (name, country) VALUES ('Yana Lapikova', NULL)")
    with migrated.connect() as conn:
        trans = conn.begin()
        conn.execute(insert)
        with pytest.raises(IntegrityError):
            conn.execute(insert)
        trans.rollback()
