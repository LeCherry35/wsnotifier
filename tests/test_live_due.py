"""`wsnotifier live-due`: the tick that re-asks today's unanswered questions.

Three things matter here and nothing else does.

**A tick that has nothing to do must cost nothing.** This runs every fifteen
minutes and on almost every one of them there is no work; if it called the agent
anyway the schedule would be unaffordable.

**A subset run must not erase the day's other answers.** One file holds the
day's answer for every event - the next tick's gate - so a retry
that re-checked two events has to merge into it rather than write it.

**A failed run must not close a watch.** The question is still open, and the
ladder is the only thing that will ask it again. Now that a tick also files a
report row, that invariant has a second half: the row must be closed *after*
the watches are backed off, so a failure while closing it cannot cost the
backing-off. The test for it asserts both in one place on purpose.

A fourth thing follows from the first: a tick that costs nothing files nothing.
Ninety-odd rows a day saying "there was nothing to do" would make the table
useless for the question it exists to answer.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from wsnotifier import agent as agent_mod
from wsnotifier import livestream as livestream_mod
from wsnotifier import watches as watches_mod
from wsnotifier import cli
from wsnotifier.config import Config
from wsnotifier.models import Event, EventStream, Report, StreamWatch
from tests.test_live_cli import _stub_agent, failing_lanes

PROJECT_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="claude",
        project_dir=PROJECT_DIR,
        work_dir=tmp_path,
    )


@pytest.fixture
def wired(monkeypatch, engine, session):
    """`cmd_live_due`'s plumbing, pointed at the test's rolled-back session."""
    monkeypatch.setattr(cli, "make_engine", lambda cfg: engine)

    class _Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return session

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cli, "make_session_factory", lambda eng: _Factory())
    monkeypatch.setattr(session, "commit", session.flush)

    @contextlib.contextmanager
    def _lock(eng, key, **kwargs):
        yield True

    monkeypatch.setattr(cli, "advisory_lock", _lock)
    return session


def _today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def _morning() -> dt.datetime:
    """09:00 UTC on the day the events in this module run.

    Ahead of STREAM_DEADLINE_HOUR (20:00) at the UTC venues these events use, so
    a watch seeded at this instant has the day still in front of it.
    """
    return dt.datetime.combine(_today(), dt.time(9), tzinfo=dt.timezone.utc)


def _event(session, name="Test Cup", **overrides) -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    event = Event(
        name=name,
        name_en=None,
        level="local",
        start_date=overrides.pop("start_date", _today()),
        end_date=None,
        timezone=overrides.pop("timezone", "UTC"),
        date_confidence="announced",
        country="Poland",
        city="Somewhere",
        venue=None,
        organizer=None,
        sanctioning_body=None,
        registration_deadline=None,
        registration_url=None,
        participants_url=None,
        judges_url=None,
        categories=[],
        source_url=f"https://example.org/{name.lower().replace(' ', '-')}",
        notes=None,
        wakesurf_only=True,
        first_seen_report_id=report.id,
        **overrides,
    )
    session.add(event)
    session.flush()
    return event


def _watch(session, event, *, due=True, state="pending") -> StreamWatch:
    """A watch that has (or has not) come due, with plenty of day left."""
    now = dt.datetime.now(dt.timezone.utc)
    watch = StreamWatch(
        event_id=event.id,
        watch_day=_today(),
        state=state,
        next_attempt_at=now - dt.timedelta(minutes=5) if due else now + dt.timedelta(hours=2),
        deadline_at=now + dt.timedelta(hours=6),
    )
    session.add(watch)
    session.flush()
    return watch


def _check(event, status="none_found", day_number=1) -> dict:
    return {
        "id": str(event.id),
        "name": event.name,
        # Echoed from the export, and cross-checked against it: every event
        # these tests build starts today, so it is always day 1.
        "day_number": day_number,
        "platforms_used": [],
        "stream_status": status,
        "stored_url_status": "absent",
        "links": (
            [
                {
                    "url": "https://youtube.com/watch?v=abc",
                    "kind": "event_stream",
                    "platform": "youtube",
                    "title": "Watch live",
                    "title_en": None,
                    "label": "Watch live",
                    "day_number": None,
                    "starts_at": None,
                    "evidence": "linked from the event page",
                }
            ]
            if status == "confirmed"
            else []
        ),
        "pages_checked": [event.source_url],
        "note": None,
    }


@pytest.fixture(autouse=True)
def every_event_gets_a_lane(monkeypatch):
    """The tests' events have no real YouTube to read; give each a lane anyway,
    and keep its links (`handed_links` is tested in test_livestream)."""
    monkeypatch.setattr(cli.livestream_mod, "needs_lane", lambda record: True)
    monkeypatch.setattr(
        cli.livestream_mod, "handed_links", lambda lane, links: ([dict(x) for x in links], 0)
    )


def _args() -> argparse.Namespace:
    return argparse.Namespace()


# --- the quiet tick --------------------------------------------------------


def test_nothing_due_calls_no_agent(cfg, wired, monkeypatch):
    """The case that runs 95 times a day. It must be a query and nothing else."""
    calls = _stub_agent(monkeypatch)
    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert calls == []


def test_a_quiet_tick_takes_no_lock(cfg, wired, monkeypatch):
    """The tick with nothing to do must not hold the sweep's lock.

    Both day-of cron lines share `LIVE_LOCK_KEY`, and the sweep stands down when
    it finds it held. So a ticker that took the lock and only then discovered it
    had nothing due would cost the day its sweep - which is what happened on
    2026-09-03: both fired at 07:00:00, the ticker won, nothing was due because
    the sweep is what opens the day's watches, and no watch was opened at all.
    """
    taken = []

    @contextlib.contextmanager
    def _lock(eng, key, **kwargs):
        taken.append(key)
        yield True

    monkeypatch.setattr(cli, "advisory_lock", _lock)
    calls = _stub_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert taken == []
    assert calls == []


def test_a_watch_not_yet_due_is_left_alone(cfg, wired, monkeypatch):
    event = _event(wired)
    _watch(wired, event, due=False)
    calls = _stub_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert calls == []


def test_an_overdue_watch_is_closed_without_an_agent_call(cfg, wired, monkeypatch):
    event = _event(wired)
    watch = _watch(wired, event)
    watch.deadline_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    wired.flush()
    calls = _stub_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert calls == []
    assert wired.scalars(select(StreamWatch)).one().state == "expired"


# --- a tick with work ------------------------------------------------------


def test_a_due_watch_reaches_the_agent_and_resolves_on_a_find(cfg, wired, monkeypatch):
    event = _event(wired)
    _watch(wired, event)
    calls = _stub_agent(
        monkeypatch,
        {"checked": [_check(event, "confirmed")], "report": {"comment": "", "platform_notes": []}},
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert len(calls) == 1
    assert calls[0]["handoff"].output == cfg.due_output_path
    assert calls[0]["handoff"].events == cfg.due_events_path

    watch = wired.scalars(select(StreamWatch)).one()
    assert watch.state == "resolved"
    assert watch.last_status == "confirmed"
    assert watch.attempts == 1


def test_finding_nothing_re_arms_rather_than_closing(cfg, wired, monkeypatch):
    event = _event(wired)
    _watch(wired, event)
    before = wired.scalars(select(StreamWatch)).one().next_attempt_at
    _stub_agent(
        monkeypatch,
        {"checked": [_check(event, "none_found")], "report": {"comment": "", "platform_notes": []}},
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    watch = wired.scalars(select(StreamWatch)).one()
    assert watch.state == "pending"
    assert watch.next_attempt_at > before


def test_a_failed_agent_leaves_the_watch_open(cfg, wired, monkeypatch):
    """Nothing was learned, so nothing may be closed."""
    event = _event(wired)
    _watch(wired, event)
    _stub_agent(monkeypatch)  # writes no output file

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_FAILED
    watch = wired.scalars(select(StreamWatch)).one()
    assert watch.state == "pending"
    assert watch.attempts == 0, "no attempt was made, so none is counted"
    assert watch.last_status is None


def test_a_failed_run_defers_the_watch_rather_than_leaving_it_due(cfg, wired, monkeypatch):
    """Otherwise a broken agent is re-run every fifteen minutes until 20:00."""
    event = _event(wired)
    watch = _watch(wired, event)
    was_due_at = watch.next_attempt_at
    _stub_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_FAILED
    assert watch.next_attempt_at > was_due_at

    # And the very next tick therefore finds nothing to do.
    calls = _stub_agent(monkeypatch)
    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert calls == []


def test_a_failed_run_late_in_the_day_closes_the_watch(cfg, wired, monkeypatch):
    """A deferral past the deadline is the day running out, not a lost question."""
    event = _event(wired)
    watch = _watch(wired, event)
    watch.deadline_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
    wired.flush()
    _stub_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_FAILED
    assert watch.state == "expired"


# --- the merge -------------------------------------------------------------


def test_the_merge_leaves_other_events_answers_alone(cfg, wired, monkeypatch):
    """The whole reason a subset run may not simply write the day's file."""
    checked = _event(wired, name="Rechecked")
    untouched = _event(wired, name="Untouched")
    _watch(wired, checked)
    # Before the deadline hour the tick would open a watch on "Untouched" too
    # (it has no stream link), and the stub answers only for "Rechecked".
    monkeypatch.setattr(cli.watches_mod, "open_today", lambda *args, **kwargs: 0)

    # The morning sweep's answers for both events.
    cfg.livestream_output_path.write_text(
        json.dumps(
            {
                "checked": [_check(checked, "too_early"), _check(untouched, "none_found")],
                "report": {"comment": "morning", "platform_notes": []},
            }
        ),
        encoding="utf-8",
    )

    _stub_agent(
        monkeypatch,
        {
            "checked": [_check(checked, "confirmed")],
            "report": {"comment": "afternoon", "platform_notes": []},
        },
    )
    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK

    day = json.loads(cfg.livestream_output_path.read_text(encoding="utf-8"))
    by_id = {item["id"]: item for item in day["checked"]}
    assert len(day["checked"]) == 2
    assert by_id[str(checked.id)]["stream_status"] == "confirmed", "the retry's answer won"
    assert by_id[str(untouched.id)]["stream_status"] == "none_found", "the sweep's answer kept"
    assert day["report"]["comment"] == "event-01: confirmed"


