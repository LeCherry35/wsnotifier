from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path

import pytest

from wsnotifier import iwwf, livestream, ytchannel
from wsnotifier.livestream import (
    EventTargetError,
    _iwwf_competition_id,
    attach_channel_streams,
    attach_found_channels,
    attach_previous_checks,
    attach_search_hits,
    attach_source_text,
    export_events,
    load_and_verify,
    render_summary,
    resolve_event_ids,
    select_events,
)
from wsnotifier.models import Event, Report, Resource
from wsnotifier.validate import ValidationFailed


def _today() -> dt.date:
    """UTC, matching the `timezone('utc', now())` the query filters on."""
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
        "start_date": _today(),
        "end_date": None,
        "date_confidence": "announced",
        "country": "Poland",
        "city": "Gdynia",
        "venue": None,
        "organizer": None,
        "sanctioning_body": None,
        "registration_deadline": None,
        "registration_url": None,
        "participants_url": None,
        "judges_url": None,
        "categories": [],
        "source_url": "https://example.org/test-cup",
        "notes": None,
        "wakesurf_only": True,
    }
    fields.update(overrides)
    return Event(**fields, first_seen_report_id=report.id)


def _write(path, payload) -> object:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _export(session, tmp_path, **kwargs):
    """The two handoff files, as `wsnotifier live` writes them."""
    events = tmp_path / "todays-events.json"
    platforms = tmp_path / "platforms.json"
    kwargs.setdefault("with_source_text", False)
    kwargs.setdefault("day", _today())
    counts = export_events(session, events, platforms, **kwargs)
    return counts, events, platforms


def _resource(**overrides) -> Resource:
    fields = {
        "name": "Example Federation",
        "source_url": "https://example.org/calendar",
        "homepage_url": "https://example.org/",
        "organization": "Example Federation",
        "organization_type": "federation",
        "resource_type": "calendar",
        "scope": "world",
        "country": None,
        "languages": ["en"],
        "disciplines": ["wakesurf"],
        "wakesurf_coverage": "mixed",
        "fetch_method": "web",
        "feed_url": None,
        "access": "open",
        "access_notes": None,
        "update_frequency": None,
        "stream_role": "broadcaster",
        "stream_link_location": "Under the schedule table, a 'Watch live' block.",
        "stream_platforms": ["youtube"],
        "stream_channel_url": "https://youtube.example/@example/streams",
        "stream_schedule_url": None,
        "stream_access": "free",
        "stream_lead_time": "a week out",
        "stream_archive": True,
        "stream_notes": None,
        "trust": "high",
        "notes": None,
    }
    fields.update(overrides)
    return Resource(**fields)


# --- export --------------------------------------------------------------


def test_empty_database_exports_an_empty_array(session, tmp_path):
    counts, events, platforms = _export(session, tmp_path)
    assert (counts.events, counts.platforms, counts.fetched) == (0, 0, 0)
    assert json.loads(events.read_text(encoding="utf-8")) == []
    assert json.loads(platforms.read_text(encoding="utf-8")) == []


def test_an_event_running_today_is_one_that_started_and_has_not_finished(session, tmp_path):
    """The whole point of the day-of pass: a championship is checked every day
    it runs, not only on the day it opened."""
    report = _report(session)
    day = _today()
    session.add(_event(report, name="Single day", start_date=day))
    session.add(
        _event(
            report,
            name="Mid-championship",
            start_date=day - dt.timedelta(days=2),
            end_date=day + dt.timedelta(days=1),
        )
    )
    session.add(
        _event(
            report,
            name="Final day",
            start_date=day - dt.timedelta(days=2),
            end_date=day,
        )
    )
    session.add(_event(report, name="Tomorrow", start_date=day + dt.timedelta(days=1)))
    session.add(
        _event(
            report,
            name="Finished yesterday",
            start_date=day - dt.timedelta(days=3),
            end_date=day - dt.timedelta(days=1),
        )
    )
    session.add(_event(report, name="Yesterday, single day", start_date=day - dt.timedelta(days=1)))
    session.flush()

    counts, path, _ = _export(session, tmp_path)
    names = {record["name"] for record in json.loads(path.read_text(encoding="utf-8"))}

    assert counts.events == 3
    assert names == {"Single day", "Mid-championship", "Final day"}


def test_export_shape_is_what_the_skill_expects(session, tmp_path):
    report = _report(session)
    session.add(
        _event(
            report,
            name="Стрім Кап ❤️",
            registration_deadline=dt.date(2026, 9, 1),
        )
    )
    session.flush()

    _, path, _ = _export(session, tmp_path)
    (record,) = json.loads(path.read_text(encoding="utf-8"))

    assert set(record) == {
        "id",
        "platform_urls",
        "source_text",
        # What each of this event's YouTube channels is broadcasting, read by
        # the pipeline because the agent's fetcher cannot see a channel tab.
        "channel_streams",
        # And what YouTube's own search returned for the event's name, and for
        # its venue when the name matched nothing near today.
        "youtube_search",
        # What only the day-of pass needs: which day of the run this is, and
        # every day already stored for the event.
        "day_number",
        "stream_day",
        "total_days",
        "known_streams",
        *Event.SCHEMA_FIELDS,
    }
    assert isinstance(record["id"], str)
    assert record["name"] == "Стрім Кап ❤️"
    assert record["registration_deadline"] == "2026-09-01"
    # The day the check is answering for, which is what makes a per-day answer
    # possible at all.
    assert record["day_number"] == 1
    assert record["stream_day"] == _today().isoformat()
    assert record["total_days"] == 1
    assert record["known_streams"] == []


def test_write_is_atomic_no_tmp_file_left_behind(session, tmp_path):
    _, events, platforms = _export(session, tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [events.name, platforms.name]
    )


# --- the join to the resources table -------------------------------------


