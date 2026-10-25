"""Stream review: every new link waits for a person, and a declined one stays gone.

What is pinned here, in the order a link lives through it:

- **A new link is `pending`**, and is still posted. A re-reported declined one
  stays declined; a placeholder that gets its first URL is a new link.
- **A declined link is out of everything that drives the work** - posts,
  watches, the lane's input - and **out of the agent's answer** before that
  answer is written anywhere, so it can neither close a watch nor be carried
  over by the next tick.
- **The notice fits Telegram**, new links first, and goes out only after the
  run's rows are committed.
- **After a decline** the day's search opens again and the post is edited;
  an Undo puts the link back.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest
from sqlalchemy import select

from wsnotifier import cli, livestream, stream_review, streams, telegram, watches
from wsnotifier.models import Event, EventStream, StreamWatch
from tests.test_live_cli import _stub_agent
from tests.test_live_due import (  # noqa: F401 - fixtures
    _check,
    _event,
    _today,
    _watch,
    cfg,
    every_event_gets_a_lane,
    wired,
)

URL = "https://youtube.com/watch?v=abc"
OTHER = "https://youtube.com/watch?v=def"


def _stream(session, event, url=URL, state="pending", **overrides) -> EventStream:
    row = EventStream(
        event_id=event.id,
        day_number=overrides.pop("day_number", 1),
        stream_day=overrides.pop("stream_day", event.start_date),
        url=url,
        title=overrides.pop("title", "WakeBoard, Area A"),
        review_state=state,
        **overrides,
    )
    session.add(row)
    session.flush()
    return row


def _payload(*checks) -> dict:
    return {"checked": list(checks), "report": {"comment": "", "platform_notes": []}}


# --- what a link starts as ---------------------------------------------------
def test_a_new_link_is_pending(session):
    event = _event(session)
    row, created = streams.upsert(session, event, day_number=1, url=URL, starts_at=None)
    session.flush()
    assert created and row.review_state == "pending"


def test_a_declined_link_reported_again_stays_declined(session):
    event = _event(session)
    row = _stream(session, event, state="declined")
    again, created = streams.upsert(session, event, day_number=1, url=URL, starts_at=None)
    assert not created and again.id == row.id
    assert again.review_state == "declined"


def test_a_placeholder_getting_its_link_is_a_new_link(session):
    event = _event(session)
    at = dt.datetime.combine(_today(), dt.time(10), tzinfo=dt.timezone.utc)
    placeholder, _ = streams.upsert(session, event, day_number=1, url=None, starts_at=at)
    placeholder.review_state = "verified"
    session.flush()
    row, created = streams.upsert(session, event, day_number=1, url=URL, starts_at=None)
    assert not created and row.review_state == "pending"


def test_the_run_reports_its_new_links_with_real_ids(session):
    event = _event(session)
    known = _stream(session, event, url=OTHER, state="verified")
    check = _check(event, "confirmed")
    check["links"].append({**check["links"][0], "url": OTHER})

    counts = streams.record_check(session, [event], _payload(check), day=_today())

    new = session.scalars(select(EventStream).where(EventStream.url == URL)).one()
    assert counts.new_links == (new.id,)
    assert known.id not in counts.new_links


# --- declined is out of what drives the work ---------------------------------
def test_the_selects_leave_a_declined_link_out(session):
    event = _event(session)
    _stream(session, event, state="declined")
    good = _stream(session, event, url=OTHER)
    assert [r.id for r in streams.select_for_events(session, [event.id])[event.id]] == [good.id]
    assert [r.id for r in streams.select_for_day(session, [event.id], _today())[event.id]] == [good.id]
    assert len(streams.select_for_events(session, [event.id], include_declined=True)[event.id]) == 2


def test_a_day_whose_only_link_was_declined_gets_a_watch(session):
    event = _event(session)
    _stream(session, event, state="declined")
    now = dt.datetime.combine(_today(), dt.time(9), tzinfo=dt.timezone.utc)
    assert watches.open_today(session, [(event, _today())], deadline_hour=18, now=now) == 1


@pytest.mark.parametrize(("channel", "lowered"), [(False, "none_found"), (True, "likely")])
def test_a_declined_link_is_taken_out_of_the_answer(session, channel, lowered):
    event = _event(session)
    _stream(session, event, state="declined")
    check = _check(event, "confirmed")
    if channel:
        check["links"].append({**check["links"][0], "kind": "channel", "url": "https://youtube.com/@club"})
    payload = _payload(check)

    lines = livestream.drop_declined(session, payload)

    assert lines and "declined" in lines[0]
    assert not [l for l in check["links"] if l["kind"] == "event_stream"]
    assert check["stream_status"] == lowered
    assert not livestream.resolves_watch(check)


def test_a_declined_link_is_matched_by_video_id(session):
    event = _event(session)
    _stream(session, event, state="declined")
    check = _check(event, "confirmed")
    check["links"][0]["url"] = "https://www.youtube.com/live/abc"
    assert livestream.drop_declined(session, _payload(check))
    assert check["stream_status"] == "none_found"


def test_an_answer_without_declined_links_is_left_alone(session):
    event = _event(session)
    _stream(session, event, url=OTHER, state="declined")
    check = _check(event, "confirmed")
    assert livestream.drop_declined(session, _payload(check)) == []
    assert check["stream_status"] == "confirmed"


# --- the pipeline: filtered before anything is written -----------------------
def test_a_tick_re_reporting_a_declined_link_does_not_close_the_watch(cfg, wired, monkeypatch):
    event = _event(wired)
    _stream(wired, event, state="declined")
    _watch(wired, event)
    _stub_agent(monkeypatch, _payload(_check(event, "confirmed")))

    assert cli.cmd_live_due(cfg, cli.argparse.Namespace()) == cli.EXIT_OK

    assert wired.scalars(select(StreamWatch)).one().state == "pending"
    assert wired.scalars(select(EventStream)).one().review_state == "declined"
    day = json.loads(cfg.livestream_output_path.read_text(encoding="utf-8"))
    assert URL not in json.dumps(day), "the merged day file must not keep the declined link"


def test_an_answer_carried_from_before_the_decline_does_not_close_the_watch(cfg, wired, monkeypatch):
    event = _event(wired)
    _stream(wired, event, state="declined")
    _watch(wired, event)
    carried = {
        "id": str(event.id),
        "name": event.name,
        "day_number": 1,
        "stream_status": "confirmed",
        # The day file's shape: `platform` is the lane's, not the output's.
        "links": [
            {k: v for k, v in link.items() if k != "platform"}
            for link in _check(event, "confirmed")["links"]
        ],
        "note": "morning, before the decline",
        "videos_seen": [],
    }
    cfg.livestream_output_path.write_text(
        json.dumps({"checked": [carried], "report": {"comment": ""}}), encoding="utf-8"
    )
    monkeypatch.setattr(cli.livestream_mod, "videos_seen", lambda lane: [])
    calls = _stub_agent(monkeypatch)

    assert cli.cmd_live_due(cfg, cli.argparse.Namespace()) == cli.EXIT_OK

    assert calls == [], "the carried answer is kept, no lane"
    assert wired.scalars(select(StreamWatch)).one().state == "pending"
    assert URL not in cfg.livestream_output_path.read_text(encoding="utf-8")


def test_the_notice_goes_out_after_the_commit_with_the_new_ids(cfg, wired, monkeypatch):
    event = _event(wired)
    _watch(wired, event)
    _stub_agent(monkeypatch, _payload(_check(event, "confirmed")))
    committed = []
    monkeypatch.setattr(wired, "commit", lambda: (wired.flush(), committed.append(True)))
    seen = []
    monkeypatch.setattr(
        cli.stream_review_mod,
        "notify_new_streams",
        lambda cfg, factory, ids: seen.append((list(ids), bool(committed))) or True,
    )

    assert cli.cmd_live_due(cfg, cli.argparse.Namespace()) == cli.EXIT_OK

    row = wired.scalars(select(EventStream)).one()
    assert seen == [([row.id], True)]


# --- the notice ----------------------------------------------------------------
def _pending(n: int, title: str) -> list[tuple[EventStream, Event]]:
    event = Event(name="Чемпионат России по вейксёрфу 🏄 " * 3, start_date=dt.date(2026, 10, 24))
    return [
        (
            EventStream(
                id=i,
                event_id=None,
                day_number=1,
                stream_day=dt.date(2026, 10, 24),
                url=f"https://youtube.com/watch?v={i:011d}",
                title=title,
                title_en="Russian wakesurf championship, day one, final heats and podium",
            ),
            event,
        )
        for i in range(n, 0, -1)
    ]


def test_the_notice_fits_telegram_and_says_how_many_are_left():
    rows = _pending(40, "Финал чемпионата 🏄🌊 " * 20)
    text = stream_review.notice_text(rows, [3, 2])
    assert telegram.message_length(text) <= telegram.MAX_MESSAGE_CHARS
    shown = text.count("🆕 NEW") + text.count("\n• ")
    assert f"… and {40 - shown} more" in text
    lines = text.splitlines()
    assert lines[1].startswith("🆕 NEW") and lines[2].startswith("🆕 NEW"), "new links first"
    assert "watch?v=00000000003" in lines[1]


def test_a_short_list_has_no_tail_and_escapes_titles():
    rows = _pending(2, "A <b>bold</b> & title")
    text = stream_review.notice_text(rows, [2])
    assert "more" not in text
    assert "A &lt;b&gt;bold&lt;/b&gt; &amp; title" in text
    assert text.count("🆕 NEW") == 1


def test_no_notice_without_new_links_or_alerts(cfg):
    assert not stream_review.notify_new_streams(cfg, None, [])
    assert not stream_review.notify_new_streams(cfg, None, [1])  # alerts off in cfg


# --- set_review: the buttons' one write ----------------------------------------
def test_verify_and_decline_act_on_a_pending_link_once(session):
    event = _event(session)
    row = _stream(session, event)
    assert stream_review.set_review(session, row.id, "declined")
    assert not stream_review.set_review(session, row.id, "verified"), "a second press is a no-op"
    session.expire_all()
    assert session.get(EventStream, row.id).review_state == "declined"
    assert session.get(EventStream, row.id).reviewed_at is not None


def test_undo_takes_a_reviewed_link_back_and_only_that(session):
    event = _event(session)
    row = _stream(session, event)
    assert not stream_review.set_review(session, row.id, "pending")
    stream_review.set_review(session, row.id, "verified")
    assert stream_review.set_review(session, row.id, "pending")
    session.expire_all()
    assert session.get(EventStream, row.id).review_state == "pending"


def test_a_state_no_button_sets_is_refused(session):
    with pytest.raises(stream_review.ReviewError):
        stream_review.set_review(session, 1, "maybe")


def test_the_pending_list_is_newest_first_and_skip_goes_older(session):
    event = _event(session)
    old = _stream(session, event, url=OTHER)
    new = _stream(session, event)
    _stream(session, event, url="https://youtube.com/watch?v=ghi", state="verified")
    page = stream_review.pending_page(session)
    assert page["pending"] == 2 and page["stream"]["id"] == new.id
    assert stream_review.pending_page(session, before=new.id)["stream"]["id"] == old.id
    assert stream_review.pending_page(session, before=old.id)["stream"] is None


# --- after a review: re-open the search, edit the post -------------------------
@pytest.fixture
def follow(monkeypatch, cfg):
    """`follow_up` with the post edit recorded rather than sent."""
    from dataclasses import replace

    from wsnotifier import publish

    edited = []
    # Comments first, as post-today does: a re-send keeps a commented post.
    monkeypatch.setattr(
        publish, "collect_comments", lambda session, cfg: edited.append("comments") or 0
    )
    monkeypatch.setattr(publish, "day_post_for", lambda session, chat, event_id: object())
    monkeypatch.setattr(
        publish,
        "update_day",
        lambda session, cfg, event_id, *, day, streams=(), **kw: (
            edited.append((event_id, day, [s.url for s in streams])),
            (None, "edited"),
        )[1],
    )
    return replace(cfg, telegram_bot_token="123:pub", telegram_chat_id="@chan"), edited


def _now() -> dt.datetime:
    return dt.datetime.combine(_today(), dt.time(9), tzinfo=dt.timezone.utc)


def test_a_decline_re_opens_the_days_resolved_watch_and_edits_the_post(session, follow):
    cfg, edited = follow
    event = _event(session)
    row = _stream(session, event)
    watch = _watch(session, event, state="resolved")
    watch.closed_at = _now() - dt.timedelta(hours=1)
    watch.deadline_at = _now() + dt.timedelta(hours=6)
    stream_review.set_review(session, row.id, "declined", now=_now() - dt.timedelta(minutes=5))

    done = stream_review.follow_up(cfg, session, now=_now())

    assert done.reopened and watch.state == "pending" and watch.closed_at is None
    assert edited == ["comments", (event.id, _today(), [])], "the post is rendered without the declined link"


def test_a_decline_with_no_watch_opens_one(session, follow):
    cfg, _ = follow
    event = _event(session)
    row = _stream(session, event)
    stream_review.set_review(session, row.id, "declined", now=_now())
    stream_review.follow_up(cfg, session, now=_now())
    assert session.scalars(select(StreamWatch)).one().state == "pending"


def test_no_re_open_when_another_link_covers_the_day(session, follow):
    cfg, _ = follow
    event = _event(session)
    row = _stream(session, event)
    _stream(session, event, url=OTHER, state="verified")
    stream_review.set_review(session, row.id, "declined", now=_now())
    assert not stream_review.follow_up(cfg, session, now=_now()).reopened


def test_no_second_re_open_once_the_search_closed_again(session, follow):
    cfg, _ = follow
    event = _event(session)
    row = _stream(session, event)
    watch = _watch(session, event, state="resolved")
    stream_review.set_review(session, row.id, "declined", now=_now() - dt.timedelta(hours=1))
    watch.closed_at = _now() - dt.timedelta(minutes=10)
    assert not stream_review.follow_up(cfg, session, now=_now()).reopened
    assert watch.state == "resolved"


def test_an_undone_decline_puts_the_link_back_without_a_search(session, follow):
    cfg, edited = follow
    event = _event(session)
    row = _stream(session, event)
    stream_review.set_review(session, row.id, "declined", now=_now() - dt.timedelta(minutes=10))
    stream_review.set_review(session, row.id, "pending", now=_now() - dt.timedelta(minutes=5))

    done = stream_review.follow_up(cfg, session, now=_now())

    assert not done.reopened
    assert edited == ["comments", (event.id, _today(), [URL])]


def test_a_finished_event_s_post_is_edited_on_its_last_day(session, follow):
    cfg, edited = follow
    event = _event(session, start_date=_today() - dt.timedelta(days=3))
    row = _stream(session, event)
    stream_review.set_review(session, row.id, "declined", now=_now())
    done = stream_review.follow_up(cfg, session, now=_now())
    assert not done.reopened, "a finished day's search is not re-opened"
    assert edited == ["comments", (event.id, event.start_date, [])]


def test_the_stream_review_command_undoes_by_hand(cfg, wired, capsys):
    event = _event(wired)
    row = _stream(wired, event, state="verified")
    args = cli.argparse.Namespace(stream_id=row.id, state="pending")
    assert cli.cmd_stream_review(cfg, args) == cli.EXIT_OK
    wired.expire_all()
    assert wired.get(EventStream, row.id).review_state == "pending"
    assert cli.cmd_stream_review(cfg, args) == cli.EXIT_FAILED, "nothing left to undo"
