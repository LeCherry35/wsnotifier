"""`wsnotifier live` end to end, with the agent stubbed out.

The whole command was unreachable for a while: `cmd_live` referenced a
`report_id` that was never bound in it, so every run that actually had events
today died with a NameError right after the export. Days with no events
short-circuit before that line, which is why it read as healthy.

The name is bound now, and to a real row: the sweep opens one, `kind='live'`,
but only once it knows the run is going to spend an agent. So these tests are
about both halves - taking the command past that line, and the rule for which
runs get a row at all. A day with no events, and a lost lock, still get none.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from wsnotifier import agent as agent_mod
from wsnotifier import cli
from wsnotifier import render as render_mod
from wsnotifier import watches as watches_mod
from wsnotifier import ytchannel
from wsnotifier.config import Config
from wsnotifier.models import Event, Report, Resource, ResourceLead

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


def _today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


@pytest.fixture(autouse=True)
def morning(monkeypatch):
    """Pin the sweep to the hour it actually runs at.

    `cmd_live` seeds watches off the wall clock, and `watches.seed` opens one
    already `expired` when 20:00 has passed at the venue. Run this file after
    18:00 UTC and a Polish event's watch is born expired - correct behaviour,
    and a useless thing to assert against, so the morning cron's hour is what
    these tests see.
    """
    six_am = dt.datetime.combine(_today(), dt.time(6), tzinfo=dt.timezone.utc)
    monkeypatch.setattr(watches_mod, "_now", lambda: six_am)


@pytest.fixture(autouse=True)
def every_event_gets_a_lane(monkeypatch):
    """The tests' events have no real YouTube to read; give each a lane anyway,
    and keep its links (`handed_links` is tested in test_livestream)."""
    monkeypatch.setattr(cli.livestream_mod, "needs_lane", lambda record: True)
    monkeypatch.setattr(
        cli.livestream_mod, "handed_links", lambda lane, links: ([dict(x) for x in links], 0)
    )


def _event(session) -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    event = Event(
        name="Test Cup",
        name_en=None,
        level="local",
        start_date=_today(),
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
        source_url="https://example.org/test-cup",
        notes=None,
        wakesurf_only=True,
        first_seen_report_id=report.id,
    )
    session.add(event)
    session.flush()
    return event


@pytest.fixture
def wired(monkeypatch, engine, session):
    """`cmd_live`'s database plumbing, pointed at the test session.

    The command opens its own engine and session factory; both are replaced so
    the run happens inside the test's rolled-back transaction.
    """
    monkeypatch.setattr(cli, "make_engine", lambda cfg: engine)

    class _Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return session

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cli, "make_session_factory", lambda eng: _Factory())
    # `flush`, not a no-op: `_open_report` commits to get the row's id, and the
    # id is the agent log's name. A no-op here left it None.
    monkeypatch.setattr(session, "commit", session.flush)

    import contextlib

    @contextlib.contextmanager
    def _lock(eng, key, **kwargs):
        yield True

    monkeypatch.setattr(cli, "advisory_lock", _lock)
    return session


def _lane(item: dict) -> dict:
    """One `checked` entry as the `live_lane` answer a worker would give for it."""
    return {
        "stream_status": item["stream_status"],
        "links": [
            {k: link.get(k) for k in (
                "url", "kind", "title", "title_en", "day_number", "starts_at", "evidence"
            )}
            for link in item.get("links") or []
        ],
        "note": item.get("note"),
    }


def write_lanes(cfg, handoff, output_payload) -> None:
    """Each `checked` entry as the lane file of its event, by export order."""
    records = json.loads(Path(handoff.events).read_text(encoding="utf-8"))
    order = {str(r["id"]): n for n, r in enumerate(records, start=1)}
    cfg.live_findings_dir.mkdir(parents=True, exist_ok=True)
    for item in output_payload["checked"]:
        path = cfg.live_findings_dir / f"event-{order[str(item['id'])]:02d}.json"
        path.write_text(json.dumps(_lane(item), ensure_ascii=False), encoding="utf-8")


def _ok_run(cost: str = "0.01") -> agent_mod.AgentResult:
    return agent_mod.AgentResult(0, 1.0, False, Decimal(cost), "stub", "")


def stub_lanes(monkeypatch, answer) -> list[dict]:
    """Stand in for the workers: `answer(event_id)` gives each lane's (payload, run).

    The real `_live_lanes` and `_live_on_workers` run, retry included; only the
    HTTP is faked. Each run that sends lanes is one entry in the list returned,
    with the handoff it was given and the event ids it sent.
    """
    calls: list[dict] = []
    seen: dict = {}
    real_lanes, real_workers = cli._live_lanes, cli._live_on_workers

    def lanes(cfg, handoff, carried=None):
        seen["handoff"] = handoff
        return real_lanes(cfg, handoff, carried)

    def on_workers(cfg, records, send):
        calls.append({
            "handoff": seen["handoff"],
            "event_ids": [str(records[n - 1].get("id")) for n in send],
        })
        return real_workers(cfg, records, send)

    def submit(target, kind, input, **kwargs):
        return {"kind": kind, "input": input}

    def wait(jobs, **kwargs):
        return [answer(job["input"]["event"]["id"]) for job in jobs]

    monkeypatch.setattr(cli, "_live_lanes", lanes)
    monkeypatch.setattr(cli, "_live_on_workers", on_workers)
    monkeypatch.setattr(cli.workers_mod, "submit", submit)
    monkeypatch.setattr(cli.workers_mod, "wait", wait)
    return calls


def _stub_agent(monkeypatch, output_payload=None):
    """Every event gets a lane (the tests' events have no real YouTube to read),
    and the payload's entries become the lanes' answers. An event the payload
    leaves out gets no answer: its lane fails as `no_output`."""
    answers = {
        str(item["id"]): _lane(item) for item in (output_payload or {}).get("checked", [])
    }

    def answer(event_id):
        if event_id in answers:
            return answers[event_id], _ok_run()
        return None, agent_mod.AgentResult(
            -1, 1.0, False, None, None, "no answer", failure_kind="no_output"
        )

    return stub_lanes(monkeypatch, answer)


def failing_lanes(monkeypatch, run: agent_mod.AgentResult) -> list[dict]:
    """Every lane fails the way `run` did."""
    return stub_lanes(monkeypatch, lambda event_id: (None, run))


def _live_report(session, kind: str = "live") -> Report:
    """The newest report row this pipeline opened. Fails if there is none."""
    report = session.scalars(
        select(Report).where(Report.kind == kind).order_by(Report.id.desc()).limit(1)
    ).first()
    assert report is not None, f"no {kind} report row was opened"
    return report


def _live_reports(session, kind: str = "live") -> list[Report]:
    return list(session.scalars(select(Report).where(Report.kind == kind)))


def _args(event_ids=None) -> argparse.Namespace:
    return argparse.Namespace(event_ids=event_ids or [])


def test_a_day_with_events_reaches_the_agent(cfg, wired, monkeypatch):
    """The regression. This is the line that raised NameError."""
    event = _event(wired)
    calls = _stub_agent(monkeypatch)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_FAILED  # no lane answered
    # One dispatch for the whole day, however many events it holds: a lane per
    # event inside it, which is what keeps one report row per run.
    assert len(calls) == 1
    assert calls[0]["handoff"].output == cfg.livestream_output_path
    assert calls[0]["handoff"].events == cfg.todays_events_path
    assert calls[0]["event_ids"] == [str(event.id)]


def test_a_quiet_day_still_short_circuits(cfg, wired, monkeypatch):
    calls = _stub_agent(monkeypatch)
    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK
    assert calls == []


def test_a_full_run_validates_and_prints(cfg, wired, monkeypatch, capsys):
    event = _event(wired)
    payload = {
        "checked": [
            {
                "id": str(event.id),
                "name": event.name,
                "day_number": 1,
                "platforms_used": [],
                "stream_status": "none_found",
                "stored_url_status": "absent",
                "links": [],
                "pages_checked": ["https://example.org/test-cup"],
                "note": None,
            }
        ],
        "report": {"comment": "One event, no stream.", "platform_notes": []},
    }
    _stub_agent(monkeypatch, payload)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "1 event(s) — none_found=1" in out
    assert "[none_found] Test Cup" in out


def test_a_targeted_run_writes_its_own_file(cfg, wired, monkeypatch):
    """livestream-output.json is the day's answer for every event - the next
    tick's gate and the run summary - so re-checking one event must
    not be able to overwrite it."""
    event = _event(wired)
    cfg.livestream_output_path.write_text('{"day": "answers"}', encoding="utf-8")
    calls = _stub_agent(monkeypatch)

    cli.cmd_live(cfg, _args(event_ids=[str(event.id)]))

    assert calls[0]["handoff"].output == cfg.live_target_output_path
    assert cfg.livestream_output_path.read_text(encoding="utf-8") == '{"day": "answers"}'


def test_a_mistyped_id_costs_nothing(cfg, wired, monkeypatch):
    calls = _stub_agent(monkeypatch)
    assert cli.cmd_live(cfg, _args(event_ids=["not-a-uuid"])) == cli.EXIT_FAILED
    assert calls == []


def test_an_unknown_id_fails_rather_than_checking_todays_events(cfg, wired, monkeypatch):
    _event(wired)
    calls = _stub_agent(monkeypatch)
    missing = "00000000-0000-4000-8000-000000000000"

    assert cli.cmd_live(cfg, _args(event_ids=[missing])) == cli.EXIT_FAILED
    assert calls == []


def test_a_stale_lane_file_is_cleared_before_the_lanes_run(cfg, wired, monkeypatch):
    """Yesterday's lane must never be read back as today's answer for an event."""
    _event(wired)
    stale = cfg.live_findings_dir / "event-01-yesterday.json"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("{}", encoding="utf-8")
    _stub_agent(monkeypatch)

    cli.cmd_live(cfg, _args())

    assert not stale.exists()


# --- the report row -------------------------------------------------------
#
# One row per agent run, and only per agent run. The rule the rest of the table
# is worth anything under: a pipeline that files a row for every tick it slept
# through buries the runs that cost money under the runs that cost nothing.


PLATFORM_URL = "https://example.org/calendar"


def _platform(session, **overrides) -> Resource:
    """One broadcaster, so a report note has something real to name."""
    resource = Resource(
        name="Example Federation",
        source_url=PLATFORM_URL,
        homepage_url="https://example.org/",
        organization="Example Federation",
        organization_type="federation",
        resource_type="calendar",
        scope="world",
        country=None,
        languages=["en"],
        disciplines=["wakesurf"],
        wakesurf_coverage="mixed",
        fetch_method="web",
        feed_url=None,
        access="open",
        access_notes=None,
        update_frequency=None,
        stream_role="broadcaster",
        stream_link_location="Under the schedule table, a 'Watch live' block.",
        stream_platforms=["youtube"],
        stream_channel_url="https://youtube.example/@example/streams",
        stream_schedule_url=None,
        stream_access="free",
        stream_lead_time=None,
        stream_archive=True,
        stream_notes=None,
        trust="high",
        notes=None,
    )
    for field, value in overrides.items():
        setattr(resource, field, value)
    session.add(resource)
    session.flush()
    return resource


def _payload(event, status="none_found", notes=None):
    return {
        "checked": [
            {
                "id": str(event.id),
                "name": event.name,
                "day_number": 1,
                "platforms_used": [],
                "stream_status": status,
                "stored_url_status": "absent",
                "links": [],
                "pages_checked": ["https://example.org/test-cup"],
                "note": None,
            }
        ],
        "report": {
            "comment": "One event.",
            "platform_notes": [] if notes is None else notes,
        },
    }


def test_a_sweep_records_what_it_found(cfg, wired, monkeypatch):
    """The row this whole table exists for: what the check asked and answered."""
    event = _event(wired)
    _platform(wired)
    notes = [
        {
            "source_url": PLATFORM_URL,
            "directions": "unreadable",
            "note": "403 on every fetch; nothing to follow.",
        }
    ]
    _stub_agent(monkeypatch, _payload(event, notes=notes))

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK

    report = _live_report(wired)
    assert report.status == "ok"
    assert report.kind == "live"
    assert report.known_exported == 1
    # Nothing found, so nothing stored and nothing resolved - and a watch left
    # open, which is the number that says the day is not answered yet.
    assert report.new_count == 0
    assert report.verified_count == 0
    assert report.unmatched_count == 1
    assert report.comment == "event-01: none_found"
    # The lanes read no platform pages, so there is nothing to note.
    assert report.platform_notes is None
    # `lookahead_days` scopes event discovery; a day-of check has a day.
    assert report.lookahead_days is None


def test_a_found_stream_is_counted_as_stored_and_resolved(cfg, wired, monkeypatch):
    event = _event(wired)
    payload = _payload(event, status="scheduled")
    payload["checked"][0]["links"] = [
        {
            "url": "https://youtube.com/watch?v=abc",
            "kind": "event_stream",
            "platform": "youtube",
            "title": "Day 1",
            "title_en": None,
            "label": "Day 1",
            "day_number": None,
            "starts_at": None,
            "evidence": "Linked from the organizer's page.",
        }
    ]
    _stub_agent(monkeypatch, payload)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK

    report = _live_report(wired)
    assert report.new_count == 1
    assert report.verified_count == 1
    # Answered, so no watch was opened for it.
    assert report.unmatched_count == 0


# --- the lock the sweep cannot afford to lose ------------------------------


def test_the_sweep_waits_for_the_lock_rather_than_skipping_its_turn(
    cfg, wired, monkeypatch
):
    """A ladder tick can skip its turn - the next is fifteen minutes away. The
    sweep runs once a day, so skipping costs every event running today."""
    import contextlib

    seen = {}

    @contextlib.contextmanager
    def _lock(eng, key, **kwargs):
        seen.update(kwargs)
        yield True

    monkeypatch.setattr(cli, "advisory_lock", _lock)
    _event(wired)
    _stub_agent(monkeypatch)

    cli.cmd_live(cfg, _args())
    assert seen["wait"] == cli.LIVE_LOCK_WAIT_SECONDS


def test_a_lock_never_won_fails_rather_than_passing_for_a_healthy_morning(
    cfg, wired, monkeypatch
):
    """Non-zero, so `&&` stops `post-today` posting a day nobody checked.

    EXIT_OK here is exactly what let 2026-09-03 read as a healthy morning: the
    sweep stood down, the chain carried on, and every job logged success.
    """
    import contextlib

    @contextlib.contextmanager
    def _lock(eng, key, **kwargs):
        yield False

    monkeypatch.setattr(cli, "advisory_lock", _lock)
    _event(wired)
    calls = _stub_agent(monkeypatch)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_FAILED
    assert calls == []
    assert _live_reports(wired) == []


def test_a_day_already_swept_spends_no_second_agent_run(cfg, wired, monkeypatch):
    """What makes waiting for the lock safe: the row decides, not the lock.

    The sweep now waits rather than standing down, so it has to be able to tell
    "a tick released it and today is unswept" from "another sweep released it
    having finished the day".
    """
    event = _event(wired)
    calls = _stub_agent(monkeypatch, _payload(event))

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK
    assert len(calls) == 1

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK
    assert len(calls) == 1, "the second sweep spent an agent run on an answered day"


def test_a_sweep_that_failed_leaves_the_day_open(cfg, wired, monkeypatch):
    """A failed row is a day that still wants sweeping, not a day answered."""
    event = _event(wired)

    failing_lanes(monkeypatch, agent_mod.AgentResult(1, 1.0, False, Decimal("0.01"), "", "boom"))
    assert cli.cmd_live(cfg, _args()) == cli.EXIT_FAILED

    calls = _stub_agent(monkeypatch, _payload(event))
    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK
    assert len(calls) == 1


def test_a_targeted_run_ignores_whether_the_day_was_swept(cfg, wired, monkeypatch):
    """Naming an event is the whole point of asking again after the sweep."""
    event = _event(wired)
    calls = _stub_agent(monkeypatch, _payload(event))
    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK

    cli.cmd_live(cfg, _args(event_ids=[str(event.id)]))
    assert len(calls) == 2


def test_a_quiet_day_opens_no_row(cfg, wired, monkeypatch):
    """Most days. A run that spends no agent is not a run."""
    _stub_agent(monkeypatch)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK
    assert _live_reports(wired) == []


def test_a_mistyped_id_opens_no_row(cfg, wired, monkeypatch):
    _stub_agent(monkeypatch)

    assert cli.cmd_live(cfg, _args(event_ids=["not-a-uuid"])) == cli.EXIT_FAILED
    assert _live_reports(wired) == []


def test_a_failed_agent_still_leaves_a_row_saying_so(cfg, wired, monkeypatch):
    """The promise `docs/commands.md` already made for the other two pipelines."""
    _event(wired)
    _stub_agent(monkeypatch)  # no lane answers

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_FAILED

    report = _live_report(wired)
    assert report.status == "failed_agent"
    assert report.finished_at is not None
    assert report.error


def test_a_run_records_what_the_agent_cost_even_when_it_fails(cfg, wired, monkeypatch):
    """Stamped before the outcome is known, so a timed-out run still says what it spent."""
    _event(wired)
    # A lane that fails is tried twice, and both attempts are paid for.
    failing_lanes(monkeypatch, agent_mod.AgentResult(1, 1.0, False, Decimal("0.01"), "", "boom"))

    cli.cmd_live(cfg, _args())

    report = _live_report(wired)
    assert report.agent_cost_usd == Decimal("0.020000")
    assert report.agent_exit_code == 1


def test_a_targeted_run_is_the_row_with_no_watch_count(cfg, wired, monkeypatch):
    """How a spot-check is told from a sweep: same kind, no ladder.

    A targeted run deliberately opens and closes no watch, so the column stays
    null - which is what `docs/commands.md` documents as the discriminator.
    """
    event = _event(wired)
    _stub_agent(monkeypatch, _payload(event))

    assert cli.cmd_live(cfg, _args(event_ids=[str(event.id)])) == cli.EXIT_OK

    report = _live_report(wired)
    assert report.kind == "live"
    assert report.status == "ok"
    assert report.unmatched_count is None
    assert report.known_exported == 1


# --- the helpers the command tests share ----------------------------------


def _state_args(**overrides) -> argparse.Namespace:
    args = {"day": None, "dry_run": False, "input": None}
    args.update(overrides)
    return argparse.Namespace(**args)


def _post_args(**overrides) -> argparse.Namespace:
    args = {
        "day": None,
        "chat_id": None,
        "dry_run": False,
        "force": False,
        "refresh": False,
    }
    args.update(overrides)
    return argparse.Namespace(**args)


# --- the day after the run: the post turns into its final version ---------
#
# The CWSA Asian Championship of 2026-08-30 is the event these are written from:
# one day, no stored `end_date`. The morning after, the refresh edits its post
# into the record of the run, silently.


def _yesterdays_event(session):
    """An event whose one and only day was yesterday, as the DB stores it."""
    event = _event(session)
    event.start_date = _today() - dt.timedelta(days=1)
    event.end_date = None
    session.flush()
    return event


def _open_row(session, event, video="HQ93Jh6VLls"):
    """A broadcast stored for the event's first day."""
    from wsnotifier import streams as streams_mod

    row, _ = streams_mod.upsert(
        session=session,
        event=event,
        day_number=1,
        url=f"https://www.youtube.com/watch?v={video}",
        starts_at=None,
    )
    session.flush()
    return row


def test_the_day_after_the_run_the_post_becomes_its_final_version(
    cfg, wired, monkeypatch
):
    """The refresh the morning after moves the post, and moves it silently."""
    from wsnotifier import publish as publish_mod
    from wsnotifier import telegram

    event = _yesterdays_event(wired)
    row = _open_row(wired, event)
    yesterday = event.start_date

    telegram_cfg = replace(
        cfg,
        telegram_bot_token="token",
        telegram_chat_id="@chan",
        telegram_comments=False,
    )
    sent: list[dict] = []

    def fake_read(token, method, payload, *, timeout):
        sent.append({"method": method, "payload": payload})
        return 200, json.dumps({"ok": True, "result": {"message_id": 4242}})

    monkeypatch.setattr(telegram, "_read", fake_read)

    # Sent as the morning tick would have: on the day, not retroactively.
    post, _ = publish_mod.update_day(
        wired,
        telegram_cfg,
        event.id,
        day=yesterday,
        streams=[row],
        now=dt.datetime.combine(yesterday, dt.time(12), tzinfo=dt.timezone.utc),
    )
    wired.flush()
    assert "Finished" not in post.body

    sent.clear()
    assert cli.cmd_post_today(telegram_cfg, _post_args(refresh=True)) == cli.EXIT_OK

    assert "Finished" in post.body
    assert render_mod.ONE_DAY_REPLAY in post.body
    assert "replay</a>" in post.body
    # Edited in place: same message, no notification, and the day it is about
    # stays the day it ran.
    assert [call["method"] for call in sent] == ["editMessageText"]
    assert post.message_id == 4242
    assert post.post_day == yesterday


def test_a_finished_run_is_rewritten_as_its_final_version(cfg, wired, monkeypatch):
    """A run of three days: the refresh after it is the record of the whole run.

    `post-today --refresh` clamps the day it renders to the last day of the run
    (`cli.cmd_post_today`), and `render.run_is_over` reads the clock past it. One
    `editMessageText`, no notification.
    """
    from wsnotifier import publish as publish_mod
    from wsnotifier import streams as streams_mod
    from wsnotifier import telegram

    event = _event(wired)
    event.start_date = _today() - dt.timedelta(days=3)
    event.end_date = _today() - dt.timedelta(days=1)
    wired.flush()

    # Day 1 and day 3 broadcast. Day 2 nobody found.
    first, _ = streams_mod.upsert(
        session=wired, event=event, day_number=1,
        url="https://www.youtube.com/watch?v=dayone", starts_at=None,
    )
    last = _open_row(wired, event, video="HQ93Jh6VLls")
    last.day_number = 3
    last.stream_day = event.end_date
    wired.flush()

    telegram_cfg = replace(
        cfg,
        telegram_bot_token="token",
        telegram_chat_id="@chan",
        telegram_comments=False,
    )
    sent: list[dict] = []

    def fake_read(token, method, payload, *, timeout):
        sent.append({"method": method, "payload": payload})
        return 200, json.dumps({"ok": True, "result": {"message_id": 7171}})

    monkeypatch.setattr(telegram, "_read", fake_read)

    post, _ = publish_mod.update_day(
        wired, telegram_cfg, event.id,
        day=event.end_date,
        streams=[first, last],
        now=dt.datetime.combine(event.end_date, dt.time(12), tzinfo=dt.timezone.utc),
    )
    wired.flush()
    assert "Day 3 of 3" in post.body

    sent.clear()
    assert cli.cmd_post_today(telegram_cfg, _post_args(refresh=True)) == cli.EXIT_OK

    assert [call["method"] for call in sent] == ["editMessageText"]
    assert post.message_id == 7171
    assert render_mod.ALL_DAYS in post.body
    assert "Finished — 3 days" in post.body
    assert "dayone" in post.body and "HQ93Jh6VLls" in post.body
    middle = event.start_date + dt.timedelta(days=1)
    assert f"{middle:%d.%m}" not in post.body.split(render_mod.ALL_DAYS)[1]
    assert render_mod.NO_STREAM not in post.body


def test_the_refresh_never_announces_a_finished_event(cfg, wired, monkeypatch):
    """The day after a run must not bring a first post about it.

    `update_day` heals a send that failed in the morning, and the window reaches
    it for events whose run is over - so without a guard the refresh would
    announce a competition that finished, with a notification, to a channel that
    was never told about it while it was on.
    """
    from wsnotifier import telegram

    event = _yesterdays_event(wired)
    _open_row(wired, event)
    telegram_cfg = replace(
        cfg,
        telegram_bot_token="token",
        telegram_chat_id="@chan",
        telegram_comments=False,
    )

    sent: list[dict] = []

    def fake_read(token, method, payload, *, timeout):
        sent.append({"method": method, "payload": payload})
        return 200, json.dumps({"ok": True, "result": {"message_id": 99}})

    monkeypatch.setattr(telegram, "_read", fake_read)

    assert cli.cmd_post_today(telegram_cfg, _post_args(refresh=True)) == cli.EXIT_OK
    assert [c["method"] for c in sent] == []


def test_the_first_post_goes_out_at_midnight_at_the_venue(cfg, wired, monkeypatch):
    """Hangzhou's tomorrow begins at 16:00 UTC today, and so does its post."""
    from wsnotifier import telegram

    event = _event(wired)
    event.start_date = _today() + dt.timedelta(days=1)
    event.timezone = "Asia/Shanghai"
    wired.flush()
    telegram_cfg = replace(
        cfg,
        telegram_bot_token="token",
        telegram_chat_id="@chan",
        telegram_comments=False,
    )
    sent: list[dict] = []

    def fake_read(token, method, payload, *, timeout):
        sent.append({"method": method, "payload": payload})
        return 200, json.dumps({"ok": True, "result": {"message_id": 88}})

    monkeypatch.setattr(telegram, "_read", fake_read)

    _at_venue(monkeypatch, 15, 45)
    assert cli.cmd_post_today(telegram_cfg, _post_args(refresh=True)) == cli.EXIT_OK
    assert sent == []

    _at_venue(monkeypatch, 16)
    assert cli.cmd_post_today(telegram_cfg, _post_args(refresh=True)) == cli.EXIT_OK
    assert [c["method"] for c in sent] == ["sendMessage"]
    assert "UTC+8" in sent[0]["payload"]["text"]
    assert sent[0]["payload"]["disable_notification"] is True


# --- the platform a stream was found on ----------------------------------


def _stream_link(url: str, **overrides) -> dict:
    link = {
        "url": url,
        "kind": "event_stream",
        "platform": "youtube",
        "title": "Day 1",
        "title_en": None,
        "label": "Day 1",
        "day_number": None,
        "starts_at": None,
        "evidence": "The channel's listing carried this event's name.",
    }
    link.update(overrides)
    return link


def test_a_stream_on_an_unsurveyed_channel_is_proposed_for_survey(
    cfg, wired, monkeypatch
):
    """The loop back into `wsnotifier source`, and the point of the whole thing.

    The check is the only pass that opens a live event page, so it is the only
    thing that ever meets a federation's own channel. Before this the sighting
    died with the run.
    """
    event = _event(wired)
    payload = _payload(event, status="confirmed")
    payload["checked"][0]["links"] = [
        _stream_link("https://www.youtube.com/@ukrwake/live")
    ]
    _stub_agent(monkeypatch, payload)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK

    lead = wired.scalars(select(ResourceLead)).one()
    assert lead.url == "https://www.youtube.com/@ukrwake"
    assert lead.state == "pending"
    assert lead.event_id == event.id


def test_a_stream_on_a_channel_the_table_already_has_proposes_nothing(
    cfg, wired, monkeypatch
):
    """The common case. A queue that re-proposes the CWSA every day is noise."""
    event = _event(wired)
    _platform(wired, stream_channel_url="https://www.youtube.com/@ukrwake/streams")
    # The export reads that channel. It is stored, so what it carries changes
    # nothing here; what matters is that the link is already a channel URL.
    monkeypatch.setattr(ytchannel, "read_channel", lambda url, **kwargs: ([], None))
    payload = _payload(event, status="confirmed")
    payload["checked"][0]["links"] = [
        _stream_link("https://www.youtube.com/@ukrwake/live")
    ]
    _stub_agent(monkeypatch, payload)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK

    assert wired.scalars(select(ResourceLead)).all() == []


def test_a_broadcast_we_cannot_attribute_costs_the_run_nothing(
    cfg, wired, monkeypatch
):
    """A Facebook video URL names a video, not a publisher. The run still passes."""
    event = _event(wired)
    payload = _payload(event, status="confirmed")
    payload["checked"][0]["links"] = [
        _stream_link(
            "https://www.facebook.com/100064123/videos/778899", platform="facebook"
        )
    ]
    _stub_agent(monkeypatch, payload)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK

    assert _live_report(wired).status == "ok"
    assert wired.scalars(select(ResourceLead)).all() == []


def test_a_broken_lead_pass_does_not_cost_the_run_its_report(cfg, wired, monkeypatch):
    """The savepoint. A lead is never worth a run, and the row proves it."""
    event = _event(wired)
    payload = _payload(event, status="confirmed")
    payload["checked"][0]["links"] = [
        _stream_link("https://www.youtube.com/@ukrwake/live")
    ]
    _stub_agent(monkeypatch, payload)

    def _boom(*args, **kwargs):
        raise RuntimeError("the queue is on fire")

    monkeypatch.setattr(cli.leads_mod, "record", _boom)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK

    report = _live_report(wired)
    assert report.status == "ok"
    # The broadcast itself was still stored: the two passes are independent.
    assert report.new_count == 1
    assert wired.scalars(select(ResourceLead)).all() == []


# --- the iwwfed-ea.net pass ------------------------------------------------
#
# `wsnotifier iwwfea`: the competition's own record, read off the scoring
# software. No agent and no judgement - the addresses are a function of the
# IWWF code, and "are the results out" is a status code.

EMS_GUID = "d7906cb1-b1cd-49da-8b48-af98f78901cb"
EMS_URL = f"https://ems.iwwf.sport/Competitions/Details?Id={EMS_GUID}"
EA_CODE = "26UKR003"


def _iwwfea(
    monkeypatch,
    *,
    code=EA_CODE,
    page=True,
    roster=None,
    results=False,
    finals=None,
    podiums=None,
):
    """Stub the six questions `_probe_iwwfea` asks, and record which were put.

    `finals` is the timetable's answer as `(division, page)` pairs and
    `podiums` maps a results page to its placings as `(rank, name, country)`.

    Every one of them answers None on a real failure, so a test wanting the
    failure path passes None rather than raising.

    The clock is the last day's afternoon (`_at_venue`), inside the results
    window; a test about the window moves it.
    """
    from wsnotifier import iwwfea

    _at_venue(monkeypatch, 15)
    asked: list[str] = []

    def _code_from_source(source_url, **kwargs):
        asked.append(f"code:{source_url}")
        return code if source_url == EMS_URL else None

    def _has_page(value, **kwargs):
        asked.append(f"page:{value}")
        return page

    def _roster(value, **kwargs):
        asked.append(f"roster:{value}")
        return iwwfea.Roster(*roster) if roster else None

    def _results_ready(value, **kwargs):
        asked.append(f"results:{value}")
        return results

    monkeypatch.setattr(cli.iwwfea_mod, "code_from_source", _code_from_source)
    monkeypatch.setattr(cli.iwwfea_mod, "has_page", _has_page)
    monkeypatch.setattr(cli.iwwfea_mod, "roster", _roster)
    def _finals(value, **kwargs):
        asked.append(f"finals:{value}")
        return [iwwfea.Final(*final) for final in finals] if finals else None

    def _podium(value, results_page, **kwargs):
        asked.append(f"podium:{results_page}")
        placings = (podiums or {}).get(results_page)
        return [iwwfea.Placing(*placing) for placing in placings] if placings else None

    monkeypatch.setattr(cli.iwwfea_mod, "results_ready", _results_ready)
    monkeypatch.setattr(cli.iwwfea_mod, "finals", _finals)
    monkeypatch.setattr(cli.iwwfea_mod, "podium", _podium)
    return asked


def _at_venue(monkeypatch, hour, minute=0, *, day=0):
    """`cli._now` at this hour of today (+`day`); the test events have no zone, so UTC."""
    now = dt.datetime.combine(
        _today() + dt.timedelta(days=day), dt.time(hour, minute), tzinfo=dt.timezone.utc
    )
    monkeypatch.setattr(cli, "_now", lambda: now)


def _on_ems(session):
    event = _event(session)
    event.source_url = EMS_URL
    session.flush()
    return event


def test_an_event_with_no_stream_at_all_is_still_asked_about(cfg, wired, monkeypatch):
    """Every event of the day is asked about, broadcast or not.

    Most events have no broadcast on most days - which are exactly the ones
    whose post has nothing in it but a start list.
    """
    event = _on_ems(wired)
    asked = _iwwfea(monkeypatch, roster=(61, 1), results=True)

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK

    assert asked == [
        f"code:{EMS_URL}",
        f"page:{EA_CODE}",
        f"roster:{EA_CODE}",
        f"results:{EA_CODE}",
        f"finals:{EA_CODE}",
    ]
    assert event.iwwf_ea_code == EA_CODE
    assert (event.iwwf_ea_riders, event.iwwf_ea_countries) == (61, 1)
    assert event.iwwf_ea_results_at is not None


def test_an_event_on_other_software_costs_one_request_a_day(cfg, wired, monkeypatch):
    """The negative cache, and the reason the whole pass is affordable.

    Most competitions in the catalogue are scored elsewhere and will never have a
    code. Without the stamp this is the same fruitless lookup every quarter hour
    of every day of the run.
    """
    event = _event(wired)
    asked = _iwwfea(monkeypatch, code=None)

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK
    assert asked == [f"code:{event.source_url}"]
    assert event.iwwf_ea_checked_at is not None
    assert event.iwwf_ea_code is None

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK
    assert len(asked) == 1


def test_a_code_that_is_not_on_the_platform_is_not_stored(cfg, wired, monkeypatch):
    """An IWWF code is not a promise the scoring site carries the competition."""
    event = _on_ems(wired)
    asked = _iwwfea(monkeypatch, page=False)

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK

    assert asked == [f"code:{EMS_URL}", f"page:{EA_CODE}"]
    assert event.iwwf_ea_code is None
    assert event.iwwf_ea_checked_at is not None


def test_a_site_that_cannot_be_reached_stores_nothing(cfg, wired, monkeypatch):
    """None is not False. A bad afternoon must not read as an absent competition."""
    event = _on_ems(wired)
    _iwwfea(monkeypatch, page=None)

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK
    assert event.iwwf_ea_code is None


def test_the_start_list_is_re_read_while_the_competition_is_on(cfg, wired, monkeypatch):
    """Riders withdraw, so the published list shrinks and the post follows it."""
    event = _on_ems(wired)
    event.iwwf_ea_code = EA_CODE
    event.iwwf_ea_riders = 62
    event.iwwf_ea_countries = 1
    wired.flush()
    _iwwfea(monkeypatch, roster=(61, 1))

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK
    assert (event.iwwf_ea_riders, event.iwwf_ea_countries) == (61, 1)


def test_an_unreadable_start_list_leaves_the_stored_counts_alone(
    cfg, wired, monkeypatch
):
    """`iwwfea.roster` answers None rather than zero, and None overwrites nothing."""
    event = _on_ems(wired)
    event.iwwf_ea_code = EA_CODE
    event.iwwf_ea_riders = 61
    event.iwwf_ea_countries = 1
    wired.flush()
    _iwwfea(monkeypatch, roster=None)

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK
    assert (event.iwwf_ea_riders, event.iwwf_ea_countries) == (61, 1)


def test_results_are_stamped_once_and_never_unstamped(cfg, wired, monkeypatch):
    """Forwards only.

    A file that has been published stays published, and a timed-out HEAD on the
    next tick must not be able to take the link back out of the post.
    """
    event = _on_ems(wired)
    event.iwwf_ea_code = EA_CODE
    wired.flush()
    _iwwfea(monkeypatch, roster=(61, 1), results=True)

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK
    stamped = event.iwwf_ea_results_at
    assert stamped is not None

    _iwwfea(monkeypatch, roster=(61, 1), results=None)
    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK
    assert event.iwwf_ea_results_at == stamped


def test_a_settled_competition_is_not_asked_again(cfg, wired, monkeypatch):
    """Results out and counts read is everything this platform has to say."""
    event = _on_ems(wired)
    event.iwwf_ea_code = EA_CODE
    event.iwwf_ea_riders = 61
    event.iwwf_ea_countries = 1
    event.iwwf_ea_results_at = cli._now()
    wired.flush()
    asked = _iwwfea(monkeypatch, roster=(61, 1), results=True)

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK
    assert asked == []


def test_a_dry_run_writes_nothing(cfg, wired, monkeypatch, capsys):
    """Asserted on the commit rather than on the row: a dry run rolls the
    session back, taking the event the test just inserted with it.
    """
    _on_ems(wired)
    _iwwfea(monkeypatch, roster=(61, 1), results=True)
    committed: list[bool] = []
    monkeypatch.setattr(type(wired), "commit", lambda self: committed.append(True))

    assert cli.cmd_iwwfea(cfg, _state_args(dry_run=True)) == cli.EXIT_OK

    assert committed == []
    assert "dry run: nothing written" in capsys.readouterr().out


SURF_FINAL = ("Open Men Wake Surf", "men_wake_surf_final_startlist_r")
SKIM_FINAL = ("Open Men Wake Skim", "men_wake_skim_final_startlist_r")
SURF_PODIUM = [(1, "Edwards Anthony", "GBR"), (2, "Perren Mathieu", "SUI"), (3, "Erba Matia", "SUI")]


def _coded(session):
    event = _on_ems(session)
    event.iwwf_ea_code = EA_CODE
    event.iwwf_ea_riders = 61
    event.iwwf_ea_countries = 1
    session.flush()
    return event


def test_a_scored_final_puts_its_podium_on_the_event(cfg, wired, monkeypatch):
    event = _coded(wired)
    asked = _iwwfea(
        monkeypatch,
        roster=(61, 1),
        finals=[SURF_FINAL, ("Open Men Wake Skim", None)],
        podiums={SURF_FINAL[1]: SURF_PODIUM},
    )

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK

    assert asked[-2:] == [f"finals:{EA_CODE}", f"podium:{SURF_FINAL[1]}"]
    assert event.iwwf_ea_podiums == [
        {
            "division": "Open Men Wake Surf",
            "placings": [
                {"rank": 1, "name": "Edwards Anthony", "country": "GBR"},
                {"rank": 2, "name": "Perren Mathieu", "country": "SUI"},
                {"rank": 3, "name": "Erba Matia", "country": "SUI"},
            ],
        }
    ]


def test_a_stored_podium_is_not_fetched_again_while_the_run_is_on(
    cfg, wired, monkeypatch
):
    """One timetable read a tick, and a results page only for a new final."""
    event = _coded(wired)
    _iwwfea(monkeypatch, finals=[SURF_FINAL], podiums={SURF_FINAL[1]: SURF_PODIUM})
    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK

    asked = _iwwfea(
        monkeypatch,
        finals=[SURF_FINAL, SKIM_FINAL],
        podiums={SKIM_FINAL[1]: [(1, "Someone", "ITA")]},
    )
    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK

    assert f"podium:{SURF_FINAL[1]}" not in asked
    assert [entry["division"] for entry in event.iwwf_ea_podiums] == [
        "Open Men Wake Surf",
        "Open Men Wake Skim",
    ]


def test_every_podium_is_read_again_when_the_results_file_appears(
    cfg, wired, monkeypatch
):
    """The combined file comes after the last correction, so it is the last read."""
    event = _coded(wired)
    event.iwwf_ea_podiums = [
        {"division": SURF_FINAL[0], "placings": [{"rank": 1, "name": "Wrong", "country": "GBR"}]}
    ]
    wired.flush()
    asked = _iwwfea(
        monkeypatch,
        results=True,
        finals=[SURF_FINAL],
        podiums={SURF_FINAL[1]: SURF_PODIUM},
    )

    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK

    assert f"podium:{SURF_FINAL[1]}" in asked
    assert event.iwwf_ea_podiums[0]["placings"][0]["name"] == "Edwards Anthony"


@pytest.mark.parametrize(
    ("hour", "minute", "day", "asked"),
    [(13, 59, 0, False), (14, 0, 0, True), (23, 45, 0, True), (12, 0, 1, False)],
)
def test_results_are_asked_for_from_the_hour_on_the_last_day_only(
    cfg, wired, monkeypatch, hour, minute, day, asked
):
    """From IWWF_RESULTS_HOUR at the venue until its midnight; the day after,
    only `results --yesterday` asks."""
    event = _coded(wired)
    seen = _iwwfea(monkeypatch, results=False, finals=[SURF_FINAL])
    _at_venue(monkeypatch, hour, minute, day=day)

    assert cli.cmd_iwwfea(cfg, _state_args(day=event.start_date.isoformat())) == cli.EXIT_OK

    assert (f"results:{EA_CODE}" in seen) is asked
    assert (f"finals:{EA_CODE}" in seen) is asked


def test_the_window_is_the_venues_clock(wired):
    event = _coded(wired)
    event.timezone = "America/Los_Angeles"
    # 22:30 UTC is 15:30 in Los Angeles on the same day; 06:00 UTC the next
    # day is still 23:00 there.
    last = dt.datetime.combine(event.start_date, dt.time(), tzinfo=dt.timezone.utc)
    assert not cli._in_results_window(event, last + dt.timedelta(hours=20), 14)
    assert cli._in_results_window(event, last + dt.timedelta(hours=22, minutes=30), 14)
    assert cli._in_results_window(event, last + dt.timedelta(hours=30), 14)
    assert not cli._in_results_window(event, last + dt.timedelta(hours=31), 14)
    assert cli._in_results_window(event, last + dt.timedelta(days=5), None)


def test_a_podium_the_site_will_not_give_back_is_kept(cfg, wired, monkeypatch):
    """A stored podium is replaced by a newer reading, never by its absence."""
    event = _coded(wired)
    stored = [
        {"division": SURF_FINAL[0], "placings": [{"rank": 1, "name": "Kept", "country": "GBR"}]}
    ]
    event.iwwf_ea_podiums = stored
    wired.flush()

    _iwwfea(monkeypatch, finals=None)
    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK
    assert event.iwwf_ea_podiums == stored

    _iwwfea(monkeypatch, results=True, finals=[SURF_FINAL], podiums={})
    assert cli.cmd_iwwfea(cfg, _state_args()) == cli.EXIT_OK
    assert event.iwwf_ea_podiums == stored


# --- the final post writes the riders down -------------------------------


def _finished_iwwf_event(session):
    event = _yesterdays_event(session)
    event.iwwf_ea_code = "26UKR003"
    event.iwwf_ea_results_at = dt.datetime.now(dt.timezone.utc)
    event.iwwf_ea_podiums = [
        {
            "division": "Open Men Wake Surf",
            "placings": [{"rank": 1, "name": "Edwards Anthony", "country": "GBR"}],
        }
    ]
    session.flush()
    return event


def _telegram(cfg, monkeypatch):
    from wsnotifier import telegram

    monkeypatch.setattr(
        telegram,
        "_read",
        lambda token, method, payload, *, timeout: (
            200,
            json.dumps({"ok": True, "result": {"message_id": 5}}),
        ),
    )
    return replace(
        cfg, telegram_bot_token="token", telegram_chat_id="@chan", telegram_comments=False
    )


def test_the_final_post_records_the_riders(cfg, wired, monkeypatch):
    from wsnotifier import iwwfea
    from wsnotifier.models import Medal, Sportsman

    event = _finished_iwwf_event(wired)
    monkeypatch.setattr(
        iwwfea,
        "entrants",
        lambda code, **kw: [iwwfea.Entrant("Edwards Anthony", "GBR", "Ope M Wake Surf")],
    )

    assert cli.cmd_post_today(_telegram(cfg, monkeypatch), _post_args(refresh=True)) == cli.EXIT_OK

    assert event.athletes_recorded_at is not None
    assert wired.scalars(select(Sportsman.name)).all() == ["Edwards Anthony"]
    assert len(wired.scalars(select(Medal)).all()) == 1


def test_results_out_on_the_last_day_turn_the_post_final_that_evening(
    cfg, wired, monkeypatch
):
    """The results file is the competition saying it is over: riders and medals
    are recorded and the post is edited to its final version, not re-sent."""
    from wsnotifier import iwwfea, render, telegram

    event = _finished_iwwf_event(wired)
    event.start_date = _today()
    results_at, event.iwwf_ea_results_at = event.iwwf_ea_results_at, None
    wired.flush()
    monkeypatch.setattr(
        iwwfea,
        "entrants",
        lambda code, **kw: [iwwfea.Entrant("Edwards Anthony", "GBR", "Ope M Wake Surf")],
    )
    tg = _telegram(cfg, monkeypatch)
    assert cli.cmd_post_today(tg, _post_args()) == cli.EXIT_OK
    assert event.athletes_recorded_at is None

    event.iwwf_ea_results_at = results_at
    wired.flush()
    methods = []
    monkeypatch.setattr(
        telegram,
        "_read",
        lambda token, method, payload, *, timeout: methods.append(method)
        or (200, json.dumps({"ok": True, "result": {"message_id": 5}})),
    )
    assert cli.cmd_post_today(tg, _post_args(refresh=True)) == cli.EXIT_OK

    assert event.athletes_recorded_at is not None
    assert methods == ["editMessageText"]
    assert render.PODIUMS in render.render_day(event, today=_today())


def test_a_running_event_records_nothing(cfg, wired, monkeypatch):
    from wsnotifier import iwwfea

    event = _finished_iwwf_event(wired)
    event.start_date = _today()
    event.end_date = _today() + dt.timedelta(days=1)
    wired.flush()
    monkeypatch.setattr(iwwfea, "entrants", lambda code, **kw: pytest.fail("read early"))

    cli.cmd_post_today(_telegram(cfg, monkeypatch), _post_args())

    assert event.athletes_recorded_at is None


def test_a_recording_failure_never_costs_the_post(cfg, wired, monkeypatch):
    from wsnotifier import athletes

    event = _finished_iwwf_event(wired)

    def boom(session, event, **kw):
        raise RuntimeError("scoring site moved")

    monkeypatch.setattr(athletes, "record_results", boom)
    called = []
    real = cli.publish_mod.update_day
    monkeypatch.setattr(
        cli.publish_mod,
        "update_day",
        lambda *a, **kw: called.append(1) or real(*a, **kw),
    )

    assert cli.cmd_post_today(_telegram(cfg, monkeypatch), _post_args(refresh=True)) == cli.EXIT_OK

    assert called == [1]
    assert event.athletes_recorded_at is None


def _finished_cwsa_event(session):
    event = _yesterdays_event(session)
    event.source_url = "https://thecwsa.org/events/2026/european-championship"
    session.flush()
    return event


def _at_minute(monkeypatch, minute):
    now = dt.datetime.now(dt.timezone.utc).replace(minute=minute)
    monkeypatch.setattr(cli, "_now", lambda: now)


def test_the_final_post_records_a_cwsa_event_once_an_hour(cfg, wired, monkeypatch):
    from wsnotifier import cwsa, iwwfea
    from wsnotifier.models import Medal

    event = _finished_cwsa_event(wired)
    asked = []
    found = cwsa.Results(
        [iwwfea.Entrant("Adina Vetsch", "SUI", "Outlaw Female Skim", gender="F")],
        [
            {
                "division": "Outlaw Female Skim",
                "placings": [{"name": "Adina Vetsch", "country": "SUI", "rank": 1}],
            }
        ],
    )
    monkeypatch.setattr(cwsa, "results", lambda url, **kw: asked.append(url) or found)

    # The page is read in the first quarter of the hour only.
    _at_minute(monkeypatch, 40)
    cli.cmd_post_today(_telegram(cfg, monkeypatch), _post_args(refresh=True))
    assert asked == [] and event.athletes_recorded_at is None

    _at_minute(monkeypatch, 5)
    assert cli.cmd_post_today(_telegram(cfg, monkeypatch), _post_args(refresh=True)) == cli.EXIT_OK
    assert asked == [event.source_url]
    assert (event.results_source, event.results_url) == ("cwsa", event.source_url)
    assert len(wired.scalars(select(Medal)).all()) == 1


def test_cwsa_results_not_posted_yet_record_nothing(cfg, wired, monkeypatch):
    from wsnotifier import cwsa

    event = _finished_cwsa_event(wired)
    monkeypatch.setattr(cwsa, "results", lambda url, **kw: None)
    _at_minute(monkeypatch, 5)

    assert cli.cmd_post_today(_telegram(cfg, monkeypatch), _post_args(refresh=True)) == cli.EXIT_OK
    assert event.athletes_recorded_at is None


def test_an_auth_failure_is_named_on_the_row_and_alerted(cfg, wired, monkeypatch):
    """An expired token used to read "agent exit 1", the same as any other fault.

    The envelope is the one the CLI really prints for a refused token
    (tests/fixtures/agent/), and the row now says `auth` and what to do.
    """
    _event(wired)
    envelope = json.loads(
        (PROJECT_DIR / "tests/fixtures/agent/auth-invalid-token.json").read_text(
            encoding="utf-8"
        )
    )

    refused = agent_mod.AgentResult(
        exit_code=1,
        duration_seconds=2.5,
        timed_out=False,
        cost_usd=Decimal("0"),
        result_text=envelope["result"],
        stderr="",
        is_error=True,
        subtype=envelope["subtype"],
        api_error_status=envelope["api_error_status"],
        terminal_reason=envelope["terminal_reason"],
        envelope=True,
    )

    alerts = []
    failing_lanes(monkeypatch, refused)
    monkeypatch.setattr(
        cli.alerts_mod,
        "notify_failure",
        lambda cfg, pipeline, failure, report_id=None: alerts.append(
            (pipeline, failure.kind, report_id)
        ),
    )

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_FAILED

    report = _live_report(wired)
    assert report.status == "failed_agent"
    assert report.failure_kind == "auth"
    assert "OAuth access token is invalid" in report.error
    assert "claude setup-token" in report.error
    assert alerts == [("live", "auth", report.id)]


def test_a_missing_output_file_is_named_no_output(cfg, wired, monkeypatch):
    _event(wired)
    _stub_agent(monkeypatch)  # exits 0, writes no output file

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_FAILED

    assert _live_report(wired).failure_kind == "no_output"


# --- on the workers -----------------------------------------------------------


def _lane_answer(status="confirmed"):
    return {
        "stream_status": status,
        "links": [
            {
                "url": "https://www.youtube.com/watch?v=abc",
                "kind": "event_stream",
                "title": "Day 1",
                "title_en": None,
                "day_number": 1,
                "starts_at": None,
                "evidence": "titled for day 1",
            }
        ],
        "note": None,
    }


@pytest.fixture
def on_workers(cfg, monkeypatch):
    import dataclasses

    from tests.test_research_on_workers import FakeWorkers

    worker_cfg = dataclasses.replace(
        cfg,
        worker_no_web_url="http://agent-no-web:8080",
        worker_no_web_token="no-web",
    )

    def install(answer):
        fake = FakeWorkers(answer)
        monkeypatch.setattr(cli.workers_mod, "submit", fake.submit)
        monkeypatch.setattr(cli.workers_mod, "wait", fake.wait)
        return fake

    return worker_cfg, install


def test_a_sweep_on_the_workers_sends_one_live_lane_per_event(on_workers, wired):
    from tests.test_research_on_workers import _ok

    cfg, install = on_workers
    event = _event(wired)
    fake = install(lambda kind, job_input, attempt: (_lane_answer(), _ok()))

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK

    (job,) = fake.jobs
    assert (job["kind"], job["target"]) == ("live_lane", "WSN_WORKER_NO_WEB_URL")
    assert set(job["input"]) == {"event", "channels", "search"}
    assert job["input"]["event"]["id"] == str(event.id)
    assert job["log_path"].name == "agent-live-event-01.log"
    day = json.loads(cfg.livestream_output_path.read_text(encoding="utf-8"))
    assert day["checked"][0]["stream_status"] == "confirmed"
    report = _live_report(wired)
    assert report.status == "ok" and report.new_count == 1


def test_a_failed_worker_lane_is_retried_once_then_unreachable(on_workers, wired):
    from tests.test_research_on_workers import _failed, _ok

    cfg, install = on_workers
    first, second = _event(wired), _event(wired)

    def answer(kind, job_input, attempt):
        if job_input["event"]["id"] == str(first.id):
            return _lane_answer(), _ok()
        return None, _failed()

    fake = install(answer)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_OK
    assert len(fake.jobs) == 3
    statuses = {
        item["id"]: item["stream_status"]
        for item in json.loads(cfg.livestream_output_path.read_text(encoding="utf-8"))["checked"]
    }
    assert statuses == {str(first.id): "confirmed", str(second.id): "unreachable"}


def test_every_worker_lane_failed_is_a_failed_run(on_workers, wired):
    from tests.test_research_on_workers import _failed

    cfg, install = on_workers
    _event(wired)
    install(lambda kind, job_input, attempt: (None, _failed("auth")))

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_FAILED
    assert _live_report(wired).status == "failed_agent"


# --- `stream-times` -----------------------------------------------------------


def _times_args(**overrides) -> argparse.Namespace:
    args = {"since": None, "dry_run": False}
    args.update(overrides)
    return argparse.Namespace(**args)


def _stored_stream(session, event, url="https://www.youtube.com/watch?v=abc123"):
    from wsnotifier import streams as streams_mod

    row, _ = streams_mod.upsert(
        session, event, day_number=1, url=url, starts_at=None, title="Test Cup Day 1"
    )
    session.flush()
    return row


def test_stream_times_stores_what_the_api_says_of_a_stored_broadcast(
    cfg, wired, monkeypatch
):
    import dataclasses

    from wsnotifier import youtube_api

    event = _event(wired)
    row = _stored_stream(wired, event)
    began = dt.datetime.combine(_today(), dt.time(9), tzinfo=dt.timezone.utc)
    asked = []

    def videos(ids, *, key, **kwargs):
        asked.append((list(ids), key))
        return {"abc123": youtube_api.ApiVideo("abc123", "live", started_at=began)}

    monkeypatch.setattr(cli.youtube_api_mod, "videos", videos)
    keyed = dataclasses.replace(cfg, youtube_api_key="k")

    assert cli.cmd_stream_times(keyed, _times_args()) == cli.EXIT_OK

    assert asked == [(["abc123"], "k")]
    assert row.started_at == began
    assert row.starts_at == began
    assert row.live_seen_at is not None
    assert row.ended_at is None


def test_stream_times_takes_a_live_broadcast_nobody_watches_off_air(
    cfg, wired, monkeypatch
):
    import dataclasses

    from wsnotifier import youtube_api

    row = _stored_stream(wired, _event(wired))
    began = dt.datetime.combine(_today(), dt.time(9), tzinfo=dt.timezone.utc)
    row.live_seen_at = began
    asked = []

    def videos(ids, *, key, **kwargs):
        asked.append(list(ids))
        video = youtube_api.ApiVideo("abc123", "live", started_at=began, viewers=0)
        return {"abc123": video}

    slept = []
    monkeypatch.setattr(cli.youtube_api_mod, "videos", videos)
    monkeypatch.setattr(cli.time, "sleep", slept.append)
    keyed = dataclasses.replace(cfg, youtube_api_key="k")

    assert cli.cmd_stream_times(keyed, _times_args()) == cli.EXIT_OK

    assert len(asked) == 3 and slept == [300.0, 300.0]
    assert row.live_seen_at is None
    assert row.started_at == began


def test_stream_times_without_a_key_asks_nothing_and_still_succeeds(
    cfg, wired, monkeypatch
):
    def explode(*args, **kwargs):
        raise AssertionError("asked the API without a key")

    monkeypatch.setattr(cli.youtube_api_mod, "videos", explode)
    row = _stored_stream(wired, _event(wired))

    assert cli.cmd_stream_times(cfg, _times_args()) == cli.EXIT_OK
    assert row.started_at is None and row.live_seen_at is None


def test_stream_times_survives_an_api_that_does_not_answer(cfg, wired, monkeypatch):
    import dataclasses

    monkeypatch.setattr(cli.youtube_api_mod, "videos", lambda ids, **kw: None)
    row = _stored_stream(wired, _event(wired))

    keyed = dataclasses.replace(cfg, youtube_api_key="k")
    assert cli.cmd_stream_times(keyed, _times_args()) == cli.EXIT_OK
    assert row.started_at is None


def test_refresh_podiums_rereads_every_final_with_its_bib(monkeypatch):
    from types import SimpleNamespace

    from wsnotifier import iwwfea

    stored = [{"division": "Open Men Wake Skim", "placings": []}]
    event = SimpleNamespace(name="Worlds", iwwf_ea_podiums=stored)
    monkeypatch.setattr(iwwfea, "finals", lambda code: [iwwfea.Final(*SKIM_FINAL)])
    monkeypatch.setattr(
        iwwfea, "podium", lambda code, page: [iwwfea.Placing(1, "Lambert Jett", "USA", "170")]
    )

    assert cli._reread_podiums(event, "26IWWF10") is True
    assert event.iwwf_ea_podiums == [
        {
            "division": "Open Men Wake Skim",
            "placings": [{"rank": 1, "name": "Lambert Jett", "country": "USA", "bib": "170"}],
        }
    ]


def test_refresh_podiums_changes_nothing_when_a_final_will_not_load(monkeypatch):
    """`record-results --refresh-podiums` rewrites medals from what this reads:
    a partial read must not drop the finals it missed."""
    from types import SimpleNamespace

    from wsnotifier import iwwfea

    stored = [{"division": "Open Men Wake Skim", "placings": []}]
    event = SimpleNamespace(name="Worlds", iwwf_ea_podiums=stored)
    monkeypatch.setattr(
        iwwfea, "finals", lambda code: [iwwfea.Final(*SKIM_FINAL), iwwfea.Final(*SURF_FINAL)]
    )
    monkeypatch.setattr(
        iwwfea,
        "podium",
        lambda code, page: None if page == SURF_FINAL[1] else [iwwfea.Placing(1, "A", "USA")],
    )

    assert cli._reread_podiums(event, "26IWWF10") is False
    assert event.iwwf_ea_podiums is stored


def test_refresh_podiums_keeps_a_stored_final_the_timetable_no_longer_links(monkeypatch):
    from types import SimpleNamespace

    from wsnotifier import iwwfea

    surf = {"division": SURF_FINAL[0], "placings": [{"rank": 1, "name": "B", "country": "GBR"}]}
    event = SimpleNamespace(name="Worlds", iwwf_ea_podiums=[surf])
    monkeypatch.setattr(
        iwwfea, "finals", lambda code: [iwwfea.Final(*SKIM_FINAL), iwwfea.Final(SURF_FINAL[0], None)]
    )
    monkeypatch.setattr(iwwfea, "podium", lambda code, page: [iwwfea.Placing(1, "A", "USA", "170")])

    assert cli._reread_podiums(event, "26IWWF10") is True
    assert [e["division"] for e in event.iwwf_ea_podiums] == [SKIM_FINAL[0], SURF_FINAL[0]]
    assert event.iwwf_ea_podiums[1] is surf


def test_refresh_podiums_refuses_when_a_stored_final_is_gone(monkeypatch):
    from types import SimpleNamespace

    from wsnotifier import iwwfea

    stored = [{"division": "Grom Boys Wake Surf", "placings": []}]
    event = SimpleNamespace(name="Worlds", iwwf_ea_podiums=stored)
    monkeypatch.setattr(iwwfea, "finals", lambda code: [iwwfea.Final(*SKIM_FINAL)])
    monkeypatch.setattr(iwwfea, "podium", lambda code, page: [iwwfea.Placing(1, "A", "USA")])

    assert cli._reread_podiums(event, "26IWWF10") is False
    assert event.iwwf_ea_podiums is stored
