"""`research` with WSN_RESEARCH_VIA_WORKER: lanes on agent-web, the merge on agent-no-web.

`workers.submit` and `workers.wait` are faked; the client itself has its own
tests (tests/test_workers.py). What is tested here is `cli._research_on_workers`:
which jobs it sends, what it does with each answer, and the one AgentResult it
hands the report row.
"""

from __future__ import annotations

import dataclasses
import json
from decimal import Decimal

import pytest
from sqlalchemy import select

from wsnotifier import agent as agent_mod
from wsnotifier.models import Report
from tests.test_iwwf_research import (  # noqa: F401 - fixtures
    _agent_event,
    _cwsa_down,
    _resource_row,
    cfg,
    wired,
)

COVERED = {"name": "Owned Cup", "source_url": "https://ems.iwwf.sport/c/1"}
KNOWN = [
    {"id": "11111111-1111-1111-1111-111111111111", "name": "Lake Cup", "source_url": "https://lake.example/cup"},
    {"id": "22222222-2222-2222-2222-222222222222", "name": "Owned Cup", "source_url": COVERED["source_url"]},
]
REGISTRY = [{"name": "Lake calendar", "url": "https://lake.example", "trust": "high", "fetch": "web",
             "lane": "source-01-lake-calendar", "country": "Italy"}]


def _ok(cost: str = "0.10") -> agent_mod.AgentResult:
    return agent_mod.AgentResult(0, 5.0, False, Decimal(cost), "done", "")


def _failed(kind: str = "timeout") -> agent_mod.AgentResult:
    if kind == "timeout":
        return agent_mod.AgentResult(-1, 5.0, True, None, None, "timed out")
    return agent_mod.AgentResult(-1, 5.0, False, None, None, kind, failure_kind=kind)


def _findings(*candidates) -> dict:
    return {
        "source": {"name": "x", "url": None, "status": "ok"},
        "candidates": list(candidates),
        "report": {"comment": "", "suggested_sources": []},
    }


class FakeWorkers:
    """`submit` records each job; `wait` answers it from `answer(kind, input, attempt)`."""

    def __init__(self, answer):
        self.answer = answer
        self.jobs: list[dict] = []

    def submit(self, target, kind, input, **kwargs):
        attempt = sum(1 for job in self.jobs if job["kind"] == kind and job["input"] == input)
        job = {"target": target.url_var, "kind": kind, "input": input, "attempt": attempt, **kwargs}
        self.jobs.append(job)
        return job

    def wait(self, jobs, **kwargs):
        return [self.answer(job["kind"], job["input"], job["attempt"]) for job in jobs]

    def lanes(self):
        return [job for job in self.jobs if job["kind"] == "event_lane"]

    def merges(self):
        return [job for job in self.jobs if job["kind"] == "event_merge"]


@pytest.fixture
def on_workers(cfg, monkeypatch):
    from wsnotifier import cli

    worker_cfg = dataclasses.replace(
        cfg,
        research_via_worker=True,
        worker_web_url="http://agent-web:8080",
        worker_web_token="web",
        worker_no_web_url="http://agent-no-web:8080",
        worker_no_web_token="no-web",
    )
    worker_cfg.registry_path.write_text(json.dumps(REGISTRY), encoding="utf-8")
    worker_cfg.known_events_path.write_text(json.dumps(KNOWN), encoding="utf-8")
    worker_cfg.iwwf_covered_path.write_text(json.dumps([COVERED]), encoding="utf-8")

    def install(answer):
        fake = FakeWorkers(answer)
        monkeypatch.setattr(cli.workers_mod, "submit", fake.submit)
        monkeypatch.setattr(cli.workers_mod, "wait", fake.wait)
        return fake

    return cli, worker_cfg, install


