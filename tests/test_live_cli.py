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


def _stub_agent(monkeypatch, output_payload=None):
    """Stand in for the `claude -p` call, recording how it was invoked."""
    calls = []

    def run(cfg, handoff, log_path=None):
        calls.append({"log_path": log_path, "handoff": handoff})
        if output_payload is not None:
            Path(handoff.output).write_text(
                json.dumps(output_payload, ensure_ascii=False), encoding="utf-8"
            )
        return agent_mod.AgentResult(
            exit_code=0,
            duration_seconds=1.0,
            timed_out=False,
            cost_usd=Decimal("0.01"),
            result_text="stub",
            stderr="",
            log_path=log_path,
        )

    monkeypatch.setattr(cli.agent_mod, "run_live_agent", run)
    return calls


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
    _event(wired)
    calls = _stub_agent(monkeypatch)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_FAILED  # no output written
    # One process for the whole day, however many events it holds: the skill
    # fans out to a lane per event *inside* it, which is what keeps one report
    # row per run and one shared channel-listing cache per export.
    assert len(calls) == 1
    assert calls[0]["handoff"].output == cfg.livestream_output_path
    assert calls[0]["handoff"].events == cfg.todays_events_path
    # Tagged with the run id, like every other agent call. The day tag it used
    # to carry collided with itself on a second sweep.
    report = _live_report(wired)
    assert calls[0]["log_path"].name == f"agent-{report.id}.log"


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
    """`post-today` reads livestream-output.json for the whole day's posts, so
    re-checking one event must not be able to overwrite it."""
    event = _event(wired)
    cfg.livestream_output_path.write_text('{"day": "answers"}', encoding="utf-8")
    calls = _stub_agent(monkeypatch)

    cli.cmd_live(cfg, _args(event_ids=[str(event.id)]))

    assert calls[0]["handoff"].output == cfg.live_target_output_path
    assert calls[0]["log_path"].name == f"agent-{_live_report(wired).id}.log"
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


def test_each_mode_names_its_own_pair_and_no_other_mode_s(cfg):
    """The prompt and the cross-check may never be told about different files.

    `live-due` exported `due-events.json` and handed the agent
    `todays-events.json` on every tick it ever ran, because the events path was
    hardcoded while the output path was a parameter. `LiveHandoff` carries both
    or neither now, and this is the test that says so.
    """
    modes = {
        "sweep": agent_mod.LiveHandoff.sweep(cfg),
        "targeted": agent_mod.LiveHandoff.targeted(cfg),
        "due": agent_mod.LiveHandoff.due(cfg),
    }
    for name, handoff in modes.items():
        prompt = agent_mod.build_live_prompt(cfg, handoff)
        assert str(handoff.events) in prompt, name
        assert str(handoff.output) in prompt, name
        # The two that never vary, and used to be half of what this asserted.
        assert str(cfg.platforms_path) in prompt, name
        assert str(cfg.live_findings_dir) in prompt, name
        for other, elsewhere in modes.items():
            if elsewhere.events != handoff.events:
                assert str(elsewhere.events) not in prompt, f"{name} named {other}'s events"
            if elsewhere.output != handoff.output:
                assert str(elsewhere.output) not in prompt, f"{name} named {other}'s output"


def test_the_live_agent_may_fan_out_but_may_not_go_looking(cfg):
    """The skill is an orchestrator now, and still reads only what it is named.

    `Task`/`Agent` is what makes the per-event fan-out possible at all - without
    it the skill silently degrades to one context holding every event of the
    day. `Glob`/`Grep` stay out for the reason they always were: they are ways
    to find a *different* input file (see `agent._agent_path`).
    """
    tools = agent_mod.LIVE_ALLOWED_TOOLS.split(",")

    assert "Task" in tools and "Agent" in tools
    assert "Glob" not in tools and "Grep" not in tools


