from __future__ import annotations

import copy
import datetime as dt

from sqlalchemy import func, select

from wsnotifier import locations
from wsnotifier.ingest import ingest
from wsnotifier.models import Event, Location, Report


def _report(session) -> Report:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    return report


def _event(session, report, **overrides) -> Event:
    fields = dict(
        name="Test Cup",
        level="local",
        start_date=dt.date(2026, 9, 5),
        date_confidence="announced",
        country="Ukraine",
        city="Kyiv",
        venue="BreakWater Club",
        categories=[],
        source_url="https://example.org/test-cup",
        wakesurf_only=True,
        first_seen_report_id=report.id,
    )
    fields.update(overrides)
    event = Event(**fields)
    session.add(event)
    session.flush()
    return event


def test_an_event_added_without_a_location_gets_one(session):
    event = _event(session, _report(session))

    assert event.location_id is not None
    assert (event.location.venue, event.location.city, event.location.country) == (
        "BreakWater Club",
        "Kyiv",
        "Ukraine",
    )
    assert event.location.country_code == "UA"


def test_the_same_place_spelled_differently_is_one_row(session):
    report = _report(session)
    first = _event(session, report)
    second = _event(
        session, report, name="Other Cup", venue="  breakwater club ", city="KYIV"
    )

    assert first.location_id == second.location_id
    assert session.scalar(select(func.count()).select_from(Location)) == 1


def test_two_new_events_in_one_flush_share_a_row(session):
    report = _report(session)
    for name in ("A", "B"):
        session.add(
            Event(
                name=name,
                level="local",
                start_date=dt.date(2026, 9, 5),
                date_confidence="announced",
                country="Italy",
                city="Gozzano",
                venue="Lago d'Orta",
                categories=[],
                source_url=f"https://example.org/{name}",
                wakesurf_only=True,
                first_seen_report_id=report.id,
            )
        )
    session.flush()

    assert session.scalar(select(func.count()).select_from(Location)) == 1


def test_a_hit_moves_last_seen(session):
    report = _report(session)
    event = _event(session, report)
    later = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)

    found, created = locations.find_or_create(
        session, country="Ukraine", city="Kyiv", venue="BreakWater Club", now=later
    )

    assert not created and found.id == event.location_id
    assert found.last_seen_at == later


def test_ingest_places_every_new_event_and_counts_new_places(session, payload):
    report = _report(session)

    counts = ingest(session, payload, report)
    session.flush()

    events = session.scalars(select(Event)).all()
    assert all(e.location_id is not None for e in events)
    assert counts.new_locations == session.scalar(
        select(func.count()).select_from(Location)
    )
    assert counts.relocated == 0


def test_a_corrected_venue_moves_the_event_and_keeps_the_old_place(session, payload):
    report = _report(session)
    ingest(session, payload, report)
    session.flush()
    event = session.scalars(select(Event).order_by(Event.name)).first()
    old = event.location_id

    correction = copy.deepcopy(payload)
    correction["new_events"] = []
    correction["verified_unchanged"] = []
    correction["changed_events"] = [{"id": str(event.id), "venue": "Somewhere New"}]
    counts = ingest(session, correction, _report(session))
    session.flush()

    assert counts.relocated == 1 and counts.new_locations == 1
    assert event.location_id != old
    assert event.location.venue == "Somewhere New"
    assert session.get(Location, old) is not None


def test_a_club_is_matched_by_venue_in_the_riders_country(session):
    _event(session, _report(session))

    club = locations.club_for(session, "breakwater club", "UKR")

    assert club is not None and club.venue == "BreakWater Club"
    assert locations.club_for(session, "BreakWater Club", "POL") is None
    assert locations.club_for(session, "Flip Club", "UKR") is None
    assert locations.club_for(session, "", "UKR") is None


def test_a_club_two_places_answer_to_is_not_guessed(session):
    report = _report(session)
    _event(session, report)
    _event(session, report, name="Other", city="Lviv")

    assert locations.club_for(session, "BreakWater Club", "UKR") is None