def test_an_event_carries_the_platform_it_was_found_on(session, tmp_path):
    """The point of the rewrite: the check is handed the platform's stream
    knowledge instead of re-deriving it from the event page every run."""
    report = _report(session)
    resource = _resource(source_url="https://thewwa.example/events/")
    session.add(resource)
    session.add(
        _event(report, source_url="https://thewwa.example/events/panda-wake-games/")
    )
    session.flush()

    counts, events, platforms = _export(session, tmp_path)
    (record,) = json.loads(events.read_text(encoding="utf-8"))
    (platform,) = json.loads(platforms.read_text(encoding="utf-8"))

    assert counts.linked == 1
    assert record["platform_urls"] == ["https://thewwa.example/events/"]
    assert platform["source_url"] == "https://thewwa.example/events/"
    assert platform["stream_link_location"] is not None


def test_every_cited_platform_is_in_the_platforms_file(session, tmp_path):
    """The file's one invariant. A linked platform with no stream knowledge -
    `stream_role: unknown`, which the stream filter drops - would otherwise
    leave an event pointing at a row the agent cannot see."""
    report = _report(session)
    session.add(
        _resource(
            source_url="https://unsurveyed.example/events/",
            stream_role="unknown",
            stream_link_location=None,
            stream_channel_url=None,
            stream_lead_time=None,
        )
    )
    session.add(_event(report, source_url="https://unsurveyed.example/events/x"))
    session.flush()

    _, events, platforms = _export(session, tmp_path)
    cited = {url for r in json.loads(events.read_text(encoding="utf-8")) for url in r["platform_urls"]}
    known = {p["source_url"] for p in json.loads(platforms.read_text(encoding="utf-8"))}

    assert cited == {"https://unsurveyed.example/events/"}
    assert cited <= known


def test_an_event_with_no_surveyed_platform_carries_an_empty_list(session, tmp_path):
    """The common case while the table is young, and not a failure."""
    report = _report(session)
    session.add(_event(report, source_url="https://nobody-surveyed.example/open"))
    session.flush()

    counts, events, _ = _export(session, tmp_path)
    (record,) = json.loads(events.read_text(encoding="utf-8"))

    assert record["platform_urls"] == []
    assert (counts.linked, counts.unlinked) == (0, 1)


def test_a_platform_that_streams_is_exported_even_with_no_event_on_it(session, tmp_path):
    """SKILL.md §4: an EMS-sourced championship finds its federation's channel
    in this file, and the federation has no event of its own today."""
    report = _report(session)
    session.add(_resource(source_url="https://federation.example/", country="UA"))
    session.add(_event(report, source_url="https://ems.iwwf.sport/x?Id=1"))
    session.flush()

    _, _, platforms = _export(session, tmp_path)
    known = {p["source_url"] for p in json.loads(platforms.read_text(encoding="utf-8"))}

    assert known == {"https://federation.example/"}


# --- aiming it at one event ----------------------------------------------


def test_no_arguments_means_todays_events(session):
    assert resolve_event_ids(None) is None
    assert resolve_event_ids([]) is None


def test_a_mistyped_id_is_caught_before_any_work_happens():
    with pytest.raises(EventTargetError) as exc:
        resolve_event_ids(["not-a-uuid"])
    assert "not an event id" in str(exc.value)


def test_a_repeated_id_is_one_target():
    same = "8f2a1c44-9e3b-4d17-a0c5-1b6e2f7d3a90"
    assert len(resolve_event_ids([same, same])) == 1


def test_a_targeted_run_ignores_dates_entirely(session, tmp_path):
    """The whole point of naming an event: 'nothing at 07:00' is a question
    worth asking again, and next week's event is worth checking today."""
    report = _report(session)
    future = _event(report, name="Next month", start_date=_today() + dt.timedelta(days=30))
    session.add(future)
    session.add(_event(report, name="Running today"))
    session.flush()

    counts, events, _ = _export(session, tmp_path, event_ids=[future.id])
    (record,) = json.loads(events.read_text(encoding="utf-8"))

    assert counts.events == 1
    assert record["name"] == "Next month"


def test_an_id_matching_no_row_fails_rather_than_checking_the_rest(session):
    """Unlike a URL handed to `source`, which is a discovery, an event id is a
    claim about a row that should exist."""
    import uuid

    report = _report(session)
    session.add(_event(report))
    session.flush()

    missing = uuid.UUID("00000000-0000-4000-8000-000000000000")
    with pytest.raises(EventTargetError) as exc:
        select_events(session, [missing])
    assert str(missing) in str(exc.value)


# --- the source the agent cannot fetch -----------------------------------


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://ems.iwwf.sport/Competitions/Details?Id=12345", "12345"),
        ("https://ems.iwwf.sport/Competitions/Details?Id=12345&tab=2", "12345"),
        ("https://ems.iwwf.sport/Competitions/Details", None),
        ("https://ems.iwwf.sport/Competitions/Details?Id=", None),
        # A host that merely ends the same way is not the same host.
        ("https://notems.iwwf.sport.example.com/x?Id=9", None),
        ("https://www.thewwa.com/event/panda-wake-games/", None),
        ("", None),
    ],
)
def test_only_real_ems_urls_are_prefetched(url, expected):
    assert _iwwf_competition_id(url) == expected


def test_the_ems_page_is_fetched_for_the_agent(monkeypatch):
    """WebFetch gets a 403 on ems.iwwf.sport every time, so an EMS-sourced event
    could otherwise only ever come back `unreachable`."""
    calls = []
    monkeypatch.setattr(
        iwwf, "fetch_detail_text", lambda cid: calls.append(cid) or "the page text"
    )
    records = [
        {"source_url": "https://www.thewwa.com/event/x/", "source_text": None},
        {
            "source_url": "https://ems.iwwf.sport/Competitions/Details?Id=12345",
            "source_text": None,
        },
    ]

    assert attach_source_text(records) == (1, 0)
    assert calls == ["12345"]
    assert records[1]["source_text"] == "the page text"
    # Every other host the agent fetches itself, so nothing is spent on it here.
    assert records[0]["source_text"] is None


