from __future__ import annotations

import copy
import datetime as dt
import json

import pytest

from wsnotifier import iwwf
from wsnotifier.livestream import (
    EventTargetError,
    _iwwf_competition_id,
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
