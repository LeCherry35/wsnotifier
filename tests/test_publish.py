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

from wsnotifier import publish, render, streams, telegram
from wsnotifier import timecodes as timecodes_mod
from wsnotifier.config import Config, ConfigError
from wsnotifier.models import Event, EventStream, Report, StreamTimecode, TelegramPost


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
        # Off unless a test is about comments: on, every event post is followed
        # by a getUpdates drain, and every stubbed call queue here would have to
        # account for a poll that has nothing to do with what it is testing.
        telegram_comments=False,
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
        "participants_url": None,
        "judges_url": None,
        "categories": [],
        "source_url": "https://example.org/test-cup",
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


#: The channel's linked discussion group, where comments live.
GROUP = "-1001999"


def _ok(message_id: int) -> tuple[int, str]:
    return 200, json.dumps({"ok": True, "result": {"message_id": message_id}})


def _no_updates() -> tuple[int, str]:
    """A getUpdates round that came back with nothing."""
    return 200, json.dumps({"ok": True, "result": []})


def _updates(*updates) -> tuple[int, str]:
    return 200, json.dumps({"ok": True, "result": list(updates)})


def _auto_forward(update_id: int, origin: int, message_id: int, *, channel="chan"):
    """Telegram copying a channel post into the linked discussion group.

    `is_automatic_forward` is what distinguishes it from someone forwarding the
    post by hand, and only this one is a comment thread's root.
    """
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "chat": {"id": int(GROUP), "type": "supergroup"},
            "is_automatic_forward": True,
            "forward_origin": {
                "type": "channel",
                "chat": {"id": -1001000, "username": channel, "type": "channel"},
                "message_id": origin,
            },
        },
    }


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


def test_an_event_post_previews_its_source_page(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(1))
    event = _event(session)

    publish.publish_event(session, _cfg(), event.id)

    assert calls[0]["payload"]["link_preview_options"] == {
        "url": "https://example.org/test-cup",
        "show_above_text": False,
    }


def test_an_event_without_a_source_page_keeps_previews_off(session, monkeypatch):
    """Empty rather than null: `events.source_url` is NOT NULL and the research
    schema calls it REQUIRED, so a blank is the only "no source page" a stored
    event can have - which is the case `_preview_url`'s `or ""` guards."""
    calls = _sending(monkeypatch, _ok(1))
    event = _event(session, source_url="")

    publish.publish_event(session, _cfg(), event.id)

    assert calls[0]["payload"]["link_preview_options"] == {"is_disabled": True}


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


def test_forcing_deletes_the_old_message_and_sends_a_new_one(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(1), _ok(2), _ok(2))
    event = _event(session)

    first, _ = publish.publish_event(session, _cfg(), event.id)
    second, was_new = publish.publish_event(session, _cfg(), event.id, force=True)

    assert was_new is True
    assert second.id != first.id
    assert second.message_id == 2
    assert [call["method"] for call in calls] == [
        "sendMessage",
        "deleteMessage",
        "sendMessage",
    ]
    assert calls[1]["payload"] == {"chat_id": "@chan", "message_id": 1}


def test_the_replaced_row_is_kept_as_superseded(session, monkeypatch):
    """History, not a hole: the row records a message that was once live."""
    _sending(monkeypatch, _ok(1), _ok(2), _ok(2))
    event = _event(session)

    publish.publish_event(session, _cfg(), event.id)
    publish.publish_event(session, _cfg(), event.id, force=True)

    assert [row.status for row in _rows(session)] == ["superseded", "sent"]
    live = publish.already_posted(session, "@chan", event.id)
    assert live is not None
    assert live.message_id == 2


def test_a_message_telegram_has_already_lost_does_not_block_the_repost(
    session, monkeypatch
):
    _sending(
        monkeypatch,
        _ok(1),
        (
            400,
            json.dumps(
                {"ok": False, "description": "Bad Request: message to delete not found"}
            ),
        ),
        _ok(2),
    )
    event = _event(session)

    publish.publish_event(session, _cfg(), event.id)
    post, was_new = publish.publish_event(session, _cfg(), event.id, force=True)

    assert was_new is True
    assert post.message_id == 2


def test_a_refused_delete_leaves_the_old_post_untouched(session, monkeypatch):
    """If the message is still live, its row must keep describing it."""
    calls = _sending(monkeypatch, _ok(1), _refused())
    event = _event(session)

    publish.publish_event(session, _cfg(), event.id)
    with pytest.raises(telegram.TelegramError):
        publish.publish_event(session, _cfg(), event.id, force=True)

    rows = _rows(session)
    assert len(rows) == 1
    assert rows[0].status == "sent"
    assert rows[0].message_id == 1
    assert [call["method"] for call in calls] == ["sendMessage", "deleteMessage"]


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


# --- the recency window ---------------------------------------------------


def _seen_at(session, event, when: dt.datetime) -> None:
    event.first_seen_at = when
    session.flush()


def test_the_window_selects_only_events_seen_inside_it(session):
    now = dt.datetime.now(dt.timezone.utc)
    fresh = _event(session, name="Fresh Cup")
    stale = _event(session, name="Stale Cup")
    _seen_at(session, fresh, now - dt.timedelta(hours=2))
    _seen_at(session, stale, now - dt.timedelta(hours=30))

    names = [e.name for e in publish.select_recent_events(session, 24, now=now)]

    assert names == ["Fresh Cup"]


def test_the_furthest_off_competition_is_posted_first(session):
    """So the soonest one ends up at the foot of the channel.

    Posting order is the reverse of reading order: Telegram appends, so whatever
    goes out last is what a reader scrolling to the end sees.
    """
    now = dt.datetime.now(dt.timezone.utc)
    soon = _event(session, name="Soon Cup", start_date=dt.date(2026, 9, 1))
    later = _event(session, name="Later Cup", start_date=dt.date(2026, 11, 1))
    _seen_at(session, soon, now - dt.timedelta(hours=5))
    _seen_at(session, later, now - dt.timedelta(hours=1))

    names = [e.name for e in publish.select_recent_events(session, 24, now=now)]

    assert names == ["Later Cup", "Soon Cup"]


def test_events_on_the_same_date_keep_sighting_order(session):
    now = dt.datetime.now(dt.timezone.utc)
    second = _event(session, name="Second Cup")
    first = _event(session, name="First Cup")
    _seen_at(session, second, now - dt.timedelta(hours=1))
    _seen_at(session, first, now - dt.timedelta(hours=5))

    names = [e.name for e in publish.select_recent_events(session, 24, now=now)]

    assert names == ["First Cup", "Second Cup"]


def test_a_non_positive_window_is_refused(session):
    with pytest.raises(publish.PublishError, match="must be positive"):
        publish.select_recent_events(session, 0)


def test_republishing_the_window_sends_nothing_twice(session, monkeypatch):
    """What makes a scheduled `post-new` safe to run after every pipeline pass."""
    now = dt.datetime.now(dt.timezone.utc)
    event = _event(session)
    _seen_at(session, event, now - dt.timedelta(hours=1))
    calls = _sending(monkeypatch, _ok(31))

    for _ in range(2):
        for candidate in publish.select_recent_events(session, 24, now=now):
            publish.publish_event(session, _cfg(), candidate.id)

    assert len(calls) == 1
    assert len(_rows(session)) == 1


# --- the day-of post ------------------------------------------------------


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
                "day_number": None,
                "starts_at": None,
                "evidence": "the page carries the player",
            }
        ],
        "pages_checked": ["https://example.org/test-cup"],
        "note": None,
    }
    record.update(overrides)
    return record


def _three_day(session, **overrides) -> Event:
    return _event(
        session,
        start_date=dt.date(2026, 9, 1),
        end_date=dt.date(2026, 9, 3),
        **overrides,
    )


def test_a_day_post_is_recorded_under_its_kind_and_its_day(session, monkeypatch):
    event = _three_day(session)
    _sending(monkeypatch, _ok(900))

    post, was_new = publish.publish_day(
        session, _cfg(), event.id, day=dt.date(2026, 9, 2)
    )

    assert was_new is True
    assert post.kind == "daily"
    assert post.event_id == event.id
    assert post.post_day == dt.date(2026, 9, 2)
    assert "Day 2 of 3" in post.body


def test_a_second_pass_on_the_same_day_sends_nothing(session, monkeypatch):
    """What makes a daily cron safe to run on every tick."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(901))
    day = dt.date(2026, 9, 2)

    first, was_new = publish.publish_day(session, _cfg(), event.id, day=day)
    again, was_new_again = publish.publish_day(session, _cfg(), event.id, day=day)

    assert (was_new, was_new_again) == (True, False)
    assert again.id == first.id
    assert len(calls) == 1
    assert len(_rows(session)) == 1


def test_a_whole_run_earns_one_post(session, monkeypatch):
    """The reason post_day is no longer in the index: three days, one message.

    A three-day championship used to put three posts in the channel, each
    showing one day and forgetting the two before it. `publish_day` sends the
    one; moving it on to day 2 is `update_day`'s business.
    """
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(902), _ok(903), _ok(904))

    for offset in range(3):
        publish.publish_day(
            session, _cfg(), event.id, day=dt.date(2026, 9, 1) + dt.timedelta(days=offset)
        )

    assert len(calls) == 1
    assert [row.post_day for row in _rows(session)] == [dt.date(2026, 9, 1)]


# --- update_day: the retry ladder's way of correcting a post ---------------
#
# `publish_day` is deliberately a no-op the second time and `force` is a blanket
# replace. Neither answers "the 15:00 check finally found the stream, so that one
# post is now wrong". `content_hash` is what tells the two cases apart.

#: The middle day of `_three_day()`, in the morning.
DAY_TWO_MORNING = dt.datetime(2026, 9, 2, 9, 0, tzinfo=dt.timezone.utc)


def _stored(session, event, check: dict, *, day: dt.date, now: dt.datetime) -> list:
    """Store `check` the way `live` does, and return the event's rows.

    The only way a check reaches a post: `post-today` renders `event_streams`
    and nothing else.
    """
    streams.record_check(session, [event], {"checked": [check]}, day=day, now=now)
    session.flush()
    return streams.select_for_events(session, [event.id]).get(event.id, [])


def _found(event) -> dict:
    """A livestream-check entry that did find a stream."""
    return {
        "id": str(event.id),
        "name": event.name,
        "platforms_used": [],
        "stream_status": "confirmed",
        "stored_url_status": "absent",
        "links": [
            {
                "url": "https://youtube.com/watch?v=abc",
                "kind": "event_stream",
                "platform": "youtube",
                "title": "Test Cup - Dia 2",
                "title_en": "Test Cup - Day 2",
                "label": None,
                "day_number": None,
                "starts_at": None,
                "evidence": "linked from the event page",
            }
        ],
        "pages_checked": [event.source_url],
        "note": None,
    }


def test_refreshing_an_unchanged_post_sends_nothing(session, monkeypatch):
    """The overwhelmingly common tick. It must cost the channel nothing."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(910))
    day = dt.date(2026, 9, 2)

    publish.publish_day(session, _cfg(), event.id, day=day)
    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=day, now=DAY_TWO_MORNING
    )

    assert outcome == "unchanged"
    assert post.message_id == 910
    assert len(calls) == 1, "no second send"
    assert len(_rows(session)) == 1