def test_a_failed_ems_fetch_leaves_the_run_standing(monkeypatch):
    monkeypatch.setattr(iwwf, "fetch_detail_text", lambda cid: None)
    records = [
        {
            "source_url": "https://ems.iwwf.sport/Competitions/Details?Id=12345",
            "source_text": None,
        }
    ]

    assert attach_source_text(records) == (1, 1)
    assert records[0]["source_text"] is None


# --- the channel prefetch -------------------------------------------------
#
# The agent's fetcher renders a channel tab to markdown and the listing is built
# in JavaScript, so the page comes back as footer links and an absence there
# looks exactly like a channel that is not streaming. Its only readable channel
# URL was `/@handle/live`, a single slot resolving to the current or next
# broadcast - so on 2026-08-29, with seven broadcasts on the CWSA channel, it saw
# the Asian Championship while asking about the North American final and reported
# `none_found` all day. This is that page, read here and handed over as data.

CHANNEL = "https://www.youtube.com/@wakesurf"
OTHER_CHANNEL = "https://www.youtube.com/channel/UCother"
#: What the page states about itself, and what a collector builds a feed URL
#: from. Read off the channel page the listing already fetched.
CHANNEL_ID = "UCDvI34N0RkAhMKRaDlr9g7w"


def _platform(**overrides) -> dict:
    record = {"source_url": "https://thecwsa.org/events/2026", "stream_channel_url": CHANNEL}
    record.update(overrides)
    return record


def _record(**overrides) -> dict:
    record = {
        "platform_urls": ["https://thecwsa.org/events/2026"],
        "known_streams": [],
        "channel_streams": [],
    }
    record.update(overrides)
    return record


def _video(video_id="gfUSrPRWGug", title="LIVE: 2026 CWSA North American Championship"):
    return ytchannel.ChannelVideo(
        video_id=video_id, url=ytchannel.watch_url(video_id), title=title
    )


@pytest.fixture()
def channels(monkeypatch):
    """Every channel fetch this run made, in order. No network."""
    asked = []

    def read_channel(url, **kwargs):
        asked.append(url)
        return [_video()], CHANNEL_ID

    monkeypatch.setattr(ytchannel, "read_channel", read_channel)
    monkeypatch.setattr(ytchannel, "enrich", lambda videos, **kw: videos)
    monkeypatch.setattr(ytchannel, "near", lambda videos, **kw: videos)
    return asked


def test_the_channel_listing_is_handed_over_as_data(channels):
    records = [_record()]

    assert attach_channel_streams(records, [_platform()]) == (1, 0, 1)
    (entry,) = records[0]["channel_streams"]
    assert entry["channel_url"] == CHANNEL
    assert entry["videos"][0]["url"] == "https://www.youtube.com/watch?v=gfUSrPRWGug"
    assert entry["videos"][0]["title"].endswith("North American Championship")


def test_one_channel_carrying_three_championships_is_one_fetch(channels):
    """The weekend that broke this: NA, European and Asian all on @wakesurf."""
    records = [_record(), _record(), _record()]

    assert attach_channel_streams(records, [_platform()]) == (1, 0, 1)
    assert channels == [CHANNEL]
    assert all(len(r["channel_streams"]) == 1 for r in records)


def test_two_spellings_of_one_channel_are_not_two_fetches(channels):
    """A row holding the id form and a stored `@handle` alias are one channel."""
    records = [
        _record(
            known_streams=[{"day_number": 1, "url": "https://www.youtube.com/@wakesurf/live"}]
        )
    ]

    assert attach_channel_streams(records, [_platform()]) == (1, 0, 1)
    assert channels == [CHANNEL]
    assert len(records[0]["channel_streams"]) == 1


def test_a_channel_named_only_by_yesterdays_stored_stream_is_still_read(channels):
    """Day 1's URL is not day 2's answer, but it does say where this event broadcasts."""
    records = [
        _record(
            platform_urls=[],
            known_streams=[{"day_number": 1, "url": ytchannel.watch_url("abc")}],
        )
    ]

    # A watch URL is not a channel, so there is nothing here to read.
    assert attach_channel_streams(records, [_platform()]) == (0, 0, 0)
    assert records[0]["channel_streams"] == []

    records = [_record(platform_urls=[], known_streams=[{"day_number": 1, "url": OTHER_CHANNEL}])]
    assert attach_channel_streams(records, [_platform()]) == (1, 0, 1)
    assert channels == [OTHER_CHANNEL]


def test_a_channel_that_could_not_be_read_is_absent_not_empty(monkeypatch):
    """`[]` means read and quiet; a missing entry means the question went unasked."""
    monkeypatch.setattr(ytchannel, "read_channel", lambda url, **kw: (None, None))
    records = [_record()]

    assert attach_channel_streams(records, [_platform()]) == (0, 1, 0)
    assert records[0]["channel_streams"] == []


def test_a_channel_read_and_quiet_is_a_real_finding(monkeypatch):
    monkeypatch.setattr(ytchannel, "read_channel", lambda url, **kw: ([], CHANNEL_ID))
    records = [_record()]

    assert attach_channel_streams(records, [_platform()]) == (1, 0, 0)
    assert records[0]["channel_streams"] == [
        {"channel_url": CHANNEL, "channel_id": CHANNEL_ID, "videos": []}
    ]


def test_a_platform_with_no_channel_costs_nothing(channels):
    records = [_record()]

    assert attach_channel_streams(records, [_platform(stream_channel_url=None)]) == (0, 0, 0)
    assert channels == []


def test_only_the_platforms_this_event_points_at_are_read(channels):
    """A federation's channel is not read for an event found on another platform."""
    records = [_record(platform_urls=["https://elsewhere.example/calendar"])]

    assert attach_channel_streams(records, [_platform()]) == (0, 0, 0)
    assert channels == []


def test_only_the_entries_near_today_cost_a_watch_page(monkeypatch):
    """The tail of a channel tab is last season and must not be probed."""
    probed = []
    monkeypatch.setattr(
        ytchannel,
        "read_channel",
        lambda url, **kw: (
            [_video(), _video("FD6_EYrpuno", "2025 CWSA World Championship")],
            CHANNEL_ID,
        ),
    )
    monkeypatch.setattr(ytchannel, "near", lambda videos, **kw: videos[:1])
    monkeypatch.setattr(
        ytchannel, "enrich", lambda videos, **kw: probed.extend(videos) or videos
    )
    records = [_record()]

    assert attach_channel_streams(records, [_platform()]) == (1, 0, 1)
    assert [v.video_id for v in probed] == ["gfUSrPRWGug"]