def test_every_lane_ok_then_one_merge(on_workers):
    cli, cfg, install = on_workers
    event = _agent_event()
    judgement = {"groups": [{"members": [["search", 0]], "match": None}], "comment": "one new"}

    def answer(kind, job_input, attempt):
        if kind == "event_merge":
            return judgement, _ok("0.30")
        if job_input["assignment"].get("search"):
            return _findings(event), _ok()
        return _findings(), _ok()

    fake = install(answer)
    stale = cfg.findings_dir / "source-09-yesterday.json"
    cfg.findings_dir.mkdir(exist_ok=True)
    stale.write_text("{}", encoding="utf-8")

    result = cli._research_agent(cfg, 7)

    assert result.ok
    assert [job["input"]["assignment"].get("lane", "search") for job in fake.lanes()] == [
        "source-01-lake-calendar", "search",
    ]
    assert {job["target"] for job in fake.lanes()} == {"WSN_WORKER_WEB_URL"}
    lane = fake.lanes()[0]
    assert lane["input"]["covered"] == [COVERED] and "known" not in lane["input"]
    assert lane["log_path"].name == "agent-7-source-01-lake-calendar.log"
    assert fake.lanes()[1]["input"]["assignment"] == {"search": True, "regions": ["Italy"]}

    (merge,) = fake.merges()
    assert merge["target"] == "WSN_WORKER_NO_WEB_URL"
    assert [k["name"] for k in merge["input"]["known"]] == ["Lake Cup"]  # the owned one is left out
    assert [(l["key"], l["status"]) for l in merge["input"]["lanes"]] == [
        ("source-01-lake-calendar", "ok"), ("search", "ok"),
    ]

    assert not stale.exists()
    assert json.loads((cfg.findings_dir / "search.json").read_text())["candidates"][0]["name"] == event["name"]
    assert json.loads(cfg.merge_path.read_text()) == judgement
    assert result.cost_usd == Decimal("0.50")
    assert result.result_text.splitlines()[:3] == [
        "done", "source-01-lake-calendar: ok, 0 candidate(s)", "search: ok, 1 candidate(s)",
    ]

    payload = cli._assembled_payload(cfg)
    assert [e["name"] for e in payload["new_events"]] == [event["name"]]


def test_the_search_lane_gets_the_seeds(on_workers):
    cli, cfg, install = on_workers
    cfg.seeds_path.write_text(json.dumps(["https://jwsa.example/final"]), encoding="utf-8")
    fake = install(lambda kind, job_input, attempt: (
        ({"groups": [], "comment": ""}, _ok()) if kind == "event_merge" else (_findings(), _ok())
    ))

    cli._research_agent(cfg, 7)

    search = fake.lanes()[-1]["input"]["assignment"]
    assert search == {"search": True, "regions": ["Italy"], "seeds": ["https://jwsa.example/final"]}


def test_a_failed_lane_is_retried_once_and_named_to_the_merge(on_workers):
    cli, cfg, install = on_workers

    def answer(kind, job_input, attempt):
        if kind == "event_merge":
            return {"groups": [], "comment": ""}, _ok()
        if job_input["assignment"].get("search"):
            return _findings(), _ok()
        return None, _failed("timeout")

    fake = install(answer)
    result = cli._research_agent(cfg, "manual")

    assert result.ok
    assert [job["attempt"] for job in fake.lanes()] == [0, 0, 1]
    lanes = fake.merges()[0]["input"]["lanes"]
    assert lanes[0]["status"] == "failed" and "timeout" in lanes[0]["reason"].lower()
    assert not (cfg.findings_dir / "source-01-lake-calendar.json").exists()
    payload = cli._assembled_payload(cfg)
    assert "lane source-01-lake-calendar failed" in payload["report"]["comment"]


def test_an_auth_failure_is_not_retried(on_workers):
    cli, cfg, install = on_workers

    def answer(kind, job_input, attempt):
        if kind == "event_merge":
            return {"groups": [], "comment": ""}, _ok()
        if job_input["assignment"].get("search"):
            return _findings(), _ok()
        return None, _failed("auth")

    fake = install(answer)
    cli._research_agent(cfg, "manual")
    assert len(fake.lanes()) == 2


