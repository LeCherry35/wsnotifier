from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path

import pytest

from wsnotifier import iwwf, livestream, ytchannel
from wsnotifier.livestream import (
    EventTargetError,
    assemble,
    attach_channel_streams,
    attach_found_channels,
    attach_search_hits,
    export_events,
    lane_input,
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
    """The records and the lane inputs, as `wsnotifier live` writes them."""
    events = tmp_path / "todays-events.json"
    inputs = tmp_path / "live-events"
    kwargs.setdefault("fetch_youtube", False)
    kwargs.setdefault("day", _today())
    counts = export_events(session, events, records_dir=inputs, **kwargs)
    return counts, events, inputs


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
    counts, events, inputs = _export(session, tmp_path)
    assert counts.events == 0
    assert json.loads(events.read_text(encoding="utf-8")) == []
    assert list(inputs.iterdir()) == []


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
    _, events, inputs = _export(session, tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([events.name, inputs.name])


# --- the join to the resources table -------------------------------------


def test_an_event_carries_the_platform_it_was_found_on(session, tmp_path):
    """`platform_urls` is what `channel_urls_for` reads the platform's channels by."""
    report = _report(session)
    resource = _resource(source_url="https://thewwa.example/events/")
    session.add(resource)
    session.add(
        _event(report, source_url="https://thewwa.example/events/panda-wake-games/")
    )
    session.flush()

    counts, events, _ = _export(session, tmp_path)
    (record,) = json.loads(events.read_text(encoding="utf-8"))

    assert counts.linked == 1
    assert record["platform_urls"] == ["https://thewwa.example/events/"]


def test_an_event_with_no_surveyed_platform_carries_an_empty_list(session, tmp_path):
    """The common case while the table is young, and not a failure."""
    report = _report(session)
    session.add(_event(report, source_url="https://nobody-surveyed.example/open"))
    session.flush()

    counts, events, _ = _export(session, tmp_path)
    (record,) = json.loads(events.read_text(encoding="utf-8"))

    assert record["platform_urls"] == []
    assert (counts.linked, counts.unlinked) == (0, 1)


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


# --- no EMS fetch ---------------------------------------------------------


def test_an_ems_event_costs_no_ems_fetch(session, tmp_path, monkeypatch):
    """Organizer, federation and venue are in the row; the page adds nothing."""

    def explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("fetched an EMS page")

    monkeypatch.setattr(iwwf, "fetch_detail_text", explode)
    monkeypatch.setattr(ytchannel, "read_channel", lambda url, **kw: (None, None))
    monkeypatch.setattr(ytchannel, "search", lambda query, **kw: None)
    report = _report(session)
    session.add(_event(report, source_url="https://ems.iwwf.sport/Competitions/Details?Id=1"))
    session.flush()

    counts, events, _ = _export(session, tmp_path, fetch_youtube=True)
    (record,) = json.loads(events.read_text(encoding="utf-8"))
    assert counts.events == 1
    assert "source_text" not in record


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
    """`fetch_youtube=False` is the no-network export; the key still exists."""
    report = _report(session)
    session.add(_event(report, start_date=_today(), end_date=_today()))
    session.commit()

    counts, events, _ = _export(session, tmp_path)
    assert json.loads(events.read_text(encoding="utf-8"))[0]["channel_streams"] == []
    assert (counts.channels, counts.channels_failed, counts.broadcasts) == (0, 0, 0)


# --- validation ----------------------------------------------------------


def test_the_reference_output_validates(live_payload, live_schema_path, todays_events_path, tmp_path):
    out = _write(tmp_path / "livestream-output.json", live_payload)
    payload = load_and_verify(out, live_schema_path, todays_events_path)
    assert len(payload["checked"]) == 4
    assert {item["stream_status"] for item in payload["checked"]} == {
        "confirmed",
        "likely",
        "none_found",
        "unreachable",
    }


def test_a_skipped_event_fails_the_run(live_payload, live_schema_path, todays_events_path, tmp_path):
    """The check JSON Schema cannot make: a run that quietly dropped events
    would otherwise pass as clean, and 'no stream' would look the same as
    'never looked'."""
    broken = copy.deepcopy(live_payload)
    dropped = broken["checked"].pop(1)
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path)
    assert [f"no entry for exported event {dropped['id']}" in e for e in exc.value.errors].count(True) == 1


def test_an_invented_event_fails_the_run(live_payload, live_schema_path, todays_events_path, tmp_path):
    broken = copy.deepcopy(live_payload)
    extra = copy.deepcopy(broken["checked"][0])
    extra["id"] = "00000000-0000-4000-8000-000000000000"
    broken["checked"].append(extra)
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path)
    assert any("was not in todays-events.sample.json" in e for e in exc.value.errors)


