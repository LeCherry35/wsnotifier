"""The resources table -> the file the research agent reads.

Two properties carry the weight. A row an event collector cannot work must not
become a lane, and no `stream_*` value may reach one at all: a collector handed
a platform's standing channel URL will find somewhere to put it, and a channel
is not an event's stream. That is the bug this projection exists to prevent.
"""

from __future__ import annotations

import json

import pytest

from wsnotifier.models import Resource
from wsnotifier.registry import (
    REGISTRY_FIELDS,
    RegistryError,
    build_registry,
    entry_url,
    makes_a_lane,
    render_counts,
    write_registry,
)

WWA_FEED = "https://www.thewwa.com/calendar/?ical=1"
WWA_PAGE = "https://www.thewwa.com/calendar"


def _resource(session, **overrides) -> Resource:
    fields = {
        "name": "WWA - World Wake Association event calendar",
        "source_url": WWA_PAGE,
        "homepage_url": "https://www.thewwa.com/",
        "organization": "World Wake Association",
        "organization_type": "federation",
        "resource_type": "calendar",
        "scope": "world",
        "country": None,
        "languages": ["en"],
        "disciplines": ["wakesurf", "wakeboard"],
        "wakesurf_coverage": "mixed",
        "fetch_method": "ics",
        "feed_url": WWA_FEED,
        "access": "open",
        "access_notes": None,
        "update_frequency": "weekly in season",
        "participants_url_notes": None,
        "judges_url_notes": None,
        "results_url_notes": None,
        "athletes_url_notes": None,
        "stream_role": "announcer",
        "stream_link_location": "Under the event's Watch heading.",
        "stream_platforms": ["youtube"],
        "stream_channel_url": "https://youtube.com/@thewwa",
        "stream_schedule_url": None,
        "stream_access": "free",
        "stream_lead_time": "a day or two before",
        "stream_archive": True,
        "stream_notes": None,
        "trust": "high",
        "notes": None,
    }
    fields.update(overrides)
    resource = Resource(**fields)
    session.add(resource)
    session.flush()
    return resource


# --- an empty table -------------------------------------------------------


def test_an_empty_table_is_an_error(session):
    with pytest.raises(RegistryError, match="no active row"):
        build_registry(session)


def test_a_retired_only_table_is_an_error(session):
    _resource(session, active=False)
    with pytest.raises(RegistryError, match="1 row"):
        build_registry(session)


def test_a_table_of_only_unusable_rows_is_search_only(session, tmp_path):
    """Both known calendars prefetched: the run is the search lane and the merge."""
    _resource(session, resource_type="streaming_channel")
    _resource(session, name="CWSA", fetch_method="prefetch", source_url="https://thecwsa.org/events/2026")
    records, counts = build_registry(session)
    assert records == []
    assert counts.skipped == 2
    out = tmp_path / "registry.json"
    write_registry(session, out)
    assert json.loads(out.read_text(encoding="utf-8")) == []
    assert "search only" in render_counts(counts, out)


def test_force_puts_a_prefetched_row_back_as_a_web_lane(session):
    _resource(session, name="CWSA", fetch_method="prefetch", source_url="https://thecwsa.org/events/2026")
    _resource(session, name="IWWF", fetch_method="prefetch", source_url="https://ems.iwwf.sport/Competitions")
    records, counts = build_registry(session, force=("thecwsa.org",))
    assert [(r["name"], r["fetch"], r["lane"]) for r in records] == [
        ("CWSA", "web", "source-01-cwsa")
    ]
    assert counts.forced == 1


def test_a_name_with_nothing_to_slug_still_gets_a_lane(session):
    _resource(session, name="一般社団法人日本ウェイクサーフィン協会")
    records, _ = build_registry(session)
    assert records[0]["lane"] == "source-01"


# --- the projection -------------------------------------------------------


def test_a_row_becomes_a_lane(session):
    _resource(session)
    records, counts = build_registry(session)

    assert counts.entries == 1
    entry = records[0]
    assert set(entry) == {*REGISTRY_FIELDS, "lane"}
    assert entry["lane"] == "source-01-wwa-world-wake-association-event-calendar"
    assert entry["name"] == "WWA - World Wake Association event calendar"
    assert entry["type"] == "calendar"
    assert entry["fetch"] == "ics"
    assert entry["trust"] == "high"
    assert entry["wakesurf_coverage"] == "mixed"
    assert entry["disciplines"] == ["wakesurf", "wakeboard"]


def test_stream_fields_are_withheld(session):
    """A channel is not an event's stream, and research has no field for one."""
    _resource(session)
    records, _ = build_registry(session)

    assert not [key for key in records[0] if key.startswith("stream_")]
    assert "https://youtube.com/@thewwa" not in json.dumps(records)


