"""The `resources` table's two load-bearing constraints, against a real Postgres.

The constraints the resource survey's ingest has to obey, and the URL matching
that joins a stored event to the platform it was found on.
"""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy.exc import IntegrityError

from wsnotifier import resources as resources_mod
from wsnotifier.models import Event, Report, Resource


def _resource(**overrides) -> Resource:
    fields = {
        "name": "WWA - World Wake Association event calendar",
        "source_url": "https://www.thewwa.com/calendar/?ical=1",
        "homepage_url": "https://www.thewwa.com/",
        "organization": "World Wake Association",
        "organization_type": "federation",
        "resource_type": "calendar",
        "scope": "world",
        "country": None,
        "languages": ["en"],
        "disciplines": ["wakesurf", "wakeboard", "wakeskate"],
        "wakesurf_coverage": "mixed",
        "fetch_method": "ics",
        "feed_url": "https://www.thewwa.com/calendar/?ical=1",
        "access": "open",
        "access_notes": None,
        "update_frequency": "weekly in season",
        "participants_url_notes": None,
        "judges_url_notes": None,
        "results_url_notes": None,
        "athletes_url_notes": None,
        "stream_role": "announcer",
        "stream_link_location": (
            "Follow the feed row to its series page; the stream link sits under "
            "the event's Watch heading, added a day or two out."
        ),
        "stream_platforms": ["youtube", "facebook"],
        "stream_channel_url": None,
        "stream_schedule_url": None,
        "stream_access": "free",
        "stream_lead_time": "a day or two before",
        "stream_archive": True,
        "stream_notes": None,
        "trust": "high",
        "notes": None,
    }
    fields.update(overrides)
    return Resource(**fields)


def test_round_trips_with_defaults(session):
    session.add(_resource())
    session.flush()

    stored = session.query(Resource).one()
    assert stored.id is not None
    assert stored.active is True
    assert stored.first_seen_at is not None
    # Nullable here, unlike on Event: a hand-seeded row belongs to no run.
    assert stored.first_seen_report_id is None
    assert stored.stream_platforms == ["youtube", "facebook"]


def test_server_defaults_cover_the_unresearched_row(session):
    """The minimum a row can be created with, and what the database fills in."""
    session.add(
        Resource(
            name="Some club",
            source_url="https://club.example/events",
            organization_type="club",
            resource_type="calendar",
            scope="PL",
            wakesurf_coverage="incidental",
            fetch_method="web",
            access="open",
            trust="low",
        )
    )
    session.flush()

    stored = session.query(Resource).one()
    assert stored.stream_role == "unknown"
    assert stored.stream_access == "unknown"
    assert stored.stream_link_location is None
    assert stored.languages == []
    assert stored.disciplines == []
    #: Not False. False is the claim that streams are taken down.
    assert stored.stream_archive is None


@pytest.mark.parametrize("stream_role", ["broadcaster", "aggregator", "announcer"])
def test_a_streaming_platform_must_say_where_the_links_are(session, stream_role):
    session.add(_resource(stream_role=stream_role, stream_link_location=None))
    with pytest.raises(IntegrityError, match="ck_resources_stream_link_location"):
        session.flush()


@pytest.mark.parametrize("stream_role", ["none", "unknown"])
def test_a_platform_with_no_streams_has_nothing_to_describe(session, stream_role):
    session.add(_resource(stream_role=stream_role, stream_link_location=None))
    session.flush()

    assert session.query(Resource).one().stream_link_location is None


def test_source_url_is_the_natural_key(session):
    session.add(_resource())
    session.flush()
    session.add(_resource(name="The same feed, found again"))
    with pytest.raises(IntegrityError, match="uq_resources_source_url"):
        session.flush()


def test_enum_columns_are_checked(session):
    session.add(_resource(organization_type="conglomerate"))
    with pytest.raises(IntegrityError, match="ck_resources_org_type"):
        session.flush()


def test_schema_fields_are_all_columns(session):
    """SCHEMA_FIELDS is what the future ingest will splat; a typo there is silent."""
    columns = set(Resource.__table__.columns.keys())
    assert set(Resource.SCHEMA_FIELDS) <= columns
    # Everything not skill-facing is pipeline-owned, and there are six of those.
    assert columns - set(Resource.SCHEMA_FIELDS) == {
        "id",
        "active",
        "first_seen_at",
        "last_verified_at",
        "first_seen_report_id",
        "youtube_channels_url",
    }