def test_a_stream_found_later_is_edited_into_the_days_post(session, monkeypatch):
    """The morning post goes out, the afternoon edit carries the link - silently."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(911), _ok(True))
    day = dt.date(2026, 9, 2)

    first, _ = publish.publish_day(session, _cfg(), event.id, day=day)
    assert "youtube.com" not in first.body
    assert first.edited_at is None

    rows = _stored(session, event, _found(event), day=day, now=DAY_TWO_MORNING)
    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=day, streams=rows, now=DAY_TWO_MORNING
    )

    assert outcome == "edited"
    assert post.id == first.id
    assert post.edited_at is not None, "the review counts an edit as a change"
    assert "youtube.com/watch?v=abc" in post.body
    # Named by its own title, the English after it.
    assert ">Test Cup - Dia 2</a> (Test Cup - Day 2)" in post.body
    assert [c["method"] for c in calls] == ["sendMessage", "editMessageText"]
    assert len(_rows(session)) == 1


def test_refreshing_a_day_with_no_post_yet_sends_one(session, monkeypatch):
    """A morning send that failed heals on the next tick instead of staying silent."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(913))

    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=dt.date(2026, 9, 2), now=DAY_TWO_MORNING
    )

    assert outcome == "sent"
    assert post.message_id == 913
    assert len(calls) == 1


def test_a_refresh_that_changed_nothing_leaves_one_live_row(session, monkeypatch):
    """Two refreshes after a real change still leave exactly one live post."""
    event = _three_day(session)
    _sending(monkeypatch, _ok(914), _ok(True))
    day = dt.date(2026, 9, 2)
    publish.publish_day(session, _cfg(), event.id, day=day)
    rows = _stored(session, event, _found(event), day=day, now=DAY_TWO_MORNING)
    publish.update_day(
        session, _cfg(), event.id, day=day, streams=rows, now=DAY_TWO_MORNING
    )
    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=day, streams=rows, now=DAY_TWO_MORNING
    )

    assert outcome == "unchanged"
    assert post.message_id == 914
    live = [row for row in _rows(session) if row.status == "sent"]
    assert len(live) == 1


def test_the_index_refuses_a_second_row_for_the_same_event_and_day(session):
    """The guarantee is Postgres', not the already_posted lookup's."""
    event = _three_day(session)
    for _ in range(2):
        session.add(
            TelegramPost(
                chat_id="@chan",
                kind="daily",
                status="sent",
                event_id=event.id,
                post_day=dt.date(2026, 9, 2),
                body="x",
                content_hash="h",
            )
        )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_an_announcement_does_not_block_the_day_post(session, monkeypatch):
    """post_day IS NULL is what keeps the two indexes from colliding."""
    event = _three_day(session)
    _sending(monkeypatch, _ok(905), _ok(906))

    publish.publish_event(session, _cfg(), event.id)
    post, was_new = publish.publish_day(
        session, _cfg(), event.id, day=dt.date(2026, 9, 1)
    )

    assert was_new is True
    assert {row.kind for row in _rows(session)} == {"event", "daily"}


def test_the_days_stream_check_reaches_the_post(session, monkeypatch):
    event = _three_day(session)
    _sending(monkeypatch, _ok(907))

    day = dt.date(2026, 9, 2)
    rows = _stored(session, event, _live_check(event), day=day, now=DAY_TWO_MORNING)
    post, _ = publish.publish_day(session, _cfg(), event.id, day=day, streams=rows)

    assert "watch?v=abc" in post.body


def test_a_failed_day_post_leaves_the_slot_open_for_a_retry(session, monkeypatch):
    event = _three_day(session)
    _sending(monkeypatch, _refused(), _ok(908))
    day = dt.date(2026, 9, 2)

    with pytest.raises(telegram.TelegramError):
        publish.publish_day(session, _cfg(), event.id, day=day)

    retried, was_new = publish.publish_day(session, _cfg(), event.id, day=day)
    assert was_new is True
    assert retried.status == "sent"


def test_events_running_on_a_day_include_the_middle_of_a_run(session):
    _three_day(session, name="Running Cup")
    _event(session, name="Other Cup", start_date=dt.date(2026, 9, 10))

    events = publish.select_events_on(session, dt.date(2026, 9, 2))

    assert [e.name for e in events] == ["Running Cup"]


def test_a_finished_run_is_out_of_the_answer_the_next_day(session):
    """A finished run is not today's news."""
    _event(session, name="One Day Cup", start_date=dt.date(2026, 9, 1), end_date=None)

    assert publish.select_events_on(session, dt.date(2026, 9, 2)) == []


def test_the_settle_window_keeps_a_finished_run_in_reach(session):
    """`settle` is what lets the refresh turn a post final the day after.

    A one-day event storing no `end_date` is the shape to watch: the bound is
    `coalesce(end_date, start_date)`, so the run ends the day it starts.
    """
    _event(session, name="One Day Cup", start_date=dt.date(2026, 9, 1), end_date=None)

    events = publish.select_events_on(session, dt.date(2026, 9, 2), settle=1)

    assert [e.name for e in events] == ["One Day Cup"]


def test_the_settle_window_still_lets_go(session):
    """A grace period, not a retention policy: two days on is out of reach."""
    _event(session, name="One Day Cup", start_date=dt.date(2026, 9, 1), end_date=None)

    assert publish.select_events_on(session, dt.date(2026, 9, 3), settle=1) == []


def test_the_settle_window_does_not_reach_forwards(session):
    """It relaxes the end bound only. An event that has not begun is not today's."""
    _event(session, name="Later Cup", start_date=dt.date(2026, 9, 10))

    assert publish.select_events_on(session, dt.date(2026, 9, 2), settle=1) == []


def test_the_last_day_of_a_run_falls_back_to_its_start(session):
    one_day = _event(session, name="One Day Cup", start_date=dt.date(2026, 9, 1))
    three_day = _three_day(session, name="Running Cup")

    assert publish.last_day_of(one_day) == dt.date(2026, 9, 1)
    assert publish.last_day_of(three_day) == three_day.end_date


# --- the weekly roundup ---------------------------------------------------


def test_the_week_runs_monday_to_sunday():
    for day in ("2026-08-24", "2026-08-27", "2026-08-30"):
        monday, sunday = publish.week_bounds(dt.date.fromisoformat(day))
        assert (monday, sunday) == (dt.date(2026, 8, 24), dt.date(2026, 8, 30))


def test_the_week_selects_everything_on_the_water(session):
    """Carry-overs included: a championship in progress is part of this week."""
    _event(
        session,
        name="Carry Over",
        start_date=dt.date(2026, 8, 20),
        end_date=dt.date(2026, 8, 25),
    )
    _event(session, name="Starts Friday", start_date=dt.date(2026, 8, 28))
    _event(session, name="Next Month", start_date=dt.date(2026, 9, 20))

    events, monday = publish.select_week_events(session, today=dt.date(2026, 8, 26))

    assert monday == dt.date(2026, 8, 24)
    assert [e.name for e in events] == ["Carry Over", "Starts Friday"]


def test_the_weekly_roundup_is_keyed_on_its_week(session, monkeypatch):
    _sending(monkeypatch, _ok(910))
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 8, 26))]

    posts, was_new = publish.publish_week(
        session, _cfg(), events, monday=dt.date(2026, 8, 24)
    )

    assert was_new is True
    assert posts[0].kind == "weekly"
    assert posts[0].event_id is None
    assert posts[0].post_day == dt.date(2026, 8, 24)
    assert "This week" in posts[0].body


def test_the_weekly_roundup_is_sent_silently(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(918))
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 8, 26))]

    publish.publish_week(session, _cfg(), events, monday=dt.date(2026, 8, 24))

    assert calls[0]["payload"]["disable_notification"] is True


def test_a_second_monday_run_sends_nothing(session, monkeypatch):
    """A cron that fires twice, or a retry after a failure, posts once."""
    calls = _sending(monkeypatch, _ok(911))
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 8, 26))]
    monday = dt.date(2026, 8, 24)

    first, was_new = publish.publish_week(session, _cfg(), events, monday=monday)
    again, was_new_again = publish.publish_week(session, _cfg(), events, monday=monday)

    assert (was_new, was_new_again) == (True, False)
    assert [post.id for post in again] == [post.id for post in first]
    assert len(calls) == 1


def test_next_week_is_a_different_post(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(912), _ok(913))
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 8, 26))]

    publish.publish_week(session, _cfg(), events, monday=dt.date(2026, 8, 24))
    publish.publish_week(session, _cfg(), events, monday=dt.date(2026, 8, 31))

    assert len(calls) == 2
    assert len(_rows(session)) == 2


def test_the_index_refuses_a_second_roundup_for_one_week(session):
    for _ in range(2):
        session.add(
            TelegramPost(
                chat_id="@chan",
                kind="weekly",
                status="sent",
                event_id=None,
                post_day=dt.date(2026, 8, 24),
                body="x",
                content_hash="h",
            )
        )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_a_digest_is_still_not_deduplicated_by_the_period_index(session, monkeypatch):
    """The digest leaves post_day null on purpose, so the index ignores it."""
    calls = _sending(monkeypatch, _ok(914), _ok(915))
    events = [_event(session, name="Test Cup")]

    publish.publish_digest(session, _cfg(), events, days=30)
    publish.publish_digest(session, _cfg(), events, days=30)

    assert len(calls) == 2
    assert all(row.post_day is None for row in _rows(session))


def test_forcing_replaces_a_weeks_roundup(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(916), _ok(917), _ok(917))
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 8, 26))]
    monday = dt.date(2026, 8, 24)

    publish.publish_week(session, _cfg(), events, monday=monday)
    posts, was_new = publish.publish_week(
        session, _cfg(), events, monday=monday, force=True
    )

    assert was_new is True
    assert posts[0].message_id == 917
    assert [call["method"] for call in calls] == [
        "sendMessage",
        "deleteMessage",
        "sendMessage",
    ]
    assert sorted(row.status for row in _rows(session)) == ["sent", "superseded"]


# --- the month-ahead roundup ----------------------------------------------


def test_the_month_ahead_is_keyed_on_its_monday(session, monkeypatch):
    _sending(monkeypatch, _ok(920))
    monday = dt.date(2026, 8, 31)
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 9, 12))]

    posts, was_new = publish.publish_month(
        session, _cfg(), events, monday=monday, days=30
    )

    assert was_new is True
    assert posts[0].kind == "monthly"
    assert posts[0].event_id is None
    assert posts[0].post_day == monday
    assert "Coming up: next 30 days" in posts[0].body


