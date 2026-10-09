"""`agent-ping`: one `ping` job on each worker.

`workers.submit` and `workers.wait` are faked, as in
tests/test_research_on_workers.py; the alerts are recorded, not sent.
"""

from __future__ import annotations

import argparse
from decimal import Decimal

import pytest

from wsnotifier import agent as agent_mod
from wsnotifier import cli
from wsnotifier import config as config_mod

URLS = {
    "WSN_WORKER_NO_WEB_URL": "http://agent-no-web:8080",
    "WSN_WORKER_NO_WEB_TOKEN": "no-web",
    "WSN_WORKER_WEB_URL": "http://agent-web:8080",
    "WSN_WORKER_WEB_TOKEN": "web",
}


def _ok() -> agent_mod.AgentResult:
    return agent_mod.AgentResult(0, 2.0, False, Decimal("0.001"), "ok", "")


def _unreachable() -> agent_mod.AgentResult:
    return agent_mod.AgentResult(
        -1, 0.1, False, None, None, "connection refused", failure_kind="worker_unreachable"
    )


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config_mod, "load_dotenv", lambda **_: None)
    for name in URLS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wsn:wsn@db/wsnotifier")
    monkeypatch.setenv("LOOKAHEAD_DAYS", "28")
    monkeypatch.setenv("PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("WORK_DIR", str(tmp_path))
    return monkeypatch


@pytest.fixture
def alerts(monkeypatch):
    sent: dict[str, list] = {"failure": [], "success": []}
    monkeypatch.setattr(
        cli.alerts_mod,
        "notify_failure",
        lambda cfg, pipeline, failure, **kw: sent["failure"].append((pipeline, failure)),
    )
    monkeypatch.setattr(
        cli.alerts_mod, "notify_success", lambda cfg, pipeline: sent["success"].append(pipeline)
    )
    return sent


def _on_workers(env, answers: dict[str, agent_mod.AgentResult]) -> list[dict]:
    """Both workers configured; `answers` keyed by the target's URL variable."""
    for name, value in URLS.items():
        env.setenv(name, value)
    jobs: list[dict] = []

    def submit(target, kind, input, **kwargs):
        job = {"target": target.url_var, "kind": kind, "input": input, **kwargs}
        jobs.append(job)
        return job

    env.setattr(cli.workers_mod, "submit", submit)
    env.setattr(cli.workers_mod, "wait", lambda js, **kw: [(None, answers[j["target"]]) for j in js])
    return jobs


def test_both_workers_answer(env, alerts):
    jobs = _on_workers(env, {"WSN_WORKER_NO_WEB_URL": _ok(), "WSN_WORKER_WEB_URL": _ok()})
    assert cli.cmd_agent_ping(config_mod.load_config(), argparse.Namespace()) == cli.EXIT_OK
    assert [(j["target"], j["kind"], j["input"]) for j in jobs] == [
        ("WSN_WORKER_NO_WEB_URL", "ping", None),
        ("WSN_WORKER_WEB_URL", "ping", None),
    ]
    assert all(j["timeout"] == agent_mod.PING_TIMEOUT_SECONDS for j in jobs)
    assert alerts == {"failure": [], "success": ["agent-ping"]}


def test_one_worker_down_alerts_by_name_and_clears_nothing(env, alerts):
    _on_workers(env, {"WSN_WORKER_NO_WEB_URL": _ok(), "WSN_WORKER_WEB_URL": _unreachable()})
    assert cli.cmd_agent_ping(config_mod.load_config(), argparse.Namespace()) == cli.EXIT_FAILED
    assert alerts["success"] == [], "agent-no-web's answer must not clear agent-web's alert"
    [(pipeline, failure)] = alerts["failure"]
    assert pipeline == "agent-ping"
    assert failure.kind == "worker_unreachable"
    assert failure.summary.startswith("agent-web: ")
