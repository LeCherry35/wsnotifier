"""The `resources` table's two load-bearing constraints, against a real Postgres.

Nothing writes this table yet - the skill that fills it is docs/todo.md - so
these tests stand in for the ingest that does not exist, and pin the two rules
the future skill has to obey.
"""

from __future__ import annotations

import pytest
from sqlalchemy.exc import IntegrityError

from wsnotifier.models import Resource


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
    # Everything not skill-facing is pipeline-owned, and there are five of those.
    assert columns - set(Resource.SCHEMA_FIELDS) == {
        "id",
        "active",
        "first_seen_at",
        "last_verified_at",
        "first_seen_report_id",
    }