def test_the_month_ahead_is_sent_silently(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(928))
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 9, 12))]

    publish.publish_month(session, _cfg(), events, monday=dt.date(2026, 8, 31), days=30)

    assert calls[0]["payload"]["disable_notification"] is True


def test_a_second_monday_run_sends_nothing(session, monkeypatch):
    """The Monday cron firing twice posts once."""
    calls = _sending(monkeypatch, _ok(921))
    monday = dt.date(2026, 8, 31)
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 9, 12))]

    first, was_new = publish.publish_month(
        session, _cfg(), events, monday=monday, days=30
    )
    again, was_new_again = publish.publish_month(
        session, _cfg(), events, monday=monday, days=30
    )

    assert was_new is True
    assert was_new_again is False
    assert [post.id for post in again] == [post.id for post in first]
    assert len(calls) == 1


def test_next_monday_is_a_different_post(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(922), _ok(923))
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 9, 12))]

    publish.publish_month(session, _cfg(), events, monday=dt.date(2026, 8, 31), days=30)
    publish.publish_month(session, _cfg(), events, monday=dt.date(2026, 9, 7), days=30)

    assert len(calls) == 2
    assert len(_rows(session)) == 2


def test_the_two_monday_roundups_do_not_mask_each_other(session, monkeypatch):
    """Different kinds, so the period index keys them separately on the Monday
    they both go out on - which is now every Monday."""
    calls = _sending(monkeypatch, _ok(924), _ok(925))
    monday = dt.date(2026, 6, 1)
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 6, 10))]

    publish.publish_month(session, _cfg(), events, monday=monday, days=30)
    publish.publish_week(session, _cfg(), events, monday=monday)

    assert len(calls) == 2
    assert sorted(row.kind for row in _rows(session)) == ["monthly", "weekly"]


def test_the_index_refuses_a_second_roundup_for_one_monday(session):
    for _ in range(2):
        session.add(
            TelegramPost(
                chat_id="@chan",
                kind="monthly",
                status="sent",
                event_id=None,
                post_day=dt.date(2026, 8, 31),
                body="x",
                content_hash="h",
            )
        )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_the_window_opens_on_the_monday_being_rendered(session, monkeypatch):
    """`today` is separable from `monday` so next Monday's post can be rehearsed
    today: it renders the window next Monday will see, not this one's."""
    _sending(monkeypatch, _ok(928))
    _event(session, name="Just Inside", start_date=dt.date(2026, 10, 5))

    events = publish.select_upcoming_events(session, 30, today=dt.date(2026, 9, 7))
    posts, _ = publish.publish_month(
        session,
        _cfg(),
        events,
        monday=dt.date(2026, 9, 7),
        days=30,
        today=dt.date(2026, 9, 7),
    )

    assert "Just Inside" in posts[0].body
    assert "already running" not in posts[0].body


def test_forcing_replaces_this_mondays_roundup(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(926), _ok(927), _ok(927))
    monday = dt.date(2026, 8, 31)
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 9, 12))]

    publish.publish_month(session, _cfg(), events, monday=monday, days=30)
    posts, was_new = publish.publish_month(
        session, _cfg(), events, monday=monday, days=30, force=True
    )

    assert was_new is True
    assert posts[0].message_id == 927
    assert [call["method"] for call in calls] == [
        "sendMessage",
        "deleteMessage",
        "sendMessage",
    ]
    assert sorted(row.status for row in _rows(session)) == ["sent", "superseded"]


def test_a_roundup_too_big_for_one_message_is_stored_as_its_parts(
    session, monkeypatch
):
    """`uq_telegram_posts_period` keys on the part number as well as the period.

    Without it part 2 collides with part 1 and a roundup big enough to split -
    which the thirty-day pinned one routinely is - cannot be published at all.
    """
    calls = _sending(monkeypatch, _ok(930), _ok(931), _ok(932))
    monday = dt.date(2026, 8, 31)
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 9, 12))]

    with monkeypatch.context() as patched:
        patched.setattr(
            publish,
            "render_digest",
            lambda events, *, days, today: ["one", "two", "three"],
        )
        posts, was_new = publish.publish_month(
            session, _cfg(), events, monday=monday, days=30
        )

    assert was_new is True
    assert [post.part for post in posts] == [1, 2, 3]
    assert {post.post_day for post in posts} == {monday}
    assert [post.message_id for post in posts] == [930, 931, 932]
    assert len([call for call in calls if call["method"] == "sendMessage"]) == 3


def test_a_split_roundup_is_still_one_roundup_for_the_week(session, monkeypatch):
    """Every part is retired together, and a second run sends none of them."""
    calls = _sending(monkeypatch, _ok(933), _ok(934))
    monday = dt.date(2026, 8, 31)
    events = [_event(session, name="Test Cup", start_date=dt.date(2026, 9, 12))]

    with monkeypatch.context() as patched:
        patched.setattr(
            publish, "render_digest", lambda events, *, days, today: ["one", "two"]
        )
        first, _ = publish.publish_month(
            session, _cfg(), events, monday=monday, days=30
        )
        again, was_new_again = publish.publish_month(
            session, _cfg(), events, monday=monday, days=30
        )

    assert was_new_again is False
    assert [post.id for post in again] == [post.id for post in first]
    assert len(calls) == 2


def test_the_index_still_refuses_a_second_part_one(session):
    for _ in range(2):
        session.add(
            TelegramPost(
                chat_id="@chan",
                kind="monthly",
                status="sent",
                event_id=None,
                post_day=dt.date(2026, 8, 31),
                part=1,
                body="x",
                content_hash="h",
            )
        )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


# --- retiring the roundup a new one replaces -------------------------------


def _monthly_row(session, *, post_day, message_id, status="sent", chat_id="@chan"):
    row = TelegramPost(
        chat_id=chat_id,
        kind="monthly",
        status=status,
        event_id=None,
        post_day=post_day,
        message_id=message_id,
        body="x",
        content_hash="h",
    )
    session.add(row)
    session.commit()
    return row


def test_retiring_deletes_every_earlier_roundup(session, monkeypatch):
    """Every stale one, not only the newest: a week the container was down
    leaves two behind, and nothing else decides which of them is current."""
    calls = _sending(monkeypatch, _ok(1), _ok(2))
    old = _monthly_row(session, post_day=dt.date(2026, 8, 17), message_id=101)
    older = _monthly_row(session, post_day=dt.date(2026, 8, 24), message_id=102)
    current = _monthly_row(session, post_day=dt.date(2026, 8, 31), message_id=103)

    retired, failures = publish.retire_period_posts(
        session, _cfg(), "@chan", "monthly", keep=dt.date(2026, 8, 31)
    )

    assert failures == []
    assert {post.id for post in retired} == {old.id, older.id}
    assert [call["method"] for call in calls] == ["deleteMessage", "deleteMessage"]
    assert sorted(call["payload"]["message_id"] for call in calls) == [101, 102]
    assert current.status == "sent"
    assert old.status == "superseded" and older.status == "superseded"


def test_retiring_leaves_other_kinds_and_dead_rows_alone(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(1))
    session.add(
        TelegramPost(
            chat_id="@chan",
            kind="weekly",
            status="sent",
            event_id=None,
            post_day=dt.date(2026, 8, 24),
            message_id=200,
            body="x",
            content_hash="h",
        )
    )
    _monthly_row(
        session, post_day=dt.date(2026, 8, 17), message_id=201, status="superseded"
    )
    _monthly_row(session, post_day=dt.date(2026, 8, 10), message_id=202, status="failed")
    _monthly_row(session, post_day=dt.date(2026, 8, 24), message_id=203)
    _monthly_row(session, post_day=None, message_id=204)

    retired, _ = publish.retire_period_posts(
        session, _cfg(), "@chan", "monthly", keep=dt.date(2026, 8, 31)
    )

    assert [post.message_id for post in retired] == [203]
    assert [call["payload"]["message_id"] for call in calls] == [203]


def test_retiring_another_channel_is_not_this_channels_business(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(1))
    _monthly_row(
        session, post_day=dt.date(2026, 8, 24), message_id=300, chat_id="@elsewhere"
    )
    _monthly_row(session, post_day=dt.date(2026, 8, 24), message_id=301)

    retired, _ = publish.retire_period_posts(
        session, _cfg(), "@chan", "monthly", keep=dt.date(2026, 8, 31)
    )

    assert [post.message_id for post in retired] == [301]
    assert [call["payload"]["message_id"] for call in calls] == [301]


def test_one_undeletable_roundup_does_not_stop_the_sweep(session, monkeypatch):
    """Abandoning half way leaves more stale messages up than finishing does."""
    calls = _sending(monkeypatch, _refused(), _ok(1))
    doomed = _monthly_row(session, post_day=dt.date(2026, 8, 17), message_id=401)
    other = _monthly_row(session, post_day=dt.date(2026, 8, 24), message_id=402)

    retired, failures = publish.retire_period_posts(
        session, _cfg(), "@chan", "monthly", keep=dt.date(2026, 8, 31)
    )

    assert [call["payload"]["message_id"] for call in calls] == [401, 402]
    assert [post.message_id for post in retired] == [402]
    assert len(failures) == 1
    assert doomed.status == "sent"
    assert other.status == "superseded"


def test_retiring_the_calendar_month_roundup_it_replaced(session, monkeypatch):
    """The changeover, which happens exactly once: the live post keyed on some
    month's 1st is a `monthly` row like any other, so the first Monday run takes
    it down without a migration or an operator."""
    calls = _sending(monkeypatch, _ok(1))
    legacy = _monthly_row(session, post_day=dt.date(2026, 8, 1), message_id=500)

    retired, _ = publish.retire_period_posts(
        session, _cfg(), "@chan", "monthly", keep=dt.date(2026, 8, 31)
    )

    assert [post.id for post in retired] == [legacy.id]
    assert legacy.status == "superseded"
    assert [call["payload"]["message_id"] for call in calls] == [500]


# --- digests --------------------------------------------------------------


def _today() -> dt.date:
    return dt.date(2026, 8, 24)


def test_the_window_selects_what_starts_inside_it(session):
    inside = _event(session, name="Inside Cup", start_date=dt.date(2026, 9, 1))
    _event(session, name="Outside Cup", start_date=dt.date(2026, 12, 1))

    events = publish.select_upcoming_events(session, 30, today=_today())

    assert [e.name for e in events] == [inside.name]


def test_an_event_already_running_is_still_coming_up(session):
    """Day two of a championship is very much "on now" to a reader."""
    _event(
        session,
        name="Running Cup",
        start_date=dt.date(2026, 8, 23),
        end_date=dt.date(2026, 8, 25),
    )
    _event(session, name="Finished Cup", start_date=dt.date(2026, 8, 20))

    events = publish.select_upcoming_events(session, 30, today=_today())

    assert [e.name for e in events] == ["Running Cup"]