def test_the_export_leaves_the_field_present_when_nothing_was_fetched(session, tmp_path):
    """`with_source_text=False` is the no-network export; the key still exists."""
    report = _report(session)
    session.add(_event(report, start_date=_today(), end_date=_today()))
    session.commit()

    counts, events, _ = _export(session, tmp_path)
    assert json.loads(events.read_text(encoding="utf-8"))[0]["channel_streams"] == []
    assert (counts.channels, counts.channels_failed, counts.broadcasts) == (0, 0, 0)


# --- validation ----------------------------------------------------------


def test_the_reference_output_validates(live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path):
    out = _write(tmp_path / "livestream-output.json", live_payload)
    payload = load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert len(payload["checked"]) == 4
    assert {item["stream_status"] for item in payload["checked"]} == {
        "confirmed",
        "likely",
        "too_early",
        "unreachable",
    }


def test_a_skipped_event_fails_the_run(live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path):
    """The check JSON Schema cannot make: a run that quietly dropped events
    would otherwise pass as clean, and 'no stream' would look the same as
    'never looked'."""
    broken = copy.deepcopy(live_payload)
    dropped = broken["checked"].pop(1)
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert [f"no entry for exported event {dropped['id']}" in e for e in exc.value.errors].count(True) == 1


def test_an_invented_event_fails_the_run(live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path):
    broken = copy.deepcopy(live_payload)
    extra = copy.deepcopy(broken["checked"][0])
    extra["id"] = "00000000-0000-4000-8000-000000000000"
    broken["checked"].append(extra)
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("was not in todays-events.sample.json" in e for e in exc.value.errors)


def test_a_duplicated_event_fails_the_run(live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path):
    broken = copy.deepcopy(live_payload)
    broken["checked"].append(copy.deepcopy(broken["checked"][0]))
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("appears more than once" in e for e in exc.value.errors)


def test_a_dead_lane_becomes_an_unreachable_entry_not_a_hole(live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path):
    """The orchestrator's fallback when a per-event lane writes no file.

    It cannot drop the event - `id_errors` fails the whole run over a missing
    id, so one dead lane would cost every other event of the day its answer.
    What it writes instead is an entry that requested nothing: empty
    `pages_checked` is the honest record of a lane that died before its first
    fetch, and it is why that array has no `minItems`.
    """
    payload = copy.deepcopy(live_payload)
    entry = payload["checked"][1]
    entry.update(
        stream_status="unreachable",
        stored_url_status="absent",
        links=[],
        platforms_used=[],
        pages_checked=[],
        note="lane died without reporting",
    )
    out = _write(tmp_path / "livestream-output.json", payload)

    verified = load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert verified["checked"][1]["pages_checked"] == []


def test_a_missing_input_file_is_an_error_not_a_pass(live_payload, live_schema_path, platforms_path, tmp_path):
    out = _write(tmp_path / "livestream-output.json", live_payload)
    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, tmp_path / "gone.json", platforms_path)
    assert any("does not exist" in e for e in exc.value.errors)


def test_an_unknown_stream_status_is_rejected(live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path):
    broken = copy.deepcopy(live_payload)
    broken["checked"][0]["stream_status"] = "probably"
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("stream_status" in e for e in exc.value.errors)


def test_a_link_without_evidence_is_rejected(live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path):
    broken = copy.deepcopy(live_payload)
    del broken["checked"][0]["links"][0]["evidence"]
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("evidence" in e for e in exc.value.errors)


def test_a_link_that_is_not_a_url_is_rejected(live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path):
    """Needs the jsonschema[format] extra to bite - without it every string
    passes as a uri."""
    broken = copy.deepcopy(live_payload)
    broken["checked"][0]["links"][0]["url"] = "the organizer's youtube"
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("uri" in e for e in exc.value.errors)


def test_extra_keys_are_rejected(live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path):
    broken = copy.deepcopy(live_payload)
    broken["checked"][0]["confidence"] = "high"
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("confidence" in e for e in exc.value.errors)


# --- the platform cross-checks -------------------------------------------
#
# The same class of rule as the id check: JSON Schema never sees the platforms
# file, so it cannot know whether a cited platform was ever handed over.


def test_an_invented_platform_fails_the_run(
    live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path
):
    """`platforms_used` carries claims about rows the pipeline supplied. One
    that matches nothing is the only hallucination detector this check has."""
    broken = copy.deepcopy(live_payload)
    broken["checked"][0]["platforms_used"] = ["https://invented.example/calendar"]
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("invented.example" in e for e in exc.value.errors)


def test_a_platform_note_about_an_unknown_platform_fails_the_run(
    live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path
):
    """A note is a correction to a stored row. A note about a row that does not
    exist would be written back to nothing, or worse, to the wrong platform."""
    broken = copy.deepcopy(live_payload)
    broken["report"]["platform_notes"][0]["source_url"] = "https://nowhere.example/"
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("nowhere.example" in e for e in exc.value.errors)


def test_too_early_without_a_lead_time_fails_the_run(
    live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path
):
    """`too_early` is a claim about a platform's habits. Without a stored
    `stream_lead_time` behind it, it decays into a softer `none_found` and the
    distinction stops meaning anything."""
    broken = copy.deepcopy(live_payload)
    # EMS is stream_role: none and carries no lead time.
    broken["checked"][2]["platforms_used"] = ["https://ems.iwwf.sport/Competitions"]
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("too_early" in e and "stream_lead_time" in e for e in exc.value.errors)


def test_too_early_citing_no_platform_at_all_fails_the_run(
    live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path
):
    broken = copy.deepcopy(live_payload)
    broken["checked"][2]["platforms_used"] = []
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("too_early" in e for e in exc.value.errors)


