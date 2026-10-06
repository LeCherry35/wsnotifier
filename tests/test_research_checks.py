"""`research_checks.apply`: what Python drops from the agent's payload before ingest."""

from __future__ import annotations

import datetime as dt
import uuid

from wsnotifier import research_checks
from wsnotifier.models import Event, Report

TODAY = dt.date(2026, 10, 6)
WINDOW = (TODAY, TODAY + dt.timedelta(days=28))


def _stored(session, **overrides) -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    fields = dict(
        name="Lake Cup",
        level="local",
        start_date=dt.date(2026, 10, 20),
        date_confidence="announced",
        country="Italy",
        city="Como",
        categories=["Pro Men Surf"],
        towboats=[],
        source_url="https://lake.example/cup",
        wakesurf_only=True,
        first_seen_report_id=report.id,
    )
    event = Event(**(fields | overrides))
    session.add(event)
    session.flush()
    return event


def _new(**overrides) -> dict:
    record = {name: None for name in Event.SCHEMA_FIELDS}
    record |= {
        "name": "New Cup",
        "level": "local",
        "start_date": "2026-10-15",
        "date_confidence": "announced",
        "country": "Italy",
        "city": "Como",
        "categories": [],
        "towboats": [],
        "source_url": "https://lake.example/new",
        "wakesurf_only": True,
    }
    return record | overrides


def _payload(new=(), changed=(), verified=()) -> dict:
    return {
        "new_events": list(new),
        "changed_events": list(changed),
        "verified_unchanged": list(verified),
        "report": {"comment": "", "suggested_sources": []},
    }


def test_a_clean_payload_passes_through_untouched(session):
    event = _stored(session)
    payload = _payload(
        new=[_new()],
        changed=[{"id": str(event.id), "start_date": "2026-10-21"}],
    )
    checked, dropped = research_checks.apply(session, payload, WINDOW)
    assert checked == payload
    assert dropped == []


def test_new_events_outside_the_window_or_without_a_source_are_dropped(session):
    payload = _payload(
        new=[
            _new(name="Past", start_date="2026-10-01"),
            _new(name="Far", start_date="2027-03-01"),
            _new(name="Nowhere", source_url=None),
            _new(name="Kept", start_date=WINDOW[1].isoformat()),
        ]
    )
    checked, dropped = research_checks.apply(session, payload, WINDOW)
    assert [e["name"] for e in checked["new_events"]] == ["Kept"]
    assert len(dropped) == 3


def test_a_no_op_correction_is_trimmed_or_moved_to_verified(session):
    one = _stored(session)
    two = _stored(session, name="Other Cup", source_url="https://lake.example/other")
    payload = _payload(
        changed=[
            # Only spelling, case and order: nothing changed.
            {"id": str(one.id), "city": " como", "categories": ["pro men surf"]},
            # One real change beside a no-op.
            {"id": str(two.id), "city": "Como", "start_date": "2026-10-22"},
        ]
    )
    checked, dropped = research_checks.apply(session, payload, WINDOW)
    assert checked["changed_events"] == [{"id": str(two.id), "start_date": "2026-10-22"}]
    assert checked["verified_unchanged"] == [str(one.id)]
    assert len(dropped) == 2


def test_an_id_in_both_lists_keeps_the_correction(session):
    event = _stored(session)
    payload = _payload(
        changed=[{"id": str(event.id), "start_date": "2026-10-22"}],
        verified=[str(event.id)],
    )
    checked, dropped = research_checks.apply(session, payload, WINDOW)
    assert checked["verified_unchanged"] == []
    assert len(checked["changed_events"]) == 1
    assert "both corrected and verified" in dropped[0]


def test_an_unknown_id_is_left_for_ingest_to_count(session):
    payload = _payload(changed=[{"id": str(uuid.uuid4()), "city": "Como"}, {"id": "nope", "city": "X"}])
    checked, dropped = research_checks.apply(session, payload, WINDOW)
    assert checked["changed_events"] == payload["changed_events"]
    assert dropped == []