def test_the_digest_reads_soonest_first(session):
    """The reverse of select_recent_events: one post is read from the top."""
    _event(session, name="Later Cup", start_date=dt.date(2026, 9, 20))
    _event(session, name="Sooner Cup", start_date=dt.date(2026, 9, 2))

    events = publish.select_upcoming_events(session, 60, today=_today())

    assert [e.name for e in events] == ["Sooner Cup", "Later Cup"]


def test_a_non_positive_digest_window_is_refused(session):
    with pytest.raises(publish.PublishError, match="must be positive"):
        publish.select_upcoming_events(session, 0)


def test_a_digest_is_recorded_under_its_own_kind_with_no_event_id(session, monkeypatch):
    """One row per part, tied to the window rather than to any one event."""
    _sending(monkeypatch, _ok(700))
    events = [_event(session, name="Test Cup")]

    posts = publish.publish_digest(session, _cfg(), events, days=30)

    assert len(posts) == 1
    assert posts[0].kind == "digest"
    assert posts[0].event_id is None
    assert posts[0].status == "sent"
    assert "Test Cup" in posts[0].body
    assert "Coming up" in posts[0].body


def test_running_the_digest_twice_sends_it_twice(session, monkeypatch):
    """Deliberately the opposite of the per-event posts.

    A roundup of what is coming up is legitimately repeatable - next week's is a
    different post about an overlapping set of events - so digest rows carry no
    event_id and the partial unique index leaves them alone.
    """
    calls = _sending(monkeypatch, _ok(701), _ok(702))
    events = [_event(session, name="Test Cup")]

    publish.publish_digest(session, _cfg(), events, days=30)
    publish.publish_digest(session, _cfg(), events, days=30)

    assert len(calls) == 2
    assert len(_rows(session)) == 2


def test_an_event_can_be_announced_and_still_appear_in_a_digest(session, monkeypatch):
    _sending(monkeypatch, _ok(703), _ok(704))
    event = _event(session)

    publish.publish_event(session, _cfg(), event.id)
    posts = publish.publish_digest(session, _cfg(), [event], days=30)

    assert posts[0].status == "sent"
    assert {row.kind for row in _rows(session)} == {"event", "digest"}


def test_a_failed_part_stops_the_batch(session, monkeypatch):
    """A digest with a hole in the middle still reads as a complete one."""
    calls = _sending(monkeypatch, _ok(705), _refused())
    events = [
        _event(session, name=f"Cup {i}", start_date=dt.date(2026, 9, i + 1))
        for i in range(12)
    ]

    with monkeypatch.context() as patched:
        patched.setattr(
            publish,
            "render_digest",
            lambda events, *, days, today: ["one", "two", "three"],
        )
        posts = publish.publish_digest(session, _cfg(), events, days=30)

    assert [post.status for post in posts] == ["sent", "failed"]
    assert len(calls) == 2, "the third part never reached the network"
    assert "chat not found" in posts[-1].error


# --- pinning ---------------------------------------------------------------


def _pinned(session) -> list[int]:
    return [row.message_id for row in _rows(session) if row.pinned_at is not None]


def test_pinning_a_digest_records_it_on_the_row(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(800), _ok(800))
    events = [_event(session, name="Test Cup")]

    posts = publish.publish_digest(session, _cfg(), events, days=30)
    unpinned = publish.pin_post(session, _cfg(), posts[0])

    assert unpinned == []
    assert _pinned(session) == [800]
    assert [call["method"] for call in calls] == ["sendMessage", "pinChatMessage"]
    assert calls[1]["payload"]["message_id"] == 800


def test_a_new_digest_unpins_the_one_it_replaces(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(801), _ok(801), _ok(802), _ok(802), _ok(802))
    events = [_event(session, name="Test Cup")]

    first = publish.publish_digest(session, _cfg(), events, days=30)
    publish.pin_post(session, _cfg(), first[0])
    second = publish.publish_digest(session, _cfg(), events, days=30)
    unpinned = publish.pin_post(session, _cfg(), second[0])

    assert [row.id for row in unpinned] == [first[0].id]
    assert _pinned(session) == [802]
    assert [call["method"] for call in calls] == [
        "sendMessage",
        "pinChatMessage",
        "sendMessage",
        "pinChatMessage",
        "unpinChatMessage",
    ]


def test_the_new_message_is_pinned_before_the_old_one_is_unpinned(session, monkeypatch):
    """So the channel is never left with nothing at the top."""
    calls = _sending(monkeypatch, _ok(803), _ok(803), _ok(804), _ok(804), _ok(804))
    events = [_event(session, name="Test Cup")]

    first = publish.publish_digest(session, _cfg(), events, days=30)
    publish.pin_post(session, _cfg(), first[0])
    second = publish.publish_digest(session, _cfg(), events, days=30)
    publish.pin_post(session, _cfg(), second[0])

    methods = [call["method"] for call in calls]
    assert methods.index("pinChatMessage", 2) < methods.index("unpinChatMessage")


def test_a_message_pinned_by_hand_is_never_touched(session, monkeypatch):
    """Only rows carrying pinned_at are unpinned - what the bot pinned itself."""
    calls = _sending(monkeypatch, _ok(805), _ok(805))
    events = [_event(session, name="Test Cup")]

    posts = publish.publish_digest(session, _cfg(), events, days=30)
    publish.pin_post(session, _cfg(), posts[0])

    assert "unpinChatMessage" not in [call["method"] for call in calls]


def test_a_message_already_unpinned_is_not_an_error(session, monkeypatch):
    """Somebody unpinned it by hand: the state the unpin wanted, reached early."""
    _sending(
        monkeypatch,
        _ok(806),
        _ok(806),
        _ok(807),
        _ok(807),
        (
            400,
            json.dumps(
                {"ok": False, "description": "Bad Request: message to unpin not found"}
            ),
        ),
    )
    events = [_event(session, name="Test Cup")]

    first = publish.publish_digest(session, _cfg(), events, days=30)
    publish.pin_post(session, _cfg(), first[0])
    second = publish.publish_digest(session, _cfg(), events, days=30)
    publish.pin_post(session, _cfg(), second[0])

    assert _pinned(session) == [807]


def test_a_refused_unpin_is_not_swallowed(session, monkeypatch):
    """"chat not found" contains "not found" - it must not read as success."""
    _sending(monkeypatch, _ok(808), _ok(808), _ok(809), _ok(809), _refused())
    events = [_event(session, name="Test Cup")]

    first = publish.publish_digest(session, _cfg(), events, days=30)
    publish.pin_post(session, _cfg(), first[0])
    second = publish.publish_digest(session, _cfg(), events, days=30)

    with pytest.raises(telegram.TelegramError):
        publish.pin_post(session, _cfg(), second[0])


def test_pinning_is_silent(session, monkeypatch):
    """The post itself already notified everyone; the pin need not do it again."""
    calls = _sending(monkeypatch, _ok(810), _ok(810))
    events = [_event(session, name="Test Cup")]

    posts = publish.publish_digest(session, _cfg(), events, days=30)
    publish.pin_post(session, _cfg(), posts[0])

    assert calls[1]["payload"]["disable_notification"] is True


def test_a_post_that_was_never_sent_cannot_be_pinned(session, monkeypatch):
    _sending(monkeypatch, _refused())
    events = [_event(session, name="Test Cup")]

    posts = publish.publish_digest(session, _cfg(), events, days=30)

    with pytest.raises(publish.PublishError, match="never sent"):
        publish.pin_post(session, _cfg(), posts[0])


# --- update_day: what an edit costs ---------------------------------------
#
# Every change inside a day is an edit in place. The re-sends are a new day of
# the run (below) and a roundup landing under the post (further below).

LIVE_DAY = dt.date(2026, 9, 2)
LIVE_START = dt.datetime(2026, 9, 2, 17, 0, tzinfo=dt.timezone.utc)


def _moment(hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 9, 2, hour, minute, tzinfo=dt.timezone.utc)


def _row(**overrides) -> dict:
    """One day's `event_streams` row, as render reads it."""
    record = {
        "day_number": 2,
        "stream_day": LIVE_DAY.isoformat(),
        "url": "https://youtube.com/watch?v=abc",
        "starts_at": LIVE_START.isoformat(),
        "title": None,
        "title_en": None,
    }
    record.update(overrides)
    return record


def _methods(calls) -> list[str]:
    return [call["method"] for call in calls]


#: A second part of the same day, found after the morning post went out.
PART_TWO = "https://youtube.com/watch?v=part-2"


def _morning(session, event) -> TelegramPost:
    """The day's first send, on the same clock the ticks that follow read."""
    post, _ = publish.publish_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=[_row()], now=_moment(9)
    )
    return post


def test_an_unchanged_post_touches_nothing(session, monkeypatch):
    """The overwhelmingly common tick, and it must stay free."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(930))

    _morning(session, event)
    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=[_row()], now=_moment(17, 30)
    )

    assert outcome == "unchanged"
    assert post.message_id == 930
    assert _methods(calls) == ["sendMessage"]


def test_a_title_learned_later_edits_in_place_and_never_pings(session, monkeypatch):
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(931), _ok(True))

    first = _morning(session, event)
    post, outcome = publish.update_day(
        session,
        _cfg(),
        event.id,
        day=LIVE_DAY,
        streams=[_row(title="Test Cup Day 2")],
        now=_moment(16, 30),
    )

    assert outcome == "edited"
    assert _methods(calls) == ["sendMessage", "editMessageText"]
    # The same message: same id, same row, still one post in the channel.
    assert post.id == first.id
    assert post.message_id == 931
    assert ">Test Cup Day 2</a>" in post.body
    assert "LIVE NOW" not in post.body
    assert len(_rows(session)) == 1


def test_a_day_with_no_post_yet_gets_one(session, monkeypatch):
    """The heal branch: a morning send that failed must not leave the day silent."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(938))

    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=[_row()], now=_moment(9)
    )

    assert outcome == "sent"
    assert _methods(calls) == ["sendMessage"]
    assert post.message_id == 938


def test_a_post_that_never_landed_is_replaced_not_edited(session, monkeypatch):
    """There is nothing in the channel to edit, so the row is superseded and re-sent.

    No deleteMessage either: `supersede` has no message id to delete, and asking
    Telegram to remove a message that was never sent would be one API call spent
    on a refusal.
    """
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(939), _ok(940))

    first = _morning(session, event)
    first.message_id = None
    session.commit()

    post, outcome = publish.update_day(
        session,
        _cfg(),
        event.id,
        day=LIVE_DAY,
        streams=[_row(), _row(url=PART_TWO)],
        now=_moment(16, 30),
    )

    assert outcome == "replaced"
    assert _methods(calls) == ["sendMessage", "sendMessage"]
    assert post.message_id == 940