def test_a_stale_lane_file_is_cleared_before_the_live_agent_runs(cfg, monkeypatch):
    """Yesterday's lane must never be read back as today's answer for an event."""
    stale = cfg.live_findings_dir / "event-01-yesterday.json"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("{}", encoding="utf-8")

    def _fake_run(command, **kwargs):
        raise AssertionError("the subprocess should not be reached in this test")

    monkeypatch.setattr(agent_mod.shutil, "which", lambda _: "claude")
    monkeypatch.setattr(agent_mod.subprocess, "run", _fake_run)

    with pytest.raises(AssertionError):
        agent_mod.run_live_agent(cfg, agent_mod.LiveHandoff.sweep(cfg))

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
    assert report.comment == "One event."
    # The field the row is worth opening for: why the check came back empty.
    assert report.platform_notes == notes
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
    """Non-zero, so `&&` stops `post-today` publishing yesterday's answers.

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

    def _broken(cfg, log_path=None, output_path=None):
        return agent_mod.AgentResult(
            exit_code=1,
            duration_seconds=1.0,
            timed_out=False,
            cost_usd=Decimal("0.01"),
            result_text="",
            stderr="boom",
            log_path=log_path,
        )

    monkeypatch.setattr(cli.agent_mod, "run_live_agent", _broken)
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
    _stub_agent(monkeypatch)  # writes no output file

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_FAILED

    report = _live_report(wired)
    assert report.status == "failed_validation"
    assert report.finished_at is not None
    assert report.error


def test_a_run_records_what_the_agent_cost_even_when_it_fails(cfg, wired, monkeypatch):
    """Stamped before the outcome is known, so a timed-out run still says what it spent."""
    _event(wired)
    _stub_agent(monkeypatch)

    cli.cmd_live(cfg, _args())

    report = _live_report(wired)
    assert report.agent_cost_usd == Decimal("0.010000")
    assert report.agent_exit_code == 0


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


# --- the lifecycle of a day broadcast in several parts --------------------
#
# Every part is its own row, and every row is probed and stamped on its own. The
# day is not over until the last part is: the CWSA North American final of
# 2026-08-29 went out as four, from 14:43 to 22:51 UTC, and treating the day as
# one broadcast ended it at 15:37 with three hours of the final still to come.
# `record_broadcast` never walks a column back, so that mistake would not have
# washed out.

PARTS = [
    ("gfUSrPRWGug", dt.time(14, 43)),
    ("ON-rIqwuMYo", dt.time(15, 43)),
    ("vIOAf5-dbwQ", dt.time(16, 23)),
    ("ELolgpfpTAw", dt.time(20, 0)),
]


def _four_part_check(event) -> dict:
    day = _today()
    return {
        "checked": [
            {
                "id": str(event.id),
                "name": event.name,
                "day_number": 1,
                "platforms_used": [],
                "stream_status": "confirmed",
                "stored_url_status": "absent",
                "links": [
                    {
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "kind": "event_stream",
                        "platform": "youtube",
                        "label": "LIVE: 2026 CWSA North American Championship",
                        "day_number": None,
                        "starts_at": dt.datetime.combine(
                            day, at, tzinfo=dt.timezone.utc
                        ).isoformat(),
                        "evidence": "the channel listing, titled with this event's name",
                    }
                    for vid, at in PARTS
                ],
                "pages_checked": ["https://example.org/test-cup"],
                "note": None,
            }
        ],
        "report": {"comment": "Four parts.", "platform_notes": []},
    }


def _state_args(**overrides) -> argparse.Namespace:
    args = {"day": None, "dry_run": False, "input": None}
    args.update(overrides)
    return argparse.Namespace(**args)


def _post_args(**overrides) -> argparse.Namespace:
    args = {
        "day": None,
        "input": None,
        "chat_id": None,
        "dry_run": False,
        "force": False,
        "refresh": False,
    }
    args.update(overrides)
    return argparse.Namespace(**args)


def _store_parts(session, event):
    """The four parts as `wsnotifier live` would have stored them: four rows."""
    from wsnotifier import streams as streams_mod

    streams_mod.record_check(
        session, [event], _four_part_check(event), day=_today()
    )
    session.flush()
    return _rows_of(session, event)


def _rows_of(session, event):
    """This event's stored broadcasts, earliest first."""
    from wsnotifier import streams as streams_mod

    return sorted(
        streams_mod.select_for_events(session, [event.id]).get(event.id, []),
        key=lambda row: row.url,
    )


def _by_id(rows):
    return {row.url.rsplit("=", 1)[-1]: row for row in rows}


