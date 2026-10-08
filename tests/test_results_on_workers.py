"""`results`: one lane per event (the skill, or `results_lane` jobs on agent-web),
then `results.assemble` builds the output.

`workers.submit` and `workers.wait` are faked as in tests/test_research_on_workers.py.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
from decimal import Decimal

import pytest
from sqlalchemy import select

from wsnotifier import agent as agent_mod
from wsnotifier import results
from wsnotifier.models import Medal
from wsnotifier.validate import validate_payload
from tests.test_iwwf_research import cfg, wired  # noqa: F401 - fixtures
from tests.test_research_on_workers import FakeWorkers, _failed, _ok
from tests.test_results import SCHEMA, _event, _result

PAGE = "https://waterski.org.gr/lagonissi-2026/"


def _lane(event_id: str, *, status="found", result=None, pages=(PAGE,), note="Federation news post.") -> dict:
    return {
        "event_id": event_id,
        "status": status,
        "result": result,
        "note": note,
        "pages_checked": list(pages),
    }


def _entry(event) -> dict:
    return {"id": str(event.id), "name": event.name}


# --- assemble ----------------------------------------------------------------


def test_every_event_lands_once_and_the_output_validates(session):
    found, unloaded, failed, silent = (_event(session, name=n) for n in ("A", "B", "C", "D"))
    lanes = [
        _lane(str(found.id), result=_result(found)),
        _lane(str(unloaded.id), result=_result(unloaded), pages=["https://elsewhere.example/"]),
        _lane("00000000-0000-0000-0000-000000000000", status="not_found", note="stray"),
    ]
    payload = results.assemble(
        [_entry(e) for e in (found, unloaded, failed, silent)], lanes, {str(failed.id): "timeout"}
    )

    validate_payload(payload, SCHEMA)
    assert [r["event_id"] for r in payload["results"]] == [str(found.id)]
    notes = {item["event_id"]: item["note"] for item in payload["not_found"]}
    assert notes[str(unloaded.id)] == f"evidence not in pages_checked: {PAGE}"
    assert notes[str(failed.id)] == "lane failed: timeout"
    assert notes[str(silent.id)] == "lane failed: no findings"
    assert payload["report"]["comment"].splitlines()[0] == "A: found. Federation news post."
    assert "stray lane" in payload["report"]["comment"]


def test_a_trailing_slash_is_the_same_page(session):
    event = _event(session)
    lane = _lane(str(event.id), result=_result(event), pages=[PAGE.rstrip("/")])
    assert results.assemble([_entry(event)], [lane])["results"]


def test_an_invalid_findings_file_is_dropped_with_its_reason(tmp_path, session):
    event = _event(session)
    (tmp_path / "event-01.json").write_text(json.dumps(_lane(str(event.id), result=_result(event))), encoding="utf-8")
    (tmp_path / "event-02.json").write_text(json.dumps({"event_id": "x"}), encoding="utf-8")
    (tmp_path / "event-03.json").write_text("{", encoding="utf-8")

    lanes, problems = results.read_findings(tmp_path)

    assert [lane["event_id"] for lane in lanes] == [str(event.id)]
    assert [p.split(":")[0] for p in problems] == ["event-02.json", "event-03.json"]


# --- on the workers -----------------------------------------------------------


@pytest.fixture
def on_workers(cfg, monkeypatch):  # noqa: F811 - the imported fixture
    from wsnotifier import cli

    worker_cfg = dataclasses.replace(
        cfg, results_via_worker=True, worker_web_url="http://agent-web:8080", worker_web_token="web"
    )

    def install(answer):
        fake = FakeWorkers(answer)
        monkeypatch.setattr(cli.workers_mod, "submit", fake.submit)
        monkeypatch.setattr(cli.workers_mod, "wait", fake.wait)
        return fake

    return cli, worker_cfg, install


def test_one_lane_per_event_and_a_failed_one_retried_once(on_workers):
    cli, cfg, install = on_workers
    events = [{"id": "e1", "name": "A"}, {"id": "e2", "name": "B"}]

    def answer(kind, job_input, attempt):
        if job_input["event"]["id"] == "e1":
            return _lane("e1", status="not_found"), _ok()
        return None, _failed()

    fake = install(answer)
    result, failed = cli._results_agent(cfg, events)

    assert result.ok
    assert [(job["kind"], job["target"], job["input"]["event"]["id"]) for job in fake.jobs] == [
        ("results_lane", "WSN_WORKER_WEB_URL", "e1"),
        ("results_lane", "WSN_WORKER_WEB_URL", "e2"),
        ("results_lane", "WSN_WORKER_WEB_URL", "e2"),
    ]
    assert fake.jobs[0]["log_path"].name == "agent-results-event-01.log"
    assert failed == {"e2": "timeout: timed out"}
    assert json.loads((cfg.results_findings_dir / "event-01.json").read_text())["event_id"] == "e1"
    assert not (cfg.results_findings_dir / "event-02.json").exists()
    assert result.cost_usd == Decimal("0.10")
    assert result.result_text.splitlines()[1:] == ["event-01: not_found", "event-02: failed (timeout: timed out)"]


def test_every_lane_failed_is_a_failed_run(on_workers):
    cli, cfg, install = on_workers
    fake = install(lambda kind, job_input, attempt: (None, _failed("auth")))

    result, failed = cli._results_agent(cfg, [{"id": "e1", "name": "A"}])

    assert not result.ok
    assert len(fake.jobs) == 1  # auth is not retried
    assert result.result_text.splitlines()[0] == "every lane failed"


@pytest.mark.parametrize("via_worker", [True, False])
def test_results_end_to_end(via_worker, wired, on_workers, monkeypatch, session):  # noqa: F811
    cli, cfg, install = on_workers
    cfg = dataclasses.replace(cfg, results_via_worker=via_worker)
    event = _event(session)
    lane = _lane(str(event.id), result=_result(event))
    monkeypatch.setattr(cli.publish_mod, "refresh_final", lambda *a, **k: "unchanged")

    def skill(cfg_, log_path=None):
        assert "Output" not in agent_mod.build_results_prompt(cfg_)
        cfg_.results_findings_dir.mkdir(parents=True, exist_ok=True)
        (cfg_.results_findings_dir / "event-01.json").write_text(json.dumps(lane), encoding="utf-8")
        return _ok()

    monkeypatch.setattr(cli.agent_mod, "run_results_agent", skill)
    install(lambda kind, job_input, attempt: (lane, _ok()))
    args = argparse.Namespace(event_ids=[str(event.id)], all=False, force=False, dry_run=False, from_output=False)

    assert cli.cmd_results(cfg, args) == cli.EXIT_OK
    assert event.results_source == "agent"
    assert len(session.scalars(select(Medal).where(Medal.event_id == event.id)).all()) == 3
    assert json.loads(cfg.results_output_path.read_text())["results"][0]["event_id"] == str(event.id)