def test_results_appearing_edit_the_post_rather_than_announce_it(session, monkeypatch):
    """The whole delivery decision for the results link, and it is made elsewhere.

    Nothing in `update_day` knows what iwwfed-ea.net is. A results link is just
    another change to the rendered body, and a change that is not a new day is a
    silent `editMessageText` - so the message
    keeps its id, its place in the channel and every link shared to it, and
    nobody is pinged about a competition that has finished.
    """
    event = _three_day(session)
    event.iwwf_ea_code = "26UKR003"
    session.commit()
    calls = _sending(monkeypatch, _ok(950), _ok(True))

    first = _morning(session, event)
    before = first.content_hash

    event.iwwf_ea_results_at = _moment(18)
    session.commit()

    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=[_row()], now=_moment(9)
    )

    assert outcome == "edited"
    assert _methods(calls) == ["sendMessage", "editMessageText"]
    assert post.id == first.id
    assert post.message_id == 950
    assert post.content_hash != before
    assert "Full results" in post.body


def test_a_start_list_that_shrinks_moves_the_post(session, monkeypatch):
    """Riders withdraw mid-run, so the counts are re-read rather than written once.

    An edit, not a re-send: the entry list changing is not news, and a
    three-day championship whose numbers moved twice a day would otherwise put a
    notification in the channel each time.
    """
    event = _three_day(session)
    event.iwwf_ea_code = "26UKR003"
    event.iwwf_ea_riders = 62
    event.iwwf_ea_countries = 1
    session.commit()
    calls = _sending(monkeypatch, _ok(951), _ok(True))

    _morning(session, event)
    event.iwwf_ea_riders = 61
    session.commit()

    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=[_row()], now=_moment(9)
    )

    assert outcome == "edited"
    assert _methods(calls) == ["sendMessage", "editMessageText"]
    assert "61 riders, 1 country" in post.body


def test_an_edit_carries_the_same_preview_as_the_send(session, monkeypatch):
    """Omitting link_preview_options would silently drop the explicit preview."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(941), _ok(True))

    _morning(session, event)
    publish.update_day(
        session,
        _cfg(),
        event.id,
        day=LIVE_DAY,
        streams=[_row(), _row(url=PART_TWO)],
        now=_moment(16, 30),
    )

    sent, edited = calls[0]["payload"], calls[1]["payload"]
    assert edited["link_preview_options"] == sent["link_preview_options"]
    assert edited["parse_mode"] == "HTML"
    assert edited["message_id"] == 941


# --- one post for the whole run -------------------------------------------
#
# A three-day championship used to be three messages, each showing one day and
# forgetting the two before it. It is one message now, moved as the run goes on -
# which makes what re-sends and what edits silently the whole design.


def _day_one_row(**overrides) -> dict:
    record = _row(
        day_number=1,
        stream_day=dt.date(2026, 9, 1).isoformat(),
        url="https://youtube.com/watch?v=day-one",
        starts_at=None,
    )
    record.update(overrides)
    return record


def test_a_new_day_re_sends_so_the_post_is_at_the_foot_of_the_channel(session, monkeypatch):
    """An edit keeps the message where it was, and day 2 belongs at the bottom."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(950), _ok(True), _ok(951))

    publish.publish_day(
        session,
        _cfg(),
        event.id,
        day=dt.date(2026, 9, 1),
        streams=[_day_one_row()],
        now=_moment(9) - dt.timedelta(days=1),
    )
    post, outcome = publish.update_day(
        session,
        _cfg(),
        event.id,
        day=LIVE_DAY,
        streams=[_day_one_row(), _row()],
        now=_moment(9),
    )

    assert outcome == "replaced"
    assert _methods(calls) == ["sendMessage", "deleteMessage", "sendMessage"]
    assert post.post_day == LIVE_DAY
    assert "Day 2 of 3" in post.body
    # And still one live post for the event.
    assert len([row for row in _rows(session) if row.status == "sent"]) == 1


def test_the_run_keeps_one_post_across_all_of_its_days(session, monkeypatch):
    event = _three_day(session)
    _sending(monkeypatch, _ok(960), _ok(True), _ok(961), _ok(True), _ok(962))

    publish.publish_day(session, _cfg(), event.id, day=dt.date(2026, 9, 1))
    for offset in (1, 2):
        publish.update_day(
            session,
            _cfg(),
            event.id,
            day=dt.date(2026, 9, 1) + dt.timedelta(days=offset),
            now=_moment(9),
        )

    live = [row for row in _rows(session) if row.status == "sent"]
    assert len(live) == 1
    assert live[0].post_day == dt.date(2026, 9, 3)


def test_the_days_already_run_stay_in_the_post(session, monkeypatch):
    """The archive is the reason the post carries every stored row, not today's."""
    event = _three_day(session)
    _sending(monkeypatch, _ok(970), _ok(True), _ok(971))

    publish.publish_day(
        session, _cfg(), event.id, day=dt.date(2026, 9, 1), streams=[_day_one_row()]
    )
    post, _ = publish.update_day(
        session,
        _cfg(),
        event.id,
        day=LIVE_DAY,
        streams=[_day_one_row(), _row()],
        now=_moment(9),
    )

    assert "Earlier days" in post.body
    assert "day-one" in post.body


def test_a_new_part_of_the_same_day_is_a_silent_edit(session, monkeypatch):
    """The feed dropped and came back. Worth showing, not worth a notification."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(980), _ok(True))

    publish.publish_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=[_row()], now=_moment(9)
    )
    post, outcome = publish.update_day(
        session,
        _cfg(),
        event.id,
        day=LIVE_DAY,
        streams=[_row(), _row(url=PART_TWO)],
        now=_moment(9),
    )

    assert outcome == "edited"
    assert _methods(calls) == ["sendMessage", "editMessageText"]
    assert post.message_id == 980
    assert "part-2" in post.body


def test_a_re_render_of_an_earlier_day_never_rewinds_the_post(session, monkeypatch):
    """`post-today --day` in the past is an operator's question, not a day change."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(990), _ok(True))

    _morning(session, event)
    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=dt.date(2026, 9, 1), now=_moment(9)
    )

    assert outcome == "edited"
    assert "deleteMessage" not in _methods(calls)
    assert post.post_day == LIVE_DAY


def test_a_day_two_post_does_not_link_day_ones_broadcast(session, monkeypatch):
    """End to end, the reported bug: the check hands back both days' videos."""
    event = _three_day(session, timezone="Europe/Belgrade")
    _sending(monkeypatch, _ok(995))

    check = {
        "id": str(event.id),
        "name": event.name,
        "platforms_used": [],
        "stream_status": "confirmed",
        "stored_url_status": "absent",
        "links": [
            {
                "url": "https://youtube.com/watch?v=day-two",
                "kind": "event_stream",
                "platform": "youtube",
                "title": "… - Day 2",
                "title_en": None,
                "label": "… - Day 2",
                "day_number": None,
                "starts_at": "2026-09-02T08:00:00+00:00",
                "evidence": "the channel listing",
            },
            {
                "url": "https://youtube.com/watch?v=day-one",
                "kind": "event_stream",
                "platform": "youtube",
                "title": "… - Day 1",
                "title_en": None,
                "label": "… - Day 1",
                "day_number": None,
                "starts_at": "2026-09-01T08:06:00+00:00",
                "evidence": "the channel listing",
            },
        ],
        "pages_checked": [],
        "note": None,
    }

    rows = _stored(session, event, check, day=LIVE_DAY, now=_moment(9))
    post, _ = publish.publish_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=rows, now=_moment(9)
    )

    headline, _, archive = post.body.partition("Earlier days")
    assert "day-two" in headline
    assert "day-one" not in headline
    assert "day-one" in archive


# --- the final version, at the end of the run ------------------------------
#
# `render.run_is_over` turns the post into `render.render_final` once the venue's
# calendar is past the run's last day. Nothing here is a new code path in
# `publish`: the body renders differently, so the hash moves, so `update_day`
# edits. These tests are the proof that it stays an edit - a competition that has
# already happened must never put a notification in the channel.

#: The last day of `_three_day()`, an evening on it, and the morning after.
RUN_END = dt.date(2026, 9, 3)
RUN_EVENING = dt.datetime(2026, 9, 3, 20, 0, tzinfo=dt.timezone.utc)
MORNING_AFTER = dt.datetime(2026, 9, 4, 7, 0, tzinfo=dt.timezone.utc)


def _ended(day: str, url: str) -> dict:
    """A stored row for a broadcast that went out on `day`."""
    return {
        "day_number": int(day[-1]),
        "stream_day": day,
        "url": url,
        "starts_at": f"{day}T10:00:00+00:00",
    }


#: Every day of the run, broadcast and over.
WHOLE_RUN = [
    _ended("2026-09-01", "https://youtube.com/watch?v=one"),
    _ended("2026-09-02", "https://youtube.com/watch?v=two"),
    _ended("2026-09-03", "https://youtube.com/watch?v=three"),
]


def test_the_final_version_arrives_as_a_silent_edit(session, monkeypatch):
    """The post people were already told about, corrected. Not a second message."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(940), _ok(True))

    first, _ = publish.publish_day(
        session, _cfg(), event.id, day=RUN_END, streams=WHOLE_RUN, now=RUN_EVENING
    )
    assert "Day 3 of 3" in first.body

    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=RUN_END, streams=WHOLE_RUN, now=MORNING_AFTER
    )

    assert outcome == "edited"
    assert _methods(calls) == ["sendMessage", "editMessageText"]
    assert post.id == first.id
    assert post.message_id == 940
    assert render.ALL_DAYS in post.body
    assert "Day 3 of 3" not in post.body
    assert len(_rows(session)) == 1


def test_a_post_that_is_already_final_costs_the_ticker_nothing(session, monkeypatch):
    """It renders the same at every later tick, so every later tick is free."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(941))

    publish.publish_day(
        session, _cfg(), event.id, day=RUN_END, streams=WHOLE_RUN, now=MORNING_AFTER
    )
    post, outcome = publish.update_day(
        session,
        _cfg(),
        event.id,
        day=RUN_END,
        streams=WHOLE_RUN,
        now=dt.datetime(2026, 9, 20, 3, 15, tzinfo=dt.timezone.utc),
    )

    assert outcome == "unchanged"
    assert _methods(calls) == ["sendMessage"]
    assert post.message_id == 941


def test_the_final_version_hides_a_banned_medallists_flag(session, monkeypatch):
    """The ban reaches the podiums through the config, not through the caller."""
    event = _three_day(
        session,
        podiums=[
            {
                "division": "Open Men Surf",
                "placings": [
                    {"rank": 1, "name": "A", "country": "GBR"},
                    {"rank": 2, "name": "B", "country": "RUS"},
                ],
            }
        ],
    )
    _sending(monkeypatch, _ok(942))

    post, _ = publish.publish_day(
        session,
        _cfg(banned_countries=frozenset({"russia"})),
        event.id,
        day=RUN_END,
        streams=WHOLE_RUN,
        now=MORNING_AFTER,
    )

    assert "🥇 A 🇬🇧\n🥈 B 🏳️" in post.body