def test_citing_no_platform_is_fine_for_every_other_status(
    live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path
):
    """An event with no surveyed platform is the common case, not an error."""
    fine = copy.deepcopy(live_payload)
    fine["checked"][0]["platforms_used"] = []
    fine["checked"][1]["platforms_used"] = []
    out = _write(tmp_path / "livestream-output.json", fine)

    assert load_and_verify(out, live_schema_path, todays_events_path, platforms_path)


def test_a_missing_platforms_file_is_an_error_not_a_pass(
    live_payload, live_schema_path, todays_events_path, tmp_path
):
    out = _write(tmp_path / "livestream-output.json", live_payload)
    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, tmp_path / "gone.json")
    assert any("does not exist" in e for e in exc.value.errors)


def test_an_unknown_directions_value_is_rejected(
    live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path
):
    broken = copy.deepcopy(live_payload)
    broken["report"]["platform_notes"][0]["directions"] = "mostly right"
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("directions" in e for e in exc.value.errors)


def test_a_platform_note_without_a_note_is_rejected(
    live_payload, live_schema_path, todays_events_path, platforms_path, tmp_path
):
    """A note saying only 'stale' tells the next survey nothing to rewrite from."""
    broken = copy.deepcopy(live_payload)
    broken["report"]["platform_notes"][0]["note"] = ""
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path, platforms_path)
    assert any("note" in e for e in exc.value.errors)


# --- summary -------------------------------------------------------------


def test_the_summary_leads_with_the_streams_that_exist(live_payload):
    text = render_summary(live_payload, today=dt.date(2026, 8, 22))
    lines = text.splitlines()

    assert lines[0] == (
        "livestream check 2026-08-22: 4 event(s) — "
        "confirmed=1 likely=1 too_early=1 unreachable=1"
    )
    statuses = [line.strip().split("]")[0][1:] for line in lines if line.startswith("  [")]
    assert statuses == ["confirmed", "likely", "too_early", "unreachable"]


def test_the_summary_carries_the_link_and_flags_a_dead_stored_url(live_payload):
    text = render_summary(live_payload, today=dt.date(2026, 8, 22))

    assert "event_stream: https://www.youtube.com/watch?v=stored-stream-id" in text
    assert "starts 2026-08-22T17:00:00+00:00" in text
    # The likely event has no stream link, so its channel link is shown instead.
    assert "channel: https://www.youtube.com/@waterski-ukraine/streams" in text
    assert "stored URL for day 3 is dead" in text
    assert "agent comment:" in text


def test_a_quiet_day_says_so_without_pretending_to_have_checked(live_payload):
    empty = {"checked": [], "report": {"comment": ""}}
    assert render_summary(empty, today=dt.date(2026, 8, 22)) == (
        "livestream check 2026-08-22: no events running today"
    )


def test_the_summary_names_the_platforms_worth_re_surveying(live_payload):
    """The loop back into `wsnotifier source`. A stored stream_link_location
    that has gone stale is only ever discovered by this check, and only worth
    discovering if the operator sees it."""
    text = render_summary(live_payload, today=dt.date(2026, 8, 22))

    assert "platforms worth re-surveying (1):" in text
    assert "stale: https://surfplay.example.jp/" in text
    assert "no longer in the details table" in text
    # `held` is the survey being right, which is not an action.
    assert "https://www.thewwa.com/events/" not in text.split("re-surveying")[1]


def test_a_run_that_leaned_on_no_platforms_says_nothing_about_them(live_payload):
    quiet = copy.deepcopy(live_payload)
    quiet["report"]["platform_notes"] = []
    assert "re-surveying" not in render_summary(quiet, today=dt.date(2026, 8, 22))


# --- the summary's view of a link that belongs to another day -------------
#
# The links are filed under the day they belong to rather than dropped, so
# nothing downstream is wrong. This line is the operator's only sight of the
# agent answering off-day, and a count that climbs is the thing to look at.

OFF_DAY_EVENT = "0dcc2818-9a8b-4285-8d29-a300fe53468c"


def _off_day_events(tmp_path):
    """One event, day 2 of 2, at a venue two hours ahead of UTC."""
    path = tmp_path / "todays-events.json"
    path.write_text(
        json.dumps(
            [
                {
                    "id": OFF_DAY_EVENT,
                    "name": "CWSA European Championship",
                    "start_date": "2026-08-29",
                    "end_date": "2026-08-30",
                    "timezone": "Europe/Belgrade",
                    "day_number": 2,
                    "stream_day": "2026-08-30",
                    "total_days": 2,
                }
            ]
        ),
        encoding="utf-8",
    )
    return path


def _off_day_payload():
    def link(url, label, starts_at):
        return {
            "url": url,
            "kind": "event_stream",
            "platform": "youtube",
            "title": label,
            "title_en": None,
            "label": label,
            "day_number": None,
            "starts_at": starts_at,
            "evidence": "the channel listing",
        }

    return {
        "checked": [
            {
                "id": OFF_DAY_EVENT,
                "name": "CWSA European Championship",
                "day_number": 2,
                "platforms_used": [],
                "stream_status": "confirmed",
                "stored_url_status": "absent",
                "links": [
                    link(
                        "https://www.youtube.com/watch?v=wne7D18ZqBg",
                        "… - Day 2",
                        "2026-08-30T08:00:32+00:00",
                    ),
                    link(
                        "https://www.youtube.com/watch?v=R47XgXu6dK8",
                        "… - Day 1",
                        "2026-08-29T08:06:02+00:00",
                    ),
                ],
                "pages_checked": [],
                "note": None,
            }
        ],
        "report": {"comment": "", "platform_notes": []},
    }


def test_the_day_context_comes_from_the_file_the_agent_was_handed(tmp_path):
    context = livestream.day_context(_off_day_events(tmp_path))

    assert context[OFF_DAY_EVENT].day == dt.date(2026, 8, 30)
    assert context[OFF_DAY_EVENT].day_number == 2
    assert livestream.day_context(tmp_path / "nothing.json") == {}


