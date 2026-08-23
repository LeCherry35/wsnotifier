from __future__ import annotations

import copy
import datetime as dt
import json

import pytest

from wsnotifier import iwwf
from wsnotifier.livestream import (
    _iwwf_competition_id,
    attach_source_text,
    export_todays_events,
    load_and_verify,
    render_summary,
)
from wsnotifier.models import Event, Report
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
        "categories": [],
        "source_url": "https://example.org/test-cup",
        "livestream_url": None,
        "notes": None,
        "wakesurf_only": True,
    }
    fields.update(overrides)
    return Event(**fields, first_seen_report_id=report.id)


def _write(path, payload) -> object:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


# --- export --------------------------------------------------------------


def test_empty_database_exports_an_empty_array(session, tmp_path):
    path = tmp_path / "todays-events.json"
    assert export_todays_events(session, path, with_source_text=False) == (0, 0, 0)
    assert json.loads(path.read_text(encoding="utf-8")) == []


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

    path = tmp_path / "todays-events.json"
    count, _, _ = export_todays_events(session, path, with_source_text=False)
    names = {record["name"] for record in json.loads(path.read_text(encoding="utf-8"))}

    assert count == 3
    assert names == {"Single day", "Mid-championship", "Final day"}


def test_export_shape_is_what_the_skill_expects(session, tmp_path):
    report = _report(session)
    session.add(
        _event(
            report,
            name="Стрім Кап ❤️",
            livestream_url="https://youtube.example/watch?v=abc",
            registration_deadline=dt.date(2026, 9, 1),
        )
    )
    session.flush()

    path = tmp_path / "todays-events.json"
    export_todays_events(session, path, with_source_text=False)
    (record,) = json.loads(path.read_text(encoding="utf-8"))

    assert set(record) == {"id", "source_text", *Event.SCHEMA_FIELDS}
    assert isinstance(record["id"], str)
    assert record["name"] == "Стрім Кап ❤️"
    assert record["registration_deadline"] == "2026-09-01"
    # The stored stream URL is the first thing the skill checks, so it has to
    # survive the export.
    assert record["livestream_url"] == "https://youtube.example/watch?v=abc"


def test_write_is_atomic_no_tmp_file_left_behind(session, tmp_path):
    path = tmp_path / "todays-events.json"
    export_todays_events(session, path, with_source_text=False)
    assert list(tmp_path.iterdir()) == [path]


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


def test_the_summary_carries_the_link_and_flags_a_dead_stored_url(live_payload):
    text = render_summary(live_payload, today=dt.date(2026, 8, 22))

    assert "event_stream: https://www.youtube.com/watch?v=stored-stream-id" in text
    assert "starts 2026-08-22T17:00:00+00:00" in text
    # The likely event has no stream link, so its channel link is shown instead.
    assert "channel: https://www.youtube.com/@waterski-ukraine/streams" in text
    assert "stored livestream_url is dead" in text
    assert "agent comment:" in text


def test_a_quiet_day_says_so_without_pretending_to_have_checked(live_payload):
    empty = {"checked": [], "report": {"comment": ""}}
    assert render_summary(empty, today=dt.date(2026, 8, 22)) == (
        "livestream check 2026-08-22: no events running today"
    )
