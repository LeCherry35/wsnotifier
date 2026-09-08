"""`wsnotifier post-month`: the pinned Monday roundup of the next 30 days.

Two things matter here that matter nowhere else.

**Exactly one month-ahead roundup stands in the channel.** Pinning alone would
leave every past one behind, each still titled "Coming up: next 30 days" and each
wrong about what is coming up. So the new one is sent, pinned, and only then is
the old one deleted - that order, because Telegram allows several pinned messages
at once and it is what keeps the channel from ever having nothing at the top.

**Neither of those happens for a half-sent roundup.** An incomplete post pinned
at the top is worse than last week's complete one, and taking last week's down to
make room for it is worse again.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from wsnotifier import cli, telegram
from wsnotifier.config import Config
from wsnotifier.models import Event, Report, TelegramPost

PROJECT_DIR = Path(__file__).resolve().parents[1]
MONDAY = dt.date(2026, 8, 31)


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="claude",
        project_dir=PROJECT_DIR,
        work_dir=tmp_path,
        telegram_bot_token="token",
        telegram_chat_id="@chan",
        telegram_comments=False,
        digest_days=30,
        pin_digest=True,
    )


@pytest.fixture
def wired(monkeypatch, engine, session):
    """`cmd_post_month`'s plumbing, pointed at the test's rolled-back session."""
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
    return session


def _args(**overrides) -> argparse.Namespace:
    defaults = {
        "week": MONDAY.isoformat(),
        "days": None,
        "chat_id": None,
        "dry_run": False,
        "force": False,
        "pin": None,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _event(
    session, name="Test Cup", start_date=dt.date(2026, 9, 12), country="France"
) -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    event = Event(
        id=uuid.uuid4(),
        name=name,
        level="national",
        start_date=start_date,
        date_confidence="confirmed",
        country=country,
        categories=[],
        wakesurf_only=True,
        source_url="https://example.test/e",
        first_seen_report_id=report.id,
    )
    session.add(event)
    session.flush()
    return event


def _sending(monkeypatch, *responses):
    calls: list[dict] = []
    queue = list(responses)

    def fake_read(token, method, payload, *, timeout):
        calls.append({"method": method, "payload": payload})
        return queue.pop(0) if queue else (200, json.dumps({"ok": True, "result": True}))

    monkeypatch.setattr(telegram, "_read", fake_read)
    return calls


def _ok(message_id: int) -> tuple[int, str]:
    return 200, json.dumps({"ok": True, "result": {"message_id": message_id}})


def _refused() -> tuple[int, str]:
    return 400, json.dumps({"ok": False, "description": "Bad Request: chat not found"})


def _rows(session, kind="monthly") -> list[TelegramPost]:
    return list(
        session.scalars(
            select(TelegramPost)
            .where(TelegramPost.kind == kind)
            .order_by(TelegramPost.id)
        )
    )


def _stale(session, *, post_day, message_id) -> TelegramPost:
    row = TelegramPost(
        chat_id="@chan",
        kind="monthly",
        status="sent",
        event_id=None,
        post_day=post_day,
        message_id=message_id,
        pinned_at=dt.datetime.now(dt.timezone.utc),
        body="last week",
        content_hash="h",
    )
    session.add(row)
    session.flush()
    return row


def test_the_first_run_posts_and_pins_and_has_nothing_to_retire(
    cfg, wired, monkeypatch, capsys
):
    calls = _sending(monkeypatch, _ok(801))
    _event(wired)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK

    assert [call["method"] for call in calls] == ["sendMessage", "pinChatMessage"]
    posts = _rows(wired)
    assert [(p.post_day, p.status, p.message_id) for p in posts] == [
        (MONDAY, "sent", 801)
    ]
    assert posts[0].pinned_at is not None
    assert "Coming up: next 30 days" in posts[0].body
    assert "removed" not in capsys.readouterr().out


def test_a_second_run_the_same_monday_sends_nothing(cfg, wired, monkeypatch, capsys):
    calls = _sending(monkeypatch, _ok(802))
    _event(wired)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK
    before = len(calls)
    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK

    assert len(calls) == before
    assert "already posted the month ahead" in capsys.readouterr().out
    assert len(_rows(wired)) == 1


def test_the_next_monday_pins_the_new_one_then_deletes_the_old(
    cfg, wired, monkeypatch, capsys
):
    """Send, pin, delete - in that order. Pinning last would leave a window with
    nothing at the top of the channel; deleting first would leave a longer one."""
    calls = _sending(monkeypatch, _ok(803))
    last_week = _stale(wired, post_day=dt.date(2026, 8, 24), message_id=799)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK

    assert [call["method"] for call in calls] == [
        "sendMessage",
        "pinChatMessage",
        "unpinChatMessage",
        "deleteMessage",
    ]
    assert calls[-1]["payload"]["message_id"] == 799
    assert last_week.status == "superseded"
    assert "removed 1 message(s)" in capsys.readouterr().out


def test_the_calendar_month_roundup_is_taken_down_by_the_first_monday_run(
    cfg, wired, monkeypatch
):
    """The changeover, which happens exactly once. The live post is keyed on some
    month's 1st and is a `monthly` row like any other, so no migration and no
    operator is needed to retire it."""
    calls = _sending(monkeypatch, _ok(804))
    legacy = _stale(wired, post_day=dt.date(2026, 8, 1), message_id=700)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK

    assert legacy.status == "superseded"
    assert [call["payload"]["message_id"] for call in calls if call["method"] ==
            "deleteMessage"] == [700]


def test_a_half_sent_roundup_neither_pins_nor_retires(cfg, wired, monkeypatch):
    """An incomplete post at the top of the channel is worse than last week's
    complete one, and taking last week's down for it is worse again."""
    calls = _sending(monkeypatch, _ok(805), _refused())
    last_week = _stale(wired, post_day=dt.date(2026, 8, 24), message_id=798)
    for index in range(30):
        _event(
            wired,
            name=f"Cup number {index}",
            start_date=dt.date(2026, 9, 1) + dt.timedelta(days=index % 25),
        )

    monkeypatch.setattr(
        cli, "render_digest", lambda events, *, days, today: ["one", "two"]
    )
    monkeypatch.setattr(
        "wsnotifier.publish.render_digest",
        lambda events, *, days, today: ["one", "two"],
    )

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_FAILED

    assert [call["method"] for call in calls] == ["sendMessage", "sendMessage"]
    assert last_week.status == "sent"
    assert last_week.pinned_at is not None