def test_the_summary_prints_the_link_for_the_day_it_was_asked_about(tmp_path):
    """Without the context it printed the earliest link, which is yesterday's."""
    text = render_summary(
        _off_day_payload(),
        today=dt.date(2026, 8, 30),
        context=livestream.day_context(_off_day_events(tmp_path)),
    )

    assert "event_stream: https://www.youtube.com/watch?v=wne7D18ZqBg" in text


def test_the_summary_names_the_link_it_filed_under_another_day(tmp_path):
    text = render_summary(
        _off_day_payload(),
        today=dt.date(2026, 8, 30),
        context=livestream.day_context(_off_day_events(tmp_path)),
    )

    assert "filed under 2026-08-29, not this day" in text
    assert "R47XgXu6dK8" in text


def test_a_clean_answer_names_nothing(tmp_path):
    payload = _off_day_payload()
    payload["checked"][0]["links"] = payload["checked"][0]["links"][:1]

    text = render_summary(
        payload,
        today=dt.date(2026, 8, 30),
        context=livestream.day_context(_off_day_events(tmp_path)),
    )

    assert "filed under" not in text


def test_a_summary_with_no_context_is_what_it_always_was(live_payload):
    """`cmd_live_validate` has only the output file, and still prints a summary."""
    assert render_summary(live_payload, today=dt.date(2026, 8, 22)) == render_summary(
        live_payload, today=dt.date(2026, 8, 22), context=None
    )


# --- the rung below the channels ------------------------------------------


def _hit(video_id="aaa", title="2026 Test Cup - Day 1", state=ytchannel.LIVE, **kw):
    return ytchannel.ChannelVideo(
        video_id=video_id,
        url=ytchannel.watch_url(video_id),
        title=title,
        state=state,
        channel_url="https://www.youtube.com/@wakesurf",
        channel_name="CWSA",
        **kw,
    )


def _searchable(**overrides) -> dict:
    record = _record(
        name="Test Cup", venue="Aqua Park Vranje", stream_day="2026-09-02"
    )
    record.update(overrides)
    return record


@pytest.fixture()
def searches(monkeypatch):
    """Every query this run asked, in order, and what each one answered.

    `answers` maps a query to its result; anything unlisted comes back `[]`, the
    "ran and matched nothing" answer that opens the venue rung.
    """
    asked: list[str] = []
    answers: dict[str, list | None] = {}

    def search(query, **kwargs):
        asked.append(query)
        return answers.get(query, [])

    monkeypatch.setattr(ytchannel, "search", search)
    monkeypatch.setattr(ytchannel, "near", lambda videos, **kw: videos)
    monkeypatch.setattr(ytchannel, "enrich", lambda videos, **kw: videos)
    return asked, answers


def test_the_search_is_handed_over_as_data(searches):
    asked, answers = searches
    answers["Test Cup"] = [_hit()]
    records = [_searchable()]

    assert attach_search_hits(records) == (1, 0, 1, 0)
    (entry,) = records[0]["youtube_search"]
    assert entry["basis"] == "name"
    assert entry["query"] == "Test Cup"
    assert entry["videos"][0]["url"] == "https://www.youtube.com/watch?v=aaa"
    # The field the channel tab cannot give, and the reason a searched broadcast
    # names its channel without a second request.
    assert entry["videos"][0]["channel_url"] == "https://www.youtube.com/@wakesurf"


def test_the_venue_is_asked_only_when_the_name_finds_nothing(searches):
    """The gate is a fact - no recent broadcast - not a judgement about titles."""
    asked, answers = searches
    answers["Test Cup"] = [_hit()]

    attach_search_hits([_searchable()])
    assert asked == ["Test Cup"]


def test_a_name_that_matched_nothing_spends_the_venue_query(searches):
    asked, answers = searches
    records = [_searchable()]

    assert attach_search_hits(records) == (2, 0, 0, 1)
    assert asked == ["Test Cup", "Aqua Park Vranje wakesurf 2026"]
    assert [e["basis"] for e in records[0]["youtube_search"]] == ["name", "venue"]


def test_a_name_that_could_not_be_read_still_earns_the_venue_query(searches):
    """An unanswered question is not an answered one. The fallback is still due."""
    asked, answers = searches
    answers["Test Cup"] = None
    records = [_searchable()]

    assert attach_search_hits(records) == (1, 1, 0, 1)
    assert asked == ["Test Cup", "Aqua Park Vranje wakesurf 2026"]
    name, venue = records[0]["youtube_search"]
    # Null and `[]` are different answers: one is `unreachable`, one is
    # `none_found`, and the check turns on telling them apart.
    assert name["videos"] is None
    assert venue["videos"] == []


def test_an_event_with_no_venue_asks_one_question(searches):
    asked, _ = searches
    records = [_searchable(venue=None)]

    assert attach_search_hits(records) == (1, 0, 0, 0)
    assert asked == ["Test Cup"]
    assert [e["basis"] for e in records[0]["youtube_search"]] == ["name"]


def test_two_events_at_one_venue_are_one_search(searches):
    """Cached per query, as the channel prefetch is cached per tab."""
    asked, _ = searches
    records = [_searchable(), _searchable()]

    assert attach_search_hits(records) == (2, 0, 0, 1)
    assert asked == ["Test Cup", "Aqua Park Vranje wakesurf 2026"]
    assert all(len(r["youtube_search"]) == 2 for r in records)


def test_an_unnamed_event_is_never_searched_for(searches):
    asked, _ = searches
    records = [_searchable(name="", venue=None)]

    assert attach_search_hits(records) == (0, 0, 0, 0)
    assert asked == []
    assert records[0]["youtube_search"] == []


