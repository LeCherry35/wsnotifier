"""Publishing tests: the record-then-send ordering, and the no-double-post index.

Runs against a real Postgres via the `session` fixture, because the guarantee
being tested is a partial unique index and not a Python `if`.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from wsnotifier import publish, telegram
from wsnotifier.config import Config, ConfigError
from wsnotifier.models import Event, Report, TelegramPost


def _cfg(**overrides) -> Config:
    fields = dict(
        database_url="postgresql+psycopg://unused",
        lookahead_days=28,
        run_timeout_seconds=1800,
        claude_bin="claude",
        project_dir=Path("."),
        work_dir=Path("."),
        telegram_bot_token="TOKEN",
        telegram_chat_id="@chan",
    )
    fields.update(overrides)
    return Config(**fields)


def _report(session) -> Report:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    return report


def _event(session, **overrides) -> Event:
    report = _report(session)
    fields = {
        "name": "Test Cup",
        "name_en": None,
        "level": "local",
        "start_date": dt.date(2026, 9, 1),
        "end_date": None,
        "date_confidence": "confirmed",
        "country": "Poland",
        "city": "Gdynia",
        "venue": None,
        "organizer": None,
        "sanctioning_body": None,
        "registration_deadline": None,
        "registration_url": None,
        "categories": [],
        "source_url": "https://example.org/test-cup",
        "livestream_url": None,
        "notes": None,
        "wakesurf_only": True,
    }
    fields.update(overrides)
    event = Event(**fields, first_seen_report_id=report.id)
    session.add(event)
    session.flush()
    return event


def _sending(monkeypatch, *responses):
    """Stub the network seam; return the list of calls actually made."""
    calls: list[dict] = []
    queue = list(responses)

    def fake_read(token, method, payload, *, timeout):
        calls.append({"method": method, "payload": payload})
        return queue.pop(0)

    monkeypatch.setattr(telegram, "_read", fake_read)
    return calls


def _ok(message_id: int) -> tuple[int, str]:
    return 200, json.dumps({"ok": True, "result": {"message_id": message_id}})


def _refused() -> tuple[int, str]:
    return 400, json.dumps({"ok": False, "description": "Bad Request: chat not found"})


def _rows(session) -> list[TelegramPost]:
    return list(session.scalars(select(TelegramPost).order_by(TelegramPost.id)))


def test_a_sent_message_leaves_one_row_carrying_its_message_id(session, monkeypatch):
    _sending(monkeypatch, _ok(555))

    post = publish.send_text(session, _cfg(), "hello")

    assert post.status == "sent"
    assert post.message_id == 555
    assert post.chat_id == "@chan"
    assert post.kind == "text"
    assert post.body == "hello"
    assert post.sent_at is not None
    assert len(_rows(session)) == 1


def test_a_failed_send_still_leaves_its_row(session, monkeypatch):
    """The point of writing before sending.

    The row is committed before the API call, so a send that fails - or a process
    that dies mid-call - leaves a record to answer questions from, instead of a
    message that may or may not be live in the channel with nothing to show for it.
    """
    _sending(monkeypatch, _refused())

    with pytest.raises(telegram.TelegramError):
        publish.send_text(session, _cfg(), "hello")

    rows = _rows(session)
    assert len(rows) == 1
    assert rows[0].status == "failed"
    assert rows[0].message_id is None
    assert "chat not found" in rows[0].error


def test_publishing_an_event_records_the_event_id(session, monkeypatch):
    _sending(monkeypatch, _ok(1))
    event = _event(session)

    post, was_new = publish.publish_event(session, _cfg(), event.id)

    assert was_new is True
    assert post.kind == "event"
    assert post.event_id == event.id
    assert "Test Cup" in post.body


def test_publishing_the_same_event_twice_sends_once(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(1))
    event = _event(session)

    first, was_new_first = publish.publish_event(session, _cfg(), event.id)
    second, was_new_second = publish.publish_event(session, _cfg(), event.id)

    assert was_new_first is True
    assert was_new_second is False
    assert second.id == first.id
    assert second.message_id == 1
    # The second call never reached the network at all.
    assert len(calls) == 1
    assert len(_rows(session)) == 1


def test_the_database_refuses_a_second_live_post_for_one_event(session, monkeypatch):
    """The guarantee is the partial unique index, not the Python check above it."""
    _sending(monkeypatch, _ok(1))
    event = _event(session)
    publish.publish_event(session, _cfg(), event.id)

    session.add(
        TelegramPost(
            chat_id="@chan",
            kind="event",
            status="sending",
            event_id=event.id,
            body="a second one",
            content_hash="x" * 64,
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_a_failed_post_does_not_block_a_retry(session, monkeypatch):
    """A failure is not a publication, so the index has to ignore it."""
    _sending(monkeypatch, _refused(), _ok(77))
    event = _event(session)

    with pytest.raises(telegram.TelegramError):
        publish.publish_event(session, _cfg(), event.id)

    post, was_new = publish.publish_event(session, _cfg(), event.id)

    assert was_new is True
    assert post.status == "sent"
    assert post.message_id == 77
    statuses = sorted(row.status for row in _rows(session))
    assert statuses == ["failed", "sent"]


def test_the_same_event_can_go_to_a_second_channel(session, monkeypatch):
    """Per (chat, event), so a test channel is never blocked by the real one."""
    _sending(monkeypatch, _ok(1), _ok(2))
    event = _event(session)

    publish.publish_event(session, _cfg(), event.id)
    post, was_new = publish.publish_event(session, _cfg(), event.id, chat_id="@other")

    assert was_new is True
    assert post.chat_id == "@other"
    assert len(_rows(session)) == 2


def test_ad_hoc_text_posts_are_not_deduplicated(session, monkeypatch):
    """Only events publish once; sending the same text twice is legitimate."""
    _sending(monkeypatch, _ok(1), _ok(2))

    publish.send_text(session, _cfg(), "ping")
    publish.send_text(session, _cfg(), "ping")

    assert len(_rows(session)) == 2


def test_an_unknown_event_id_is_reported_not_posted(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(1))

    with pytest.raises(publish.PublishError, match="no event with id"):
        publish.publish_event(session, _cfg(), uuid.uuid4())
    assert calls == []
    assert _rows(session) == []


def test_a_malformed_event_id_is_reported(session):
    with pytest.raises(publish.PublishError, match="not a valid event id"):
        publish.publish_event(session, _cfg(), "not-a-uuid")


def test_posting_without_a_configured_bot_is_a_config_error(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(1))

    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        publish.send_text(session, _cfg(telegram_bot_token=None), "hello")
    assert calls == []
    assert _rows(session) == []


def test_already_posted_ignores_failures(session, monkeypatch):
    _sending(monkeypatch, _refused())
    event = _event(session)

    with pytest.raises(telegram.TelegramError):
        publish.publish_event(session, _cfg(), event.id)

    assert publish.already_posted(session, "@chan", event.id) is None


def test_losing_the_race_to_publish_is_reported_not_a_traceback(session, monkeypatch):
    """The reserve commit can lose to a concurrent publisher. The index says so."""
    calls = _sending(monkeypatch, _ok(1))
    event = _event(session)
    session.add(
        TelegramPost(
            chat_id="@chan",
            kind="event",
            status="sent",
            event_id=event.id,
            message_id=5,
            body="already out",
            content_hash="y" * 64,
        )
    )
    session.commit()

    with pytest.raises(publish.PublishError, match="concurrently"):
        publish.send_text(
            session, _cfg(), "a racing post", kind="event", event_id=event.id
        )

    assert calls == []
    assert len(_rows(session)) == 1


# --- livestream posts -----------------------------------------------------


def _live_check(event, **overrides) -> dict:
    record = {
        "id": str(event.id),
        "name": event.name,
        "stream_status": "confirmed",
        "stored_url_status": "absent",
        "links": [
            {
                "url": "https://youtube.com/watch?v=abc",
                "kind": "event_stream",
                "platform": "youtube",
                "label": "Finals",
                "starts_at": None,
                "evidence": "the page carries the player",
            }
        ],
        "pages_checked": ["https://example.org/test-cup"],
        "note": None,
    }
    record.update(overrides)
    return record


def test_a_livestream_post_is_recorded_under_its_own_kind(session, monkeypatch):
    event = _event(session)
    _sending(monkeypatch, _ok(900))

    post, was_new = publish.publish_livestream(
        session, _cfg(), event.id, _live_check(event)
    )

    assert was_new is True
    assert post.kind == "livestream"
    assert post.event_id == event.id
    assert post.status == "sent"
    assert "Streaming now" in post.body


def test_the_same_event_can_carry_an_announcement_and_a_livestream_post(
    session, monkeypatch
):
    """The reason `kind` is in the unique index.

    Keyed on (chat_id, event_id) alone, announcing an event would permanently
    block its livestream notice - which is exactly the pair of posts one event
    is supposed to get.
    """
    event = _event(session)
    _sending(monkeypatch, _ok(901), _ok(902))

    announcement, first = publish.publish_event(session, _cfg(), event.id)
    livestream, second = publish.publish_livestream(
        session, _cfg(), event.id, _live_check(event)
    )

    assert (first, second) == (True, True)
    assert announcement.message_id != livestream.message_id
    assert {row.kind for row in _rows(session)} == {"event", "livestream"}


def test_a_second_livestream_post_for_one_event_is_a_no_op(session, monkeypatch):
    """Multi-day events come back running on two or three consecutive days."""
    event = _event(session)
    calls = _sending(monkeypatch, _ok(903))

    first, was_new = publish.publish_livestream(
        session, _cfg(), event.id, _live_check(event)
    )
    again, was_new_again = publish.publish_livestream(
        session, _cfg(), event.id, _live_check(event)
    )

    assert (was_new, was_new_again) == (True, False)
    assert again.id == first.id
    assert len(calls) == 1, "the second day must not send a second message"
    assert len(_rows(session)) == 1


def test_the_index_refuses_a_duplicate_livestream_row(session):
    """The guarantee is Postgres', not the `already_posted` lookup's."""
    event = _event(session)
    for _ in range(2):
        session.add(
            TelegramPost(
                chat_id="@chan",
                kind="livestream",
                status="sent",
                event_id=event.id,
                body="x",
                content_hash="h",
            )
        )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_a_failed_livestream_post_leaves_the_slot_open_for_a_retry(session, monkeypatch):
    event = _event(session)
    _sending(monkeypatch, _refused(), _ok(904))

    with pytest.raises(telegram.TelegramError):
        publish.publish_livestream(session, _cfg(), event.id, _live_check(event))

    retried, was_new = publish.publish_livestream(
        session, _cfg(), event.id, _live_check(event)
    )
    assert was_new is True
    assert retried.status == "sent"
    assert {row.status for row in _rows(session)} == {"failed", "sent"}
