"""`results --yesterday`: the midday check of every event that ended yesterday.

IWWF-coded events are read off iwwfed-ea.net once more and never handed to the
agent, CWSA events off their page, the rest go to the agent; one alert lists
what is still missing.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json

import pytest

from wsnotifier import cwsa, iwwfea
from tests.test_iwwf_research import cfg, wired  # noqa: F401 - fixtures
from tests.test_research_on_workers import _ok
from tests.test_results import _event, _result
from tests.test_results_on_workers import _lane

ENDED = dt.date(2026, 9, 13)
NOON = dt.datetime(2026, 9, 14, 12, 0, tzinfo=dt.timezone.utc)


def _args(**overrides) -> argparse.Namespace:
    fields = dict(
        event_ids=[], all=False, yesterday=True, force=False, dry_run=False, from_output=False
    )
    fields.update(overrides)
    return argparse.Namespace(**fields)


@pytest.fixture
def check(cfg, wired, monkeypatch, session):  # noqa: F811 - the imported fixtures
    from wsnotifier import cli

    monkeypatch.setattr(cli, "_now", lambda: NOON)
    monkeypatch.setattr(cli.publish_mod, "refresh_final", lambda *a, **k: "edited")
    monkeypatch.setattr(iwwfea, "roster", lambda code, **kw: None)
    monkeypatch.setattr(iwwfea, "finals", lambda code, **kw: None)
    monkeypatch.setattr(iwwfea, "results_ready", lambda code, **kw: code == "26GRE001")
    monkeypatch.setattr(
        iwwfea, "entrants", lambda code, **kw: [iwwfea.Entrant("Edwards Anthony", "GBR", "Open")]
    )
    monkeypatch.setattr(cwsa, "page_for", lambda event, **kw: "https://thecwsa.org/events/2026/x")
    monkeypatch.setattr(cwsa, "results", lambda url, **kw: None)
    alerted: list = []
    monkeypatch.setattr(
        cli.alerts_mod, "notify_results_missing", lambda cfg_, day, missing: alerted.append((day, missing))
    )
    agent_saw: list = []

    def answer(*lanes):
        def run(cfg_, exported):
            agent_saw.extend(entry["name"] for entry in exported)
            cfg_.results_findings_dir.mkdir(parents=True, exist_ok=True)
            for n, lane in enumerate(lanes, start=1):
                (cfg_.results_findings_dir / f"event-{n:02d}.json").write_text(
                    json.dumps(lane), encoding="utf-8"
                )
            return _ok(), {}

        monkeypatch.setattr(cli, "_results_agent", run)

    return cli, cfg, session, alerted, agent_saw, answer


def test_each_event_by_its_source_and_one_alert_for_the_rest(check):
    cli, cfg, session, alerted, agent_saw, answer = check
    iwwf_out = _event(session, name="IWWF out", end=ENDED, iwwf_ea_code="26GRE001")
    _event(session, name="IWWF pending", end=ENDED, iwwf_ea_code="26GRE002")
    _event(session, name="CWSA cup", end=ENDED, source_url="https://thecwsa.org/events/2026/x")
    found = _event(session, name="Found", end=ENDED)
    silent = _event(session, name="Silent", end=ENDED)
    _event(session, name="Recorded", end=ENDED, results_source="agent")
    _event(session, name="Older", end=ENDED - dt.timedelta(days=1))
    answer(
        _lane(str(found.id), result=_result(found), pages=["https://waterski.org.gr/lagonissi-2026/"]),
        _lane(str(silent.id), status="not_found", note="Nothing published yet."),
    )

    assert cli.cmd_results(cfg, _args()) == cli.EXIT_OK

    assert sorted(agent_saw) == ["Found", "Silent"]
    assert iwwf_out.results_source == "iwwf"
    assert found.results_source == "agent"
    [(day, missing)] = alerted
    assert day == ENDED
    assert sorted(missing) == [
        ("CWSA cup", "no CWSA results yet on https://thecwsa.org/events/2026/x"),
        ("IWWF pending", "IWWF results file not published"),
        ("Silent", "Nothing published yet."),
    ]


def test_nothing_missing_runs_no_agent_and_alerts_nothing(check):
    cli, cfg, session, alerted, agent_saw, answer = check
    _event(session, name="IWWF out", end=ENDED, iwwf_ea_code="26GRE001")
    answer()

    assert cli.cmd_results(cfg, _args()) == cli.EXIT_OK

    assert agent_saw == []
    assert alerted == [(ENDED, [])]


def test_a_dry_run_lists_by_source_and_touches_nothing(check, capsys):
    cli, cfg, session, alerted, agent_saw, answer = check
    event = _event(session, name="IWWF pending", end=ENDED, iwwf_ea_code="26GRE002")
    _event(session, name="Plain", end=ENDED)

    assert cli.cmd_results(cfg, _args(dry_run=True)) == cli.EXIT_OK

    out = capsys.readouterr().out
    assert "pending: IWWF pending (iwwfed-ea.net)" in out
    assert "pending: Plain (agent)" in out
    assert event.iwwf_ea_checked_at is None
    assert alerted == [] and agent_saw == []


@pytest.mark.parametrize(
    "overrides", [dict(all=True), dict(from_output=True), dict(event_ids=["x"])]
)
def test_yesterday_takes_nothing_else(check, overrides):
    cli, cfg, session, alerted, agent_saw, answer = check
    assert cli.cmd_results(cfg, _args(**overrides)) == cli.EXIT_FAILED
    assert alerted == []


class _Rideline:
    """`rideline.client` stand-in: the "WWA Final" is on Rideline, nothing else."""

    configured = True
    login_error = None
    signed_in = True

    def __init__(self, rows):
        self.rows = rows

    def find_event(self, name, start_date):
        return "RL1" if name == "WWA Final" else None

    def results(self, event_id):
        from wsnotifier import rideline

        return rideline.parse_results(self.rows)


def _rideline_row(final=True):
    return {
        "athleteName": "Keenan Flegel",
        "divisionName": "Pro Men Surf",
        "rank": 1,
        "country": "United States",
        "isFinal": final,
    }


def test_a_rideline_event_is_recorded_without_the_agent(check, monkeypatch):
    from wsnotifier import rideline

    cli, cfg, session, alerted, agent_saw, answer = check
    monkeypatch.setattr(rideline, "client", lambda cfg_: _Rideline([_rideline_row()]))
    wwa = _event(session, name="WWA Final", end=ENDED)
    silent = _event(session, name="Silent", end=ENDED)
    answer(_lane(str(silent.id), status="not_found", note="Nothing published yet."))

    assert cli.cmd_results(cfg, _args()) == cli.EXIT_OK

    assert agent_saw == ["Silent"]
    assert wwa.results_source == "rideline"
    assert rideline.id_of(wwa.results_url) == "RL1"
    assert alerted == [(ENDED, [("Silent", "Nothing published yet.")])]


def test_rideline_scores_not_final_still_go_to_the_agent(check, monkeypatch):
    from wsnotifier import rideline

    cli, cfg, session, alerted, agent_saw, answer = check
    monkeypatch.setattr(rideline, "client", lambda cfg_: _Rideline([_rideline_row(final=False)]))
    wwa = _event(session, name="WWA Final", end=ENDED)
    answer(_lane(str(wwa.id), result=_result(wwa), pages=["https://waterski.org.gr/lagonissi-2026/"]))

    assert cli.cmd_results(cfg, _args()) == cli.EXIT_OK

    assert agent_saw == ["WWA Final"]
    assert wwa.results_source == "agent"