def _at(hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime.combine(_today(), dt.time(hour, minute), tzinfo=dt.timezone.utc)


def _probe_states(monkeypatch, states, owners=None):
    """One `youtube.Broadcast` per video id, and a record of what was asked.

    Patches `probe_page`, which is what `cmd_live_state` calls: it reads the
    watch page once and returns the broadcast beside the channel that published
    it, so the no-show recovery pass has a channel to ask without a second GET.
    `owners` maps a video id to that channel and defaults to none at all, which
    is the shape every test here wanted before recovery existed.
    """
    asked = []

    def probe_page(url, **kwargs):
        asked.append(url)
        vid = url.rsplit("=", 1)[-1]
        owner = (owners or {}).get(vid)
        return states.get(vid), (owner, None) if owner else None

    monkeypatch.setattr(cli.youtube_mod, "probe_page", probe_page)
    return asked


def test_every_part_is_probed_and_stamped_on_its_own_row(cfg, wired, monkeypatch):
    """The regression this was written for, and the shape of the fix.

    One row per broadcast, so part 1 having ended cannot end the day and part 3
    being live is recorded where it happened. The old version folded one combined
    answer into one row, which is also how a day holding yesterday's link beside
    today's could report itself `upcoming` and stamp nothing at all.
    """
    from wsnotifier import youtube

    event = _event(wired)
    _store_parts(wired, event)
    started = dt.datetime.combine(_today(), PARTS[0][1], tzinfo=dt.timezone.utc)
    asked = _probe_states(
        monkeypatch,
        {
            "gfUSrPRWGug": youtube.Broadcast(
                youtube.ENDED, starts_at=started, ended_at=started + dt.timedelta(minutes=54)
            ),
            "ON-rIqwuMYo": youtube.Broadcast(youtube.ENDED, ended_at=started),
            "vIOAf5-dbwQ": youtube.Broadcast(youtube.LIVE),
            "ELolgpfpTAw": youtube.Broadcast(youtube.UPCOMING),
        },
    )

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    rows = _by_id(_rows_of(wired, event))
    assert len(asked) == 4
    assert rows["gfUSrPRWGug"].ended_at is not None
    assert rows["vIOAf5-dbwQ"].live_at is not None
    assert rows["vIOAf5-dbwQ"].ended_at is None
    assert rows["ELolgpfpTAw"].live_at is None


def test_a_day_is_not_over_while_a_later_part_is_still_running(cfg, wired, monkeypatch):
    """What the post reads off those rows: the day is live, not finished."""
    from wsnotifier import render, youtube

    event = _event(wired)
    _store_parts(wired, event)
    _probe_states(
        monkeypatch,
        {
            "gfUSrPRWGug": youtube.Broadcast(youtube.ENDED, ended_at=_at(15, 37)),
            "ON-rIqwuMYo": youtube.Broadcast(youtube.ENDED, ended_at=_at(16, 2)),
            "vIOAf5-dbwQ": youtube.Broadcast(youtube.LIVE),
            "ELolgpfpTAw": youtube.Broadcast(youtube.UPCOMING),
        },
    )

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert render.phase_of_day(_rows_of(wired, event)) == render.PHASE_LIVE


def test_a_day_ends_when_its_last_part_does(cfg, wired, monkeypatch):
    from wsnotifier import render, youtube

    event = _event(wired)
    _store_parts(wired, event)
    last = _at(22, 51)
    _probe_states(
        monkeypatch,
        {
            vid: youtube.Broadcast(
                youtube.ENDED, ended_at=last if vid == PARTS[3][0] else _at(16, 0)
            )
            for vid, _ in PARTS
        },
    )

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    rows = _rows_of(wired, event)
    assert render.phase_of_day(rows) == render.PHASE_FINISHED
    assert _by_id(rows)[PARTS[3][0]].ended_at == last


def test_the_probe_reads_the_table_and_needs_no_check_file(cfg, wired, monkeypatch):
    """A `--day` in the past, or a check that never ran again after the sweep.

    The parts used to come out of the morning's output file, which meant probing
    a past day - or any day whose file had been overwritten - saw one URL. Every
    part is a row now, so the table is the whole answer and the file is not read
    here at all.
    """
    from wsnotifier import streams as streams_mod
    from wsnotifier import youtube

    event = _event(wired)
    row, _ = streams_mod.upsert(
        session=wired,
        event=event,
        day_number=1,
        url=f"https://www.youtube.com/watch?v={PARTS[0][0]}",
        starts_at=None,
    )
    wired.flush()
    asked = _probe_states(monkeypatch, {PARTS[0][0]: youtube.Broadcast(youtube.LIVE)})

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert asked == [row.url]
    assert row.live_at is not None


def test_a_stored_alias_is_skipped_but_its_permanent_siblings_are_not(cfg, wired, monkeypatch):
    """An older row may hold `/@handle/live`; it resolves to another event tomorrow."""
    from wsnotifier import streams as streams_mod
    from wsnotifier import youtube

    event = _event(wired)
    alias, _ = streams_mod.upsert(
        session=wired,
        event=event,
        day_number=1,
        url="https://www.youtube.com/@wakesurf/live",
        starts_at=None,
    )
    _store_parts(wired, event)
    asked = _probe_states(
        monkeypatch, {vid: youtube.Broadcast(youtube.LIVE) for vid, _ in PARTS}
    )

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert "@wakesurf/live" not in "".join(asked)
    assert len(asked) == 4
    assert alias.live_at is None


# --- the day after the run: closing a broadcast nobody was left to close ----
#
# The CWSA Asian Championship of 2026-08-30 is the event these are written from.
# It ran one day, stored no `end_date`, went live at 07:00 UTC and ended at
# 09:22 - and its post said LIVE NOW for good, because the probe and the post
# refresh both stop at "which events are running today" and nothing closed the
# row before UTC rolled over.


def _yesterdays_event(session):
    """An event whose one and only day was yesterday, as the DB stores it."""
    event = _event(session)
    event.start_date = _today() - dt.timedelta(days=1)
    event.end_date = None
    session.flush()
    return event


def _open_row(session, event, video="HQ93Jh6VLls"):
    """A broadcast seen live yesterday and never closed."""
    from wsnotifier import streams as streams_mod

    row, _ = streams_mod.upsert(
        session=session,
        event=event,
        day_number=1,
        url=f"https://www.youtube.com/watch?v={video}",
        starts_at=None,
    )
    row.live_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
    session.flush()
    return row


def test_a_broadcast_that_ended_after_the_run_is_still_probed(cfg, wired, monkeypatch):
    """The settle window's whole purpose, at the smallest scale that shows it."""
    from wsnotifier import render, youtube

    event = _yesterdays_event(wired)
    row = _open_row(wired, event)
    ended_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1, hours=-2)
    asked = _probe_states(
        monkeypatch,
        {"HQ93Jh6VLls": youtube.Broadcast(youtube.ENDED, ended_at=ended_at)},
    )

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    assert asked == [row.url]
    assert row.ended_at == ended_at
    assert render.phase_of_day([row]) == render.PHASE_FINISHED


