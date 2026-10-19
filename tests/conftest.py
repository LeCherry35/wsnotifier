"""Shared fixtures. DB tests run against a real Postgres - the compose db by default."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from wsnotifier.models import Base

FIXTURES = Path(__file__).parent / "fixtures"
SKILLS = Path(__file__).resolve().parents[1] / ".claude/skills"
SCHEMA_PATH = Path(__file__).resolve().parents[1] / "wsnotifier/agents/research/schema.json"
LIVE_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "wsnotifier/agents/livestream/schema.json"
RESOURCE_SCHEMA_PATH = SKILLS / "wakesurf-resource-research/reference/schema.json"


@pytest.fixture(autouse=True)
def no_youtube(monkeypatch):
    """Nothing in this suite talks to YouTube. Every read goes through here.

    Added when `attach_search_hits` landed: the day-of export now asks YouTube a
    question for every event whether or not a channel is stored, so a test that
    forgets to stub it silently reaches the live site, takes seconds, and answers
    differently every day. Raising is what turns that into a failure naming the
    test rather than a slow suite nobody looks at.

    Stub above this line - `ytchannel.search`, `ytchannel.listing`,
    `youtube.probe` - the way the existing channel tests do.
    """

    def refuse(url, **kwargs):
        raise AssertionError(f"test reached the network: {url}")

    monkeypatch.setattr("wsnotifier.youtube.read", refuse)
    # And a default answer for the one prefetch the export makes for every event
    # whether or not anything is stored against it: the query ran and matched
    # nothing near today. `listing` gets no default - `tests/test_ytchannel.py`
    # tests that function, and a test that wants a channel read stubs it.
    monkeypatch.setattr("wsnotifier.ytchannel.search", lambda query, **kwargs: [])


@pytest.fixture(autouse=True)
def no_iwwfed_ea(monkeypatch):
    """Nothing in this suite talks to iwwfed-ea.net either. Both seams, refused.

    The same guard as `no_youtube` above and added for the same reason: every
    `wsnotifier iwwfea` tick asks that platform about every event of the day, so a
    test that forgets to stub it reaches the live site, takes seconds, and
    answers differently as the season moves. Most of them never notice today -
    an event whose `source_url` is not an EMS page short-circuits before any
    request - which is precisely what makes the failure worth forcing rather
    than waiting to be surprised by.

    `tests/test_iwwfea.py` stubs these two names itself and tests them.
    """

    def refuse(url, **kwargs):
        raise AssertionError(f"test reached iwwfed-ea.net: {url}")

    monkeypatch.setattr("wsnotifier.iwwfea._read", refuse)
    monkeypatch.setattr("wsnotifier.iwwfea._status", refuse)


@pytest.fixture(autouse=True)
def no_cwsa(monkeypatch):
    """Nor to thecwsa.org: `post-today` and `record-results` read CWSA event
    pages. `tests/test_cwsa.py` stubs `_read` itself."""

    def refuse(url, **kwargs):
        raise AssertionError(f"test reached thecwsa.org: {url}")

    monkeypatch.setattr("wsnotifier.cwsa._read", refuse)


@pytest.fixture(autouse=True)
def no_rideline(monkeypatch):
    """Nor to Rideline (Firebase): `record-results` and `results --yesterday`
    sign in when a config carries the login, as one from a laptop's .env does.
    `tests/test_rideline.py` gives each client its own `_post`. The per-process
    clients are dropped, so no test sees another's sign-in or catalogue."""

    def refuse(self, url, *args, **kwargs):
        raise AssertionError(f"test reached Rideline: {url}")

    monkeypatch.setattr("wsnotifier.rideline.Client._post", refuse)
    monkeypatch.setattr("wsnotifier.rideline._CLIENTS", {})


@pytest.fixture(autouse=True)
def no_ems_or_model(monkeypatch):
    """Nor to ems.iwwf.sport, nor to the model `iwwf-research` asks.

    `research` now starts with IWWF research, so any test that reaches
    `cmd_research` without stubbing both would fetch the live calendar and
    spend a real `claude -p` call. `tests/test_iwwf.py` stubs `_read` itself.
    """

    def refuse(*args, **kwargs):
        raise AssertionError(f"test reached EMS or the IWWF model: {args[:1]}")

    monkeypatch.setattr("wsnotifier.iwwf._read", refuse)
    monkeypatch.setattr("wsnotifier.prefetch_enrich.enrich", refuse)


@pytest.fixture(autouse=True)
def no_channel_preview(monkeypatch):
    """Nor to t.me: `review-feed` reads the channel's public preview.
    `tests/test_feed.py` stubs `_read` itself."""

    def refuse(url, **kwargs):
        raise AssertionError(f"test reached t.me: {url}")

    monkeypatch.setattr("wsnotifier.feed._read", refuse)


@pytest.fixture(autouse=True)
def no_alerts(monkeypatch):
    """Nor to the alert chats. Set rather than deleted: `load_config` runs
    `load_dotenv(override=False)`, which would put a deleted variable right back
    from a laptop's .env - and the default target is the chat bot, whose token
    sits in .env for the bot - so every failure test would message a real chat.
    `tests/test_alerts.py` builds its own config with alerts on."""
    monkeypatch.setenv("ALERTS", "false")
    monkeypatch.setenv("ALERT_CHAT_ID", "")


@pytest.fixture(scope="session")
def schema_path() -> Path:
    return SCHEMA_PATH


@pytest.fixture(scope="session")
def live_schema_path() -> Path:
    return LIVE_SCHEMA_PATH


@pytest.fixture(scope="session")
def resource_schema_path() -> Path:
    return RESOURCE_SCHEMA_PATH


@pytest.fixture(scope="session")
def payload() -> dict:
    """The real 2026-08-20 agent run."""
    return json.loads((FIXTURES / "research-output.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def todays_events_path() -> Path:
    """The livestream check's input file: four events running the same day.

    `.sample.` in the name on purpose. These files are what the pipeline hands
    the agent, and a fixture named exactly `todays-events.json` is a decoy the
    agent can find and read instead of the real one - which is what happened on
    2026-08-21, before the prompt started passing absolute paths.
    """
    return FIXTURES / "todays-events.sample.json"


@pytest.fixture(scope="session")
def live_payload() -> dict:
    """An assembled livestream output covering all four events."""
    return json.loads(
        (FIXTURES / "livestream-output.sample.json").read_text(encoding="utf-8")
    )


def _test_database_url():
    """A database of its own, so tests never see or disturb dev data."""
    from wsnotifier.config import database_url

    override = os.environ.get("TEST_DATABASE_URL")
    if override:
        return make_url(override)

    base = make_url(database_url())
    target = base.set(database=f"{base.database or 'wsnotifier'}_test")

    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :name"),
            {"name": target.database},
        ).scalar()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{target.database}"'))
    admin.dispose()
    return target


@pytest.fixture(scope="session")
def engine():
    try:
        url = _test_database_url()
        eng = create_engine(url, pool_pre_ping=True)
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
    except OperationalError as exc:
        pytest.skip(f"no database available: {exc}")
    Base.metadata.create_all(eng)
    return eng


@pytest.fixture
def session(engine):
    """A session inside a transaction that is always rolled back.

    Tests see a real Postgres - arrays, uuid defaults, CHECK constraints - and
    leave nothing behind, so they are safe against the dev database.
    """
    conn = engine.connect()
    trans = conn.begin()
    sess = Session(bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint")
    try:
        yield sess
    finally:
        sess.close()
        trans.rollback()
        conn.close()