# --- BANNED_COUNTRIES -------------------------------------------------------
# The ban is a publishing rule and nothing else: research keeps finding these
# events, ingest keeps storing them and the day-of check keeps collecting their
# stream links. What these cover is the last step - what reaches the channel.

BANNED = frozenset({"russia"})


def test_a_banned_country_is_dropped_whichever_way_it_is_spelt(session):
    """The reason `drop_banned` compares canonical keys and not strings.

    Nothing normalises `events.country` on the way in, so the same place is
    stored as "Russia" by one research pass and "Russian Federation" by the
    next. A ban that held only the first spelling would be a ban on nothing in
    particular.
    """
    _event(session, name="Samara Cup", country="Russian Federation")
    _event(session, name="Gdynia Cup", country="Poland")

    kept = publish.drop_banned(publish.select_upcoming_events(session, 365,
                                                              today=dt.date(2026, 8, 1)),
                               BANNED)

    assert [event.name for event in kept] == ["Gdynia Cup"]


def test_an_empty_ban_keeps_everything(session):
    """The default on every machine that has not asked for the ban."""
    _event(session, name="Samara Cup", country="Russia")
    found = publish.select_upcoming_events(session, 365, today=dt.date(2026, 8, 1))

    assert publish.drop_banned(found, frozenset()) == found


def test_the_selectors_themselves_are_not_filtered(session):
    """The carve-out `cli.cmd_iwwfea` depends on.

    The iwwfed-ea.net pass selects through `select_events_on` and posts
    nothing. The ban keeps a competition out of the
    channel, not out of the catalogue, so the selection has to keep returning it
    and the filtering has to stay the caller's to apply.
    """
    _event(session, name="Samara Cup", country="Russia", start_date=dt.date(2026, 9, 1))

    running = publish.select_events_on(session, dt.date(2026, 9, 1))

    assert [event.name for event in running] == ["Samara Cup"]


def test_publishing_a_banned_event_by_id_is_refused(session, monkeypatch):
    """The path no selector covers: an event id typed by an operator.

    A PublishError rather than a quiet skip - somebody named this event - and
    nothing may reach Telegram before it is raised.
    """
    calls = _sending(monkeypatch, _ok(1))
    event = _event(session, name="Samara Cup", country="Russia")

    with pytest.raises(publish.PublishError, match="BANNED_COUNTRIES"):
        publish.publish_event(session, _cfg(banned_countries=BANNED), event.id)

    assert calls == []
    assert _rows(session) == []


def test_the_day_of_post_is_refused_the_same_way(session, monkeypatch):
    calls = _sending(monkeypatch, _ok(1))
    event = _event(session, name="Samara Cup", country="Russia")

    with pytest.raises(publish.PublishError, match="BANNED_COUNTRIES"):
        publish.publish_day(
            session, _cfg(banned_countries=BANNED), event.id, day=dt.date(2026, 9, 1)
        )

    assert calls == []
    assert _rows(session) == []


def test_an_unbanned_event_still_publishes(session, monkeypatch):
    """The guard has to be about the country and not about being switched on."""
    _sending(monkeypatch, _ok(7))
    event = _event(session, name="Gdynia Cup", country="Poland")

    post, was_new = publish.publish_event(session, _cfg(banned_countries=BANNED), event.id)

    assert was_new is True
    assert post.message_id == 7


def test_select_banned_posts_finds_the_live_post_of_a_banned_event(session, monkeypatch):
    """What `retire-banned` takes down: posts sent before the ban existed."""
    _sending(monkeypatch, _ok(11), _ok(12))
    banned_event = _event(session, name="Samara Cup", country="Russia")
    other = _event(session, name="Gdynia Cup", country="Poland")
    publish.publish_event(session, _cfg(), banned_event.id)
    publish.publish_event(session, _cfg(), other.id)

    found = publish.select_banned_posts(session, "@chan", BANNED)

    assert [(post.message_id, event.name) for post, event in found] == [
        (11, "Samara Cup")
    ]


def test_select_banned_posts_ignores_a_message_no_longer_in_the_channel(
    session, monkeypatch
):
    """`failed` and `superseded` describe no live message, so there is nothing
    to delete - the same predicate `already_posted` uses."""
    _sending(monkeypatch, _ok(11))
    event = _event(session, name="Samara Cup", country="Russia")
    post, _ = publish.publish_event(session, _cfg(), event.id)
    post.status = "superseded"
    session.commit()

    assert publish.select_banned_posts(session, "@chan", BANNED) == []


def test_select_banned_posts_leaves_the_roundups_alone(session, monkeypatch):
    """A roundup belongs to a period, not to a competition, and carries no
    event id. It corrects itself on the next scheduled run instead."""
    _sending(monkeypatch, _ok(21))
    _event(session, name="Samara Cup", country="Russia")
    publish.send_text(session, _cfg(), "the week ahead", kind="weekly")

    assert publish.select_banned_posts(session, "@chan", BANNED) == []


def test_nothing_is_selected_when_no_country_is_banned(session, monkeypatch):
    _sending(monkeypatch, _ok(11))
    event = _event(session, name="Samara Cup", country="Russia")
    publish.publish_event(session, _cfg(), event.id)

    assert publish.select_banned_posts(session, "@chan", frozenset()) == []


def test_select_banned_posts_looks_only_at_the_chat_it_was_asked_about(
    session, monkeypatch
):
    """`telegram_posts` outlives any single configuration.

    A development machine restored from production's database holds rows for a
    channel its bot was never added to. Sweeping the table would aim a delete at
    that channel and get a Forbidden every time; scoping to the chat makes
    "nothing to retire" the honest answer there.
    """
    _sending(monkeypatch, _ok(41))
    event = _event(session, name="Samara Cup", country="Russia")
    publish.publish_event(session, _cfg(), event.id, chat_id="@production")

    assert publish.select_banned_posts(session, "@dev", BANNED) == []
    found = publish.select_banned_posts(session, "@production", BANNED)
    assert [post.message_id for post, _ in found] == [41]


# --- chapters ---------------------------------------------------------------


def _broadcast(session, event, *, day=1, url="https://www.youtube.com/watch?v=FD6") -> EventStream:
    stream = EventStream(
        event_id=event.id,
        day_number=day,
        stream_day=dt.date(2026, 9, 1),
        url=url,
        starts_at=None,
    )
    session.add(stream)
    session.flush()
    return stream


def _chapters(*offsets):
    return [
        StreamTimecode(offset_seconds=offset, label=f"Heat {n}", kind="round")
        for n, offset in enumerate(offsets, start=1)
    ]


def _posted(session, monkeypatch, event, *, kind="event", message_id=100, **extra):
    """Give the event a live post, with the comment thread already captured.

    The thread's id is deliberately not the channel message's: they are ids in
    different chats, and a comment sent to the channel message's number would be
    a reply to whatever else happens to hold that number in the group.
    """
    _sending(monkeypatch, _ok(message_id))
    post = publish.send_text(
        session, _cfg(), "the post", kind=kind, event_id=event.id, **extra
    )
    publish.set_discussion(session, post, GROUP, message_id + 1)
    return post


def test_chapters_are_a_comment_under_the_events_post(session, monkeypatch):
    event = _event(session)
    stream = _broadcast(session, event)
    _posted(session, monkeypatch, event, message_id=100)

    calls = _sending(monkeypatch, _ok(200))
    posts, sent = publish.publish_timecodes(
        session, _cfg(), stream, event, _chapters(60)
    )

    assert sent is True
    assert [post.message_id for post in posts] == [200]
    assert posts[0].stream_id == stream.id
    assert posts[0].kind == "timecodes"
    # Into the discussion group, replying to the auto-forwarded copy - which is
    # what a person commenting on the post does. Not a reply in the channel.
    assert posts[0].chat_id == GROUP
    assert calls[0]["payload"]["chat_id"] == GROUP
    assert calls[0]["payload"]["reply_parameters"]["message_id"] == 101


def test_the_day_of_post_wins_over_the_announcement(session, monkeypatch):
    """It is the one that already carries the broadcast links."""
    event = _event(session)
    stream = _broadcast(session, event)
    _posted(session, monkeypatch, event, kind="event", message_id=100)
    _posted(
        session, monkeypatch, event, kind="daily", message_id=200,
        post_day=dt.date(2026, 9, 1),
    )

    calls = _sending(monkeypatch, _ok(300))
    publish.publish_timecodes(session, _cfg(), stream, event, _chapters(60))

    assert calls[0]["payload"]["reply_parameters"]["message_id"] == 201


def test_an_event_with_no_post_has_nothing_to_hang_chapters_under(session, monkeypatch):
    event = _event(session)
    stream = _broadcast(session, event)
    _sending(monkeypatch)

    with pytest.raises(publish.PublishError, match="no live post"):
        publish.publish_timecodes(session, _cfg(), stream, event, _chapters(60))

    assert _rows(session) == []


def test_a_post_with_no_comment_thread_refuses_rather_than_replies(session, monkeypatch):
    """The loud failure the escape hatch exists for.

    A post published before the auto-forward was ever captured has no thread to
    comment under. Falling back to a reply in the channel would put a second
    message in the feed - the shape this feature exists to get away from - and
    would hide a discussion group that is misconfigured.
    """
    event = _event(session)
    stream = _broadcast(session, event)
    _sending(monkeypatch, _ok(100))
    publish.send_text(session, _cfg(), "the post", kind="event", event_id=event.id)

    calls = _sending(monkeypatch, *(_no_updates() for _ in range(telegram.FORWARD_ROUNDS)))
    with pytest.raises(publish.PublishError, match="no comment thread"):
        publish.publish_timecodes(session, _cfg(), stream, event, _chapters(60))

    # It looked first - a post sent earlier today is still findable - and sent
    # nothing when the queue had nothing to offer.
    assert {call["method"] for call in calls} == {"getUpdates"}
    assert [row.kind for row in _rows(session)] == ["event"]


def test_posting_the_same_broadcast_twice_sends_once(session, monkeypatch):
    event = _event(session)
    stream = _broadcast(session, event)
    _posted(session, monkeypatch, event, message_id=100)
    _sending(monkeypatch, _ok(200))
    publish.publish_timecodes(session, _cfg(), stream, event, _chapters(60))

    calls = _sending(monkeypatch)
    posts, sent = publish.publish_timecodes(
        session, _cfg(), stream, event, _chapters(60)
    )

    assert sent is False
    assert calls == []
    assert [post.message_id for post in posts] == [200]


def test_two_videos_of_one_event_each_get_their_own_chapters(session, monkeypatch):
    """What `event_id` could not key: a run is several broadcasts."""
    event = _event(session)
    first = _broadcast(session, event, day=1, url="https://x.example/1")
    second = _broadcast(session, event, day=2, url="https://x.example/2")
    _posted(session, monkeypatch, event, message_id=100)

    _sending(monkeypatch, _ok(200))
    publish.publish_timecodes(session, _cfg(), first, event, _chapters(60))
    _sending(monkeypatch, _ok(201))
    posts, sent = publish.publish_timecodes(session, _cfg(), second, event, _chapters(60))

    assert sent is True
    assert posts[0].message_id == 201