def test_a_duplicated_event_fails_the_run(live_payload, live_schema_path, todays_events_path, tmp_path):
    broken = copy.deepcopy(live_payload)
    broken["checked"].append(copy.deepcopy(broken["checked"][0]))
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path)
    assert any("appears more than once" in e for e in exc.value.errors)


def test_a_missing_input_file_is_an_error_not_a_pass(live_payload, live_schema_path, tmp_path):
    out = _write(tmp_path / "livestream-output.json", live_payload)
    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, tmp_path / "gone.json")
    assert any("does not exist" in e for e in exc.value.errors)


def test_an_unknown_stream_status_is_rejected(live_payload, live_schema_path, todays_events_path, tmp_path):
    broken = copy.deepcopy(live_payload)
    broken["checked"][0]["stream_status"] = "probably"
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path)
    assert any("stream_status" in e for e in exc.value.errors)


def test_a_link_without_evidence_is_rejected(live_payload, live_schema_path, todays_events_path, tmp_path):
    broken = copy.deepcopy(live_payload)
    del broken["checked"][0]["links"][0]["evidence"]
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path)
    assert any("evidence" in e for e in exc.value.errors)


def test_a_link_that_is_not_a_url_is_rejected(live_payload, live_schema_path, todays_events_path, tmp_path):
    """Needs the jsonschema[format] extra to bite - without it every string
    passes as a uri."""
    broken = copy.deepcopy(live_payload)
    broken["checked"][0]["links"][0]["url"] = "the organizer's youtube"
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path)
    assert any("uri" in e for e in exc.value.errors)


def test_extra_keys_are_rejected(live_payload, live_schema_path, todays_events_path, tmp_path):
    broken = copy.deepcopy(live_payload)
    broken["checked"][0]["confidence"] = "high"
    out = _write(tmp_path / "livestream-output.json", broken)

    with pytest.raises(ValidationFailed) as exc:
        load_and_verify(out, live_schema_path, todays_events_path)
    assert any("confidence" in e for e in exc.value.errors)


# --- summary -------------------------------------------------------------


def test_the_summary_leads_with_the_streams_that_exist(live_payload):
    text = render_summary(live_payload, today=dt.date(2026, 8, 22))
    lines = text.splitlines()

    assert lines[0] == (
        "livestream check 2026-08-22: 4 event(s) — "
        "confirmed=1 likely=1 none_found=1 unreachable=1"
    )
    statuses = [line.strip().split("]")[0][1:] for line in lines if line.startswith("  [")]
    assert statuses == ["confirmed", "likely", "none_found", "unreachable"]


def test_the_summary_carries_the_link_and_the_lane_lines(live_payload):
    text = render_summary(live_payload, today=dt.date(2026, 8, 22))

    assert "event_stream: https://www.youtube.com/watch?v=stored-stream-id" in text
    assert "starts 2026-08-22T17:00:00+00:00" in text
    # The likely event has no stream link, so its channel link is shown instead.
    assert "channel: https://www.youtube.com/@waterski-ukraine/streams" in text
    assert "lanes:\n  event-01: confirmed" in text


def test_a_quiet_day_says_so_without_pretending_to_have_checked(live_payload):
    empty = {"checked": [], "report": {"comment": ""}}
    assert render_summary(empty, today=dt.date(2026, 8, 22)) == (
        "livestream check 2026-08-22: no events running today"
    )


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
                "stream_status": "confirmed",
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
                "note": None,
                "videos_seen": [],
            }
        ],
        "report": {"comment": ""},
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

    assert attach_search_hits(records) == (2, 0, 1, 0)
    entry, _local = records[0]["youtube_search"]
    assert entry["basis"] == "name"
    assert entry["query"] == "Test Cup"
    assert entry["videos"][0]["url"] == "https://www.youtube.com/watch?v=aaa"
    # The field the channel tab cannot give, and the reason a searched broadcast
    # names its channel without a second request.
    assert entry["videos"][0]["channel_url"] == "https://www.youtube.com/@wakesurf"