def test_a_stream_the_probe_never_closes_is_given_up_on(cfg, wired, monkeypatch):
    """Past the window, `live-state` concludes rather than waits forever.

    The alternative is a post that says LIVE NOW about a competition that ended
    days ago, which is worse than an end time recorded to the day.
    """
    from wsnotifier import render, youtube

    event = _yesterdays_event(wired)
    event.start_date = _today() - dt.timedelta(days=2)
    wired.flush()
    row = _open_row(wired, event)
    _probe_states(monkeypatch, {"HQ93Jh6VLls": youtube.Broadcast(youtube.NOT_LIVE)})

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    assert row.ended_at is not None
    assert render.phase_of_day([row]) == render.PHASE_FINISHED


def test_an_early_day_of_a_long_run_is_still_closed_at_the_end_of_it(
    cfg, wired, monkeypatch
):
    """The close fires on the event's last day; the probe selects on the row's.

    Those are different dates for every day but the last of a multi-day run, and
    the gap between them used to strand rows for good. A day-1 broadcast of a
    five-day run leaves the probe's `stream_day` window three days before the run
    ends, so by the time the forced close became eligible for it there was no
    longer anything to close - and a row nothing can close is a post that can say
    LIVE NOW forever. Four Chinese Taipei rows from 2026-09-04 are still open in
    production for exactly this reason.
    """
    from wsnotifier import render, youtube

    event = _event(wired)
    event.start_date = _today() - dt.timedelta(days=6)
    event.end_date = _today() - dt.timedelta(days=2)
    wired.flush()

    row = _open_row(wired, event)
    # Day 1 of the run: days outside the probe's window by now, and the whole
    # point of the test.
    row.stream_day = event.start_date
    row.day_number = 1
    wired.flush()
    _probe_states(monkeypatch, {})

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    wired.refresh(row)
    assert row.ended_at is not None
    assert render.phase_of_day([row]) == render.PHASE_FINISHED


def test_a_run_still_inside_the_window_is_not_given_up_on(cfg, wired, monkeypatch):
    """Yesterday's event gets every tick of today before anyone concludes."""
    from wsnotifier import render, youtube

    event = _yesterdays_event(wired)
    row = _open_row(wired, event)
    _probe_states(monkeypatch, {"HQ93Jh6VLls": youtube.Broadcast(youtube.NOT_LIVE)})

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    assert row.ended_at is None
    assert render.phase_of_day([row]) == render.PHASE_LIVE


