"""`review-feed`: reading the channel, the verdict's schema, and what a failed
review does - alert, and hand duplicate events to the event dedupe."""

from __future__ import annotations

import datetime as dt
import json
import urllib.error
from pathlib import Path

import pytest
from sqlalchemy import select

from wsnotifier import cli, feed
from wsnotifier.agent import AgentResult
from wsnotifier.config import Config
from wsnotifier.models import Event, Report, TelegramPost
from wsnotifier.validate import ValidationFailed, load_and_validate

FIXTURES = Path(__file__).parent / "fixtures"
PROJECT_DIR = Path(__file__).resolve().parents[1]
SCHEMA = PROJECT_DIR / ".claude/skills/wakesurf-feed-review/reference/schema.json"
NOW = dt.datetime(2026, 10, 4, 8, 30, tzinfo=dt.timezone.utc)
CHAT = "@wsnotifier"


def _preview() -> str:
    return (FIXTURES / "tme-preview.sample.html").read_text(encoding="utf-8")


def _event(session, name, ems_id) -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    event = Event(
        name=name,
        level="national",
        start_date=dt.date(2026, 10, 3),
        end_date=dt.date(2026, 10, 5),
        date_confidence="confirmed",
        country="Portugal",
        venue="Clube Nautico do Zezere",
        categories=[],
        source_url=f"https://ems.iwwf.sport/Competitions/Details?Id={ems_id}",
        wakesurf_only=False,
        first_seen_report_id=report.id,
    )
    session.add(event)
    session.flush()
    return event


def _post(session, event, message_id, sent_at=NOW - dt.timedelta(hours=8)) -> TelegramPost:
    post = TelegramPost(
        chat_id=CHAT,
        kind="daily",
        status="sent",
        event_id=event.id,
        message_id=message_id,
        body=f'🏄 <a href="{event.source_url}"><b>{event.name}</b></a>\n\n▶️ Day 2 of 3',
        content_hash=str(message_id),
        post_day=sent_at.date(),
        sent_at=sent_at,
    )
    session.add(post)
    session.flush()
    return post


def _two_posts(session) -> tuple[Event, Event]:
    a = _event(session, "Campeonato Nacional de Wakeboard e Wakesurf 2026", "9fa8da4e-cf0b-4746-9f8a-dc2123e62955")
    b = _event(session, "Campeonato Nacional de wakeboard e Wakesurf 2026", "4875427d-83cd-41d0-88c7-689ee7879b68")
    _post(session, a, 147)
    _post(session, b, 148)
    return a, b


# --- reading the channel -----------------------------------------------------
def test_the_preview_parses_to_ids_times_and_text():
    posts = feed.parse_preview(_preview())

    assert [p.message_id for p in posts] == [147, 148]
    assert posts[0].date == dt.datetime(2026, 10, 4, 0, 0, 28, tzinfo=dt.timezone.utc)
    assert posts[0].text.startswith("🏄 Campeonato Nacional de Wakeboard e Wakesurf 2026 (https://ems")
    assert "Day 2 of 3\n📅 3–5 Oct 2026" in posts[0].text
    assert posts[1].text.endswith("Castelo de Bode & more")


def test_the_preview_walks_back_until_it_passes_since(monkeypatch):
    pages = []

    def read(url, **kwargs):
        pages.append(url)
        return _preview()

    monkeypatch.setattr(feed, "_read", read)
    since = dt.datetime(2026, 10, 3, tzinfo=dt.timezone.utc)

    posts = feed.read_preview("wsnotifier", since)

    assert [p.message_id for p in posts] == [147, 148]
    assert pages[0] == "https://t.me/s/wsnotifier"
    assert pages[1] == "https://t.me/s/wsnotifier?before=147"