def test_the_venue_is_asked_only_when_the_others_find_nothing(searches):
    """The gate is a fact - no recent broadcast - not a judgement about titles."""
    asked, answers = searches
    answers["Test Cup"] = [_hit()]

    attach_search_hits([_searchable()])
    assert asked == ["Test Cup", "wakesurf Aqua Park Vranje 2026"]


def test_a_name_that_matched_nothing_spends_the_venue_query(searches):
    asked, answers = searches
    records = [_searchable()]

    assert attach_search_hits(records) == (3, 0, 0, 1)
    assert asked == ["Test Cup", "wakesurf Aqua Park Vranje 2026", "Aqua Park Vranje wakesurf 2026"]
    assert [e["basis"] for e in records[0]["youtube_search"]] == ["name", "local", "venue"]


def test_a_name_that_could_not_be_read_still_earns_the_venue_query(searches):
    """An unanswered question is not an answered one. The fallback is still due."""
    asked, answers = searches
    answers["Test Cup"] = None
    records = [_searchable()]

    assert attach_search_hits(records) == (2, 1, 0, 1)
    assert asked == ["Test Cup", "wakesurf Aqua Park Vranje 2026", "Aqua Park Vranje wakesurf 2026"]
    name, _local, venue = records[0]["youtube_search"]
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

    assert attach_search_hits(records) == (3, 0, 0, 1)
    assert asked == ["Test Cup", "wakesurf Aqua Park Vranje 2026", "Aqua Park Vranje wakesurf 2026"]
    assert all(len(r["youtube_search"]) == 3 for r in records)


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
    # Asked by name and by the local query, and only the broadcast each time.
    assert set(probed) == {"aaa"}
    # And the upload is still handed over - dropping it would hide a lead.
    assert [v["video_id"] for v in records[0]["youtube_search"][0]["videos"]] == [
        "aaa",
        "bbb",
    ]


def test_the_venue_query_names_the_discipline_and_the_season(searches):
    """A bare venue returns a decade of lake footage from every sport there is."""
    asked, _ = searches
    attach_search_hits([_searchable(stream_day="2027-06-14")])
    assert asked[2] == "Aqua Park Vranje wakesurf 2027"


def test_the_english_name_is_asked_when_it_differs(searches):
    asked, _ = searches
    attach_search_hits([_searchable(name="Кубок России", name_en="Russian Cup", venue=None)])
    attach_search_hits([_searchable(name="Test Cup", name_en="test cup", venue=None)])
    assert asked == ["Кубок России", "Russian Cup", "Test Cup"]


@pytest.mark.parametrize(
    "country, city, expected",
    [
        ("Russia", "Samara", "вейксерф Samara 2026"),
        ("China", "Hangzhou", "尾波冲浪 Hangzhou 2026"),
        ("Japan", "Noda", "ウェイクサーフィン Noda 2026"),
        # A Latin-script country writes the sport as it is spelt everywhere.
        ("Italy", "Cervia", "wakesurf Cervia 2026"),
        (None, "Somewhere", "wakesurf Somewhere 2026"),
    ],
)
def test_the_local_query_is_the_sport_in_the_countrys_language(searches, country, city, expected):
    asked, _ = searches
    attach_search_hits([_searchable(country=country, city=city, venue=None)])
    assert asked == ["Test Cup", expected]