# --- the join to events --------------------------------------------------
#
# `events.resource_id` is what lets the livestream check reach a platform's
# stream_* knowledge for a given event. Nothing the agent returns decides it.


def _event(report_id, source_url: str) -> Event:
    return Event(
        name="Test Cup",
        name_en=None,
        level="local",
        start_date=dt.date(2026, 8, 22),
        end_date=None,
        date_confidence="announced",
        country="Poland",
        city=None,
        venue=None,
        organizer=None,
        sanctioning_body=None,
        registration_deadline=None,
        registration_url=None,
        participants_url=None,
        judges_url=None,
        categories=[],
        source_url=source_url,
        notes=None,
        wakesurf_only=True,
        first_seen_report_id=report_id,
    )


def _report(session) -> int:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    return report.id


@pytest.mark.parametrize(
    "source_url, matches",
    [
        ("https://www.thewwa.com/event/panda-wake-games/", True),
        # www. is dropped on both sides: a platform's calendar and the event
        # links on it disagree about it constantly.
        ("https://thewwa.com/event/x/", True),
        ("http://www.thewwa.com:80/event/x/", True),
        ("https://notthewwa.com/event/x/", False),
        # A host that merely ends the same way is a different host.
        ("https://evil-thewwa.com/x", False),
        ("", False),
    ],
)
def test_an_event_matches_the_platform_it_was_found_on(source_url, matches):
    resource = _resource()
    found = resources_mod.match_resource([resource], source_url)
    assert (found is resource) == matches


def test_the_most_specific_platform_wins_a_shared_host():
    """The normal case, not the exception: a federation routinely runs a
    calendar, a results portal and a news row on one domain."""
    calendar = _resource(source_url="https://fed.example/calendar/", trust="medium")
    results = _resource(source_url="https://fed.example/results/", trust="high")

    found = resources_mod.match_resource(
        [results, calendar], "https://fed.example/calendar/2026/x"
    )
    assert found is calendar


def test_trust_breaks_a_tie_when_no_row_is_a_prefix():
    low = _resource(source_url="https://fed.example/a", trust="low")
    high = _resource(source_url="https://fed.example/b", trust="high")

    found = resources_mod.match_resource([low, high], "https://fed.example/c/event")
    assert found is high


def test_a_retired_platform_never_claims_an_event():
    """`active: false` is the operator saying the platform is gone. Linking new
    events to it would quietly resurrect it."""
    resource = _resource()
    resource.active = False
    assert resources_mod.match_resource([resource], "https://www.thewwa.com/x") is None


def test_link_events_fills_only_what_is_null(session):
    report_id = _report(session)
    session.add(_resource())
    session.add(_event(report_id, "https://www.thewwa.com/event/x/"))
    session.add(_event(report_id, "https://nobody.example/y"))
    session.flush()

    assert resources_mod.link_events(session) == (1, 1)
    # Re-running changes nothing: the linked row is no longer null, and the
    # unmatched one still matches nothing.
    assert resources_mod.link_events(session) == (0, 1)


def test_a_platform_surveyed_later_picks_up_the_events_waiting_for_it(session):
    """The case a once-at-insert fill would never handle, and the one that
    actually happens: the events land months before anyone surveys the site."""
    report_id = _report(session)
    session.add(_event(report_id, "https://www.thewwa.com/event/x/"))
    session.flush()

    assert resources_mod.link_events(session) == (0, 1)

    session.add(_resource())
    session.flush()

    assert resources_mod.link_events(session) == (1, 0)


def test_an_existing_link_is_left_alone(session):
    """Re-pointing an event at a different platform is a decision, not a
    backfill, and nothing here is entitled to make it."""
    report_id = _report(session)
    broad = _resource(source_url="https://www.thewwa.com/")
    session.add(broad)
    event = _event(report_id, "https://www.thewwa.com/calendar/x")
    session.add(event)
    session.flush()
    resources_mod.link_events(session)
    session.flush()
    assert event.resource_id == broad.id

    specific = _resource(source_url="https://www.thewwa.com/calendar/", trust="high")
    session.add(specific)
    session.flush()

    assert resources_mod.link_events(session) == (0, 0)
    assert event.resource_id == broad.id
