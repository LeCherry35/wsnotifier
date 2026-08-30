"""`wsnotifier live` end to end, with the agent stubbed out.

The whole command was unreachable for a while: `cmd_live` referenced a
`report_id` that is never bound in it - the livestream pipeline deliberately
opens no report row - so every run that actually had events today died with a
NameError right after the export. Days with no events short-circuit before that
line, which is why it read as healthy.

These tests take the command past that line.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

import pytest

from wsnotifier import agent as agent_mod
from wsnotifier import cli
from wsnotifier.config import Config
from wsnotifier.models import Event, Report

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
    monkeypatch.setattr(session, "commit", lambda: None)

    import contextlib

    @contextlib.contextmanager
    def _lock(eng, key):
        yield True

    monkeypatch.setattr(cli, "advisory_lock", _lock)
    return session


def _stub_agent(monkeypatch, output_payload=None):
    """Stand in for the `claude -p` call, recording how it was invoked."""
    calls = []

    def run(cfg, log_path=None, output_path=None):
        calls.append({"log_path": log_path, "output_path": output_path})
        if output_payload is not None:
            Path(output_path).write_text(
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


def _args(event_ids=None) -> argparse.Namespace:
    return argparse.Namespace(event_ids=event_ids or [])


def test_a_day_with_events_reaches_the_agent(cfg, wired, monkeypatch):
    """The regression. This is the line that raised NameError."""
    _event(wired)
    calls = _stub_agent(monkeypatch)

    assert cli.cmd_live(cfg, _args()) == cli.EXIT_FAILED  # no output written
    assert len(calls) == 1
    assert calls[0]["output_path"] == cfg.livestream_output_path
    # No report row exists for this pipeline, so the transcript is tagged with
    # the day rather than a run id.
    assert calls[0]["log_path"].name == f"agent-live-{_today().isoformat()}.log"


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

    assert calls[0]["output_path"] == cfg.live_target_output_path
    assert calls[0]["log_path"].name == "agent-live-target.log"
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


def test_the_prompt_names_all_three_files(cfg):
    prompt = agent_mod.build_live_prompt(cfg)
    for path in (cfg.todays_events_path, cfg.platforms_path, cfg.livestream_output_path):
        assert str(path) in prompt


def test_a_targeted_prompt_names_the_targeted_output(cfg):
    prompt = agent_mod.build_live_prompt(cfg, cfg.live_target_output_path)
    assert str(cfg.live_target_output_path) in prompt
    assert str(cfg.livestream_output_path) not in prompt


# --- the lifecycle of a day broadcast in several parts --------------------
#
# The row stores the first part, because that is the link worth publishing and
# it still plays once the broadcast is over. The day is not over until the last
# part is: the CWSA North American final of 2026-08-29 went out as four, from
# 14:43 to 22:51 UTC, and probing only the first would have ended the day at
# 15:37 with three hours of the final still to come. `record_broadcast` never
# walks a column back, so that mistake would not have washed out.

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


def _store_first_part(session, event):
    from wsnotifier import streams as streams_mod

    row, _ = streams_mod.upsert(
        session,
        event,
        day_number=1,
        url=f"https://www.youtube.com/watch?v={PARTS[0][0]}",
        starts_at=dt.datetime.combine(_today(), PARTS[0][1], tzinfo=dt.timezone.utc),
    )
    session.flush()
    return row


def _probe_states(monkeypatch, states):
    """One `youtube.Broadcast` per video id, and a record of what was asked."""
    asked = []

    def probe(url, **kwargs):
        asked.append(url)
        vid = url.rsplit("=", 1)[-1]
        return states.get(vid)

    monkeypatch.setattr(cli.youtube_mod, "probe", probe)
    return asked


def test_a_day_is_not_over_while_a_later_part_is_still_running(cfg, wired, monkeypatch):
    """The regression this was written for."""
    from wsnotifier import youtube

    event = _event(wired)
    row = _store_first_part(wired, event)
    (cfg.work_dir / "livestream-output.json").write_text(
        json.dumps(_four_part_check(event)), encoding="utf-8"
    )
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
    # Every part was asked, not just the stored one.
    assert len(asked) == 4
    assert row.live_at is not None
    assert row.ended_at is None
    # The stored link is untouched: it is the first part, and it is permanent.
    assert row.url.endswith(PARTS[0][0])


def test_a_day_ends_when_its_last_part_does(cfg, wired, monkeypatch):
    from wsnotifier import youtube

    event = _event(wired)
    row = _store_first_part(wired, event)
    (cfg.work_dir / "livestream-output.json").write_text(
        json.dumps(_four_part_check(event)), encoding="utf-8"
    )
    last = dt.datetime.combine(_today(), dt.time(22, 51), tzinfo=dt.timezone.utc)
    _probe_states(
        monkeypatch,
        {
            vid: youtube.Broadcast(youtube.ENDED, ended_at=last if vid == PARTS[3][0] else None)
            for vid, _ in PARTS
        },
    )

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert row.ended_at == last


def test_without_the_check_file_the_stored_url_is_still_probed(cfg, wired, monkeypatch):
    """A `--day` in the past, or a check that never ran. Less complete, never wrong."""
    from wsnotifier import youtube

    event = _event(wired)
    row = _store_first_part(wired, event)
    asked = _probe_states(monkeypatch, {PARTS[0][0]: youtube.Broadcast(youtube.LIVE)})

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert asked == [row.url]
    assert row.live_at is not None


def test_a_stored_alias_is_skipped_but_its_permanent_siblings_are_not(cfg, wired, monkeypatch):
    """An older row may hold `/@handle/live`; the check's own links are permanent."""
    from wsnotifier import streams as streams_mod
    from wsnotifier import youtube

    event = _event(wired)
    row, _ = streams_mod.upsert(
        session=wired,
        event=event,
        day_number=1,
        url="https://www.youtube.com/@wakesurf/live",
        starts_at=None,
    )
    wired.flush()
    (cfg.work_dir / "livestream-output.json").write_text(
        json.dumps(_four_part_check(event)), encoding="utf-8"
    )
    asked = _probe_states(
        monkeypatch, {vid: youtube.Broadcast(youtube.LIVE) for vid, _ in PARTS}
    )

    assert cli.cmd_live_state(cfg, _state_args()) == cli.EXIT_OK
    assert "@wakesurf/live" not in "".join(asked)
    assert len(asked) == 4
    assert row.live_at is not None