def test_every_results_channel_is_kept_for_the_follow_even_when_old(monkeypatch):
    """2026-10-08: every IWWF Worlds hit was @IWWFsport's and older than two days."""
    monkeypatch.setattr(ytchannel, "search", lambda query, **kw: [
        ytchannel.ChannelVideo(video_id="old", url=ytchannel.watch_url("old"), title="Euro Cup",
                               channel_url="https://www.youtube.com/@IWWFsport"),
    ])
    monkeypatch.setattr(ytchannel, "near", lambda videos, **kw: [])
    monkeypatch.setattr(ytchannel, "enrich", lambda videos, **kw: videos)
    records = [_searchable(venue=None)]

    attach_search_hits(records)
    assert records[0]["youtube_search"][0]["videos"] == []
    assert records[0]["search_channels"] == ["https://www.youtube.com/@IWWFsport"]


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
        # One id per channel, so the id dedupe sees distinct channels.
        return [_video()], (ids or {}).get(url, "UC" + url.rsplit("/", 1)[-1])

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
        search_channels=[channel_url] if channel_url else [],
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
    records = [
        _record(
            channel_streams=[],
            youtube_search=hits,
            search_channels=[f"https://www.youtube.com/channel/UCch{n}" for n in range(5)],
        )
    ]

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
    record = _searched(channel_url=None)

    assert attach_found_channels([record]) == (0, 0, 0)
    assert asked == []


def test_a_handle_for_a_channel_already_read_by_id_is_not_filed_twice(monkeypatch):
    """CWSA's row holds `/channel/UC…`; its search hits name `@wakesurf`."""
    _found(monkeypatch, ids={CHANNEL: CHANNEL_ID})
    record = _searched(channel_url=CHANNEL)
    record["channel_streams"] = [
        {
            "channel_url": f"https://www.youtube.com/channel/{CHANNEL_ID}",
            "channel_id": CHANNEL_ID,
            "videos": [],
        }
    ]

    attach_found_channels([record])
    assert len(record["channel_streams"]) == 1


# --- what a lane is handed -------------------------------------------------

EVENT_ID = "864e878b-71dd-43af-9104-7f2bf53fd60c"


def _full_record(**overrides) -> dict:
    record = {
        "id": EVENT_ID,
        "name": "Test Cup",
        "name_en": None,
        "start_date": "2026-10-03",
        "end_date": "2026-10-05",
        "total_days": 3,
        "day_number": 3,
        "stream_day": "2026-10-05",
        "country": "Portugal",
        "city": "Trizio",
        "venue": "Clube Nautico",
        "timezone": "Europe/Lisbon",
        "organizer": "Vasco",
        "sanctioning_body": "FPM",
        "registration_url": "https://example.org/register",
        "categories": ["Open Men Surf"],
        "notes": "Bring a board.",
        "platform_urls": ["https://ems.iwwf.sport/"],
        "known_streams": [
            {
                "day_number": 2,
                "stream_day": "2026-10-04",
                "url": ytchannel.watch_url("k"),
                "starts_at": None,
                "title": "Day 2",
                "title_en": None,
            }
        ],
        "channel_streams": [
            {
                "channel_url": CHANNEL,
                "channel_id": CHANNEL_ID,
                "found_by": "search",
                "videos": [_video("v1", "Day 3").as_dict()],
            },
            {
                "channel_url": OTHER_CHANNEL,
                "channel_id": "UCother",
                "videos": [],
                "recent": [_video("r1", "2026 Euro Cup Day 2").as_dict()],
            },
        ],
        "youtube_search": [
            {
                "basis": "name",
                "query": "Test Cup",
                "videos": [_hit("v1").as_dict(), _hit("s1", "Other Cup").as_dict()],
            },
            {"basis": "local", "query": "wakesurf Trizio 2026", "videos": None},
        ],
        "search_channels": [CHANNEL],
    }
    record.update(overrides)
    return record


def test_a_lane_is_handed_only_what_it_judges_with():
    lane = lane_input(_full_record())

    assert set(lane) == {"event", "channels", "search"}
    assert set(lane["event"]) == {*livestream.LANE_EVENT_FIELDS, "known_streams"}
    assert lane["event"]["known_streams"] == [
        {
            "day_number": 2,
            "url": ytchannel.watch_url("k"),
            "title": "Day 2",
            "started_at": None,
        }
    ]
    found, quiet = lane["channels"]
    assert found == {
        "channel_url": CHANNEL,
        "found_by": "search",
        "videos": [
            {
                "url": ytchannel.watch_url("v1"),
                "title": "Day 3",
                "state": "unknown",
                "starts_at": None,
                "started_at": None,
                "published_at": None,
            }
        ],
    }
    assert quiet["videos"] == []
    assert quiet["recent"][0]["title"] == "2026 Euro Cup Day 2"
    # A hit already under a channel is not repeated; an unread query stays null.
    name, local = lane["search"]
    assert [v["url"] for v in name["videos"]] == [ytchannel.watch_url("s1")]
    assert set(name["videos"][0]) == {
        *livestream.LANE_VIDEO_FIELDS,
        "channel_url",
        "channel_name",
    }
    assert local == {"query": "wakesurf Trizio 2026", "videos": None}


