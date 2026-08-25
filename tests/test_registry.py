"""The join: sources.yaml + the resources table -> the file the agent reads.

The property that matters most is the boring one — an empty table must change
nothing — because that is what makes this safe to ship before the survey has
ever run.
"""

from __future__ import annotations

import json

import pytest

from wsnotifier.models import Resource
from wsnotifier.registry import (
    PROJECTED_FIELDS,
    REGISTRY_FIELDS,
    RegistryError,
    build_registry,
    load_registry,
    match_key,
    write_registry,
)

WWA_FEED = "https://www.thewwa.com/calendar/?ical=1"
WWA_PAGE = "https://www.thewwa.com/calendar"

REGISTRY_YAML = """
sources:
  - name: WWA event calendar
    url: https://www.thewwa.com/calendar/?ical=1
    type: federation
    scope: world
    trust: high
    fetch: ics
    notes: >-
      Mixes wakeboard and wakesurf; filter hard.
  - name: IWWF EMS
    url: https://ems.iwwf.sport/
    type: federation
    scope: world
    trust: high
    fetch: prefetch
    notes: Do not fetch this URL.
"""


@pytest.fixture
def registry_file(tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text(REGISTRY_YAML, encoding="utf-8")
    return path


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


# --- reading the registry -------------------------------------------------


def test_load_registry_returns_the_entries(registry_file):
    entries = load_registry(registry_file)
    assert [e["name"] for e in entries] == ["WWA event calendar", "IWWF EMS"]


def test_a_missing_registry_is_an_error(tmp_path):
    with pytest.raises(RegistryError, match="does not exist"):
        load_registry(tmp_path / "nope.yaml")


def test_a_registry_with_no_sources_key_is_an_error(tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text("something_else: []\n", encoding="utf-8")
    with pytest.raises(RegistryError, match="no top-level 'sources' key"):
        load_registry(path)


def test_an_entry_without_a_url_is_an_error(tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text("sources:\n  - name: nameless\n", encoding="utf-8")
    with pytest.raises(RegistryError, match="entry 0 has no url"):
        load_registry(path)


# --- the join -------------------------------------------------------------


def test_an_empty_table_changes_nothing(session, registry_file):
    """The property that makes this safe to ship before the survey has run."""
    records, counts = build_registry(session, registry_file)

    assert counts.entries == 2
    assert counts.enriched == 0
    for record, entry in zip(records, load_registry(registry_file)):
        assert record["resource"] is None
        assert {f: record[f] for f in REGISTRY_FIELDS} == {
            f: entry.get(f) for f in REGISTRY_FIELDS
        }


def test_a_matching_row_is_attached(session, registry_file):
    _resource(session)
    records, counts = build_registry(session, registry_file)

    assert counts.enriched == 1
    attached = records[0]["resource"]
    assert attached["feed_url"] == WWA_FEED
    assert attached["wakesurf_coverage"] == "mixed"
    assert records[1]["resource"] is None


def test_the_match_uses_feed_url_too(session, registry_file):
    """The registry points at the ICS; the survey stored the calendar page."""
    _resource(session, source_url=WWA_PAGE, feed_url=WWA_FEED)
    records, _ = build_registry(session, registry_file)

    # The registry entry's url is the feed, and the row's source_url is not.
    assert records[0]["resource"]["source_url"] == WWA_PAGE


def test_registry_fields_are_never_overwritten(session, registry_file):
    """The operator's worklist wins: the row's own name and trust do not leak."""
    _resource(session, name="Something else entirely", trust="low")
    records, _ = build_registry(session, registry_file)

    assert records[0]["name"] == "WWA event calendar"
    assert records[0]["trust"] == "high"
    assert records[0]["resource"]["trust"] == "low"


def test_stream_fields_are_withheld(session, registry_file):
    """An event collector handed a channel URL puts it in livestream_url."""
    _resource(session)
    records, _ = build_registry(session, registry_file)

    attached = records[0]["resource"]
    assert not [key for key in attached if key.startswith("stream_")]
    assert set(attached) == set(PROJECTED_FIELDS) | {"last_verified_at"}


def test_a_retired_row_is_not_attached(session, registry_file):
    _resource(session, active=False)
    records, counts = build_registry(session, registry_file)

    assert counts.enriched == 0
    assert records[0]["resource"] is None


def test_table_rows_outside_the_registry_are_counted_not_added(session, registry_file):
    """The catalogue is wider than the worklist, and only the worklist makes lanes."""
    _resource(session)
    _resource(session, name="Some club", source_url="https://club.example/cal", feed_url=None)

    records, counts = build_registry(session, registry_file)

    assert len(records) == 2
    assert counts.unmatched_rows == 1


def test_two_rows_claiming_one_url_are_left_unenriched(session, registry_file):
    """An ambiguous match is worse than none: it attaches the wrong platform."""
    _resource(session, source_url=WWA_FEED, feed_url=None)
    _resource(session, name="A copy", source_url=WWA_FEED + "&x=1", feed_url=WWA_FEED)

    records, counts = build_registry(session, registry_file)

    assert counts.ambiguous == 1
    assert counts.enriched == 0
    assert records[0]["resource"] is None


# --- URL matching ---------------------------------------------------------


@pytest.mark.parametrize(
    "left,right",
    [
        ("https://a.example/cal", "https://a.example/cal/"),
        ("https://A.Example/cal", "https://a.example/cal"),
        ("HTTPS://a.example/cal", "https://a.example/cal"),
        ("https://a.example:443/cal", "https://a.example/cal"),
    ],
)
def test_urls_that_are_the_same_entry_point(left, right):
    assert match_key(left) == match_key(right)


@pytest.mark.parametrize(
    "left,right",
    [
        # The whole reason the query survives normalisation.
        ("https://a.example/cal?ical=1", "https://a.example/cal"),
        ("https://a.example/cal", "http://a.example/cal"),
        ("https://a.example/cal", "https://b.example/cal"),
    ],
)
def test_urls_that_are_not(left, right):
    assert match_key(left) != match_key(right)


# --- writing --------------------------------------------------------------


def test_write_registry_writes_json_and_leaves_no_temp(session, registry_file, tmp_path):
    out = tmp_path / "registry.json"
    counts = write_registry(session, registry_file, out)

    assert counts.entries == 2
    assert len(json.loads(out.read_text(encoding="utf-8"))) == 2
    assert not list(tmp_path.glob("*.tmp"))