def test_force_replaces_the_chapters_already_posted(session, monkeypatch):
    event = _event(session)
    stream = _broadcast(session, event)
    _posted(session, monkeypatch, event, message_id=100)
    _sending(monkeypatch, _ok(200))
    publish.publish_timecodes(session, _cfg(), stream, event, _chapters(60))

    calls = _sending(monkeypatch, _ok(True), _ok(201))
    posts, sent = publish.publish_timecodes(
        session, _cfg(), stream, event, _chapters(60, 120), force=True
    )

    assert sent is True
    assert [call["method"] for call in calls] == ["deleteMessage", "sendMessage"]
    assert posts[0].message_id == 201
    assert publish.already_posted_stream(session, GROUP, stream.id) == posts


def test_every_part_of_a_split_list_hangs_off_the_same_post(session, monkeypatch):
    event = _event(session)
    stream = _broadcast(session, event)
    _posted(session, monkeypatch, event, message_id=100)

    calls = _sending(monkeypatch, *(_ok(200 + n) for n in range(8)))
    posts, _ = publish.publish_timecodes(
        session, _cfg(), stream, event, _chapters(*range(60, 60 * 200, 60))
    )

    assert len(posts) > 1
    assert [post.part for post in posts] == list(range(1, len(posts) + 1))
    assert {call["payload"]["reply_parameters"]["message_id"] for call in calls} == {101}


def test_chapters_for_a_banned_event_are_refused(session, monkeypatch):
    event = _event(session, country="Russia")
    stream = _broadcast(session, event)
    _sending(monkeypatch)

    with pytest.raises(publish.PublishError, match="BANNED_COUNTRIES"):
        publish.publish_timecodes(
            session, _cfg(banned_countries=frozenset({"russia"})), stream, event,
            _chapters(60),
        )


# --- chapters follow a replaced post ---------------------------------------
#
# Deleting a channel post deletes its comment thread, and `update_day` deletes
# and re-sends the day-of post every new day of a run. The chapters have to go
# with it or they last until midnight.

RUN_DAY_1 = dt.date(2026, 9, 1)
RUN_DAY_2 = dt.date(2026, 9, 2)


def _stored_chapters(session, stream, *offsets):
    """Chapters as the table holds them, which is what a carry reads back."""
    timecodes_mod.replace(
        session,
        stream,
        [
            timecodes_mod.Segment(offset, f"Division {n}", "division")
            for n, offset in enumerate(offsets, start=1)
        ],
    )
    session.flush()
    return timecodes_mod.select_for_stream(session, stream.id)


def _day_one_with_chapters(session, monkeypatch):
    """A three-day run on day 1: its post (100, thread 101) and chapters (150)."""
    event = _three_day(session)
    stream = _broadcast(session, event)
    chapters = _stored_chapters(session, stream, 60, 3600)
    day_post = _posted(
        session, monkeypatch, event, kind="daily", message_id=100, post_day=RUN_DAY_1
    )
    _sending(monkeypatch, _ok(150))
    posted, _ = publish.publish_timecodes(session, _cfg(), stream, event, chapters)
    return event, stream, day_post, posted


def test_a_new_day_brings_the_chapters_under_the_new_post(session, monkeypatch):
    event, stream, first, old_chapters = _day_one_with_chapters(session, monkeypatch)

    calls = _sending(
        monkeypatch,
        _ok(True),  # delete the day-1 post
        _ok(200),  # send the day-2 post
        _updates(_auto_forward(1, 200, 201)),  # its thread, caught at send time
        _ok(True),  # delete the chapters left under nothing
        _ok(250),  # the chapters again, under the new thread
    )
    post, outcome = publish.update_day(
        session,
        _cfg(telegram_comments=True),
        event.id,
        day=RUN_DAY_2,
        now=dt.datetime(2026, 9, 2, 6, 0, tzinfo=dt.timezone.utc),
    )

    assert outcome == "replaced"
    assert _methods(calls) == [
        "deleteMessage", "sendMessage", "getUpdates", "deleteMessage", "sendMessage"
    ]
    assert calls[3]["payload"] == {"chat_id": GROUP, "message_id": 150}
    assert calls[4]["payload"]["chat_id"] == GROUP
    assert calls[4]["payload"]["reply_parameters"]["message_id"] == 201
    assert post.error is None

    session.refresh(old_chapters[0])
    assert old_chapters[0].status == "superseded"
    live = publish.already_posted_stream(session, GROUP, stream.id)
    assert [row.message_id for row in live] == [250]


def test_an_edit_in_place_leaves_the_chapters_where_they_are(session, monkeypatch):
    """An edit keeps the message, so it keeps the thread."""
    event, stream, first, old_chapters = _day_one_with_chapters(session, monkeypatch)

    calls = _sending(monkeypatch, _ok(True))
    post, outcome = publish.update_day(
        session,
        _cfg(),
        event.id,
        day=RUN_DAY_1,
        now=dt.datetime(2026, 9, 1, 9, 0, tzinfo=dt.timezone.utc),
    )

    assert outcome == "edited"
    assert _methods(calls) == ["editMessageText"]
    assert publish.already_posted_stream(session, GROUP, stream.id) == old_chapters


def test_a_carry_with_no_thread_to_hang_under_is_noted_not_raised(session, monkeypatch):
    """The post is already live; its chapters failing to follow is not its failure.

    The stale rows are retired anyway - their thread is gone - so the plain
    `post-timecodes` that fixes it is not told "already posted".
    """
    event, stream, _, old_chapters = _day_one_with_chapters(session, monkeypatch)

    calls = _sending(
        monkeypatch,
        _ok(True),
        _ok(200),
        _ok(True),
        *(_no_updates() for _ in range(telegram.FORWARD_ROUNDS)),
    )
    post, outcome = publish.update_day(
        session,
        _cfg(),
        event.id,
        day=RUN_DAY_2,
        now=dt.datetime(2026, 9, 2, 6, 0, tzinfo=dt.timezone.utc),
    )

    assert outcome == "replaced"
    assert post.status == "sent"
    assert "chapters not carried" in post.error
    assert "sendMessage" not in _methods(calls)[2:]
    assert publish.already_posted_stream(session, GROUP, stream.id) == []

    publish.set_discussion(session, post, GROUP, 201)
    calls = _sending(monkeypatch, _ok(250))
    posts, sent = publish.publish_timecodes(
        session, _cfg(), stream, event, timecodes_mod.select_for_stream(session, stream.id)
    )
    assert sent is True
    assert calls[0]["payload"]["reply_parameters"]["message_id"] == 201


def test_a_forced_announcement_leaves_the_day_posts_chapters_alone(session, monkeypatch):
    """The chapters hang under the day-of post, which nothing here touched."""
    event = _three_day(session)
    stream = _broadcast(session, event)
    chapters = _stored_chapters(session, stream, 60)
    _posted(session, monkeypatch, event, kind="event", message_id=100)
    _posted(
        session, monkeypatch, event, kind="daily", message_id=200, post_day=RUN_DAY_1
    )
    _sending(monkeypatch, _ok(250))
    old_chapters, _ = publish.publish_timecodes(session, _cfg(), stream, event, chapters)

    calls = _sending(monkeypatch, _ok(True), _ok(300))
    publish.publish_event(session, _cfg(), event.id, force=True)

    assert _methods(calls) == ["deleteMessage", "sendMessage"]
    assert publish.already_posted_stream(session, GROUP, stream.id) == old_chapters


def test_chapters_cleared_since_are_retired_and_not_resent(session, monkeypatch):
    """A re-run that found nothing worth a comment: the carry has nothing to carry."""
    event, stream, _, _ = _day_one_with_chapters(session, monkeypatch)
    timecodes_mod.replace(session, stream, [])
    session.flush()

    calls = _sending(monkeypatch, _ok(True), _ok(200), _ok(True))
    _, outcome = publish.update_day(
        session,
        _cfg(),
        event.id,
        day=RUN_DAY_2,
        now=dt.datetime(2026, 9, 2, 6, 0, tzinfo=dt.timezone.utc),
    )

    assert outcome == "replaced"
    assert _methods(calls) == ["deleteMessage", "sendMessage", "deleteMessage"]
    assert publish.already_posted_stream(session, GROUP, stream.id) == []


# --- comment threads --------------------------------------------------------


def test_a_sent_post_remembers_where_its_comments_live(session, monkeypatch):
    """The one moment the auto-forward can be caught.

    Its id never comes back from sendMessage, and the update carrying it leaves
    the queue after 24 hours - so a chapter list posted next week depends on this
    having happened at send time.
    """
    event = _event(session)
    calls = _sending(monkeypatch, _ok(500), _updates(_auto_forward(1, 500, 77)))

    post, _ = publish.publish_event(session, _cfg(telegram_comments=True), event.id)

    assert [call["method"] for call in calls] == ["sendMessage", "getUpdates"]
    assert post.discussion_chat_id == GROUP
    assert post.discussion_message_id == 77


def test_the_forwards_of_other_posts_are_stored_too(session, monkeypatch):
    """An update is offered once.

    A morning `post-today` sends five, and the drain after the fifth is where
    the other four's forwards turn up. Dropping them would mean those four can
    never be commented on.
    """
    first = _event(session, name="First Cup")
    second = _event(session, name="Second Cup")
    _sending(monkeypatch, _ok(500))
    earlier, _ = publish.publish_event(session, _cfg(), first.id)

    _sending(
        monkeypatch,
        _ok(501),
        _updates(_auto_forward(1, 500, 77), _auto_forward(2, 501, 78)),
    )
    later, _ = publish.publish_event(session, _cfg(telegram_comments=True), second.id)

    assert later.discussion_message_id == 78
    assert earlier.discussion_message_id == 77


def test_a_forward_for_another_channel_is_not_adopted(session, monkeypatch):
    """Message ids are per-chat.

    A bot sitting in two channels' groups sees both, and matching on the id
    alone would hang one channel's comments under the other's post.
    """
    event = _event(session)
    calls = _sending(
        monkeypatch,
        _ok(500),
        *(_updates(_auto_forward(n, 500, 77, channel="elsewhere")) for n in range(1, 4)),
    )

    post, _ = publish.publish_event(session, _cfg(telegram_comments=True), event.id)

    assert post.discussion_message_id is None
    assert [call["method"] for call in calls].count("getUpdates") == 3


def test_a_forward_that_never_arrives_does_not_fail_the_post(session, monkeypatch):
    """The capture is best effort: the post is already live when it runs."""
    event = _event(session)
    _sending(
        monkeypatch, _ok(500), *(_no_updates() for _ in range(telegram.FORWARD_ROUNDS))
    )

    post, sent = publish.publish_event(session, _cfg(telegram_comments=True), event.id)

    assert sent is True
    assert post.status == "sent"
    assert post.discussion_message_id is None