def test_build_joins_posts_to_their_events(session, monkeypatch):
    a, b = _two_posts(session)
    monkeypatch.setattr(feed, "_read", lambda url, **kw: _preview())

    built = feed.build(session, CHAT, now=NOW)

    assert built.source == "t.me"
    assert [p["event"]["id"] for p in built.posts] == [str(a.id), str(b.id)]
    assert built.posts[0]["kind"] == "daily"


def test_an_unreadable_preview_falls_back_to_the_database(session, monkeypatch):
    _two_posts(session)

    def down(url, **kwargs):
        raise urllib.error.URLError("blocked")

    monkeypatch.setattr(feed, "_read", down)
    built = feed.build(session, CHAT, now=NOW)

    assert built.source == "database"
    assert "blocked" in built.fallback_reason
    assert [p["message_id"] for p in built.posts] == [147, 148]
    assert "(https://ems.iwwf.sport/" in built.posts[0]["text"]


def test_a_private_channel_reads_the_database_without_asking_t_me(session):
    built = feed.build(session, "-1001234", now=NOW)
    assert built.source == "database"
    assert built.posts == []


# --- the verdict -------------------------------------------------------------
def _verdict(tmp_path, payload) -> dict:
    path = tmp_path / "review-output.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return load_and_validate(path, SCHEMA)


def test_a_failed_review_must_name_its_cause(tmp_path):
    ok = {"review_passed": True, "cause": None, "issues": [], "comment": "fine"}
    assert _verdict(tmp_path, ok)["review_passed"] is True

    with pytest.raises(ValidationFailed):
        _verdict(tmp_path, {**ok, "review_passed": False})
    with pytest.raises(ValidationFailed):
        _verdict(tmp_path, {**ok, "cause": "duplicate"})
    with pytest.raises(ValidationFailed):
        _verdict(tmp_path, {**ok, "review_passed": False, "cause": "typo", "issues": [
            {"cause": "other", "message_ids": [1], "note": "x"}
        ]})


# --- the command -------------------------------------------------------------
@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="claude",
        project_dir=PROJECT_DIR,
        work_dir=tmp_path,
        telegram_bot_token="t",
        telegram_chat_id=CHAT,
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
    monkeypatch.setattr(feed, "_read", lambda url, **kw: _preview())
    return session


def _review_agent(monkeypatch, verdict):
    calls = []

    def run(cfg_, log_path=None):
        calls.append(json.loads(cfg_.feed_path.read_text(encoding="utf-8")))
        cfg_.review_output_path.write_text(json.dumps(verdict), encoding="utf-8")
        return AgentResult(0, 1.0, False, None, "ok", "")

    monkeypatch.setattr(cli.agent_mod, "run_review_agent", run)
    return calls


def _args(*extra):
    return cli.build_parser().parse_args(["review-feed", *extra])


def test_a_quiet_day_costs_no_agent(wired, cfg, monkeypatch):
    calls = _review_agent(monkeypatch, {})
    assert cli.cmd_review_feed(cfg, _args()) == 0
    assert calls == []
    assert not cfg.feed_path.exists()


def test_a_passed_review_is_a_report_row(wired, cfg, monkeypatch):
    _two_posts(wired)
    calls = _review_agent(
        monkeypatch, {"review_passed": True, "cause": None, "issues": [], "comment": "clean"}
    )

    assert cli.cmd_review_feed(cfg, _args()) == 0

    assert len(calls[0]["posts"]) == 2 and calls[0]["source"] == "t.me"
    report = wired.scalars(select(Report).where(Report.kind == "review")).one()
    assert (report.status, report.review_passed, report.review_cause) == ("ok", True, None)
    assert report.comment == "clean" and report.known_exported == 2


