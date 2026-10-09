"""The per-run agent transcript: the only record of *why* a run failed.

`_record_agent_result` keeps three numbers - exit code, seconds, cost - and
`_agent_log` prints the summary once to a console nobody is watching at 06:00 on
a Friday. Run #6 on 2026-08-25 exited 1 after 36 minutes and $4.02 with no way
left to ask what happened. These tests are about the file that would have said.

`subprocess.run` is stubbed throughout: what is under test is what gets written
around the call, not the call.
"""

from __future__ import annotations

import subprocess

import pytest

from wsnotifier import agent as agent_mod
from wsnotifier.config import Config

TOKEN = "oat-secret-value-that-must-not-be-logged"


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=1800,
        claude_bin="claude",
        project_dir=tmp_path,
        work_dir=tmp_path,
    )


@pytest.fixture(autouse=True)
def _found(monkeypatch):
    """`_run` refuses to start when the executable is missing."""
    monkeypatch.setattr(agent_mod.shutil, "which", lambda _: "/usr/bin/claude")


def _completed(returncode: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=["claude"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _stub(monkeypatch, result):
    """Stand in for the agent. `result` is returned, or raised if it is an error."""

    def fake_run(*args, **kwargs):
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(agent_mod.subprocess, "run", fake_run)


# --- the three outcomes --------------------------------------------------


def test_a_successful_run_leaves_its_transcript(cfg, monkeypatch):
    _stub(monkeypatch, _completed(0, stdout='{"total_cost_usd": 1.5}'))
    path = cfg.agent_log_path(7)

    result = agent_mod.run_resource_agent(cfg, path)

    assert result.ok
    assert result.log_path == path
    assert "total_cost_usd" in path.read_text(encoding="utf-8")


def test_a_failed_run_leaves_its_transcript(cfg, monkeypatch):
    """Run #6's case: exit 1, and until now nothing survived to explain it."""
    _stub(monkeypatch, _completed(1, stdout="partial", stderr="Error: boom"))
    path = cfg.agent_log_path(6)

    result = agent_mod.run_resource_agent(cfg, path)

    assert result.ok is False
    written = path.read_text(encoding="utf-8")
    assert "outcome   exit 1" in written
    assert "Error: boom" in written
    assert "partial" in written


def test_a_timed_out_run_keeps_the_partial_output(cfg, monkeypatch):
    """The partial output is the only evidence of what it was doing at the end."""
    _stub(
        monkeypatch,
        subprocess.TimeoutExpired(
            cmd="claude", timeout=1800, output=b"got this far", stderr=b"slow"
        ),
    )
    path = cfg.agent_log_path(8)

    result = agent_mod.run_resource_agent(cfg, path)

    assert result.timed_out is True
    written = path.read_text(encoding="utf-8")
    assert "outcome   timed out" in written
    # bytes on this path, str on the other; both have to land as text.
    assert "got this far" in written
    assert "slow" in written


# --- what the file has to contain ----------------------------------------


def test_the_log_names_every_path_the_agent_was_handed(cfg, monkeypatch):
    """The first thing to check when a run reads the wrong file."""
    _stub(monkeypatch, _completed(0))
    path = cfg.agent_log_path(1)

    agent_mod.run_resource_agent(cfg, path)

    written = path.read_text(encoding="utf-8")
    assert str(cfg.resource_targets_path) in written
    assert str(cfg.known_resources_path) in written
    assert str(cfg.resource_output_path) in written


def test_the_log_carries_no_credentials(cfg, monkeypatch):
    """Authentication reaches the agent by environment, never argv."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    _stub(monkeypatch, _completed(0))
    path = cfg.agent_log_path(2)

    agent_mod.run_resource_agent(cfg, path)

    assert TOKEN not in path.read_text(encoding="utf-8")


def test_an_empty_stream_is_marked_not_blank(cfg, monkeypatch):
    """`(empty)` distinguishes "it said nothing" from "the log is truncated"."""
    _stub(monkeypatch, _completed(0, stdout="", stderr=""))
    path = cfg.agent_log_path(3)

    agent_mod.run_resource_agent(cfg, path)

    assert path.read_text(encoding="utf-8").count("(empty)") == 2


# --- the log is never load-bearing ---------------------------------------


def test_a_run_with_no_log_path_still_runs(cfg, monkeypatch):
    """Every caller passes one today, but the parameter is optional."""
    _stub(monkeypatch, _completed(0, stdout='{"total_cost_usd": 2}'))

    result = agent_mod.run_resource_agent(cfg)

    assert result.ok
    assert result.log_path is None


def test_a_log_that_cannot_be_written_does_not_fail_the_run(cfg, monkeypatch):
    """A run that did its work must not be reported as failed over its log."""
    _stub(monkeypatch, _completed(0, stdout='{"total_cost_usd": 2}'))
    # A file where the log's parent directory should be: mkdir raises OSError.
    blocker = cfg.work_dir / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")

    result = agent_mod.run_resource_agent(cfg, blocker / "nested" / "agent-4.log")

    assert result.ok is True
    assert result.cost_usd is not None
    assert result.log_path is None


def test_two_runs_do_not_overwrite_each_other(cfg, monkeypatch):
    """Keyed on the report id, unlike the handoff files, which are rewritten."""
    _stub(monkeypatch, _completed(0, stdout="first"))
    agent_mod.run_resource_agent(cfg, cfg.agent_log_path(10))
    _stub(monkeypatch, _completed(0, stdout="second"))
    agent_mod.run_resource_agent(cfg, cfg.agent_log_path(11))

    assert "first" in cfg.agent_log_path(10).read_text(encoding="utf-8")
    assert "second" in cfg.agent_log_path(11).read_text(encoding="utf-8")