def test_the_post_stops_saying_live_now_the_day_after(cfg, wired, monkeypatch):
    """The bug, end to end: probe then refresh, and the post has to move.

    Both halves ran on the same tick and both did nothing, because each stops at
    `select_events_on`. This is the test that fails on the old code at the first
    line of either command.
    """
    from wsnotifier import publish as publish_mod
    from wsnotifier import telegram, youtube

    event = _yesterdays_event(wired)
    row = _open_row(wired, event)
    yesterday = event.start_date

    telegram_cfg = replace(
        cfg,
        telegram_bot_token="token",
        telegram_chat_id="@chan",
        telegram_comments=False,
    )

    # The post as the morning tick left it: live, and showing yesterday.
    sent: list[dict] = []

    def fake_read(token, method, payload, *, timeout):
        sent.append({"method": method, "payload": payload})
        return 200, json.dumps({"ok": True, "result": {"message_id": 4242}})

    monkeypatch.setattr(telegram, "_read", fake_read)

    # Sent as the morning tick would have: on the day, not retroactively. Past
    # the run `update_day` refuses to send a first post at all, which is its own
    # test below.
    post, _ = publish_mod.update_day(
        wired,
        telegram_cfg,
        event.id,
        day=yesterday,
        streams=[row],
        now=dt.datetime.combine(yesterday, dt.time(12), tzinfo=dt.timezone.utc),
    )
    wired.flush()
    assert "LIVE NOW" in post.body
    assert post.stream_phase == "live"

    ended_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1, hours=-2)
    _probe_states(
        monkeypatch,
        {"HQ93Jh6VLls": youtube.Broadcast(youtube.ENDED, ended_at=ended_at)},
    )
    assert cli.cmd_live_state(telegram_cfg, _state_args()) == cli.EXIT_OK

    sent.clear()
    assert cli.cmd_post_today(telegram_cfg, _post_args(refresh=True)) == cli.EXIT_OK

    assert "LIVE NOW" not in post.body
    # The run is over and its one broadcast is closed, so this is the final
    # version of the post rather than a day-of post in its `finished` phase
    # (`render.run_is_over`): the counter is gone and the recording is the whole
    # of what is left.
    assert "Finished" in post.body
    assert render_mod.ONE_DAY_REPLAY in post.body
    assert "replay</a>" in post.body
    assert post.stream_phase == "finished"
    # Edited in place: same message, no notification, and the day it is about
    # stays the day it ran.
    assert [call["method"] for call in sent] == ["editMessageText"]
    assert post.message_id == 4242
    assert post.post_day == yesterday


def test_a_finished_run_is_rewritten_as_its_final_version(cfg, wired, monkeypatch):
    """The whole chain, on a run of three days: probe, refresh, final post.

    `post-today --refresh` clamps the day it renders to the last day of the run
    (`cli.cmd_post_today`), and `render.run_is_over` reads the clock past it - so
    the tick that closes the last broadcast is the tick that turns the post into
    the record of the whole run. One `editMessageText`, no notification.
    """
    from wsnotifier import publish as publish_mod
    from wsnotifier import streams as streams_mod
    from wsnotifier import telegram, youtube

    event = _event(wired)
    event.start_date = _today() - dt.timedelta(days=3)
    event.end_date = _today() - dt.timedelta(days=1)
    wired.flush()

    # Day 1 broadcast and closed; day 3 still open. Day 2 nobody found.
    first, _ = streams_mod.upsert(
        session=wired, event=event, day_number=1,
        url="https://www.youtube.com/watch?v=dayone", starts_at=None,
    )
    first.live_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)
    first.ended_at = first.live_at + dt.timedelta(hours=6)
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
    assert "LIVE NOW" in post.body

    ended_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1, hours=-2)
    _probe_states(
        monkeypatch,
        {"HQ93Jh6VLls": youtube.Broadcast(youtube.ENDED, ended_at=ended_at)},
    )
    assert cli.cmd_live_state(telegram_cfg, _state_args()) == cli.EXIT_OK

    sent.clear()
    assert cli.cmd_post_today(telegram_cfg, _post_args(refresh=True)) == cli.EXIT_OK

    assert [call["method"] for call in sent] == ["editMessageText"]
    assert post.message_id == 7171
    assert render_mod.ALL_DAYS in post.body
    assert "Finished — 3 days" in post.body
    assert "dayone" in post.body and "HQ93Jh6VLls" in post.body
    assert f"Day 2 — {render_mod.NO_STREAM}" in post.body


