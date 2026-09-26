"""Which model a pipeline's `claude -p` runs on, and its collectors.

Until these settings existed nothing chose: every run took the account default,
and the agent logs show that default moving between runs. What is under test is
that unset still means exactly that - no flag, no variable - and that a set
value reaches the one pipeline it names.
"""

from __future__ import annotations

import dataclasses
import subprocess

import pytest

from wsnotifier import agent as agent_mod
from wsnotifier import config as config_mod
from wsnotifier.config import Config

MODEL_VARS = (
    "AGENT_MODEL",
    "RESEARCH_MODEL",
    "LIVE_MODEL",
    "RESOURCE_MODEL",
    "TIMECODES_MODEL",
    "DEDUPE_MODEL",
    "SUBAGENT_MODEL",
)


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
    monkeypatch.setattr(agent_mod.shutil, "which", lambda _: "/usr/bin/claude")


def _commands(cfg: Config) -> dict[str, list[str]]:
    return {
        "research": agent_mod.build_command(cfg),
        "live": agent_mod.build_live_command(cfg, agent_mod.LiveHandoff.sweep(cfg)),
        "resource": agent_mod.build_resource_command(cfg),
        "timecodes": agent_mod.build_timecodes_command(cfg),
        "dedupe": agent_mod.build_dedupe_command(cfg),
        "results": agent_mod.build_results_command(cfg),
    }


def _model_of(command: list[str]) -> str | None:
    if "--model" not in command:
        return None
    return command[command.index("--model") + 1]


# --- the flag --------------------------------------------------------------


def test_unset_passes_no_model_flag(cfg):
    for name, command in _commands(cfg).items():
        assert "--model" not in command, name


def test_each_pipeline_gets_its_own_model(cfg):
    cfg = dataclasses.replace(
        cfg,
        research_model="sonnet",
        live_model="opus",
        resource_model="claude-sonnet-5",
        timecodes_model="haiku",
        dedupe_model="claude-haiku-4-5",
        results_model="sonnet",
    )

    assert {name: _model_of(c) for name, c in _commands(cfg).items()} == {
        "research": "sonnet",
        "live": "opus",
        "resource": "claude-sonnet-5",
        "timecodes": "haiku",
        "dedupe": "claude-haiku-4-5",
        "results": "sonnet",
    }


# --- the collectors' model -------------------------------------------------


def _capture_env(monkeypatch) -> dict:
    seen: dict = {}

    def fake_run(command, **kwargs):
        seen["env"] = kwargs["env"]
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(agent_mod.subprocess, "run", fake_run)
    return seen


def test_subagent_model_reaches_the_cli_and_the_log(cfg, monkeypatch):
    seen = _capture_env(monkeypatch)
    path = cfg.agent_log_path(1)

    agent_mod.run_agent(dataclasses.replace(cfg, subagent_model="sonnet"), path)

    assert seen["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "sonnet"
    # The log is where a run is compared after the fact; the environment is
    # otherwise never written to it.
    assert "# env       CLAUDE_CODE_SUBAGENT_MODEL=sonnet" in path.read_text(
        encoding="utf-8"
    )


def test_unset_subagent_model_sets_nothing(cfg, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_SUBAGENT_MODEL", raising=False)
    seen = _capture_env(monkeypatch)
    path = cfg.agent_log_path(2)

    agent_mod.run_agent(cfg, path)

    assert "CLAUDE_CODE_SUBAGENT_MODEL" not in seen["env"]
    assert "# env" not in path.read_text(encoding="utf-8")


# --- the environment -------------------------------------------------------


@pytest.fixture
def env(monkeypatch, tmp_path):
    """A minimal environment for load_config, with no .env to leak in."""
    monkeypatch.setattr(config_mod, "load_dotenv", lambda **_: None)
    for name in MODEL_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wsn:wsn@db/wsnotifier")
    monkeypatch.setenv("LOOKAHEAD_DAYS", "28")
    monkeypatch.setenv("PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("WORK_DIR", str(tmp_path))
    return monkeypatch


def test_nothing_set_is_every_model_unset(env):
    cfg = config_mod.load_config()

    assert (
        cfg.research_model,
        cfg.live_model,
        cfg.resource_model,
        cfg.timecodes_model,
        cfg.dedupe_model,
        cfg.subagent_model,
    ) == (None, None, None, None, None, None)


def test_agent_model_is_the_default_a_pipeline_setting_overrides(env):
    env.setenv("AGENT_MODEL", "opus")
    env.setenv("RESEARCH_MODEL", "sonnet")

    cfg = config_mod.load_config()

    assert cfg.research_model == "sonnet"
    assert cfg.live_model == cfg.resource_model == cfg.timecodes_model == "opus"
    assert cfg.dedupe_model == cfg.results_model == "opus"


def test_agent_model_does_not_reach_the_collectors(env):
    """Collectors inherit the orchestrator's model already; a second route to
    the same value would only hide which setting was doing it."""
    env.setenv("AGENT_MODEL", "opus")

    assert config_mod.load_config().subagent_model is None
