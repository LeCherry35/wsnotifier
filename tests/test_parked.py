"""The parked pipelines fail fast, and say why, where `app` has no Claude CLI.

Timecodes and the resource survey still run their skill through the CLI, which
`app` no longer carries (docs/workers.md, Parked).
"""

from __future__ import annotations

import pytest

from wsnotifier import agent, cli
from wsnotifier.config import Config


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="no-such-claude",
        project_dir=tmp_path,
        work_dir=tmp_path,
    )


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    """The guard comes first: nothing behind it may run."""
    monkeypatch.setattr(cli, "make_engine", lambda cfg: pytest.fail("got past the guard"))


@pytest.mark.parametrize(
    "argv",
    [
        ["timecodes", "00000000-0000-4000-8000-000000000000"],
        ["source"],
        ["source", "https://example.org"],
        ["source-agent"],
    ],
)
def test_a_parked_command_says_so(cfg, argv, capsys):
    args = cli.build_parser().parse_args(argv)
    assert args.func(cfg, args) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert f"{argv[0]} is parked" in out
    assert "docs/workers.md" in out


def test_the_runner_itself_refuses_without_the_cli(cfg):
    """Behind the guard, as before: `AgentError`, which every caller catches."""
    with pytest.raises(agent.AgentError, match="claude executable not found"):
        agent.run_resource_agent(cfg)