def test_the_refresh_never_announces_a_finished_event(cfg, wired, monkeypatch):
    """The settle window must not turn into a first post about yesterday.

    `update_day` heals a send that failed in the morning, and the window now
    reaches it for events whose run is over - so without a guard the refresh
    would announce a competition that finished, with a notification, to a
    channel that was never told about it while it was on.
    """
    from wsnotifier import telegram, youtube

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
    _probe_states(monkeypatch, {"HQ93Jh6VLls": youtube.Broadcast(youtube.NOT_LIVE)})

    assert cli.cmd_post_today(telegram_cfg, _post_args(refresh=True)) == cli.EXIT_OK
    assert [c["method"] for c in sent] == []


# --- the platform a stream was found on ----------------------------------


def _stream_link(url: str, **overrides) -> dict:
    link = {
        "url": url,
        "kind": "event_stream",
        "platform": "youtube",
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


# --- a day whose broadcasts were stood up ----------------------------------
#
# 2026-09-04, the 2026 Chinese Taipei Wake Open. Two scheduled videos, both real,
# both correctly titled, both still reading "will begin in a few moments" sixteen
# hours past their hour - and the competition on a third video carrying the
# channel's default title. `render.is_missed` notices; `cmd_live_state` goes and
# looks; `ytchannel.aired_on` matches on the channel and the clock.

CHANNEL = "https://www.youtube.com/@sisihahawakeschool"
WENT_OUT = "93WD-c32Q2c"


def _stood_up(session, wired_event, *, hours_ago=9):
    """Two scheduled broadcasts, neither ever seen live."""
    from wsnotifier import streams as streams_mod

    now = cli._now()
    rows = []
    for video_id in ("YLBI-c38g7c", "vuzU8FPjSHA"):
        row, _ = streams_mod.upsert(
            session=session,
            event=wired_event,
            day_number=1,
            url=f"https://www.youtube.com/watch?v={video_id}",
            starts_at=now - dt.timedelta(hours=hours_ago),
        )
        rows.append(row)
    session.flush()
    return rows


def _recovery(monkeypatch, aired):
    """Stub the probe and the channel read. Returns the channels actually asked."""
    from wsnotifier import youtube

    asked = []

    def probe_page(url, **kwargs):
        # Every stored row still sitting behind its slate, exactly as YouTube
        # reports one: upcoming, with the hour it was due, and nothing else.
        return youtube.Broadcast(youtube.UPCOMING), (CHANNEL, "Sisi Haha")

    def aired_on(url, **kwargs):
        asked.append(url)
        return aired

    monkeypatch.setattr(cli.youtube_mod, "probe_page", probe_page)
    monkeypatch.setattr(cli.ytchannel_mod, "aired_on", aired_on)
    return asked


def _went_out(when):
    return ytchannel.ChannelVideo(
        video_id=WENT_OUT,
        url=ytchannel.watch_url(WENT_OUT),
        title="嬉嬉哈哈國際滑水學校 is live",
        state=ytchannel.ENDED,
        starts_at=when,
        ended_at=when + dt.timedelta(minutes=47),
    )


def test_a_day_whose_broadcasts_never_started_is_looked_up_on_the_channel(
    cfg, wired, monkeypatch
):
    from wsnotifier import streams as streams_mod

    event = _event(wired)
    _stood_up(wired, event)
    ran = cli._now() - dt.timedelta(hours=9)
    asked = _recovery(monkeypatch, [_went_out(ran)])

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    assert asked == [CHANNEL]
    stored = streams_mod.select_for_events(wired, [event.id])[event.id]
    recovered = [row for row in stored if WENT_OUT in (row.url or "")]
    assert len(recovered) == 1
    # It arrives with its lifecycle rather than waiting a tick for the probe.
    assert recovered[0].live_at is not None
    assert recovered[0].ended_at is not None


def test_the_channel_is_not_asked_while_any_part_of_the_day_went_out(
    cfg, wired, monkeypatch
):
    """One part on air says the day is being carried; the dead sibling is just a
    sibling. This is what keeps the lookup off every ordinary multi-part day.
    """
    from wsnotifier import streams as streams_mod

    event = _event(wired)
    rows = _stood_up(wired, event)
    rows[1].live_at = cli._now() - dt.timedelta(hours=8)
    wired.flush()
    asked = _recovery(monkeypatch, [_went_out(cli._now())])

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert asked == []


def test_the_lookup_stops_once_it_has_found_what_went_out(cfg, wired, monkeypatch):
    """Self-limiting, and that is what makes it affordable at four ticks an hour.

    The recovered row carries a `live_at`, which is the very condition the guard
    above tests - so the second tick asks nothing and every tick after it.
    """
    event = _event(wired)
    _stood_up(wired, event)
    ran = cli._now() - dt.timedelta(hours=9)
    asked = _recovery(monkeypatch, [_went_out(ran)])

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert asked == [CHANNEL]
    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert asked == [CHANNEL]


def test_a_broadcast_merely_late_is_not_chased(cfg, wired, monkeypatch):
    """Inside the window it is late, not dead, and the link stays up."""
    event = _event(wired)
    _stood_up(wired, event, hours_ago=1)
    asked = _recovery(monkeypatch, [_went_out(cli._now())])

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert asked == []


def test_a_day_long_past_is_not_re_read_on_every_tick(cfg, wired, monkeypatch):
    """The bound on the lookup, and the reason it needs one.

    A stood-up day whose channel had nothing on it would otherwise be asked again
    every quarter hour until the settle window closed the rows - several hundred
    requests to be told the same thing. One day past the venue's own date the
    question is closed.
    """
    event = _event(wired)
    rows = _stood_up(wired, event)
    for row in rows:
        row.stream_day = row.stream_day - dt.timedelta(days=3)
    wired.flush()
    asked = _recovery(monkeypatch, [])

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert asked == []


# --- what the probe records about itself ------------------------------------
#
# The recovery pass above rests on `render.phase_of` calling a day stood up, and
# that verdict used to rest on nothing but a null `live_at` and the clock. A
# probe that could not reach YouTube produced exactly the same row as a probe
# that watched a dark slate all afternoon, so a run of failed requests read as
# proof the broadcast never started - and the post deleted a link to a stream
# that was on air (2026-09-09, the Nautique Masters day-1 post).


def test_a_probe_that_read_the_page_says_so_on_the_row(cfg, wired, monkeypatch):
    """One tick, nothing learned, and the row still records that it was read.

    `updated_at` stays null because the broadcast did not move - which is the
    whole reason it could not answer this question and `last_probed_at` had to.
    """
    event = _event(wired)
    rows = _stood_up(wired, event, hours_ago=1)
    _recovery(monkeypatch, [])

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    for row in rows:
        wired.refresh(row)
        assert row.last_probed_at is not None
        assert row.probe_failures == 0
        assert row.updated_at is None


def test_a_probe_that_could_not_read_the_page_leaves_no_evidence(
    cfg, wired, monkeypatch
):
    """The incident, at the command level.

    Nine hours past its hour with every request failing, and the row is still not
    a no-show: nothing looked, so there is nothing to conclude, and the link
    survives to be rendered.
    """
    event = _event(wired)
    rows = _stood_up(wired, event)
    monkeypatch.setattr(cli.youtube_mod, "probe_page", lambda url, **kw: (None, None))
    asked = []
    monkeypatch.setattr(
        cli.ytchannel_mod, "aired_on", lambda url, **kw: asked.append(url) or []
    )

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    for row in rows:
        wired.refresh(row)
        assert row.last_probed_at is None
        assert row.probe_failures == 1
        assert not render_mod.is_missed(row)


def test_failures_stop_counting_once_the_page_comes_back(cfg, wired, monkeypatch):
    event = _event(wired)
    rows = _stood_up(wired, event, hours_ago=1)
    monkeypatch.setattr(cli.youtube_mod, "probe_page", lambda url, **kw: (None, None))
    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    for row in rows:
        wired.refresh(row)
        assert row.probe_failures == 1

    _recovery(monkeypatch, [])
    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    for row in rows:
        wired.refresh(row)
        assert row.probe_failures == 0
        assert row.last_probed_at is not None


# --- the iwwfed-ea.net pass ------------------------------------------------
#
# `live-state`'s second half: the competition's own lifecycle rather than a
# broadcast's. No agent and no judgement - the addresses are a function of the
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
    """
    from wsnotifier import iwwfea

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


def _on_ems(session):
    event = _event(session)
    event.source_url = EMS_URL
    session.flush()
    return event


def test_an_event_with_no_stream_at_all_is_still_asked_about(cfg, wired, monkeypatch):
    """The exit this pass had to be placed in front of.

    `live-state` used to return the moment it found nothing to probe, and most
    events have no broadcast on most days - which are exactly the ones whose post
    has nothing in it but a start list. The commit had to move with it.
    """
    event = _on_ems(wired)
    asked = _iwwfea(monkeypatch, roster=(61, 1), results=True)

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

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

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert asked == [f"code:{event.source_url}"]
    assert event.iwwf_ea_checked_at is not None
    assert event.iwwf_ea_code is None

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert len(asked) == 1


def test_a_code_that_is_not_on_the_platform_is_not_stored(cfg, wired, monkeypatch):
    """An IWWF code is not a promise the scoring site carries the competition."""
    event = _on_ems(wired)
    asked = _iwwfea(monkeypatch, page=False)

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    assert asked == [f"code:{EMS_URL}", f"page:{EA_CODE}"]
    assert event.iwwf_ea_code is None
    assert event.iwwf_ea_checked_at is not None


def test_a_site_that_cannot_be_reached_stores_nothing(cfg, wired, monkeypatch):
    """None is not False. A bad afternoon must not read as an absent competition."""
    event = _on_ems(wired)
    _iwwfea(monkeypatch, page=None)

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert event.iwwf_ea_code is None


def test_the_start_list_is_re_read_while_the_competition_is_on(cfg, wired, monkeypatch):
    """Riders withdraw, so the published list shrinks and the post follows it."""
    event = _on_ems(wired)
    event.iwwf_ea_code = EA_CODE
    event.iwwf_ea_riders = 62
    event.iwwf_ea_countries = 1
    wired.flush()
    _iwwfea(monkeypatch, roster=(61, 1))

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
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

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert (event.iwwf_ea_riders, event.iwwf_ea_countries) == (61, 1)


def test_results_are_stamped_once_and_never_unstamped(cfg, wired, monkeypatch):
    """The same discipline as `event_streams.live_at`: forwards only.

    A file that has been published stays published, and a timed-out HEAD on the
    next tick must not be able to take the link back out of the post.
    """
    event = _on_ems(wired)
    event.iwwf_ea_code = EA_CODE
    wired.flush()
    _iwwfea(monkeypatch, roster=(61, 1), results=True)

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    stamped = event.iwwf_ea_results_at
    assert stamped is not None

    _iwwfea(monkeypatch, roster=(61, 1), results=None)
    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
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

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert asked == []


def test_a_dry_run_writes_nothing_on_the_new_exit_either(cfg, wired, monkeypatch, capsys):
    """The flag has to reach the exit this pass added, not only the old one.

    Asserted on the commit rather than on the row: this run has no stream, so it
    leaves through the early exit, and that exit rolls the session back - taking
    the event the test just inserted with it.
    """
    _on_ems(wired)
    _iwwfea(monkeypatch, roster=(61, 1), results=True)
    committed: list[bool] = []
    monkeypatch.setattr(type(wired), "commit", lambda self: committed.append(True))

    assert cli.cmd_live_state(cfg, _state_args(dry_run=True)) == cli.EXIT_OK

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

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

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
    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    asked = _iwwfea(
        monkeypatch,
        finals=[SURF_FINAL, SKIM_FINAL],
        podiums={SKIM_FINAL[1]: [(1, "Someone", "ITA")]},
    )
    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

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

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK

    assert f"podium:{SURF_FINAL[1]}" in asked
    assert event.iwwf_ea_podiums[0]["placings"][0]["name"] == "Edwards Anthony"


def test_a_podium_the_site_will_not_give_back_is_kept(cfg, wired, monkeypatch):
    """A stored podium is replaced by a newer reading, never by its absence."""
    event = _coded(wired)
    stored = [
        {"division": SURF_FINAL[0], "placings": [{"rank": 1, "name": "Kept", "country": "GBR"}]}
    ]
    event.iwwf_ea_podiums = stored
    wired.flush()

    _iwwfea(monkeypatch, finals=None)
    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert event.iwwf_ea_podiums == stored

    _iwwfea(monkeypatch, results=True, finals=[SURF_FINAL], podiums={})
    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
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


def test_a_running_event_records_nothing(cfg, wired, monkeypatch):
    from wsnotifier import iwwfea

    event = _finished_iwwf_event(wired)
    event.start_date = _today()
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
