from __future__ import annotations

import datetime as dt
import json

from wsnotifier.export import export_known_events, serialize_event
from wsnotifier.ingest import ingest
from wsnotifier.models import Event, Report


def _today() -> dt.date:
    """The date `export.py` filters on.

    UTC, never `date.today()`: the export compares against
    `timezone('utc', now())`, so a local date that has already rolled over makes
    "yesterday" still today by UTC and the past-event test fails for the few
    hours the two disagree.
    """
    return dt.datetime.now(dt.timezone.utc).date()


def _report(session) -> Report:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    return report


def _event(report: Report, **overrides) -> Event:
    fields = {
        "name": "Test Cup",
        "name_en": None,
        "level": "local",
        "start_date": _today() + dt.timedelta(days=10),
        "end_date": None,
        "date_confidence": "announced",
        "country": "Poland",
        "city": "Gdynia",
        "venue": None,
        "organizer": None,
        "sanctioning_body": None,
        "registration_deadline": None,
        "registration_url": None,
        "categories": [],
        "source_url": "https://example.org/test-cup",
        "livestream_url": None,
        "notes": None,
        "wakesurf_only": True,
    }
    fields.update(overrides)
    return Event(**fields, first_seen_report_id=report.id)


def test_empty_database_exports_an_empty_array(session, tmp_path):
    path = tmp_path / "known-events.json"
    assert export_known_events(session, path) == 0
    assert json.loads(path.read_text(encoding="utf-8")) == []


def test_past_events_are_left_out(session, tmp_path):
    report = _report(session)
    session.add(_event(report, name="Future", start_date=_today() + dt.timedelta(days=3)))
    session.add(_event(report, name="Today", start_date=_today()))
    session.add(_event(report, name="Past", start_date=_today() - dt.timedelta(days=1)))
    session.flush()

    path = tmp_path / "known-events.json"
    count = export_known_events(session, path)
    names = {record["name"] for record in json.loads(path.read_text(encoding="utf-8"))}

    assert count == 2
    assert names == {"Future", "Today"}


def test_far_future_events_are_kept_regardless_of_the_lookahead_window(session, tmp_path):
    """The window scopes discovery only.

    An event whose date shifted a year out must still be exported, or the agent
    stops matching it and re-emits it as new forever.
    """
    report = _report(session)
    session.add(_event(report, name="Far", start_date=_today() + dt.timedelta(days=400)))
    session.flush()

    path = tmp_path / "known-events.json"
    assert export_known_events(session, path) == 1


def test_export_shape_is_what_the_skill_expects(session, tmp_path, payload):
    report = _report(session)
    ingest(session, payload, report)
    session.flush()

    path = tmp_path / "known-events.json"
    export_known_events(session, path)
    records = json.loads(path.read_text(encoding="utf-8"))

    assert records, "the real run has future-dated events"
    for record in records:
        assert set(record) == {"id", *Event.SCHEMA_FIELDS}
        assert isinstance(record["id"], str)
        # Dates go out as YYYY-MM-DD strings, matching the schema the agent reads.
        dt.date.fromisoformat(record["start_date"])
        assert isinstance(record["categories"], list)

    emoji = [r for r in records if "❤️" in r["name"]]
    assert emoji, "the emoji name must survive the file round trip"


def test_serialize_event_uses_string_ids_and_iso_dates(session):
    report = _report(session)
    event = _event(report, registration_deadline=dt.date(2026, 9, 1))
    session.add(event)
    session.flush()
    session.refresh(event)

    record = serialize_event(event)
    assert record["id"] == str(event.id)
    assert record["registration_deadline"] == "2026-09-01"


def test_write_is_atomic_no_tmp_file_left_behind(session, tmp_path):
    path = tmp_path / "known-events.json"
    export_known_events(session, path)
    assert list(tmp_path.iterdir()) == [path]