def test_an_empty_window_leaves_the_previous_roundup_standing(
    cfg, wired, monkeypatch, capsys
):
    """An empty window is not a reason to leave the channel with nothing pinned."""
    calls = _sending(monkeypatch)
    last_week = _stale(wired, post_day=dt.date(2026, 8, 24), message_id=797)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK

    assert calls == []
    assert last_week.status == "sent"
    assert "nothing to post" in capsys.readouterr().out


def test_no_pin_still_takes_the_previous_roundup_down(cfg, wired, monkeypatch):
    """PIN_DIGEST=false still means one month-ahead roundup at a time."""
    calls = _sending(monkeypatch, _ok(806))
    last_week = _stale(wired, post_day=dt.date(2026, 8, 24), message_id=796)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args(pin=False)) == cli.EXIT_OK

    assert [call["method"] for call in calls] == ["sendMessage", "deleteMessage"]
    assert last_week.status == "superseded"


def test_rehearsing_next_monday_renders_next_mondays_window(cfg, wired, capsys):
    """`--week` is how next Monday's post is read today, so it renders the window
    that Monday sees - not this one's. 5 Oct is 35 days past 31 Aug and 28 past
    7 Sep, so it is in the window for exactly one of them."""
    _event(wired, name="Only Next Monday", start_date=dt.date(2026, 10, 5))

    assert cli.cmd_post_month(cfg, _args(dry_run=True)) == cli.EXIT_OK
    assert "nothing to post" in capsys.readouterr().out

    assert cli.cmd_post_month(cfg, _args(week="2026-09-07", dry_run=True)) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "Only Next Monday" in out
    assert "for the week of 2026-09-07" in out


# --- BANNED_COUNTRIES -------------------------------------------------------


def test_a_banned_country_is_left_out_of_the_roundup(cfg, wired, monkeypatch, capsys):
    """The roundups are the reason the ban cannot live only on `publish_event`.

    A monthly post is one message about many competitions, so a banned one is
    not a post that gets skipped - it is a line inside a post that must not be
    written.
    """
    calls = _sending(monkeypatch, _ok(811))
    _event(wired, name="Gdynia Cup")
    _event(wired, name="Samara Cup", country="Russian Federation")

    code = cli.cmd_post_month(
        replace(cfg, banned_countries=frozenset({"russia"})), _args()
    )

    assert code == 0
    body = calls[0]["payload"]["text"]
    assert "Gdynia Cup" in body
    assert "Samara Cup" not in body


def test_the_held_back_count_reaches_the_log(cfg, wired, monkeypatch, capsys):
    """An operator wondering where an event went finds the answer in the run log,
    not in a debugging session - the project's habit with any exclusion."""
    _sending(monkeypatch, _ok(812))
    _event(wired, name="Gdynia Cup")
    _event(wired, name="Samara Cup", country="Russia")

    cli.cmd_post_month(replace(cfg, banned_countries=frozenset({"russia"})), _args())

    assert "held back 1 event(s) by BANNED_COUNTRIES (russia)" in capsys.readouterr().out


def test_a_window_of_nothing_but_banned_events_posts_nothing(
    cfg, wired, monkeypatch, capsys
):
    """And leaves the previous roundup standing, exactly as an empty window does.

    The alternative is a pinned post reading "Coming up: next 30 days" over an
    empty list, which says something false about the sport rather than about the
    ban.
    """
    calls = _sending(monkeypatch)
    _stale(wired, post_day=MONDAY - dt.timedelta(days=7), message_id=799)
    _event(wired, name="Samara Cup", country="Russia")

    code = cli.cmd_post_month(
        replace(cfg, banned_countries=frozenset({"russia"})), _args()
    )

    assert code == 0
    assert calls == []
    assert [row.message_id for row in _rows(wired)] == [799]


def test_the_roundup_is_unchanged_when_nothing_is_banned(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch, _ok(813))
    _event(wired, name="Samara Cup", country="Russia")

    code = cli.cmd_post_month(cfg, _args())

    assert code == 0
    assert "Samara Cup" in calls[0]["payload"]["text"]