def test_the_entry_list_directions_reach_a_lane(session):
    """Withheld and carried is the distinction: these hold no URL to misuse.

    A stream_* value handed to an event collector becomes a wrong claim about
    some event, which is why the whole block is dropped. These two are prose
    about how to read the platform - following them lands the collector on a
    page about the event it is already working - so they go over.
    """
    _resource(
        session,
        participants_url_notes=(
            "Entry lists appear as a Start list tab on the event page once "
            "entries close; absent, not empty, before that."
        ),
        judges_url_notes="Season-wide officials PDF under About, one table per event.",
    )
    records, _ = build_registry(session)

    assert "Start list tab" in records[0]["participants_url_notes"]
    assert "officials PDF" in records[0]["judges_url_notes"]


def test_a_platform_nobody_has_surveyed_for_lists_says_so_with_null(session):
    """Null reaches the collector as null - not as an omitted key it cannot read."""
    _resource(session)
    records, _ = build_registry(session)

    assert records[0]["participants_url_notes"] is None
    assert records[0]["judges_url_notes"] is None


def test_organization_type_is_withheld_but_organization_is_not(session):
    """The body's name is a search term; what kind of body it is, trust covers."""
    _resource(session)
    records, _ = build_registry(session)

    assert records[0]["organization"] == "World Wake Association"
    assert "organization_type" not in records[0]


# --- which URL a collector is pointed at ----------------------------------


def test_a_feed_row_is_pointed_at_the_feed(session):
    resource = _resource(session, fetch_method="ics", feed_url=WWA_FEED)
    assert entry_url(resource) == WWA_FEED

    records, _ = build_registry(session)
    # The page survives alongside it: it is where a collector goes when the
    # feed turns out to be empty.
    assert records[0]["source_url"] == WWA_PAGE


def test_a_feed_row_with_no_feed_falls_back_to_the_page(session):
    resource = _resource(session, fetch_method="rss", feed_url=None)
    assert entry_url(resource) == WWA_PAGE


# --- which rows make lanes ------------------------------------------------


@pytest.mark.parametrize("resource_type", ["streaming_channel", "social_profile", "forum"])
def test_a_row_that_is_not_a_listing_makes_no_lane(session, resource_type):
    """These are in the table for the livestream check, not for event lanes."""
    assert not makes_a_lane(_resource(session, resource_type=resource_type))


@pytest.mark.parametrize("resource_type", ["calendar", "results_portal", "news", "other"])
def test_a_listing_row_makes_a_lane(session, resource_type):
    assert makes_a_lane(_resource(session, resource_type=resource_type))


def test_a_manual_row_makes_no_lane(session):
    """Nothing for a collector to fetch: the lane would only report that."""
    assert not makes_a_lane(_resource(session, fetch_method="manual", feed_url=None))


def test_a_retired_row_makes_no_lane(session):
    _resource(session)
    _resource(session, active=False, source_url="https://gone.example/cal", feed_url=None)

    records, counts = build_registry(session)

    assert counts.entries == 1
    assert counts.retired == 1
    assert records[0]["source_url"] == WWA_PAGE


def test_skipped_counts_the_active_rows_that_make_no_lane(session):
    _resource(session)
    _resource(
        session,
        resource_type="streaming_channel",
        source_url="https://youtube.com/@thewwa",
        feed_url=None,
    )

    _, counts = build_registry(session)

    assert (counts.rows, counts.entries, counts.skipped) == (2, 1, 1)


# --- ordering and counts --------------------------------------------------


def test_lanes_run_highest_trust_first(session):
    """The skill runs its first wave in registry order."""
    _resource(session, name="aggregator", trust="low", source_url="https://c.example/")
    _resource(session, name="series", trust="medium", source_url="https://b.example/")
    _resource(session, name="federation", trust="high", source_url="https://a.example/")

    records, _ = build_registry(session)

    assert [r["trust"] for r in records] == ["high", "medium", "low"]


def test_equal_trust_is_ordered_by_name(session):
    _resource(session, name="Zed calendar", source_url="https://z.example/")
    _resource(session, name="alpha calendar", source_url="https://a.example/")

    records, _ = build_registry(session)

    assert [r["name"] for r in records] == ["alpha calendar", "Zed calendar"]


def test_blocked_and_unverified_are_counted(session):
    """Both still get a lane; both are worth seeing in the run log."""
    _resource(session, access="blocked", access_notes="Cloudflare 403")

    records, counts = build_registry(session)

    assert counts.blocked == 1
    assert counts.unverified == 1
    assert records[0]["access_notes"] == "Cloudflare 403"


def test_a_prefetch_row_makes_no_lane(session):
    """IWWF's calendar is read end to end by `iwwf-research` before the agent runs."""
    _resource(session)
    _resource(
        session,
        access="blocked",
        fetch_method="prefetch",
        source_url="https://ems.iwwf.sport/",
        feed_url=None,
    )

    records, counts = build_registry(session)

    assert [r["source_url"] for r in records] == [WWA_PAGE]
    assert counts.skipped == 1
    assert counts.blocked == 0


# --- writing --------------------------------------------------------------


def test_write_registry_writes_json_and_leaves_no_temp(session, tmp_path):
    _resource(session)
    out = tmp_path / "registry.json"
    counts = write_registry(session, out)

    assert counts.entries == 1
    assert len(json.loads(out.read_text(encoding="utf-8"))) == 1
    assert not list(tmp_path.glob("*.tmp"))
