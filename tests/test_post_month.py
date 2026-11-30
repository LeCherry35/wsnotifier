"""`wsnotifier post-month`: the pinned Monday roundup of the next 30 days.

A roundup that is still the channel's last post is edited and stays pinned.
Otherwise a new one is sent and pinned, and the old one is unpinned and left as
it was. Nothing is deleted, except by --force within 48 hours. A half-sent
roundup neither takes the pin nor takes it away.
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

from wsnotifier import cli, feed, publish, telegram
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
        sent_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7),
    )
    session.add(row)
    session.flush()
    return row


def _post(session, *, kind, message_id, chat_id="@chan", **fields) -> TelegramPost:
    row = TelegramPost(
        chat_id=chat_id, kind=kind, message_id=message_id, body="x", content_hash="h",
        **{"status": "sent", **fields},
    )
    session.add(row)
    session.flush()
    return row


def _bad(description) -> tuple[int, str]:
    return 400, json.dumps({"ok": False, "description": f"Bad Request: {description}"})


def _methods(calls) -> list[str]:
    return [call["method"] for call in calls]


def _parts(monkeypatch, *bodies):
    monkeypatch.setattr(publish, "render_digest", lambda events, *, days, today: list(bodies))


LAST = MONDAY - dt.timedelta(days=7)
NEXT = MONDAY + dt.timedelta(days=7)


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


def test_a_second_run_the_same_monday_sends_nothing(cfg, wired, monkeypatch, capsys):
    calls = _sending(monkeypatch, _ok(802))
    _event(wired)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK
    before = len(calls)
    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK

    assert len(calls) == before
    assert "already posted the month ahead" in capsys.readouterr().out
    assert len(_rows(wired)) == 1


def test_an_unchanged_roundup_is_kept_and_rekeyed(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch, _ok(801), _ok(801), _bad("message is not modified"))
    _event(wired)
    cli.cmd_post_month(cfg, _args())

    assert cli.cmd_post_month(cfg, _args(week=NEXT.isoformat())) == cli.EXIT_OK

    assert _methods(calls)[2:] == ["editMessageText"]
    [row] = _rows(wired)
    assert (row.post_day, row.message_id, row.edited_at) == (NEXT, 801, None)
    assert row.pinned_at is not None


@pytest.mark.parametrize("change", ["added", "dropped"])
def test_a_changed_roundup_is_edited_in_place(cfg, wired, monkeypatch, change):
    calls = _sending(monkeypatch, _ok(801), _ok(801), _ok(801))
    _event(wired, name="Kept Cup")
    if change == "dropped":
        _event(wired, name="Other Cup", start_date=dt.date(2026, 9, 2))
    cli.cmd_post_month(cfg, _args())
    if change == "added":
        _event(wired, name="Other Cup", start_date=dt.date(2026, 10, 5))

    assert cli.cmd_post_month(cfg, _args(week=NEXT.isoformat())) == cli.EXIT_OK

    assert _methods(calls)[2:] == ["editMessageText"]
    [row] = _rows(wired)
    assert ("Other Cup" in row.body) is (change == "added")
    assert (row.post_day, row.message_id) == (NEXT, 801)
    assert row.edited_at is not None and row.pinned_at is not None


@pytest.mark.parametrize(
    "below",
    [
        {"kind": "weekly", "post_day": LAST},
        {"kind": "daily", "post_day": LAST},
        {"kind": "text"},
        {"kind": "daily", "status": "superseded",
         "kept_at": dt.datetime(2026, 8, 25, tzinfo=dt.timezone.utc)},
    ],
)
def test_a_roundup_with_a_post_below_it_is_unpinned_and_left(
    cfg, wired, monkeypatch, below
):
    calls = _sending(monkeypatch, _ok(803))
    old = _stale(wired, post_day=LAST, message_id=799)
    _post(wired, message_id=800, **below)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK

    assert _methods(calls) == ["sendMessage", "pinChatMessage", "unpinChatMessage"]
    assert calls[-1]["payload"]["message_id"] == 799
    assert (old.status, old.post_day, old.body) == ("sent", LAST, "last week")
    assert old.pinned_at is None


@pytest.mark.parametrize(
    "below",
    [
        {"kind": "weekly", "status": "superseded"},
        {"kind": "weekly", "status": "failed", "message_id": None},
        {"kind": "weekly", "chat_id": "@elsewhere"},
    ],
)
def test_a_row_with_no_message_in_this_channel_is_not_the_last_post(
    cfg, wired, monkeypatch, below
):
    calls = _sending(monkeypatch)
    _stale(wired, post_day=LAST, message_id=799)
    _post(wired, **{"message_id": 800, **below})
    _event(wired)

    cli.cmd_post_month(cfg, _args())

    assert _methods(calls) == ["editMessageText"]


def test_a_kept_roundup_is_not_posted_again_below_the_weekly(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch, _bad("message is not modified"))
    _stale(wired, post_day=LAST, message_id=799)
    _event(wired)
    cli.cmd_post_month(cfg, _args())
    _post(wired, kind="weekly", post_day=MONDAY, message_id=800)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK

    assert _methods(calls) == ["editMessageText"]


def test_a_roundup_deleted_by_hand_is_posted_anew(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch, _bad("message to edit not found"), _ok(803))
    old = _stale(wired, post_day=LAST, message_id=799)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK

    assert _methods(calls) == ["editMessageText", "sendMessage", "pinChatMessage"]
    assert old.status == "superseded" and old.pinned_at is None
    assert _rows(wired)[-1].post_day == MONDAY


def test_any_other_refusal_posts_nothing(cfg, wired, monkeypatch, capsys):
    calls = _sending(monkeypatch, _bad("chat not found"))
    old = _stale(wired, post_day=LAST, message_id=799)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_FAILED

    assert _methods(calls) == ["editMessageText"]
    assert (old.status, old.post_day) == ("sent", LAST)
    assert "chat not found" in old.error
    assert "nothing posted" in capsys.readouterr().out


def _two_parts(session):
    return [
        _post(session, kind="monthly", post_day=LAST, message_id=700 + part, part=part)
        for part in (1, 2)
    ]


def test_every_part_is_edited_when_the_count_matches(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch)
    rows = _two_parts(wired)
    _event(wired)
    _parts(monkeypatch, "one", "two")

    cli.cmd_post_month(cfg, _args(pin=False))

    assert _methods(calls) == ["editMessageText"] * 2
    assert [(row.body, row.post_day) for row in rows] == [("one", MONDAY), ("two", MONDAY)]


@pytest.mark.parametrize("bodies", [["one"], ["one", "two", "three"]])
def test_another_number_of_parts_is_a_new_roundup(cfg, wired, monkeypatch, bodies):
    calls = _sending(monkeypatch, *[_ok(900 + i) for i in range(len(bodies))])
    rows = _two_parts(wired)
    _event(wired)
    _parts(monkeypatch, *bodies)

    cli.cmd_post_month(cfg, _args(pin=False))

    assert _methods(calls) == ["sendMessage"] * len(bodies)
    assert all(row.status == "sent" and row.post_day == LAST for row in rows)


def test_one_missing_part_is_a_new_roundup(cfg, wired, monkeypatch):
    calls = _sending(
        monkeypatch, _ok(701), _bad("message to edit not found"), _ok(901), _ok(902)
    )
    rows = _two_parts(wired)
    _event(wired)
    _parts(monkeypatch, "one", "two")

    cli.cmd_post_month(cfg, _args(pin=False))

    assert _methods(calls) == ["editMessageText"] * 2 + ["sendMessage"] * 2
    assert [row.status for row in rows] == ["sent", "superseded"]
    assert rows[0].post_day == LAST


def test_a_failed_second_part_leaves_the_week_open(cfg, wired, monkeypatch):
    _sending(monkeypatch, _ok(701), _bad("chat not found"))
    rows = _two_parts(wired)
    _event(wired)
    _parts(monkeypatch, "one", "two")

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_FAILED

    assert {row.post_day for row in rows} == {LAST}
    assert rows[0].body == "one", "what the channel now shows"


def test_force_edits_a_roundup_too_old_to_delete(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch)
    _stale(wired, post_day=MONDAY, message_id=799)
    _post(wired, kind="weekly", post_day=MONDAY, message_id=800)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args(force=True)) == cli.EXIT_OK

    assert _methods(calls) == ["editMessageText"]


def test_force_deletes_and_resends_a_fresh_roundup(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch, _ok(1), _ok(801))
    fresh = _stale(wired, post_day=MONDAY, message_id=799)
    fresh.sent_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=47)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args(force=True)) == cli.EXIT_OK

    assert _methods(calls)[:3] == ["deleteMessage", "sendMessage", "pinChatMessage"]


def test_force_refuses_an_old_roundup_with_other_parts(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch)
    _stale(wired, post_day=MONDAY, message_id=799)
    _event(wired)
    _parts(monkeypatch, "one", "two")

    assert cli.cmd_post_month(cfg, _args(force=True)) == cli.EXIT_FAILED
    assert calls == []


def test_force_does_not_collide_with_the_parts_that_are_left(cfg, wired, monkeypatch, capsys):
    calls = _sending(monkeypatch, _ok(701), _bad("message to edit not found"))
    for row in _two_parts(wired):
        row.post_day = MONDAY
        row.sent_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=5)
    _event(wired)
    _parts(monkeypatch, "one", "two")

    assert cli.cmd_post_month(cfg, _args(force=True)) == cli.EXIT_FAILED
    assert "too old to delete" in capsys.readouterr().out
    assert "sendMessage" not in _methods(calls)


def test_an_earlier_week_is_refused(cfg, wired, monkeypatch, capsys):
    calls = _sending(monkeypatch)
    row = _stale(wired, post_day=NEXT, message_id=799)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_FAILED

    assert calls == []
    assert row.post_day == NEXT
    assert "newer roundup" in capsys.readouterr().out


def test_an_edited_roundup_that_lost_its_pin_is_pinned(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch)
    _stale(wired, post_day=LAST, message_id=799).pinned_at = None
    _event(wired)

    cli.cmd_post_month(cfg, _args())

    assert _methods(calls) == ["editMessageText", "pinChatMessage"]


def test_a_failed_pin_leaves_the_old_one_pinned(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch, _ok(803), _bad("not enough rights"))
    old = _stale(wired, post_day=LAST, message_id=799)
    _post(wired, kind="weekly", post_day=LAST, message_id=800)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args()) == cli.EXIT_OK

    assert _methods(calls) == ["sendMessage", "pinChatMessage"]
    assert old.pinned_at is not None


@pytest.mark.parametrize(
    "state, line",
    [
        ("last", "would edit message 799"),
        ("buried", "would send a new roundup"),
        ("current", "would do nothing: already posted as message 799"),
        ("newer", "would refuse"),
    ],
)
def test_a_dry_run_says_what_would_happen(cfg, wired, monkeypatch, capsys, state, line):
    calls = _sending(monkeypatch)
    day = {"current": MONDAY, "newer": NEXT}.get(state, LAST)
    _stale(wired, post_day=day, message_id=799)
    if state == "buried":
        _post(wired, kind="weekly", post_day=LAST, message_id=800)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args(dry_run=True)) == cli.EXIT_OK

    assert calls == []
    assert line in capsys.readouterr().out


def test_an_old_roundup_left_beside_the_new_one_is_not_drift():
    now = dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)
    sent = now - dt.timedelta(days=1)
    rows = [
        TelegramPost(
            chat_id="@chan", kind="monthly", status="sent", message_id=message_id,
            body=body, content_hash=body, post_day=day, part=1, sent_at=sent,
        )
        for message_id, body, day in ((1, "old", LAST), (2, "new", MONDAY))
    ]
    preview = [feed.FeedPost(row.message_id, sent, row.body) for row in rows]

    assert feed.checks(preview, rows, now=now, since=now - dt.timedelta(days=7)) == []


def test_a_half_sent_roundup_neither_pins_nor_retires(cfg, wired, monkeypatch):
    """An incomplete post at the top of the channel is worse than last week's
    complete one, and taking last week's down for it is worse again."""
    calls = _sending(monkeypatch, _ok(805), _refused())
    last_week = _stale(wired, post_day=dt.date(2026, 8, 24), message_id=798)
    _post(wired, kind="weekly", post_day=LAST, message_id=799)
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


def test_no_pin_still_unpins_the_previous_roundup(cfg, wired, monkeypatch):
    calls = _sending(monkeypatch, _ok(806))
    last_week = _stale(wired, post_day=LAST, message_id=796)
    _post(wired, kind="weekly", post_day=LAST, message_id=797)
    _event(wired)

    assert cli.cmd_post_month(cfg, _args(pin=False)) == cli.EXIT_OK

    assert _methods(calls) == ["sendMessage", "unpinChatMessage"]
    assert last_week.status == "sent" and last_week.pinned_at is None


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
