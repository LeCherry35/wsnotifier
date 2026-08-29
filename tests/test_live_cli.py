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