def test_a_merge_with_no_sweep_file_writes_what_it_found(cfg, wired, monkeypatch):
    """`live` never ran today. The retry's answers are then all the answers there are."""
    event = _event(wired)
    _watch(wired, event)
    _stub_agent(
        monkeypatch,
        {"checked": [_check(event, "confirmed")], "report": {"comment": "", "platform_notes": []}},
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    day = json.loads(cfg.livestream_output_path.read_text(encoding="utf-8"))
    assert [item["id"] for item in day["checked"]] == [str(event.id)]


def test_the_ticker_reads_the_file_it_wrote_and_not_the_sweep_s(cfg, wired, monkeypatch):
    """The bug that failed every `live_due` run: exported one file, read another.

    This used to assert `not cfg.todays_events_path.exists()`, which held only
    because no sweep runs in this fixture. In production it exists every
    afternoon, holding the whole day - so the assertion passed while the ticker
    handed the agent the day and then rejected its answers for not being the
    subset it asked about. The sweep's file is written here on purpose.
    """
    event = _event(wired)
    _watch(wired, event)
    cfg.todays_events_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.todays_events_path.write_text(
        json.dumps([{"id": "00000000-0000-4000-8000-000000000000", "name": "not due"}]),
        encoding="utf-8",
    )
    calls = _stub_agent(
        monkeypatch,
        {"checked": [_check(event)], "report": {"comment": "", "platform_notes": []}},
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    # What the agent was actually pointed at, which is where this went wrong.
    assert calls[0]["handoff"].events == cfg.due_events_path
    exported = json.loads(cfg.due_events_path.read_text(encoding="utf-8"))
    assert [record["id"] for record in exported] == [str(event.id)]
    # And the day's file is left as the sweep wrote it.
    sweep = json.loads(cfg.todays_events_path.read_text(encoding="utf-8"))
    assert [record["name"] for record in sweep] == ["not due"]


CHANNEL = {
    "url": "https://www.youtube.com/@organizer",
    "kind": "channel",
    "platform": "youtube",
    "title": None,
    "title_en": None,
    "label": None,
    "day_number": None,
    "starts_at": None,
    "evidence": "streamed last year's edition here",
}


def _unanswered(event, status) -> dict:
    """A postable status with no broadcast of this event behind it."""
    return _check(event, status) | {"links": [CHANNEL] if status == "likely" else []}


@pytest.mark.parametrize("status", ["likely", "scheduled"])
def test_an_answer_with_no_broadcast_link_re_arms(cfg, wired, monkeypatch, status):
    """`likely` names the channel a stream would be on; `scheduled` can be an
    hour and no link. Neither is the stream, so the ladder asks again - on
    2026-10-09 a `likely` at 07:03 closed the Worlds' day 1 for good."""
    event = _event(wired)
    _watch(wired, event)
    _stub_agent(
        monkeypatch,
        {"checked": [_unanswered(event, status)], "report": {"comment": "", "platform_notes": []}},
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    watch = wired.scalars(select(StreamWatch)).one()
    assert (watch.state, watch.last_status, watch.attempts) == ("pending", status, 1)
    report = wired.scalars(select(Report).where(Report.kind == "live_due")).one()
    assert report.unmatched_count == 1


# --- seeding, from the sweep ----------------------------------------------


def test_the_morning_sweep_watches_a_likely_event(cfg, wired, monkeypatch):
    monkeypatch.setattr(watches_mod, "_now", lambda: _morning())
    found = _event(wired, name="Streamed")
    likely = _event(wired, name="Probably streamed")
    _stub_agent(
        monkeypatch,
        {
            "checked": [_check(found, "confirmed"), _unanswered(likely, "likely")],
            "report": {"comment": "", "platform_notes": []},
        },
    )

    assert cli.cmd_live(cfg, argparse.Namespace(event_ids=[])) == cli.EXIT_OK
    watches = wired.scalars(select(StreamWatch)).all()
    assert [(w.event_id, w.state) for w in watches] == [(likely.id, "pending")]
    report = wired.scalars(select(Report).where(Report.kind == "live")).one()
    # Still postable, so still counted as checked-and-postable; one watch open.
    assert (report.verified_count, report.unmatched_count) == (2, 1)


def test_the_morning_sweep_opens_the_watches(cfg, wired, monkeypatch):
    """The sweep opens a watch on what it could not resolve.

    Run at an actual morning instant, because seeding is one of the few things
    in this module that reads the wall clock rather than a time the test set:
    `seed` opens a watch as `expired` when STREAM_DEADLINE_HOUR has already
    passed at the venue, so against the real clock this asserted `pending`
    only while the suite happened to run before 20:00 UTC.
    """
    monkeypatch.setattr(watches_mod, "_now", lambda: _morning())
    found = _event(wired, name="Streamed")
    missing = _event(wired, name="Not streamed")
    _stub_agent(
        monkeypatch,
        {
            "checked": [_check(found, "confirmed"), _check(missing, "none_found")],
            "report": {"comment": "", "platform_notes": []},
        },
    )

    assert cli.cmd_live(cfg, argparse.Namespace(event_ids=[])) == cli.EXIT_OK
    watches = wired.scalars(select(StreamWatch)).all()
    assert [w.event_id for w in watches] == [missing.id]
    assert watches[0].state == "pending"


def test_a_day_with_no_link_is_searched_by_the_tick(cfg, wired, monkeypatch):
    """The day has begun at the venue and nothing is filed under it: the tick
    opens the watch itself and asks at once, with no sweep before it."""
    monkeypatch.setattr(watches_mod, "_now", lambda: _morning())
    monkeypatch.setattr(cli, "_now", lambda: _morning())
    event = _event(wired)
    calls = _stub_agent(
        monkeypatch,
        {"checked": [_check(event, "none_found")], "report": {"comment": "", "platform_notes": []}},
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert len(calls) == 1
    watch = wired.scalars(select(StreamWatch)).one()
    assert (watch.watch_day, watch.state, watch.attempts) == (_today(), "pending", 1)
    assert watch.next_attempt_at == _morning() + dt.timedelta(hours=cfg.stream_retry_hours)


def test_a_day_with_a_link_stays_a_quiet_tick(cfg, wired, monkeypatch):
    monkeypatch.setattr(watches_mod, "_now", lambda: _morning())
    event = _event(wired)
    wired.add(
        EventStream(
            event_id=event.id,
            day_number=1,
            stream_day=_today(),
            url="https://youtube.com/watch?v=abc",
        )
    )
    wired.flush()
    calls = _stub_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert calls == []
    assert wired.scalars(select(StreamWatch)).all() == []


def test_a_targeted_run_touches_no_watches(cfg, wired, monkeypatch):
    """An operator's spot-check answers a question; it does not run the day."""
    event = _event(wired)
    _stub_agent(
        monkeypatch,
        {"checked": [_check(event)], "report": {"comment": "", "platform_notes": []}},
    )

    assert cli.cmd_live(cfg, argparse.Namespace(event_ids=[str(event.id)])) == cli.EXIT_OK
    assert wired.scalars(select(StreamWatch)).all() == []


# --- the report row --------------------------------------------------------


def _reports(session, kind="live_due"):
    return list(session.scalars(select(Report).where(Report.kind == kind)))


def _failing_agent(monkeypatch, *, exit_code=1):
    """An agent that runs and fails, the way a broken tick actually looks."""

    failing_lanes(
        monkeypatch, agent_mod.AgentResult(exit_code, 2.0, False, Decimal("0.02"), None, "boom")
    )


def test_a_quiet_tick_files_no_row(cfg, wired, monkeypatch):
    """The 95-times-a-day case. It costs one query, so it costs no row."""
    _stub_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert _reports(wired) == []


def test_an_overdue_watch_closing_files_no_row(cfg, wired, monkeypatch):
    """Expiring a watch is bookkeeping, not a run: no agent, so no row."""
    event = _event(wired)
    watch = _watch(wired, event)
    watch.deadline_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    wired.flush()
    _stub_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert _reports(wired) == []


def test_a_tick_that_runs_files_its_own_row(cfg, wired, monkeypatch):
    """Its own kind, so a sweep and its retries are told apart in the table."""
    event = _event(wired)
    _watch(wired, event)
    _stub_agent(
        monkeypatch,
        {
            "checked": [_check(event, "confirmed")],
            "report": {"comment": "Found it on the second look.", "platform_notes": []},
        },
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK

    report = _reports(wired)[0]
    assert report.kind == "live_due"
    assert report.status == "ok"
    assert report.known_exported == 1
    assert report.new_count == 1
    assert report.verified_count == 1
    # Answered, so the watch closed and nothing is left open.
    assert report.unmatched_count == 0
    assert report.comment == "event-01: confirmed"
    assert report.agent_cost_usd == Decimal("0.010000")


def test_a_tick_that_finds_nothing_counts_the_watch_it_left_open(cfg, wired, monkeypatch):
    event = _event(wired)
    _watch(wired, event)
    _stub_agent(
        monkeypatch,
        {"checked": [_check(event)], "report": {"comment": "", "platform_notes": []}},
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK

    report = _reports(wired)[0]
    assert report.new_count == 0
    assert report.verified_count == 0
    # Re-armed: the ladder will ask again, and this is what says so.
    assert report.unmatched_count == 1


def test_a_failed_tick_defers_its_watches_and_closes_its_row(cfg, wired, monkeypatch):
    """Both halves, in one test, deliberately.

    Asserting them separately would let a refactor trade one for the other -
    and the trade that matters is the bad one: a tidy `failed_agent` row with
    the watches still due, so the next tick calls the broken agent again.
    """
    event = _event(wired)
    watch = _watch(wired, event)
    before = watch.next_attempt_at
    _failing_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_FAILED

    watch = wired.scalars(select(StreamWatch)).one()
    assert watch.state == "pending"
    assert watch.next_attempt_at > before

    report = _reports(wired)[0]
    assert report.status == "failed_agent"
    assert report.finished_at is not None
    assert report.error
    # Stamped before the outcome was known, so a failure still says what it cost.
    # The failed lane and its one retry, both paid for.
    assert report.agent_cost_usd == Decimal("0.040000")


def test_a_tick_whose_event_vanished_expires_and_says_why(cfg, wired, monkeypatch):
    """The one failure here that destroys state, so the one that most needs a row.

    Driven through the export rather than by deleting the event: a foreign key
    keeps an event with a live watch on it from being deleted at all, which is
    why this branch is defensive in the first place.
    """
    event = _event(wired)
    _watch(wired, event)
    calls = _stub_agent(monkeypatch)

    def gone(*args, **kwargs):
        raise livestream_mod.EventTargetError("no event with id ...")

    monkeypatch.setattr(cli.livestream_mod, "export_events", gone)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_FAILED

    # Given up on rather than left to be retried forever, and no agent was
    # reached - the row is the only account of what happened.
    assert calls == []
    assert wired.scalars(select(StreamWatch)).one().state == "expired"
    report = _reports(wired)[0]
    assert report.status == "failed_ingest"
    assert report.error


# --- the gate: no new video, no lane ---------------------------------------


def _day_answer(cfg, event, status="none_found", seen=()):
    entry = {
        "id": str(event.id),
        "name": event.name,
        "day_number": 1,
        "stream_status": status,
        "links": [],
        "note": "morning",
        "videos_seen": list(seen),
    }
    cfg.livestream_output_path.write_text(
        json.dumps({"checked": [entry], "report": {"comment": ""}}), encoding="utf-8"
    )
    return entry


def test_a_tick_with_no_new_video_keeps_the_answer_and_calls_no_lane(cfg, wired, monkeypatch):
    event = _event(wired)
    _watch(wired, event)
    _day_answer(cfg, event)
    calls = _stub_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert calls == []

    watch = wired.scalars(select(StreamWatch)).one()
    assert watch.state == "pending"
    assert watch.attempts == 1
    assert watch.last_status == "none_found"
    report = _reports(wired)[0]
    assert report.status == "ok"
    assert report.agent_cost_usd == Decimal("0")
    day = json.loads(cfg.livestream_output_path.read_text(encoding="utf-8"))
    assert day["checked"][0]["note"] == "morning"


def test_a_new_video_sends_the_event_to_a_lane(cfg, wired, monkeypatch):
    event = _event(wired)
    _watch(wired, event)
    _day_answer(cfg, event, seen=["https://www.youtube.com/watch?v=old"])
    monkeypatch.setattr(
        cli.livestream_mod,
        "videos_seen",
        lambda lane: ["https://www.youtube.com/watch?v=new", "https://www.youtube.com/watch?v=old"],
    )
    calls = _stub_agent(
        monkeypatch,
        {"checked": [_check(event, "confirmed")], "report": {"comment": ""}},
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert len(calls) == 1
    assert wired.scalars(select(StreamWatch)).one().state == "resolved"


def test_an_answer_for_another_day_is_never_carried(cfg, wired, monkeypatch):
    event = _event(wired)
    _watch(wired, event)
    entry = _day_answer(cfg, event)
    entry["day_number"] = 2
    cfg.livestream_output_path.write_text(
        json.dumps({"checked": [entry], "report": {"comment": ""}}), encoding="utf-8"
    )
    calls = _stub_agent(
        monkeypatch, {"checked": [_check(event, "none_found")], "report": {"comment": ""}}
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert len(calls) == 1


def test_an_unreachable_answer_is_asked_again(cfg, wired, monkeypatch):
    """A failed lane answered nothing; no new video is no reason to keep that."""
    event = _event(wired)
    _watch(wired, event)
    _day_answer(cfg, event, status="unreachable")
    calls = _stub_agent(
        monkeypatch, {"checked": [_check(event, "none_found")], "report": {"comment": ""}}
    )

    assert cli.cmd_live_due(cfg, _args()) == cli.EXIT_OK
    assert len(calls) == 1