def test_only_a_broadcast_is_worth_a_watch_page(monkeypatch):
    """An upload matched the words. Promoting it to `ended` would be a lie."""
    probed: list[str] = []
    monkeypatch.setattr(
        ytchannel,
        "search",
        lambda query, **kw: [
            _hit("aaa", state=ytchannel.LIVE),
            _hit("bbb", state=ytchannel.UNKNOWN),
        ],
    )
    monkeypatch.setattr(ytchannel, "near", lambda videos, **kw: videos)

    def enrich(videos, **kwargs):
        probed.extend(v.video_id for v in videos)
        return videos

    monkeypatch.setattr(ytchannel, "enrich", enrich)
    records = [_searchable()]

    attach_search_hits(records)
    assert probed == ["aaa"]
    # And the upload is still handed over - dropping it would hide a lead.
    assert [v["video_id"] for v in records[0]["youtube_search"][0]["videos"]] == [
        "aaa",
        "bbb",
    ]


def test_the_venue_query_names_the_discipline_and_the_season(searches):
    """A bare venue returns a decade of lake footage from every sport there is."""
    asked, _ = searches
    attach_search_hits([_searchable(stream_day="2027-06-14")])
    assert asked[1] == "Aqua Park Vranje wakesurf 2027"


# --- the channel the search named -----------------------------------------
#
# `attach_channel_streams` can only read a channel somebody already surveyed, so
# a broadcaster the registry has never heard of used to reach the agent as one
# video off a results page, with the rest of the competition a fetch away.


def _found(monkeypatch, videos=None, ids=None):
    """Every channel this pass followed, in order. No network."""
    asked: list[str] = []

    def read_channel(url, **kwargs):
        asked.append(url)
        if videos is not None and url in videos:
            return videos[url], (ids or {}).get(url)
        return [_video()], (ids or {}).get(url, CHANNEL_ID)

    monkeypatch.setattr(ytchannel, "read_channel", read_channel)
    monkeypatch.setattr(ytchannel, "near", lambda v, **kw: v)
    monkeypatch.setattr(ytchannel, "enrich", lambda v, **kw: v)
    return asked


def _searched(channel_url=OTHER_CHANNEL, **kw) -> dict:
    """One event whose search found a broadcast on `channel_url`."""
    hit = _hit(**kw).as_dict()
    hit["channel_url"] = channel_url
    return _record(
        channel_streams=[],
        youtube_search=[{"basis": "name", "query": "Test Cup", "videos": [hit]}],
    )


def test_a_channel_nobody_surveyed_is_read_not_left_as_one_hit(monkeypatch):
    """2026-09-09: the search found WWA's channel carrying all five days."""
    asked = _found(monkeypatch)
    records = [_searched()]

    assert attach_found_channels(records) == (1, 0, 1)
    assert asked == [OTHER_CHANNEL]
    (entry,) = records[0]["channel_streams"]
    assert entry["channel_url"] == OTHER_CHANNEL
    # The cue that nobody has described this one, and the agent's prompt to say
    # so for a survey.
    assert entry["found_by"] == "search"
    assert entry["videos"][0]["video_id"] == "gfUSrPRWGug"


def test_a_channel_the_registry_already_named_is_not_read_twice(monkeypatch):
    asked = _found(monkeypatch)
    record = _searched(channel_url=CHANNEL)
    record["channel_streams"] = [{"channel_url": CHANNEL, "channel_id": None, "videos": []}]

    assert attach_found_channels([record]) == (0, 0, 0)
    assert asked == []


def test_one_channel_found_by_two_events_is_one_fetch(monkeypatch):
    asked = _found(monkeypatch)
    records = [_searched(), _searched()]

    assert attach_found_channels(records) == (1, 0, 1)
    assert asked == [OTHER_CHANNEL]
    assert all(len(r["channel_streams"]) == 1 for r in records)


def test_a_loose_search_cannot_cost_the_run_a_dozen_fetches(monkeypatch):
    """A results page is all of YouTube; the cap is what keeps this cheap."""
    asked = _found(monkeypatch)
    hits = [
        {"basis": "name", "query": "Test Cup", "videos": [
            {**_hit(video_id=f"v{n}").as_dict(),
             "channel_url": f"https://www.youtube.com/channel/UCch{n}"}
            for n in range(5)
        ]}
    ]
    records = [_record(channel_streams=[], youtube_search=hits)]

    attach_found_channels(records)
    assert len(asked) == 2
    assert len(records[0]["channel_streams"]) == 2


def test_the_run_cap_holds_across_events(monkeypatch):
    asked = _found(monkeypatch)
    records = [
        _searched(channel_url=f"https://www.youtube.com/channel/UCevent{n}")
        for n in range(5)
    ]

    attach_found_channels(records, per_run=3)
    assert len(asked) == 3


def test_a_channel_that_could_not_be_read_costs_the_run_nothing(monkeypatch):
    monkeypatch.setattr(ytchannel, "read_channel", lambda url, **kw: (None, None))
    records = [_searched()]

    assert attach_found_channels(records) == (0, 1, 0)
    assert records[0]["channel_streams"] == []


def test_a_hit_with_no_channel_is_not_a_fetch(monkeypatch):
    """A results page that named no publisher leaves nothing to follow."""
    asked = _found(monkeypatch)
    record = _searched()
    record["youtube_search"][0]["videos"][0]["channel_url"] = None

    assert attach_found_channels([record]) == (0, 0, 0)
    assert asked == []


# --- what the day already answered ----------------------------------------


def _answer(event_id, **overrides) -> dict:
    check = {
        "id": str(event_id),
        "stream_status": "none_found",
        "note": "FFSNW's channel streams other nationals; nothing for this one yet.",
        "pages_checked": ["https://ffsnw.fr/"],
        "links": [{"url": "https://www.youtube.com/@ffsnw", "kind": "channel"}],
    }
    check.update(overrides)
    return check


EVENT_ID = "864e878b-71dd-43af-9104-7f2bf53fd60c"


def test_a_retry_is_handed_what_the_morning_already_learned(tmp_path):
    records = [_record(id=EVENT_ID)]
    path = tmp_path / "livestream-output.json"
    _write(path, {"checked": [_answer(EVENT_ID)], "report": {}})

    assert attach_previous_checks(records, path) == 1
    previous = records[0]["previous_check"]
    assert previous["stream_status"] == "none_found"
    assert previous["pages_checked"] == ["https://ffsnw.fr/"]
    assert previous["links"][0]["url"] == "https://www.youtube.com/@ffsnw"
    assert previous["note"].startswith("FFSNW")