def test_videos_seen_is_every_video_handed_over():
    lane = lane_input(_full_record())
    assert livestream.videos_seen(lane) == sorted(
        [ytchannel.watch_url("v1"), ytchannel.watch_url("s1")]
    )


def test_a_lane_input_file_is_named_for_its_event_in_any_script(tmp_path):
    records = [
        _full_record(name="Кубок России по вейксёрфингу"),
        _full_record(name="2026 Chinese Taipei Wake Open"),
        _full_record(name=""),
    ]

    assert livestream.write_lane_inputs(records, tmp_path) == 3
    assert sorted(p.name for p in tmp_path.glob("*.json")) == [
        "event-01-кубок-россии-по-вейксёрфингу.json",
        "event-02-2026-chinese-taipei-wake-open.json",
        "event-03-event.json",
    ]
    first = tmp_path / "event-01-кубок-россии-по-вейксёрфингу.json"
    assert json.loads(first.read_text(encoding="utf-8")) == lane_input(records[0])


def test_last_nights_inputs_are_not_beside_this_mornings(tmp_path):
    stale = tmp_path / "event-01-yesterdays-cup.json"
    stale.write_text("{}", encoding="utf-8")

    livestream.write_lane_inputs([_full_record(name="Test Cup")], tmp_path)

    assert not stale.exists()
    assert [p.name for p in tmp_path.glob("*.json")] == ["event-01-test-cup.json"]


# --- assembling the lanes ----------------------------------------------------


def _lane(**overrides) -> dict:
    lane = {
        "stream_status": "confirmed",
        "links": [
            {
                "url": ytchannel.watch_url("v1"),
                "kind": "event_stream",
                "title": "Day 3",
                "title_en": None,
                "day_number": 3,
                "starts_at": None,
                "evidence": "titled for day 3",
            }
        ],
        "note": None,
    }
    lane.update(overrides)
    return lane


def test_an_entry_takes_id_name_and_day_from_the_record(live_schema_path, tmp_path):
    record = _full_record()
    payload = assemble([record], {EVENT_ID: _lane()})

    (entry,) = payload["checked"]
    assert (entry["id"], entry["name"], entry["day_number"]) == (EVENT_ID, "Test Cup", 3)
    assert entry["stream_status"] == "confirmed"
    assert entry["links"][0]["label"] is None
    assert entry["videos_seen"] == livestream.videos_seen(lane_input(record))
    assert payload["report"]["comment"] == "event-01: confirmed"
    events = _write(tmp_path / "events.json", [record])
    out = _write(tmp_path / "out.json", payload)
    assert load_and_verify(out, live_schema_path, events)


def test_a_failed_lane_is_unreachable_not_a_hole():
    payload = assemble([_full_record()], {}, failed={EVENT_ID: "timeout: no result"})
    (entry,) = payload["checked"]
    assert entry["stream_status"] == "unreachable"
    assert entry["note"] == "lane failed: timeout: no result"


def test_nothing_read_is_unreachable_and_nothing_found_is_none_found():
    unread = _full_record(
        channel_streams=[], youtube_search=[{"basis": "name", "query": "x", "videos": None}]
    )
    empty = _full_record(
        id="22222222-2222-2222-2222-222222222222",
        channel_streams=[],
        youtube_search=[{"basis": "name", "query": "x", "videos": []}],
    )

    first, second = assemble([unread, empty], {})["checked"]
    assert first["stream_status"] == "unreachable"
    assert second["stream_status"] == "none_found"
    assert not livestream.needs_lane(empty)
    assert livestream.needs_lane(_full_record())


