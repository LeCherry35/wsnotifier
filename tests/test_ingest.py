from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import func, select

from wsnotifier.ingest import ingest
from wsnotifier.models import Event, Report


def _open_report(session) -> Report:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    return report


def test_ingests_the_real_run(session, payload):
    report = _open_report(session)
    counts = ingest(session, payload, report)
    session.flush()

    assert counts.new == 10
    assert session.scalar(select(func.count()).select_from(Event)) == 10
    assert (report.new_count, report.changed_count, report.verified_count) == (10, 0, 0)


def test_records_the_agent_report_on_the_run_row(session, payload):
    report = _open_report(session)
    ingest(session, payload, report)
    session.flush()

    assert report.comment == payload["report"]["comment"]
    assert report.suggested_sources == payload["report"]["suggested_sources"]


def test_every_event_is_traceable_to_its_run(session, payload):
    report = _open_report(session)
    ingest(session, payload, report)
    session.flush()

    events = session.scalars(select(Event)).all()
    assert {e.first_seen_report_id for e in events} == {report.id}
    assert all(isinstance(e.id, uuid.UUID) for e in events)
    assert all(e.first_seen_at is not None for e in events)


def test_text_survives_the_round_trip(session, payload):
    report = _open_report(session)
    ingest(session, payload, report)
    session.flush()
    session.expire_all()

    names = set(session.scalars(select(Event.name)))
    # Emoji and original casing, verbatim: the skill never normalizes a name and
    # neither does the pipeline.
    assert "Centurion I❤️Surf Classic" in names
    assert "SURF PLAY CHAMP 2026" in names


def test_types_are_real_types_not_strings(session, payload):
    report = _open_report(session)
    ingest(session, payload, report)
    session.flush()
    session.expire_all()

    event = session.scalars(
        select(Event).where(Event.name == "Nautique Masters Wakesurf Championships presented by GM Marine")
    ).one()
    assert isinstance(event.start_date, dt.date)
    assert isinstance(event.categories, list)
    assert isinstance(event.wakesurf_only, bool)

    with_categories = session.scalars(
        select(Event).where(func.array_length(Event.categories, 1) > 0)
    ).all()
    assert with_categories, "expected at least one event with wakesurf divisions"
    assert all(isinstance(c, str) for e in with_categories for c in e.categories)


def test_counts_ids_it_deliberately_ignores(session, payload):
    """changed/verified ids are counted and dropped - no rows are touched."""
    report = _open_report(session)
    stubbed = dict(payload)
    stubbed["new_events"] = []
    stubbed["changed_events"] = ["a", "b"]
    stubbed["verified_unchanged"] = ["c"]

    counts = ingest(session, stubbed, report)
    session.flush()

    assert (counts.new, counts.changed, counts.verified) == (0, 2, 1)
    assert session.scalar(select(func.count()).select_from(Event)) == 0