def test_a_thread_set_by_hand_is_not_hunted_for(session, monkeypatch):
    """What `wsnotifier link-discussion --message-id` leaves behind.

    A stored mapping is read, not re-checked: the posts it exists for are old
    enough that their forwards expired from the queue years of channel time ago.
    """
    event = _event(session)
    stream = _broadcast(session, event)
    _sending(monkeypatch, _ok(100))
    post = publish.send_text(
        session, _cfg(), "the post", kind="event", event_id=event.id
    )
    publish.set_discussion(session, post, GROUP, 4242)

    calls = _sending(monkeypatch, _ok(200))
    publish.publish_timecodes(session, _cfg(), stream, event, _chapters(60))

    assert [call["method"] for call in calls] == ["sendMessage"]
    assert calls[0]["payload"]["reply_parameters"]["message_id"] == 4242


# --- the venue's day ------------------------------------------------------------
# A run's dates are the venue's, so "today" is asked of each event's own clock.


def _utc(day: int, hour: int) -> dt.datetime:
    return dt.datetime(2026, 9, day, hour, 0, tzinfo=dt.timezone.utc)


def test_an_events_day_is_the_date_at_its_venue(session):
    hangzhou = _event(session, timezone="Asia/Shanghai")
    nowhere = _event(session, name="No Zone Cup")

    assert publish.local_day(hangzhou, _utc(1, 15)) == dt.date(2026, 9, 1)
    assert publish.local_day(hangzhou, _utc(1, 16)) == dt.date(2026, 9, 2)
    assert publish.local_day(nowhere, _utc(1, 23)) == dt.date(2026, 9, 1)


def test_an_event_is_running_from_midnight_at_its_venue(session):
    """Hangzhou's 2 September begins at 16:00 UTC on the 1st; Los Angeles's at
    07:00 UTC on the 2nd."""
    east = _event(
        session, name="East Cup", start_date=dt.date(2026, 9, 2), timezone="Asia/Shanghai"
    )
    west = _event(
        session,
        name="West Cup",
        start_date=dt.date(2026, 9, 2),
        timezone="America/Los_Angeles",
    )

    def running(now):
        return {event.name: day for event, day in publish.select_events_today(session, now=now)}

    assert running(_utc(1, 15)) == {}
    assert running(_utc(1, 16)) == {east.name: dt.date(2026, 9, 2)}
    assert running(_utc(2, 6)) == {east.name: dt.date(2026, 9, 2)}
    assert running(_utc(2, 7)) == {
        east.name: dt.date(2026, 9, 2),
        west.name: dt.date(2026, 9, 2),
    }
    # East's day is over at 16:00 UTC; West's runs on to 07:00 UTC on the 3rd.
    assert running(_utc(2, 16)) == {west.name: dt.date(2026, 9, 2)}
    assert running(_utc(3, 7)) == {}


def test_the_day_after_the_run_is_still_in_view_for_the_final_version(session):
    east = _event(
        session, name="East Cup", start_date=dt.date(2026, 9, 2), timezone="Asia/Shanghai"
    )

    found = publish.select_events_today(session, now=_utc(2, 16), settle=1)

    assert [(event.id, day) for event, day in found] == [(east.id, dt.date(2026, 9, 3))]


# --- below the roundups -----------------------------------------------------------
# A message cannot be moved, so a running event's post that a roundup landed
# under is sent again.


def _roundup(session, event, **cfg) -> None:
    publish.publish_week(session, _cfg(**cfg), [event], monday=dt.date(2026, 8, 31))


def test_a_post_a_roundup_landed_under_is_sent_again_below_it(session, monkeypatch):
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(500), _ok(600), _ok(True), _ok(601))

    first = _morning(session, event)
    _roundup(session, event)
    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=[_row()], now=_moment(10)
    )

    assert outcome == "replaced"
    assert _methods(calls) == ["sendMessage", "sendMessage", "deleteMessage", "sendMessage"]
    assert calls[2]["payload"]["message_id"] == 500
    assert post.message_id == 601
    session.refresh(first)
    assert first.status == "superseded"

    # Once: the new message is below the roundup.
    again, outcome = publish.update_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=[_row()], now=_moment(11)
    )
    assert outcome == "unchanged"
    assert again.id == post.id
    assert len(calls) == 4


def test_a_finished_events_post_stays_above_the_roundup(session, monkeypatch):
    """The record of a run is not something to keep in view."""
    event = _event(session)
    calls = _sending(monkeypatch, _ok(510), _ok(610), _ok(True))

    publish.publish_day(
        session, _cfg(), event.id, day=dt.date(2026, 9, 1), now=_moment(9) - dt.timedelta(days=1)
    )
    _roundup(session, event)
    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=dt.date(2026, 9, 1), now=_moment(9)
    )

    assert outcome == "edited"
    assert _methods(calls) == ["sendMessage", "sendMessage", "editMessageText"]
    assert post.message_id == 510
    assert "Finished" in post.body


# --- a post readers commented under -------------------------------------------------
# Deleting a channel post deletes its comment thread.


def _reader_comment(update_id: int, thread: int, *, chat: str = GROUP) -> dict:
    """Somebody commenting under a post: a group message in the post's thread."""
    return {
        "update_id": update_id,
        "message": {
            "message_id": 9000 + update_id,
            "chat": {"id": int(chat), "type": "supergroup"},
            "from": {"id": 7, "is_bot": False},
            "message_thread_id": thread,
            "text": "what a run",
        },
    }


def test_comments_in_the_queue_are_counted_on_the_post_they_hang_under(session, monkeypatch):
    event = _three_day(session)
    post = _posted(session, monkeypatch, event, kind="daily", message_id=100, post_day=RUN_DAY_1)

    calls = _sending(
        monkeypatch,
        _updates(
            _reader_comment(1, 101),
            _reader_comment(2, 101),
            _reader_comment(3, 555),  # some other thread
            _reader_comment(4, 101, chat="-1002000"),  # the same number, another group
        ),
        _no_updates(),
    )

    assert publish.collect_comments(session, _cfg()) == 2
    assert _methods(calls) == ["getUpdates", "getUpdates"]
    # The second call acknowledges the first's updates.
    assert calls[1]["payload"]["offset"] == 5
    assert post.reader_comments == 2
    assert publish.has_reader_comments(post)


def test_a_queue_that_cannot_be_read_costs_the_count_and_nothing_else(session, monkeypatch):
    _sending(monkeypatch, _refused())
    assert publish.collect_comments(session, _cfg()) == 0


def test_a_comment_met_while_hunting_a_forward_is_counted_too(session, monkeypatch):
    """That drain consumed it, so nothing else will ever see it."""
    first = _event(session, name="First Cup")
    second = _event(session, name="Second Cup")
    earlier = _posted(session, monkeypatch, first, message_id=100)

    _sending(
        monkeypatch,
        _ok(501),
        _updates(_reader_comment(1, 101), _auto_forward(2, 501, 78)),
    )
    publish.publish_event(session, _cfg(telegram_comments=True), second.id)

    assert earlier.reader_comments == 1


def test_a_post_with_reader_comments_is_left_up_when_it_is_replaced(session, monkeypatch):
    event = _three_day(session)
    first = _posted(session, monkeypatch, event, kind="daily", message_id=100, post_day=RUN_DAY_1)
    first.reader_comments = 1
    session.flush()

    calls = _sending(monkeypatch, _ok(200))
    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=RUN_DAY_2, now=_utc(2, 6)
    )

    assert outcome == "replaced"
    # No deleteMessage: the old post, and the thread under it, stay.
    assert _methods(calls) == ["sendMessage"]
    assert post.message_id == 200
    session.refresh(first)
    assert first.status == "superseded"
    assert first.kept_at is not None
    assert first.message_id == 100
    assert publish.day_post_for(session, "@chan", event.id).id == post.id


def test_a_post_nobody_commented_under_is_deleted_as_before(session, monkeypatch):
    event = _three_day(session)
    first = _posted(session, monkeypatch, event, kind="daily", message_id=100, post_day=RUN_DAY_1)

    calls = _sending(monkeypatch, _ok(True), _ok(200))
    publish.update_day(session, _cfg(), event.id, day=RUN_DAY_2, now=_utc(2, 6))

    assert _methods(calls) == ["deleteMessage", "sendMessage"]
    session.refresh(first)
    assert first.kept_at is None


def test_a_kept_post_can_still_be_taken_down(session, monkeypatch):
    """`retire-banned` reaches it, and deleting it clears the mark."""
    event = _three_day(session, country="Russia")
    first = _posted(session, monkeypatch, event, kind="daily", message_id=100, post_day=RUN_DAY_1)
    publish.supersede(session, _cfg(), first, keep=True)

    banned = frozenset({"russia"})
    found = publish.select_banned_posts(session, "@chan", banned)
    assert [post.id for post, _ in found] == [first.id]

    calls = _sending(monkeypatch, _ok(True))
    publish.supersede(session, _cfg(), first)

    assert _methods(calls) == ["deleteMessage"]
    assert first.kept_at is None
    assert publish.select_banned_posts(session, "@chan", banned) == []


# --- without a sound ----------------------------------------------------------------


def test_every_post_is_sent_without_a_notification(session, monkeypatch):
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(1), _ok(2), _ok(True), _ok(3))

    publish.publish_event(session, _cfg(), event.id)
    publish.publish_day(session, _cfg(), event.id, day=RUN_DAY_1)
    publish.update_day(session, _cfg(), event.id, day=RUN_DAY_2, now=_utc(2, 6))

    sends = [call["payload"] for call in calls if call["method"] == "sendMessage"]
    assert len(sends) == 3
    assert all(payload["disable_notification"] is True for payload in sends)


def test_live_now_arrives_and_leaves_as_an_edit(session, monkeypatch):
    """Never a re-send: the claim changes what the post says, not where it is."""
    event = _three_day(session)
    calls = _sending(monkeypatch, _ok(940), _ok(True), _ok(True))
    first = _morning(session, event)
    on_air = _row(
        started_at=LIVE_START.isoformat(), live_seen_at=_moment(17, 30).isoformat()
    )

    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=[on_air], now=_moment(17, 31)
    )
    assert outcome == "edited"
    assert post.id == first.id
    assert post.body.startswith("\U0001f534 LIVE NOW · ")

    # Nothing has said so for an hour and a half: the same row no longer vouches.
    post, outcome = publish.update_day(
        session, _cfg(), event.id, day=LIVE_DAY, streams=[on_air], now=_moment(19)
    )
    assert outcome == "edited"
    assert "LIVE NOW" not in post.body
    assert _methods(calls) == ["sendMessage", "editMessageText", "editMessageText"]
    assert len(_rows(session)) == 1
