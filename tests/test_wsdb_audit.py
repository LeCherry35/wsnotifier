"""`wsnotifier wsdb-audit`: the pick, the id check, the report row and the message."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import random
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import select

from wsnotifier import alerts, audit, cli, telegram
from wsnotifier.agent import AgentResult
from wsnotifier.config import Config
from wsnotifier.models import Report, Sportsman

NOW = dt.datetime(2026, 10, 19, 6, 0, tzinfo=dt.timezone.utc)


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="claude",
        project_dir=Path(__file__).resolve().parents[1],
        work_dir=tmp_path,
        worker_no_web_url="http://agent-no-web:8080",
        worker_no_web_token="token",
    )


@pytest.fixture
def wired(monkeypatch, engine, session):
    monkeypatch.setattr(cli, "make_engine", lambda cfg: engine)

    class _Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return session

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cli, "make_session_factory", lambda eng: _Factory())
    monkeypatch.setattr(session, "commit", session.flush)
    monkeypatch.setattr(cli, "_now", lambda: NOW)
    return session


@pytest.fixture
def notified(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli.alerts_mod,
        "notify_audit",
        lambda cfg, subject, answer, unverified, *, report_id: calls.append(
            (subject, answer, unverified, report_id)
        ),
    )
    return calls


def _rider(session, name, country="GBR", **fields) -> Sportsman:
    row = Sportsman(name=name, country=country, **fields)
    session.add(row)
    session.flush()
    return row


def _agent(monkeypatch, answer):
    calls = []

    def run_job(cfg_, kind, input, *, model, timeout, log_path, log=None, queue=False):
        assert (kind, model, queue) == ("wsdb_audit", cfg_.audit_model, True)
        calls.append(input)
        return answer, AgentResult(0, 1.0, False, None, "ok", "")

    monkeypatch.setattr(cli.workers_mod, "run_job", run_job)
    return calls


def _args(*extra):
    return cli.build_parser().parse_args(["wsdb-audit", *extra])


def _answer(**overrides):
    answer = {
        "bio": "Edwards Anthony rides for Great Britain.",
        "similar": None,
        "issues": [],
        "rows_read": 4,
        "comment": "read 4 rows",
    }
    answer.update(overrides)
    return answer


# --- the pick ----------------------------------------------------------------


def test_the_pick_skips_riders_already_audited(session):
    done = _rider(session, "Audited Already")
    fresh = _rider(session, "Not Yet")
    session.add(Report(status="ok", kind="audit", audit={"sportsman_id": done.id}))
    session.flush()
    picks = {audit.pick_sportsman(session, random.Random(seed)) for seed in range(30)}
    assert done.id not in picks
    assert fresh.id in picks


def test_once_every_rider_is_audited_any_may_be_picked(session):
    ids = sorted(session.scalars(select(Sportsman.id)))
    rider = _rider(session, "Only Rider")
    for sid in ids + [rider.id]:
        session.add(Report(status="ok", kind="audit", audit={"sportsman_id": sid}))
    session.flush()
    assert audit.pick_sportsman(session, random.Random(1)) is not None


# --- the id check --------------------------------------------------------------


def test_ids_the_database_does_not_hold_are_unverified(session):
    subject = _rider(session, "Subject Rider")
    other = _rider(session, "Other Rider")
    good = _answer(
        similar={"sportsman_id": other.id, "name": other.name, "reason": "same division"},
        issues=[{"kind": "wrong", "table": "sportsmen", "row_ids": [str(other.id)], "note": "x"}],
    )
    assert audit.unverified(session, good, subject.id) == []

    made_up = _answer(
        similar={"sportsman_id": 999_999_999, "name": "Nobody", "reason": "x"},
        issues=[
            {"kind": "wrong", "table": "events", "row_ids": ["not-a-uuid"], "note": "x"},
            {"kind": "duplicate", "table": "sportsmen", "row_ids": ["999999998"], "note": "x"},
            # `missing` may name an id with no row: that is its finding.
            {"kind": "missing", "table": "locations", "row_ids": ["gone"], "note": "x"},
        ],
    )
    problems = audit.unverified(session, made_up, subject.id)
    assert len(problems) == 3
    assert "999999999" in problems[0]
    assert any("events #not-a-uuid" in line for line in problems)

    itself = _answer(similar={"sportsman_id": subject.id, "name": subject.name, "reason": "x"})
    assert "themself" in audit.unverified(session, itself, subject.id)[0]


def test_an_id_past_bigint_is_unverified_not_an_error(session):
    subject = _rider(session, "Subject Rider")
    huge = str(2**70)
    answer = _answer(
        similar={"sportsman_id": 2**70, "name": "X", "reason": "x"},
        issues=[{"kind": "wrong", "table": "medals", "row_ids": [huge, "-1"], "note": "x"}],
    )
    assert len(audit.unverified(session, answer, subject.id)) == 3


def test_the_audit_names_the_tables_wsdb_serves():
    from wsnotifier import worker
    from wsnotifier.mcp_tools import SPECS

    schema = json.loads(
        (Path(audit.__file__).parent / "agents" / "wsdb_audit" / "schema.json").read_text(encoding="utf-8")
    )
    tables = schema["properties"]["issues"]["items"]["properties"]["table"]["enum"]
    assert set(audit.TABLES) == set(worker.WSDB_TABLES) == set(SPECS) == set(tables)
    for name, model in audit.TABLES.items():
        assert model.__tablename__ == name


def test_app_and_worker_import_without_the_mcp_extra():
    """`app` and the workers install no `[mcp]` extra, so no pydantic."""
    script = (
        "import sys; sys.modules['pydantic'] = None; "
        "import wsnotifier.cli, wsnotifier.worker, wsnotifier.worker_checks"
    )
    subprocess.run([sys.executable, "-c", script], check=True, cwd=Path(__file__).parents[1])


# --- the command ---------------------------------------------------------------


def test_a_clean_audit_stores_the_answer_and_sends_the_bio(wired, cfg, monkeypatch, notified):
    subject = _rider(wired, "Edwards Anthony")
    other = _rider(wired, "Smith John")
    answer = _answer(similar={"sportsman_id": other.id, "name": other.name, "reason": "both Open Men"})
    calls = _agent(monkeypatch, answer)

    assert cli.cmd_wsdb_audit(cfg, _args("--sportsman-id", str(subject.id))) == cli.EXIT_OK

    assert calls == [{"sportsman_id": subject.id, "today": "2026-10-19"}]
    report = wired.scalars(select(Report).where(Report.kind == "audit")).one()
    assert report.status == "ok"
    assert report.audit == {
        "sportsman_id": subject.id,
        "bio": answer["bio"],
        "similar": answer["similar"],
        "issues": [],
        "rows_read": 4,
        "unverified": [],
    }
    assert report.comment == "read 4 rows"
    [(sent_subject, sent_answer, unverified, report_id)] = notified
    assert sent_subject["name"] == "Edwards Anthony"
    assert (sent_answer, unverified, report_id) == (answer, [], report.id)


def test_issues_reach_the_report_and_the_message(wired, cfg, monkeypatch, notified):
    subject = _rider(wired, "Edwards Anthony")
    issue = {"kind": "wrong", "table": "sportsmen", "row_ids": [str(subject.id)], "note": "birth year 1890"}
    _agent(monkeypatch, _answer(issues=[issue], similar={"sportsman_id": 999_999_999, "name": "X", "reason": "x"}))

    assert cli.cmd_wsdb_audit(cfg, _args("--sportsman-id", str(subject.id))) == cli.EXIT_OK

    report = wired.scalars(select(Report).where(Report.kind == "audit")).one()
    assert report.audit["issues"] == [issue]
    assert len(report.audit["unverified"]) == 1
    assert notified[0][2] == report.audit["unverified"]


def test_an_answer_off_the_schema_fails_the_run_and_alerts(wired, cfg, monkeypatch, notified):
    subject = _rider(wired, "Edwards Anthony")
    _agent(monkeypatch, {"bio": "x"})
    failures = []
    monkeypatch.setattr(cli.alerts_mod, "notify_failure", lambda *a, **k: failures.append(a))

    assert cli.cmd_wsdb_audit(cfg, _args("--sportsman-id", str(subject.id))) == cli.EXIT_FAILED

    report = wired.scalars(select(Report).where(Report.kind == "audit")).one()
    assert report.status == "failed_validation"
    # The pick is kept, so the next run writes about someone else.
    assert report.audit == {"sportsman_id": subject.id}
    assert failures and not notified


def test_an_agent_that_read_nothing_fails_the_run(wired, cfg, monkeypatch, notified):
    """No rows means wsdb was unreachable: a bio then could only be made up."""
    subject = _rider(wired, "Edwards Anthony")
    _agent(monkeypatch, _answer(bio="-", rows_read=0, comment="the wsdb tools were absent"))
    failures = []
    monkeypatch.setattr(cli.alerts_mod, "notify_failure", lambda cfg, pipeline, failure, **k: failures.append(failure))

    assert cli.cmd_wsdb_audit(cfg, _args("--sportsman-id", str(subject.id))) == cli.EXIT_FAILED

    report = wired.scalars(select(Report).where(Report.kind == "audit")).one()
    assert (report.status, report.failure_kind) == ("failed_validation", "no_output")
    assert "mcp container" in report.error
    assert [f.kind for f in failures] == ["no_output"] and not notified


def test_a_dry_run_only_picks(wired, cfg, monkeypatch, notified):
    _rider(wired, "Edwards Anthony")
    calls = _agent(monkeypatch, _answer())
    assert cli.cmd_wsdb_audit(cfg, _args("--dry-run")) == cli.EXIT_OK
    assert calls == [] and notified == []
    assert not wired.scalars(select(Report).where(Report.kind == "audit")).all()


def test_an_unknown_rider_is_refused(wired, cfg, monkeypatch, notified):
    calls = _agent(monkeypatch, _answer())
    assert cli.cmd_wsdb_audit(cfg, _args("--sportsman-id", "999999999")) == cli.EXIT_FAILED
    assert calls == []


# --- the message ---------------------------------------------------------------

SUBJECT = {"id": 7, "name": "Edwards Anthony", "country": "GBR"}


def test_a_clean_message_is_the_bio_and_the_similar_rider():
    answer = _answer(similar={"sportsman_id": 9, "name": "Smith <John>", "reason": "both Open Men"})
    text = alerts.audit_message(SUBJECT, answer, [], report_id=12, host="box")
    assert text.startswith("🏄 <b>Edwards Anthony (GBR)</b> #7")
    assert answer["bio"] in text
    assert "Smith &lt;John&gt; #9 - both Open Men" in text
    assert "⚠️" not in text and text.endswith("box · report #12")


def test_problems_turn_the_message_into_a_warning():
    issue = {"kind": "inconsistent", "table": "medals", "row_ids": ["3", "4"], "note": "two golds"}
    text = alerts.audit_message(SUBJECT, _answer(issues=[issue]), ["an issue names events #x"], report_id=1, host="h")
    assert text.startswith("⚠️ <b>wsdb audit: 2 problem(s)</b>")
    assert "• inconsistent medals 3, 4: two golds" in text
    assert "• unverified: an issue names events #x" in text
    assert "none found" in text


def test_a_long_message_is_cut_under_the_limit():
    issues = [
        {"kind": "wrong", "table": "medals", "row_ids": [str(n)], "note": "n" * 300} for n in range(30)
    ]
    text = alerts.audit_message(SUBJECT, _answer(bio="b" * 1200, issues=issues), [], report_id=1, host="h")
    assert telegram.message_length(text) <= telegram.MAX_MESSAGE_CHARS
    assert "more in the report" in text
    assert text.startswith("⚠️ <b>wsdb audit: 30 problem(s)</b>")


def test_notify_audit_sends_every_run(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(telegram, "send_message", lambda token, chat, text, **kw: sent.append(text))
    cfg = Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="claude",
        project_dir=tmp_path,
        work_dir=tmp_path,
        alert_bot_token="987:chat-bot",
        alert_chat_ids=("111",),
    )
    assert alerts.notify_audit(cfg, SUBJECT, _answer(), [], report_id=3)
    assert "Edwards Anthony" in sent[0]
    off = dataclasses.replace(cfg, alert_chat_ids=())
    assert not alerts.notify_audit(off, SUBJECT, _answer(), [], report_id=3)


def test_the_schema_takes_the_answer_the_brief_asks_for(cfg, tmp_path):
    from wsnotifier.validate import ValidationFailed, load_and_validate

    path = tmp_path / "a.json"
    issue = {"kind": "misleading_tool", "table": "sportsmen", "row_ids": ["1"], "note": "total 5, rows 4"}
    path.write_text(json.dumps(_answer(issues=[issue])), encoding="utf-8")
    load_and_validate(path, cfg.audit_schema_path)
    path.write_text(json.dumps(_answer(similar={"sportsman_id": "7"})), encoding="utf-8")
    with pytest.raises(ValidationFailed):
        load_and_validate(path, cfg.audit_schema_path)