def test_a_carried_answer_is_kept_with_the_videos_now_seen():
    record = _full_record()
    previous = {
        **assemble([record], {EVENT_ID: _lane(stream_status="scheduled")})["checked"][0],
        "videos_seen": [],
    }

    (entry,) = assemble([record], {}, carried={EVENT_ID: previous})["checked"]
    assert entry["stream_status"] == "scheduled"
    assert entry["videos_seen"] == livestream.videos_seen(lane_input(record))


def _link(url, kind="event_stream"):
    return {**_lane()["links"][0], "url": url, "kind": kind}


def test_a_link_the_lane_was_not_handed_is_dropped():
    """No tools: a URL outside its input is invented or copied from a title."""
    links = [
        _link(ytchannel.watch_url("v1")),
        _link(ytchannel.watch_url("k")),
        _link(CHANNEL, kind="channel"),
        _link("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        _link("https://www.youtube.com/@somebody", kind="channel"),
    ]
    (entry,) = assemble([_full_record()], {EVENT_ID: _lane(links=links)})["checked"]

    assert [link["url"] for link in entry["links"]] == [
        ytchannel.watch_url("v1"),
        ytchannel.watch_url("k"),
        CHANNEL,
    ]
    assert entry["stream_status"] == "confirmed"


def test_a_status_whose_only_proof_was_dropped_falls_back():
    invented = [_link("https://www.youtube.com/watch?v=dQw4w9WgXcQ")]
    with_channel = [*invented, _link(CHANNEL, kind="channel")]

    payload = assemble([_full_record()], {EVENT_ID: _lane(links=invented)})
    assert payload["checked"][0]["stream_status"] == "none_found"
    assert payload["report"]["comment"] == (
        "event-01: none_found (1 link(s) not in its input dropped)"
    )
    (entry,) = assemble([_full_record()], {EVENT_ID: _lane(links=with_channel)})["checked"]
    assert entry["stream_status"] == "likely"


def test_findings_are_read_by_lane_number_and_bad_ones_are_named(tmp_path):
    _write(tmp_path / "event-02.json", _lane())
    _write(tmp_path / "event-03.json", {"stream_status": "maybe"})
    (tmp_path / "notes.json").write_text("{}", encoding="utf-8")

    found, problems = livestream.read_findings(tmp_path)
    assert list(found) == [2]
    assert len(problems) == 2


def test_the_leads_pass_still_sees_the_whole_record(session, tmp_path):
    """`load_events` is what `cli._record_leads` reads, and it needs the bulk."""
    report = _report(session)
    session.add(_event(report, name="Test Cup"))
    session.flush()

    _, events, _ = _export(session, tmp_path)
    (record,) = livestream.load_events(events)

    assert record["channel_streams"] == []
    assert record["known_streams"] == []


def test_the_ids_and_days_are_checked_off_the_index(session, tmp_path, live_schema_path):
    """`id_errors` and `day_errors` read the index, which still carries both."""
    report = _report(session)
    event = _event(report, name="Test Cup")
    session.add(event)
    session.flush()

    _, events, _ = _export(session, tmp_path)
    output = _write(
        tmp_path / "out.json",
        {
            "checked": [
                {
                    "id": str(event.id),
                    "name": "Test Cup",
                    "day_number": 1,
                    "stream_status": "none_found",
                    "links": [],
                    "note": None,
                    "videos_seen": [],
                }
            ],
            "report": {"comment": ""},
        },
    )

    payload = load_and_verify(output, live_schema_path, events)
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


# --- the Data API's read of the stored broadcasts ----------------------------


def _known(video_id: str, day_number: int = 1) -> dict:
    return {
        "day_number": day_number,
        "stream_day": "2026-10-09",
        "url": ytchannel.watch_url(video_id),
        "title": None,
        "starts_at": None,
        "started_at": None,
    }


def test_a_stored_broadcast_no_listing_carries_is_still_asked_about(monkeypatch):
    from wsnotifier import youtube_api

    began = dt.datetime(2026, 10, 11, 23, 31, tzinfo=dt.timezone.utc)
    asked = []

    def videos(ids, *, key, **kwargs):
        asked.append(sorted(ids))
        return {
            "old": youtube_api.ApiVideo(
                "old", "ended", title="Worlds - Day 1", started_at=began, ended_at=began
            )
        }

    monkeypatch.setattr(youtube_api, "videos", videos)
    listed = _video("seen", "Worlds - Day 2").as_dict()
    record = _record(
        known_streams=[_known("old"), _known("seen", 2), _known("gone", 3)],
        channel_streams=[{"channel_url": CHANNEL, "videos": [listed]}],
    )

    assert livestream.attach_known_videos([record], api_key="k") == 1

    # The one already in a listing is not asked about twice.
    assert asked == [["gone", "old"]]
    (read,) = record["known_videos"]
    assert read["video_id"] == "old"
    assert read["started_at"] == began.isoformat()
    assert read["starts_at"] == began.isoformat()
    assert read["state"] == "ended"


def test_no_key_reads_no_stored_broadcast(monkeypatch):
    from wsnotifier import youtube_api

    def explode(*args, **kwargs):
        raise AssertionError("asked the API without a key")

    monkeypatch.setattr(youtube_api, "videos", explode)
    record = _record(known_streams=[_known("old")])

    assert livestream.attach_known_videos([record], api_key=None) == 0
    assert record["known_videos"] == []


def test_the_stored_broadcasts_read_reaches_the_filing(tmp_path):
    began = "2026-10-11T23:31:00+00:00"
    path = tmp_path / "events.json"
    livestream.write_json(
        path,
        [
            _record(
                id="e1",
                known_videos=[
                    {"video_id": "old", "state": "ended", "started_at": began}
                ],
            )
        ],
    )

    assert livestream.videos_by_id(path)["old"]["started_at"] == began


# --- the verdict is held to the filing ---------------------------------------

IWWF_ID = "c4266a62-156b-4abf-bc02-82b34122bb44"
IWWF_DAY1 = "https://www.youtube.com/watch?v=IdjBMbtNr48"


def _iwwf_export(tmp_path, *, day_number: int, video: dict, known=()) -> Path:
    """The IWWF Worlds, 9-17 October in Hangzhou, asked about one of its days."""
    day = dt.date(2026, 10, 9) + dt.timedelta(days=day_number - 1)
    path = tmp_path / "todays-events.json"
    livestream.write_json(
        path,
        [
            {
                "id": IWWF_ID,
                "name": "2026 IWWF World Wakesurf Championships",
                "start_date": "2026-10-09",
                "end_date": "2026-10-17",
                "timezone": "Asia/Shanghai",
                "day_number": day_number,
                "stream_day": day.isoformat(),
                "total_days": 9,
                "known_streams": list(known),
                "channel_streams": [{"channel_url": CHANNEL, "videos": [video]}],
                "youtube_search": [],
            }
        ],
    )
    return path


def _iwwf_answer(status: str, day_number: int, *, channel: bool = True) -> dict:
    links = [
        {
            "url": IWWF_DAY1,
            "kind": "event_stream",
            "title": "Worlds - Day 1",
            "title_en": None,
            "label": None,
            "day_number": 1,
            "starts_at": "2026-10-11T23:30:00+00:00",
            "evidence": "the channel listing",
        }
    ]
    if channel:
        links.append({"url": CHANNEL, "kind": "channel", "title": None, "starts_at": None})
    return {
        "checked": [
            {
                "id": IWWF_ID,
                "name": "2026 IWWF World Wakesurf Championships",
                "day_number": day_number,
                "stream_status": status,
                "links": links,
                "note": None,
                "videos_seen": [],
            }
        ],
        "report": {"comment": ""},
    }


def _iwwf_video(state: str, **times) -> dict:
    video = {
        "video_id": "IdjBMbtNr48",
        "url": IWWF_DAY1,
        "title": "Worlds - Day 1",
        "state": state,
        "starts_at": "2026-10-11T23:30:00+00:00",
        "started_at": None,
        "ended_at": None,
    }
    video.update(times)
    return video


def test_a_verdict_resting_on_another_days_broadcast_is_lowered(tmp_path):
    """Day 3 of the Worlds, 11 October: the lane answered `scheduled` off `Day 1`,
    which was going out the next morning. The watch for the 11th has to stay open."""
    path = _iwwf_export(tmp_path, day_number=3, video=_iwwf_video("upcoming"))
    payload = _iwwf_answer("scheduled", 3)

    lines = livestream.settle(
        payload, path, now=dt.datetime(2026, 10, 11, 10, 15, tzinfo=dt.timezone.utc)
    )

    assert payload["checked"][0]["stream_status"] == "likely"
    assert len(lines) == 1 and "scheduled → likely" in lines[0]


def test_with_no_channel_to_point_at_the_verdict_is_none_found(tmp_path):
    path = _iwwf_export(tmp_path, day_number=3, video=_iwwf_video("upcoming"))
    payload = _iwwf_answer("confirmed", 3, channel=False)

    livestream.settle(
        payload, path, now=dt.datetime(2026, 10, 11, 10, 15, tzinfo=dt.timezone.utc)
    )

    assert payload["checked"][0]["stream_status"] == "none_found"


def test_confirmed_is_scheduled_until_the_days_broadcast_has_begun(tmp_path):
    path = _iwwf_export(tmp_path, day_number=4, video=_iwwf_video("upcoming"))
    payload = _iwwf_answer("confirmed", 4)

    lines = livestream.settle(
        payload, path, now=dt.datetime(2026, 10, 11, 23, 0, tzinfo=dt.timezone.utc)
    )

    assert payload["checked"][0]["stream_status"] == "scheduled"
    assert "confirmed → scheduled" in lines[0]


def test_a_verdict_its_own_days_broadcast_bears_out_is_left_alone(tmp_path):
    on_air = _iwwf_video("live", started_at="2026-10-11T23:31:00+00:00")
    path = _iwwf_export(tmp_path, day_number=4, video=on_air)
    payload = _iwwf_answer("confirmed", 4)

    assert livestream.settle(
        payload, path, now=dt.datetime(2026, 10, 12, 1, 0, tzinfo=dt.timezone.utc)
    ) == []
    assert payload["checked"][0]["stream_status"] == "confirmed"


def test_a_stored_broadcast_for_the_day_bears_a_verdict_out_too(tmp_path):
    """The lane re-lists a stored link only to correct it, so today's is often
    not in its answer at all."""
    stored = {
        "day_number": 3,
        "stream_day": "2026-10-11",
        "url": "https://www.youtube.com/watch?v=stored",
        "title": "Worlds - Practice",
        "starts_at": None,
        "started_at": None,
    }
    path = _iwwf_export(tmp_path, day_number=3, video=_iwwf_video("upcoming"), known=[stored])
    payload = _iwwf_answer("scheduled", 3)

    assert livestream.settle(
        payload, path, now=dt.datetime(2026, 10, 11, 10, 15, tzinfo=dt.timezone.utc)
    ) == []


def test_an_unreadable_export_leaves_every_verdict_alone(tmp_path):
    payload = _iwwf_answer("scheduled", 3)
    assert livestream.settle(payload, tmp_path / "missing.json") == []
    assert payload["checked"][0]["stream_status"] == "scheduled"


def test_a_clip_the_api_says_was_never_a_broadcast_is_not_handed_over(monkeypatch):
    """The uploads playlist lists everything a channel publishes, and a busy
    one's week of clips is not what a lane judges."""
    from dataclasses import replace

    stream, clip = _video("s1", "Worlds - Day 1"), _video("c1", "Best wipeouts")
    monkeypatch.setattr(ytchannel, "read_channel", lambda url, **kw: ([stream, clip], CHANNEL_ID))
    monkeypatch.setattr(ytchannel, "near", lambda videos, **kw: videos)
    monkeypatch.setattr(
        ytchannel,
        "enrich",
        lambda videos, **kw: [
            replace(v, state="ended" if v.video_id == "s1" else "not_live") for v in videos
        ],
    )

    videos, external_id, recent = livestream._read_broadcasts(CHANNEL, limit=30, api_key="k")

    assert [v["video_id"] for v in videos] == ["s1"]
    assert (external_id, recent) == (CHANNEL_ID, [])