def test_an_event_the_day_has_not_answered_carries_nothing(tmp_path):
    records = [_record(id=EVENT_ID)]
    path = tmp_path / "livestream-output.json"
    _write(path, {"checked": [_answer("11111111-1111-1111-1111-111111111111")], "report": {}})

    assert attach_previous_checks(records, path) == 0
    assert "previous_check" not in records[0]


@pytest.mark.parametrize("body", [None, "", "{", '{"checked": "not a list"}'])
def test_an_unreadable_days_answer_leaves_the_retry_standing(tmp_path, body):
    """The context is a convenience; a retry without it is still a retry."""
    path = tmp_path / "livestream-output.json"
    if body is not None:
        path.write_text(body, encoding="utf-8")
    records = [_record()]

    assert attach_previous_checks(records, path) == 0
    assert "previous_check" not in records[0]


# --- the index and the records --------------------------------------------
#
# The orchestrator plans lanes, checks ids and merges answers. It has no use for
# a channel listing, and it used to copy every one of them into a lane's prompt.


def test_the_bulk_moves_out_of_the_index_and_the_path_takes_its_place(tmp_path):
    records = [
        _record(id=EVENT_ID, name="Test Cup", day_number=2, source_text="page text")
    ]

    assert livestream.write_event_files(records, tmp_path) == 1

    (index,) = records
    assert index["record_path"] == str(tmp_path / "event-01-test-cup.json")
    # The index keeps what the orchestrator answers with, and loses the rest.
    assert index["id"] == EVENT_ID and index["day_number"] == 2
    assert not set(index) & set(livestream.RECORD_FIELDS)

    whole = json.loads(Path(index["record_path"]).read_text(encoding="utf-8"))
    # The lane's contract is unchanged: its file is the record it always got.
    assert whole["source_text"] == "page text"
    assert whole["id"] == EVENT_ID and whole["name"] == "Test Cup"
    assert whole["day_number"] == 2


def test_a_record_file_is_named_for_its_event_in_any_script(tmp_path):
    records = [
        _record(name="Кубок России по вейксёрфингу"),
        _record(name="2026 Chinese Taipei Wake Open"),
        _record(name=""),
    ]

    livestream.write_event_files(records, tmp_path)

    assert [Path(r["record_path"]).name for r in records] == [
        "event-01-кубок-россии-по-вейксёрфингу.json",
        "event-02-2026-chinese-taipei-wake-open.json",
        "event-03-event.json",
    ]


def test_last_nights_records_are_not_beside_this_mornings(tmp_path):
    """A different event list makes different slugs, and a stale file is a lane
    reading yesterday's answer."""
    stale = tmp_path / "event-01-yesterdays-cup.json"
    tmp_path.mkdir(parents=True, exist_ok=True)
    stale.write_text("{}", encoding="utf-8")

    livestream.write_event_files([_record(name="Test Cup")], tmp_path)

    assert not stale.exists()
    assert [p.name for p in tmp_path.glob("*.json")] == ["event-01-test-cup.json"]


def test_the_leads_pass_still_sees_the_whole_record(session, tmp_path):
    """`load_events` is what `cli._record_leads` reads, and it needs the bulk."""
    report = _report(session)
    session.add(_event(report, name="Test Cup"))
    session.flush()

    _, events, _ = _export(session, tmp_path, records_dir=tmp_path / "live-events")
    (record,) = livestream.load_events(events)

    assert record["channel_streams"] == []
    assert record["known_streams"] == []
    assert "record_path" in record


def test_a_record_file_that_vanished_costs_that_event_its_bulk_and_no_more(tmp_path):
    index = tmp_path / "todays-events.json"
    _write(index, [{"id": EVENT_ID, "record_path": str(tmp_path / "gone.json")}])

    (record,) = livestream.load_events(index)

    assert record["id"] == EVENT_ID
    assert "channel_streams" not in record


def test_the_ids_and_days_are_checked_off_the_index(session, tmp_path, live_schema_path):
    """`id_errors` and `day_errors` read the index, which still carries both."""
    report = _report(session)
    event = _event(report, name="Test Cup")
    session.add(event)
    session.flush()

    _, events, platforms = _export(
        session, tmp_path, records_dir=tmp_path / "live-events"
    )
    output = _write(
        tmp_path / "out.json",
        {
            "checked": [
                {
                    "id": str(event.id),
                    "name": "Test Cup",
                    "day_number": 1,
                    "platforms_used": [],
                    "stream_status": "none_found",
                    "stored_url_status": "absent",
                    "links": [],
                    "pages_checked": ["https://example.org/test-cup"],
                    "note": None,
                }
            ],
            "report": {"comment": "", "platform_notes": []},
        },
    )

    payload = load_and_verify(output, live_schema_path, events, platforms)
    assert payload["checked"][0]["id"] == str(event.id)


# --- the pipeline's own read of the videos ---------------------------------


def test_videos_by_id_reads_both_the_channels_and_the_search(tmp_path):
    """What `streams.placeholder_starts` checks a link's state against."""
    events = tmp_path / "todays-events.json"
    events.write_text(
        json.dumps(
            [
                {
                    "id": "e1",
                    "channel_streams": [
                        {"videos": [{"video_id": "tab", "state": "upcoming"}]}
                    ],
                    "youtube_search": [
                        {"videos": [
                            {"video_id": "hit", "state": "live"},
                            {"video_id": "tab", "state": "unknown"},
                        ]}
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )

    videos = livestream.videos_by_id(events)

    assert videos["tab"]["state"] == "upcoming", "a known state beats unknown"
    assert videos["hit"]["state"] == "live"


@pytest.mark.parametrize("content", [None, "not json", '{"not": "a list"}'])
def test_videos_by_id_never_fails_a_run(tmp_path, content):
    """An unreadable export costs the stale-schedule signal and nothing else."""
    events = tmp_path / "todays-events.json"
    if content is not None:
        events.write_text(content, encoding="utf-8")

    assert livestream.videos_by_id(events) == {}