def test_every_lane_failed_pays_for_no_merge(on_workers):
    cli, cfg, install = on_workers
    fake = install(lambda kind, job_input, attempt: (None, _failed("worker_unreachable")))

    result = cli._research_agent(cfg, "manual")

    assert not result.ok
    assert result.failure.kind == "worker_unreachable"
    assert fake.merges() == []
    assert not cfg.merge_path.exists()
    assert "every lane failed" in result.result_text


def test_an_oversized_merge_is_refused_before_it_is_sent(on_workers, monkeypatch):
    cli, cfg, install = on_workers
    monkeypatch.setitem(cli.workers_mod.INPUT_LIMITS, "event_merge", 200)

    fake = install(lambda kind, job_input, attempt: (_findings(_agent_event()), _ok()))
    result = cli._research_agent(cfg, "manual")

    assert fake.merges() == []
    assert result.failure.kind == "invalid_output"
    assert "known-events shortlist" in result.result_text


def test_the_flag_off_runs_the_legacy_skill(on_workers, monkeypatch):
    cli, cfg, install = on_workers
    fake = install(lambda *a: pytest.fail("no worker job with the flag off"))
    called = []
    monkeypatch.setattr(cli.agent_mod, "run_agent", lambda cfg_, log_path=None: called.append(log_path) or _ok())
    cli._research_agent(dataclasses.replace(cfg, research_via_worker=False), 3)
    assert called and called[0].name == "agent-3.log"
    assert fake.jobs == []


def test_research_through_the_workers_end_to_end(wired, monkeypatch, session, cfg):
    """`cmd_research` with the flag on: one search lane, a merge, the row filled in."""
    from wsnotifier import iwwf_research

    cli = wired
    _resource_row(session)
    _cwsa_down(monkeypatch)
    monkeypatch.setattr(iwwf_research.iwwf, "fetch_leads", lambda today, days: {"leads": [], "details_failed": 0})
    event = _agent_event()
    judgement = {"groups": [{"members": [["search", 0]], "match": None}], "comment": "one new"}

    def answer(kind, job_input, attempt):
        if kind == "event_merge":
            return judgement, _ok("0.25")
        if job_input["assignment"].get("search"):
            return _findings(event), _ok("0.05")
        return _findings(), _ok("0.05")

    fake = FakeWorkers(answer)
    monkeypatch.setattr(cli.workers_mod, "submit", fake.submit)
    monkeypatch.setattr(cli.workers_mod, "wait", fake.wait)
    monkeypatch.setattr(cli.agent_mod, "run_agent", lambda *a, **k: pytest.fail("legacy skill ran"))
    worker_cfg = dataclasses.replace(
        cfg,
        research_via_worker=True,
        worker_web_url="http://agent-web:8080",
        worker_web_token="web",
        worker_no_web_url="http://agent-no-web:8080",
        worker_no_web_token="no-web",
    )

    assert cli.cmd_research(worker_cfg, None) == cli.EXIT_OK

    # CWSA's step failed, so its row is a lane again this run.
    assert [job["input"]["assignment"].get("lane", "search") for job in fake.lanes()] == [
        "source-01-cwsa-calendar", "search",
    ]
    report = session.scalars(select(Report).order_by(Report.id.desc())).first()
    assert report.status == "ok"
    assert report.new_count == 1
    assert report.agent_cost_usd == Decimal("0.35")


def test_a_failed_merge_is_summarised_by_its_own_error(on_workers):
    cli, cfg, install = on_workers
    refused = agent_mod.AgentResult(
        1, 5.0, False, Decimal("0.01"),
        "API Error: 400 tools.1.custom.input_schema: JSON schema is invalid.", "",
        is_error=True, api_error_status=400, terminal_reason="api_error", envelope=True,
    )

    def answer(kind, job_input, attempt):
        if kind == "event_merge":
            return None, refused
        return _findings(), _ok()

    install(answer)
    result = cli._research_agent(cfg, "manual")
    assert not result.ok
    assert "input_schema" in result.failure.summary
