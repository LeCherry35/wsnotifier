"""`wsnotifier status`: what it says about a run in flight, and one that died.

The distinction that carries this module is `running` row + lock vs `running`
row + no lock. The first is a live run and the second is wreckage, they look
identical in the table, and only the lock separates them - so most of what is
tested here is that separation and the words it produces.

`held_locks` is exercised against a real advisory lock rather than a stub: the
`pg_locks` key reassembly is the one piece that a mock would happily get wrong.
"""

from __future__ import annotations

import datetime as dt

import pytest

from wsnotifier import status as status_mod
from wsnotifier.config import Config
from wsnotifier.db import RESOURCE_LOCK_KEY, advisory_lock
from wsnotifier.models import Report

NOW = dt.datetime(2026, 8, 25, 12, 30, 0, tzinfo=dt.timezone.utc)


@pytest.fixture
def cfg(tmp_path) -> Config:
    """A config whose work_dir is empty, so every artifact starts absent."""
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=1800,
        claude_bin="claude",
        project_dir=tmp_path,
        work_dir=tmp_path,
    )


def _running(session, kind: str = "resource", **overrides) -> Report:
    fields = {
        "kind": kind,
        "status": "running",
        "started_at": NOW - dt.timedelta(minutes=10),
    }
    fields.update(overrides)
    report = Report(**fields)
    session.add(report)
    session.commit()
    return report


def _status(kind: str, *, lock_held: bool, running: Report | None, artifacts=()):
    return status_mod.PipelineStatus(
        kind=kind, lock_held=lock_held, running=running, artifacts=list(artifacts)
    )


# --- the lock read -------------------------------------------------------


def test_held_locks_sees_a_real_advisory_lock(engine):
    """The pg_locks key reassembly, against a lock actually held."""
    assert RESOURCE_LOCK_KEY not in status_mod.held_locks(engine)
    with advisory_lock(engine, RESOURCE_LOCK_KEY) as acquired:
        assert acquired
        assert RESOURCE_LOCK_KEY in status_mod.held_locks(engine)
    assert RESOURCE_LOCK_KEY not in status_mod.held_locks(engine)


def test_reading_the_locks_does_not_take_one(engine):
    """The whole point: a status call must leave the lock free for a real run."""
    status_mod.held_locks(engine)
    with advisory_lock(engine, RESOURCE_LOCK_KEY) as acquired:
        assert acquired, "held_locks acquired the lock it was only meant to read"


# --- live run vs wreckage ------------------------------------------------


def test_a_running_row_with_the_lock_is_a_live_run(session):
    report = _running(session)
    status = _status("resource", lock_held=True, running=report)

    assert status.stale is False
    assert status.orphan_lock is False


def test_a_running_row_without_the_lock_is_stale(session):
    """A run killed at the console leaves its row saying `running` for ever."""
    report = _running(session)
    status = _status("resource", lock_held=False, running=report)

    assert status.stale is True


def test_a_lock_with_no_row_is_an_orphan(cfg):
    """A run between taking its lock and opening its row.

    Every pipeline passes through this, and `live` spends the longest in it: it
    takes the lock, exports, and only opens a row once it knows there is
    something to ask the agent about.
    """
    status = _status("live", lock_held=True, running=None)

    assert status.orphan_lock is True
    assert status.stale is False


def test_the_stale_row_is_called_out_in_words(session, cfg):
    """The one line an operator has to see, or they wait on a dead run."""
    report = _running(session)
    text = status_mod.render(
        [_status("resource", lock_held=False, running=report)], [], cfg, NOW
    )

    assert "NOT held" in text
    assert "stale" in text


def test_a_live_run_reports_elapsed_and_the_deadline(session, cfg):
    report = _running(session)
    text = status_mod.render(
        [_status("resource", lock_held=True, running=report)], [], cfg, NOW
    )

    assert f"run #{report.id} running" in text
    assert "10m 00s ago" in text
    # 30 minute timeout, 10 minutes gone.
    assert "20m 00s left" in text


