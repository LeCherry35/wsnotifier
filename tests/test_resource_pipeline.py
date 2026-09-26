"""The resource pipeline's two ends: the export, and the upsert that reads it back.

The handoff in the middle is the agent's, and untested here as the other two
pipelines' agent steps are. What is tested is every way the payload can decide
the table: insert, update, verify, retire, and the two things JSON Schema cannot
express — a key that matches nothing, and a key claimed by two arrays at once.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from wsnotifier.models import Report, Resource
from wsnotifier.ytchannel import ChannelVideo
from wsnotifier.resources import (
    READ_ONLY_FIELDS,
    Counts,
    export_known_resources,
    ingest_resources,
    render_summary,
    serialize_resource,
    write_targets,
)
from wsnotifier.validate import ValidationFailed, load_and_validate

WWA = "https://www.thewwa.com/calendar/?ical=1"
IWWF = "https://ems.iwwf.sport/"


def _never_listed(url: str):
    raise AssertionError(f"a web target is not a channel: {url}")


def _one_broadcast(url: str):
    """What `ytchannel.listing` returns, without a network."""
    return [
        ChannelVideo(
            video_id="abc123XYZ",
            url="https://www.youtube.com/watch?v=abc123XYZ",
            title="Day 2 finals",
            state="ended",
            note=None,
        )
    ]


def _record(**overrides) -> dict:
    """A full skill-emitted record: every schema field present, as required."""
    fields = {
        "name": "WWA - World Wake Association event calendar",
        "source_url": WWA,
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
        "feed_url": WWA,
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
        "stream_platforms": ["youtube"],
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
    return fields


def _payload(**overrides) -> dict:
    payload = {
        "resources": [],
        "verified_unchanged": [],
        "retired": [],
        "report": {"comment": "a run"},
    }
    payload.update(overrides)
    return payload


def _report(session) -> Report:
    report = Report(status="running", kind="resource")
    session.add(report)
    session.flush()
    return report


def _stored(session, **overrides) -> Resource:
    resource = Resource(**_record(**overrides))
    session.add(resource)
    session.flush()
    return resource


# --- export ---------------------------------------------------------------


def test_export_writes_the_schema_fields_plus_the_read_only_ones(session, tmp_path):
    _stored(session)
    path = tmp_path / "known-resources.json"

    assert export_known_resources(session, path) == 1

    records = json.loads(path.read_text(encoding="utf-8"))
    assert set(records[0]) == set(Resource.SCHEMA_FIELDS) | set(READ_ONLY_FIELDS)
    assert records[0]["source_url"] == WWA
    assert records[0]["active"] is True


def test_export_dates_the_row_the_skill_plans_lanes_by(session, tmp_path):
    """`last_verified_at` is half of the sweep rule; without it that half is inert."""
    stored = _stored(session)
    stored.last_verified_at = dt.datetime(2026, 8, 25, 9, 22, tzinfo=dt.timezone.utc)
    session.flush()
    path = tmp_path / "known-resources.json"
    export_known_resources(session, path)

    # ISO-8601, not a datetime repr: json.dumps would have raised on the latter.
    record = json.loads(path.read_text(encoding="utf-8"))[0]
    assert record["last_verified_at"] == "2026-08-25T09:22:00+00:00"


def test_a_never_verified_row_exports_a_null_not_a_crash(session, tmp_path):
    """The hand-seeded case: no run has ever touched it, and that is legal."""
    stored = _stored(session)
    stored.last_verified_at = None
    session.flush()
    path = tmp_path / "known-resources.json"
    export_known_resources(session, path)

    assert json.loads(path.read_text(encoding="utf-8"))[0]["last_verified_at"] is None


def test_export_carries_no_id(session, tmp_path):
    """source_url is the key end to end; a uuid the agent must echo back is not."""
    _stored(session)
    path = tmp_path / "known-resources.json"
    export_known_resources(session, path)

    assert "id" not in json.loads(path.read_text(encoding="utf-8"))[0]


def test_export_includes_retired_platforms(session, tmp_path):
    """A retired row the skill cannot see is one it researches again next run."""
    _stored(session)
    session.query(Resource).update({"active": False})
    path = tmp_path / "known-resources.json"

    assert export_known_resources(session, path) == 1
    assert json.loads(path.read_text(encoding="utf-8"))[0]["active"] is False


def test_serialize_matches_what_ingest_accepts(session):
    """The two ends of the handoff agree on the field set, or the loop is broken."""
    exported = serialize_resource(_stored(session))
    for field in READ_ONLY_FIELDS:
        del exported[field]
    assert set(exported) == set(_record())


# --- upsert ---------------------------------------------------------------


def test_an_unseen_source_url_is_an_insert(session):
    report = _report(session)

    counts = ingest_resources(session, _payload(resources=[_record()]), report)
    session.flush()

    assert (counts.new, counts.updated) == (1, 0)
    stored = session.query(Resource).one()
    assert stored.source_url == WWA
    assert stored.first_seen_report_id == report.id
    assert stored.last_verified_at is not None


def test_a_known_source_url_is_an_update(session):
    original = _stored(session)
    report = _report(session)

    counts = ingest_resources(
        session,
        _payload(resources=[_record(trust="medium", stream_role="broadcaster")]),
        report,
    )
    session.flush()

    assert (counts.new, counts.updated) == (0, 1)
    assert session.query(Resource).count() == 1
    session.refresh(original)
    assert original.trust == "medium"
    assert original.stream_role == "broadcaster"
    # An update never re-owns the row: first_seen stays with the run that found it.
    assert original.first_seen_report_id is None


def test_an_update_replaces_fields_wholesale(session):
    """A null in the payload erases. SKILL.md §5 is what stops that being a bug."""
    original = _stored(session)
    report = _report(session)

    ingest_resources(
        session,
        _payload(resources=[_record(stream_role="none", stream_link_location=None)]),
        report,
    )
    session.flush()
    session.refresh(original)

    assert original.stream_link_location is None


def test_re_emitting_a_retired_platform_revives_it(session):
    original = _stored(session)
    original.active = False
    session.flush()

    ingest_resources(session, _payload(resources=[_record()]), _report(session))
    session.flush()
    session.refresh(original)

    assert original.active is True


def test_verified_unchanged_only_stamps_the_time(session):
    original = _stored(session, trust="low")
    report = _report(session)

    counts = ingest_resources(session, _payload(verified_unchanged=[WWA]), report)
    session.flush()
    session.refresh(original)

    assert counts.verified == 1
    assert original.trust == "low"
    assert original.last_verified_at is not None


def test_retired_deactivates_without_deleting(session):
    original = _stored(session)
    report = _report(session)

    counts = ingest_resources(session, _payload(retired=[WWA]), report)
    session.flush()
    session.refresh(original)

    assert counts.retired == 1
    assert original.active is False
    assert session.query(Resource).count() == 1


def test_a_platform_no_array_names_is_untouched(session):
    original = _stored(session)
    original.last_verified_at = None
    session.flush()

    ingest_resources(session, _payload(), _report(session))
    session.flush()
    session.refresh(original)

    assert original.last_verified_at is None
    assert original.active is True


# --- what JSON Schema cannot see ------------------------------------------


def test_an_unknown_key_in_verified_unchanged_is_dropped_not_inserted(session):
    """A hallucinated URL must not become a row with every field null."""
    report = _report(session)

    counts = ingest_resources(
        session, _payload(verified_unchanged=[IWWF], retired=[WWA]), report
    )
    session.flush()

    assert counts.unmatched == 2
    assert (counts.verified, counts.retired) == (0, 0)
    assert session.query(Resource).count() == 0
    assert report.unmatched_count == 2


def test_a_url_in_two_arrays_is_counted_and_resolved_by_precedence(session):
    _stored(session)
    report = _report(session)

    counts = ingest_resources(
        session,
        _payload(resources=[_record(trust="low")], verified_unchanged=[WWA]),
        report,
    )
    session.flush()

    assert counts.conflicts == 1
    # The full record wins: it is the stronger claim.
    assert (counts.updated, counts.verified) == (1, 0)
    assert session.query(Resource).one().trust == "low"


def test_retired_loses_to_a_full_record(session):
    _stored(session)
    report = _report(session)

    counts = ingest_resources(
        session, _payload(resources=[_record()], retired=[WWA]), report
    )
    session.flush()

    assert (counts.updated, counts.retired) == (1, 0)
    assert session.query(Resource).one().active is True


def test_the_counts_land_on_the_report_row(session):
    _stored(session)
    _stored(session, source_url=IWWF, name="IWWF EMS")
    report = _report(session)

    ingest_resources(
        session,
        _payload(
            resources=[_record(source_url="https://new.example/cal", name="New")],
            verified_unchanged=[WWA],
            retired=[IWWF],
        ),
        report,
    )

    assert report.new_count == 1
    assert report.changed_count == 0
    assert report.verified_count == 1
    assert report.retired_count == 1
    assert report.unmatched_count == 0
    assert report.comment == "a run"


def test_render_summary_hides_the_zero_rows():
    quiet = render_summary(Counts(1, 2, 3, 0, 0, 0))
    assert "retired=0" in quiet and "unmatched" not in quiet

    loud = render_summary(Counts(0, 0, 0, 0, 2, 1))
    assert "unmatched=2" in loud and "conflicts=1" in loud


# --- the schema the agent is held to --------------------------------------


def _write(tmp_path, payload) -> object:
    path = tmp_path / "resource-output.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_a_full_payload_validates(tmp_path, resource_schema_path):
    path = _write(tmp_path, _payload(resources=[_record()], verified_unchanged=[IWWF]))
    assert load_and_validate(path, resource_schema_path)["resources"][0]["name"]


def test_a_record_missing_a_field_is_rejected(tmp_path, resource_schema_path):
    record = _record()
    del record["stream_lead_time"]
    path = _write(tmp_path, _payload(resources=[record]))

    with pytest.raises(ValidationFailed, match="stream_lead_time"):
        load_and_validate(path, resource_schema_path)


def test_an_unknown_stream_role_is_rejected(tmp_path, resource_schema_path):
    path = _write(tmp_path, _payload(resources=[_record(stream_role="maybe")]))

    with pytest.raises(ValidationFailed, match="stream_role"):
        load_and_validate(path, resource_schema_path)


def test_the_three_arrays_are_required(tmp_path, resource_schema_path):
    payload = _payload()
    del payload["retired"]
    path = _write(tmp_path, payload)

    with pytest.raises(ValidationFailed, match="retired"):
        load_and_validate(path, resource_schema_path)


def test_the_schema_covers_every_skill_facing_column(resource_schema_path):
    """The contract and the table cannot drift apart silently."""
    schema = json.loads(resource_schema_path.read_text(encoding="utf-8"))
    fields = schema["$defs"]["resource"]["properties"]

    assert set(fields) == set(Resource.SCHEMA_FIELDS)
    assert set(schema["$defs"]["resource"]["required"]) == set(Resource.SCHEMA_FIELDS)


@pytest.mark.parametrize(
    ("field", "limit"), [("notes", 300), ("results_url_notes", 300), ("stream_lead_time", 120)]
)
def test_an_overlong_note_fails_validation(tmp_path, resource_schema_path, field, limit):
    """Notes stored in the table stay brief: the schema caps them."""
    payload = _payload(resources=[_record()])
    payload["resources"][0][field] = "x" * limit
    load_and_validate(_write(tmp_path, payload), resource_schema_path)

    payload["resources"][0][field] = "x" * (limit + 1)
    with pytest.raises(ValidationFailed, match=field):
        load_and_validate(_write(tmp_path, payload), resource_schema_path)


# --- the targets handoff -------------------------------------------------


def test_a_web_target_is_written_as_the_url_it_was_typed_as(tmp_path):
    path = tmp_path / "resource-targets.json"
    write_targets(path, [WWA], fetch_listing=_never_listed)

    assert json.loads(path.read_text(encoding="utf-8")) == [{"url": WWA}]


def test_a_channel_target_carries_the_listing_the_collector_cannot_read(tmp_path):
    """The prefetch, and the reason a channel target works at all.

    A collector's fetcher renders the tab to markdown and the listing is built
    in JavaScript, so an unaided channel comes back as footer links and reads as
    a channel that broadcasts nothing. Same field name and shape the day-of
    check receives, so the two skills argue about one thing.
    """
    path = tmp_path / "resource-targets.json"
    write_targets(
        path, ["https://www.youtube.com/@ukrwake"], fetch_listing=_one_broadcast
    )

    entry = json.loads(path.read_text(encoding="utf-8"))[0]
    assert entry["url"] == "https://www.youtube.com/@ukrwake"
    assert entry["channel_streams"]["channel_url"] == "https://www.youtube.com/@ukrwake"
    assert entry["channel_streams"]["videos"][0]["title"] == "Day 2 finals"


def test_a_channel_that_will_not_read_is_still_a_target(tmp_path):
    """Worth surveying anyway: how a platform resists reading is itself a row."""
    path = tmp_path / "resource-targets.json"
    write_targets(path, ["https://www.youtube.com/@ukrwake"], fetch_listing=lambda url: None)

    assert json.loads(path.read_text(encoding="utf-8")) == [
        {"url": "https://www.youtube.com/@ukrwake"}
    ]


def test_the_url_is_never_tidied_on_its_way_into_the_file(tmp_path):
    """`source_url` is the upsert key: a corrected one makes a second row."""
    path = tmp_path / "resource-targets.json"
    write_targets(path, ["http://example.org/calendar/"], fetch_listing=_never_listed)

    assert json.loads(path.read_text(encoding="utf-8"))[0]["url"] == (
        "http://example.org/calendar/"
    )