def test_a_duplicate_alerts_and_goes_to_the_event_dedupe(wired, cfg, monkeypatch):
    a, b = _two_posts(wired)
    _review_agent(
        monkeypatch,
        {
            "review_passed": False,
            "cause": "duplicate",
            "issues": [
                {
                    "cause": "duplicate",
                    "message_ids": [147, 148],
                    "event_ids": [str(a.id), str(b.id)],
                    "note": "one championship posted twice",
                }
            ],
            "comment": "two day-2 posts",
        },
    )
    alerted, deduped = [], []
    monkeypatch.setattr(
        cli.alerts_mod, "notify_review", lambda cfg_, payload, **kw: alerted.append(payload["cause"])
    )
    monkeypatch.setattr(
        cli, "_dedupe", lambda cfg_, session, factory, **kw: deduped.append(kw) or 0
    )

    assert cli.cmd_review_feed(cfg, _args()) == 0

    report = wired.scalars(select(Report).where(Report.kind == "review")).one()
    assert (report.review_passed, report.review_cause) == (False, "duplicate")
    assert report.review_issues[0]["message_ids"] == [147, 148]
    assert alerted == ["duplicate"]
    assert deduped == [
        {"kinds": (), "flagged": [(str(a.id), str(b.id))], "trigger": "review-feed"}
    ]


def test_a_handed_over_dedupe_keeps_its_own_row(wired, cfg, monkeypatch):
    a, b = _two_posts(wired)
    _review_agent(
        monkeypatch,
        {
            "review_passed": False,
            "cause": "duplicate",
            "issues": [{"cause": "duplicate", "message_ids": [147, 148],
                        "event_ids": [str(a.id), str(b.id)], "note": "twice"}],
            "comment": "two day-2 posts",
        },
    )
    monkeypatch.setattr(cli.alerts_mod, "notify_review", lambda *a, **kw: False)
    monkeypatch.setattr(cli.alerts_mod, "notify_dedupe", lambda *a, **kw: False)

    def judge(cfg_, log_path=None):
        found = json.loads(cfg_.dedupe_candidates_path.read_text(encoding="utf-8"))
        verdicts = [{"id": c["id"], "same": False} for c in found]
        cfg_.dedupe_output_path.write_text(json.dumps({"verdicts": verdicts}), encoding="utf-8")
        return AgentResult(0, 1.0, False, None, "ok", "")

    monkeypatch.setattr(cli.agent_mod, "run_dedupe_agent", judge)

    assert cli.cmd_review_feed(cfg, _args()) == 0

    review = wired.scalars(select(Report).where(Report.kind == "review")).one()
    dedupe = wired.scalars(select(Report).where(Report.kind == "dedupe")).one()
    assert review.status == dedupe.status == "ok" and review.id != dedupe.id
    assert dedupe.comment.startswith("review-feed apply: 1 candidate(s)")


def test_no_dedupe_leaves_the_events_alone(wired, cfg, monkeypatch):
    a, b = _two_posts(wired)
    _review_agent(
        monkeypatch,
        {
            "review_passed": False,
            "cause": "duplicate",
            "issues": [{"cause": "duplicate", "message_ids": [147, 148],
                        "event_ids": [str(a.id), str(b.id)], "note": "twice"}],
            "comment": "",
        },
    )
    deduped = []
    monkeypatch.setattr(cli, "_dedupe", lambda *a, **kw: deduped.append(kw) or 0)

    assert cli.cmd_review_feed(cfg, _args("--no-dedupe")) == 0
    assert deduped == []


def test_bad_output_fails_the_run(wired, cfg, monkeypatch):
    _two_posts(wired)
    _review_agent(monkeypatch, {"review_passed": False})

    assert cli.cmd_review_feed(cfg, _args()) == 1
    report = wired.scalars(select(Report).where(Report.kind == "review")).one()
    assert (report.status, report.failure_kind) == ("failed_validation", "invalid_output")


def test_dry_run_writes_the_feed_only(wired, cfg, monkeypatch):
    _two_posts(wired)
    calls = _review_agent(monkeypatch, {})

    assert cli.cmd_review_feed(cfg, _args("--dry-run")) == 0
    assert calls == []
    assert len(json.loads(cfg.feed_path.read_text(encoding="utf-8"))["posts"]) == 2