def test_an_overrun_run_says_so_rather_than_counting_backwards(session, cfg):
    report = _running(session, started_at=NOW - dt.timedelta(minutes=45))
    text = status_mod.render(
        [_status("resource", lock_held=True, running=report)], [], cfg, NOW
    )

    assert "passed" in text
    assert "15m 00s ago" in text


def test_an_idle_pipeline_is_one_line(cfg):
    text = status_mod.render(
        [_status("research", lock_held=False, running=None)], [], cfg, NOW
    )

    assert "research: idle" in text


# --- progress artifacts --------------------------------------------------


def test_a_findings_directory_is_counted_not_sized(cfg):
    """One file per finished collector - the only number that moves mid-run."""
    findings = cfg.resource_findings_dir
    findings.mkdir(parents=True)
    (findings / "platform-01-ems.json").write_text("{}", encoding="utf-8")
    (findings / "platform-02-wwa.json").write_text("{}", encoding="utf-8")
    (findings / "notes.txt").write_text("ignored", encoding="utf-8")

    artifact = status_mod._artifact("findings", findings)

    assert artifact.is_dir is True
    assert artifact.size == 2


def test_a_missing_artifact_is_absent_not_an_error(cfg):
    artifact = status_mod._artifact("output", cfg.resource_output_path)

    assert artifact.exists is False
    assert artifact.size is None


def test_collect_covers_every_pipeline(session, engine, cfg):
    statuses = status_mod.collect(session, engine, cfg)

    assert [s.kind for s in statuses] == ["research", "resource", "live"]


def test_collect_finds_the_running_row_for_its_own_kind(session, engine, cfg):
    report = _running(session, kind="resource")
    by_kind = {s.kind: s for s in status_mod.collect(session, engine, cfg)}

    assert by_kind["resource"].running is not None
    assert by_kind["resource"].running.id == report.id
    assert by_kind["research"].running is None


def test_the_live_section_finds_a_sweeps_row(session, engine, cfg):
    """The livestream check opens rows now, and this is the section that reads them."""
    report = _running(session, kind="live")
    by_kind = {s.kind: s for s in status_mod.collect(session, engine, cfg)}

    assert by_kind["live"].running.id == report.id


def test_the_live_section_also_finds_a_ladder_ticks_row(session, engine, cfg):
    """One section, two kinds.

    A sweep and a tick are separate runs and separate rows, but they share the
    lock and the handoff files, so `status` reads them under one heading. Which
    is only unambiguous because that shared lock means one can be running.
    """
    report = _running(session, kind="live_due")
    by_kind = {s.kind: s for s in status_mod.collect(session, engine, cfg)}

    assert by_kind["live"].running.id == report.id
    assert by_kind["research"].running is None
    assert by_kind["resource"].running is None


def test_a_finished_live_run_leaves_the_section_idle(session, engine, cfg):
    """Only a `running` row counts. A closed one is history, not a live run."""
    _running(session, kind="live", status="ok")
    by_kind = {s.kind: s for s in status_mod.collect(session, engine, cfg)}

    assert by_kind["live"].running is None


# --- history -------------------------------------------------------------


def test_recent_is_newest_first_and_capped(session):
    for _ in range(4):
        report = _running(session)
        report.status = "ok"
    session.commit()

    rows = status_mod.recent(session, 2)

    assert len(rows) == 2
    assert rows[0].id > rows[1].id


def test_history_shows_the_error_of_a_failed_run(session, cfg):
    report = _running(session)
    report.status = "failed_agent"
    report.error = "agent timed out"
    session.commit()

    text = status_mod.render([], [report], cfg, NOW)

    assert "failed_agent" in text
    assert "agent timed out" in text


# --- formatting ----------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0m 00s"),
        (59, "0m 59s"),
        (600, "10m 00s"),
        (3661, "1h 01m 01s"),
        (-5, "0m 00s"),
    ],
)
def test_durations_read_at_a_glance(seconds, expected):
    assert status_mod._duration(seconds) == expected
