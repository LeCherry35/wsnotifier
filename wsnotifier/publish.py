"""Sending a post and recording it, as one operation.

This is the seam the pipelines will call. `telegram.py` knows how to talk to the
API and nothing about the database; `render.py` knows how an event should look
and nothing about either; this module is the only place the three meet.

The ordering below is the whole point of the module - see send_text.
"""

from __future__ import annotations

import datetime as dt
import uuid as uuid_mod
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from wsnotifier import telegram
from wsnotifier.config import Config, require_telegram
from wsnotifier.models import Event, TelegramPost
from wsnotifier.render import (
    PHASE_LIVE,
    content_hash,
    phase_of_day,
    render_day,
    render_digest,
    render_event,
    render_month,
    render_week,
    rows_on,
)


class PublishError(RuntimeError):
    """Nothing to publish, or nothing to publish it to."""


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _chat(cfg: Config, chat_id: str | None) -> tuple[str, str]:
    """(token, chat). An explicit chat_id overrides the configured channel."""
    token, configured = require_telegram(cfg)
    return token, chat_id or configured


def _as_uuid(value: Any) -> uuid_mod.UUID:
    if isinstance(value, uuid_mod.UUID):
        return value
    try:
        return uuid_mod.UUID(str(value))
    except ValueError as exc:
        raise PublishError(f"not a valid event id: {value!r}") from exc


def _preview_url(event: Event) -> str | None:
    """The link Telegram should preview: the event's source page, if it has one."""
    url = (event.source_url or "").strip()
    return url or None


def load_event(session: Session, event_id: Any) -> Event:
    """The stored event, or PublishError. Shared by publishing and --dry-run."""
    identifier = _as_uuid(event_id)
    event = session.get(Event, identifier)
    if event is None:
        raise PublishError(f"no event with id {identifier}")
    return event


def select_recent_events(
    session: Session, hours: int, *, now: dt.datetime | None = None
) -> list[Event]:
    """Events first seen within the last `hours`, furthest-off competition first.

    The order is the channel's reading order, not a report's. Telegram puts the
    newest message at the bottom, so posting the furthest-off event first leaves
    the soonest one at the foot of the feed - which is where a reader scrolling
    to the end of the channel wants the competition that is about to happen.
    Sighting time only breaks ties between events on the same date.

    Selection only - it says nothing about what has already been published. The
    caller hands each id to publish_event, whose per-channel idempotency is what
    keeps a second pass from reposting anything.
    """
    if hours <= 0:
        raise PublishError(f"the recency window must be positive, got {hours}")
    cutoff = (now or _now()) - dt.timedelta(hours=hours)
    stmt = (
        select(Event)
        .where(Event.first_seen_at >= cutoff)
        .order_by(Event.start_date.desc(), Event.first_seen_at, Event.name)
    )
    return list(session.scalars(stmt))


def select_upcoming_events(
    session: Session, days: int, *, today: dt.date | None = None
) -> list[Event]:
    """Events running or starting inside the next `days`, soonest first.

    A forward window, unlike select_recent_events' backward one: this asks what
    a reader has coming up, not what the pipeline happened to find yesterday.
    An event that started before today and has not finished still counts - the
    coalesce idiom is livestream.select_todays_events' - because a championship
    in its second day is very much "on now" to someone reading the channel.

    Soonest first, which is also the reverse of select_recent_events. That
    function's order is about where Telegram appends messages; this one's events
    all land in a single post, and a post is read from the top.
    """
    if days <= 0:
        raise PublishError(f"the digest window must be positive, got {days}")
    first = today or _now().date()
    last = first + dt.timedelta(days=days)
    stmt = (
        select(Event)
        .where(func.coalesce(Event.end_date, Event.start_date) >= first)
        .where(Event.start_date <= last)
        .order_by(Event.start_date, Event.name)
    )
    return list(session.scalars(stmt))


def week_bounds(today: dt.date) -> tuple[dt.date, dt.date]:
    """(Monday, Sunday) of the week `today` falls in. ISO weeks, Monday first."""
    monday = today - dt.timedelta(days=today.weekday())
    return monday, monday + dt.timedelta(days=6)


def select_week_events(
    session: Session, *, today: dt.date | None = None
) -> tuple[list[Event], dt.date]:
    """Everything on the water this week, and the Monday it is keyed on.

    Everything *running* between Monday and Sunday, not only what starts then: a
    championship that began last Friday and runs to Tuesday is part of this week
    for anyone reading. render_week marks those `(already running)` so the dates
    are not misreported.
    """
    monday, sunday = week_bounds(today or _now().date())
    stmt = (
        select(Event)
        .where(Event.start_date <= sunday)
        .where(func.coalesce(Event.end_date, Event.start_date) >= monday)
        .order_by(Event.start_date, Event.name)
    )
    return list(session.scalars(stmt)), monday


def month_bounds(today: dt.date) -> tuple[dt.date, dt.date]:
    """(1st, last day) of the calendar month `today` falls in.

    The last day is found by stepping into the next month and back one day,
    rather than by a table of lengths: February and leap years then cost
    nothing, and there is no second place for the rule to be wrong.
    """
    first = today.replace(day=1)
    if first.month == 12:
        next_first = first.replace(year=first.year + 1, month=1)
    else:
        next_first = first.replace(month=first.month + 1)
    return first, next_first - dt.timedelta(days=1)


def select_month_events(
    session: Session, *, today: dt.date | None = None
) -> tuple[list[Event], dt.date]:
    """Everything on the water this calendar month, and the 1st it is keyed on.

    select_week_events a month at a time, and the same bargain: everything
    *running* inside the month, not only what starts in it, so a championship
    that began on 29 July and runs to 2 August belongs to August too.
    render_month marks those `(already running)` so the dates are not
    misreported.

    Deliberately not select_upcoming_events with days=31. That one is a rolling
    forward window from today, which on 1 February runs two days into March and
    on 1 March stops short of the 31st. A post titled "August 2026" has to mean
    August.
    """
    first, last = month_bounds(today or _now().date())
    stmt = (
        select(Event)
        .where(Event.start_date <= last)
        .where(func.coalesce(Event.end_date, Event.start_date) >= first)
        .order_by(Event.start_date, Event.name)
    )
    return list(session.scalars(stmt)), first


def select_events_on(session: Session, day: dt.date) -> list[Event]:
    """Every event running on `day`, multi-day competitions included.

    The same question livestream.select_todays_events asks the database for the
    agent pipeline, but for an arbitrary date rather than SQL's `now()`, so a
    day-of post can be rehearsed for tomorrow and tested without freezing time.
    """
    stmt = (
        select(Event)
        .where(Event.start_date <= day)
        .where(func.coalesce(Event.end_date, Event.start_date) >= day)
        .order_by(Event.start_date, Event.name)
    )
    return list(session.scalars(stmt))


def already_posted(
    session: Session,
    chat_id: str,
    event_id: uuid_mod.UUID,
    kind: str = "event",
    *,
    post_day: dt.date | None = None,
) -> TelegramPost | None:
    """A live post of this kind for this event in this channel, if there is one.

    Mirrors the partial unique indexes, `kind` included: an event's announcement
    and its day-of posts are different posts and must not mask each other. A
    `failed` row is not a publication and must not block a retry, and a
    `superseded` one describes a message that has since been deleted.

    `post_day` picks which index is being mirrored: null asks about the
    once-and-for-all announcement. For the day-of post use `day_post_for`, which
    is keyed on the event alone - there is one of those per event now, whatever
    day it is currently showing.
    """
    stmt = select(TelegramPost).where(
        TelegramPost.chat_id == chat_id,
        TelegramPost.event_id == event_id,
        TelegramPost.kind == kind,
        TelegramPost.post_day.is_(None)
        if post_day is None
        else TelegramPost.post_day == post_day,
        TelegramPost.status.notin_(("failed", "superseded")),
    )
    return session.scalars(stmt).first()


def day_post_for(
    session: Session, chat_id: str, event_id: uuid_mod.UUID
) -> TelegramPost | None:
    """This event's one day-of post in this channel, whichever day it shows.

    Mirrors `uq_telegram_posts_event_daily`. The day used to be part of the
    lookup and a three-day championship put three messages in the channel; the
    post is one message for the whole run now, and `post_day` on the row records
    which day it is currently showing rather than which post it is.
    """
    stmt = select(TelegramPost).where(
        TelegramPost.chat_id == chat_id,
        TelegramPost.event_id == event_id,
        TelegramPost.kind == "daily",
        TelegramPost.post_day.is_not(None),
        TelegramPost.status.notin_(("failed", "superseded")),
    )
    return session.scalars(stmt).first()


def already_posted_period(
    session: Session, chat_id: str, kind: str, post_day: dt.date
) -> list[TelegramPost]:
    """Live posts covering a period rather than an event - the Monday roundup.

    A list, because a roundup too long for one message is several rows for the
    same week, and replacing it means retiring all of them.
    """
    stmt = (
        select(TelegramPost)
        .where(
            TelegramPost.chat_id == chat_id,
            TelegramPost.event_id.is_(None),
            TelegramPost.kind == kind,
            TelegramPost.post_day == post_day,
            TelegramPost.status.notin_(("failed", "superseded")),
        )
        .order_by(TelegramPost.id)
    )
    return list(session.scalars(stmt))


def supersede(session: Session, cfg: Config, post: TelegramPost) -> None:
    """Delete the live message this row describes, and retire the row.

    Deleting before retiring, for the same reason send_text records before
    sending: if the delete fails the row still describes what is in the channel.
    A message Telegram no longer knows about ("message to delete not found") is
    the outcome we wanted, so that one refusal is not an error.

    The row is kept rather than deleted - it is the record of a message that was
    live - but `superseded` is outside the unique index, so the slot is free.
    """
    token, _ = require_telegram(cfg)
    if post.message_id is not None:
        try:
            telegram.delete_message(token, post.chat_id, post.message_id)
        except telegram.TelegramError as exc:
            if telegram.NOT_DELETED not in str(exc).lower():
                raise
    post.status = "superseded"
    session.commit()


def _record(
    session: Session,
    chat: str,
    body: str,
    kind: str,
    event_id: uuid_mod.UUID | None,
    *,
    post_day: dt.date | None = None,
    stream_phase: str | None = None,
) -> TelegramPost:
    """Claim the slot: insert the row and commit it, before anything is sent.

    Split out of send_text so a caller sending several messages in a row can
    hold on to the row even when the send fails - see publish_digest.
    """
    post = TelegramPost(
        chat_id=chat,
        kind=kind,
        status="sending",
        event_id=event_id,
        post_day=post_day,
        body=body,
        content_hash=content_hash(body),
        stream_phase=stream_phase,
    )
    session.add(post)
    try:
        session.commit()
    except IntegrityError as exc:
        # The partial unique index refused it: something else published this
        # event to this channel between already_posted() and here. Losing that
        # race is the index doing its job, not an error worth a traceback.
        session.rollback()
        raise PublishError(
            f"another post for this event in {chat} was created concurrently"
        ) from exc
    return post


def _deliver(
    session: Session,
    token: str,
    post: TelegramPost,
    *,
    preview_url: str | None = None,
) -> TelegramPost:
    """Send the message this row describes and stamp the outcome on it.

    A failed send keeps its row: it is evidence, and the index ignores `failed`
    so a retry is free.
    """
    try:
        sent = telegram.send_message(
            token, post.chat_id, post.body, preview_url=preview_url
        )
    except telegram.TelegramError as exc:
        post.status = "failed"
        post.error = str(exc)[:8000]
        session.commit()
        raise

    post.message_id = sent.message_id
    post.status = "sent"
    post.sent_at = _now()
    session.commit()
    return post


def send_text(
    session: Session,
    cfg: Config,
    body: str,
    *,
    chat_id: str | None = None,
    kind: str = "text",
    event_id: uuid_mod.UUID | None = None,
    post_day: dt.date | None = None,
    preview_url: str | None = None,
    stream_phase: str | None = None,
) -> TelegramPost:
    """Record the intent, send it, then record the outcome.

    The row is inserted and committed BEFORE the API call. Sending first and
    writing after leaves a window in which a message is live in the channel and
    unknown to the database - a crash there republishes it on the next run. This
    way the worst case is a row stuck at `sending`, which is a question to answer
    rather than a duplicate in the channel, and the partial unique index has
    already claimed the slot so a concurrent caller cannot race in.
    """
    token, chat = _chat(cfg, chat_id)
    post = _record(
        session, chat, body, kind, event_id, post_day=post_day, stream_phase=stream_phase
    )
    return _deliver(session, token, post, preview_url=preview_url)


def publish_event(
    session: Session,
    cfg: Config,
    event_id: Any,
    *,
    chat_id: str | None = None,
    force: bool = False,
) -> tuple[TelegramPost, bool]:
    """Publish one stored event, at most once per channel.

    Returns (row, was_new). A second call is a reported no-op rather than an
    error, so a pipeline can call this unconditionally for every event it has.

    `force` replaces an existing post instead of skipping it: the live message is
    deleted and re-sent, so the channel gains a corrected post rather than a
    duplicate. It is an explicit operator action - nothing scheduled should pass
    it, or every run would rewrite the channel.
    """
    _, chat = _chat(cfg, chat_id)
    event = load_event(session, event_id)
    identifier = event.id

    existing = already_posted(session, chat, identifier, "event")
    if existing is not None:
        if not force:
            return existing, False
        supersede(session, cfg, existing)

    post = send_text(
        session,
        cfg,
        render_event(event),
        chat_id=chat,
        kind="event",
        event_id=identifier,
        preview_url=_preview_url(event),
    )
    return post, True


def publish_day(
    session: Session,
    cfg: Config,
    event_id: Any,
    *,
    day: dt.date,
    check: dict[str, Any] | None = None,
    streams: Any = (),
    chat_id: str | None = None,
    force: bool = False,
    now: dt.datetime | None = None,
) -> tuple[TelegramPost, bool]:
    """Publish one event's post, at most once for the whole run.

    Returns (row, was_new), like publish_event - a second pass is a reported
    no-op, so a daily cron can call this for every event running today without
    working out which ones it has already covered. **Including tomorrow:** the
    post is one message per event and day 2 is `update_day`'s business, not a
    second send.

    `check` is that event's entry from the livestream check, when the day's check
    has run, and `streams` every stored `event_streams` row for the event - what
    earlier checks found, on today and on the days already run, and the fallback
    when this one found nothing. The competition's identity comes from the stored
    event; only the stream answer comes from the agent.
    """
    _, chat = _chat(cfg, chat_id)
    event = load_event(session, event_id)
    identifier = event.id

    existing = day_post_for(session, chat, identifier)
    if existing is not None:
        if not force:
            return existing, False
        supersede(session, cfg, existing)

    post = send_text(
        session,
        cfg,
        render_day(event, today=day, check=check, streams=streams, now=now),
        chat_id=chat,
        kind="daily",
        event_id=identifier,
        post_day=day,
        preview_url=_preview_url(event),
        # Stamped here as well as in `update_day`, so the first lifecycle tick
        # after this post has something to compare against. Left null it would
        # read as a phase change on the very next tick and earn a pointless edit.
        stream_phase=phase_of_day(rows_on(streams, day), now=now),
    )
    return post, True


def refresh_day(
    session: Session,
    cfg: Config,
    event_id: Any,
    *,
    day: dt.date,
    check: dict[str, Any] | None = None,
    streams: Any = (),
    chat_id: str | None = None,
    now: dt.datetime | None = None,
) -> tuple[TelegramPost, str]:
    """Bring one day-of post up to date with what the check now knows.

    Returns (row, outcome) where outcome is `sent`, `replaced` or `unchanged`.

    This is what the retry ladder needs and `publish_day` cannot give it. A
    second `publish_day` on the same day is a deliberate no-op - that is what
    keeps a daily cron from reposting - and `force` is the opposite extreme, a
    blanket replace that rewrites every post whether or not anything about it
    moved. Neither is "the 15:00 check finally found the stream; that one post is
    now wrong".

    The test is `content_hash`, which exists for exactly this question
    (`models.py`, `render.content_hash`): render the post as it would be written
    now, and compare the fingerprint against the one stored when it was sent. A
    run that changed nothing sends nothing, so the ticker can call this on every
    tick for every event and cost the channel nothing.

    An event with no post yet gets one. That is not the ladder's main job - the
    morning `post-today` posts everything - but a morning send that failed
    should heal on the next tick rather than leave the event silent all day.

    Prefer `update_day`: this one replaces the message on every change, which was
    right when a post lived for a day and is heavy-handed now that it lives for
    the whole run.
    """
    _, chat = _chat(cfg, chat_id)
    event = load_event(session, event_id)
    identifier = event.id
    body = render_day(event, today=day, check=check, streams=streams, now=now)

    existing = day_post_for(session, chat, identifier)
    if existing is not None:
        if existing.content_hash == content_hash(body):
            return existing, "unchanged"
        # Delete and re-send rather than edit: the channel gains a corrected
        # post rather than a duplicate, and `supersede` frees the slot the
        # partial unique index is holding.
        supersede(session, cfg, existing)

    post = send_text(
        session,
        cfg,
        body,
        chat_id=chat,
        kind="daily",
        event_id=identifier,
        post_day=day,
        preview_url=_preview_url(event),
        stream_phase=phase_of_day(rows_on(streams, day), now=now),
    )
    return post, "sent" if existing is None else "replaced"


def update_day(
    session: Session,
    cfg: Config,
    event_id: Any,
    *,
    day: dt.date,
    check: dict[str, Any] | None = None,
    streams: Any = (),
    chat_id: str | None = None,
    now: dt.datetime | None = None,
) -> tuple[TelegramPost, str]:
    """Move one day-of post to whatever the broadcast is doing now.

    Returns (row, outcome) where outcome is `sent`, `edited`, `replaced` or
    `unchanged`.

    This is `refresh_day` with one distinction added, and it exists because the
    post is no longer written once. A broadcast walks four phases in an afternoon
    - scheduled, starting in an hour, live, finished (`render.phase_of_day`) -
    and the post outlives all of them, because there is one per event for the
    whole run rather than one per day. A post that announced each change by
    deleting itself and re-sending would put a dozen messages in the channel for
    a three-day championship, ping a dozen times, and break every link anyone had
    shared to the previous eleven.

    So: **every change is a silent edit, except two.**

    - **A broadcast going live.** An edit keeps the message's id, its position
      and its shared links, and Telegram notifies nobody - which is right for
      "starts in an hour" and for "finished", and precisely wrong for the one
      moment a reader wants to be told about.
    - **The run reaching a new day.** Same argument, one scale up: day 2 of a
      championship starting is news, and a post that quietly rewrote itself
      overnight would leave the channel showing "Day 2 of 3" in a message nobody
      was told had changed.

    Both delete and re-send, so the post arrives at the bottom of the channel
    with a notification the way the morning post did - and, because `post_day`
    is not part of the key any more, the channel still holds exactly one message
    for the event.

    `stream_phase` and `post_day` on the row are what make those comparisons
    instead of guesses: the post remembers which phase and which day it is
    showing, so a second tick inside the live phase edits or does nothing, and
    only the crossings re-send.

    Two guards on top of `refresh_day`'s hash test. A row whose message_id is
    null describes a send that never landed, and there is nothing to edit, so it
    is replaced. And a phase that moved without moving the text still writes the
    row back, or the transition would be re-detected on every tick forever.
    """
    token, chat = _chat(cfg, chat_id)
    event = load_event(session, event_id)
    identifier = event.id
    body = render_day(event, today=day, check=check, streams=streams, now=now)
    phase = phase_of_day(rows_on(streams, day), now=now)

    existing = day_post_for(session, chat, identifier)
    if existing is None:
        # No post for this event yet. The morning `post-today` sends these; a
        # send that failed then should heal here rather than leave the event
        # silent all day, which is the bargain `refresh_day` already strikes.
        post = send_text(
            session,
            cfg,
            body,
            chat_id=chat,
            kind="daily",
            event_id=identifier,
            post_day=day,
            preview_url=_preview_url(event),
            stream_phase=phase,
        )
        return post, "sent"

    if (
        existing.content_hash == content_hash(body)
        and existing.stream_phase == phase
        and existing.post_day == day
    ):
        return existing, "unchanged"

    going_live = phase == PHASE_LIVE and existing.stream_phase != PHASE_LIVE
    # Forwards only. A `--day` in the past - an operator re-rendering yesterday -
    # must not announce that the run has moved on to a day it has already left.
    new_day = existing.post_day is not None and day > existing.post_day
    if going_live or new_day or existing.message_id is None:
        supersede(session, cfg, existing)
        post = send_text(
            session,
            cfg,
            body,
            chat_id=chat,
            kind="daily",
            event_id=identifier,
            post_day=day,
            preview_url=_preview_url(event),
            stream_phase=phase,
        )
        return post, "replaced"

    try:
        telegram.edit_message_text(
            token,
            existing.chat_id,
            existing.message_id,
            body,
            preview_url=_preview_url(event),
        )
    except telegram.TelegramError as exc:
        # "not modified" is the outcome the edit wanted: the channel already
        # reads the way we were trying to make it read. Unreachable while the
        # hash test above holds, and reachable across a render.py change that
        # rewrote a body without changing what it says.
        if telegram.NOT_MODIFIED not in str(exc).lower():
            existing.error = str(exc)[:8000]
            session.commit()
            raise

    existing.body = body
    existing.content_hash = content_hash(body)
    existing.stream_phase = phase
    # Which day this message is now showing. Only ever forwards: a re-render of
    # an earlier day corrects the text without rewinding what the post is about.
    existing.post_day = max(existing.post_day or day, day)
    existing.error = None
    session.commit()
    return existing, "edited"


def publish_week(
    session: Session,
    cfg: Config,
    events: list[Event],
    *,
    monday: dt.date,
    chat_id: str | None = None,
    force: bool = False,
) -> tuple[list[TelegramPost], bool]:
    """Publish the Monday roundup, at most once for the week it covers.

    Returns (rows, was_new). Keyed on the week rather than on any single event -
    the roundup belongs to none of them - so a cron that fires twice on a Monday,
    or a retry after a failed run, sends nothing the second time.

    Like publish_digest, a part that fails stops the batch: a roundup with a hole
    in the middle still reads as a complete one.
    """
    token, chat = _chat(cfg, chat_id)

    existing = already_posted_period(session, chat, "weekly", monday)
    if existing:
        if not force:
            return existing, False
        for post in existing:
            supersede(session, cfg, post)

    posts: list[TelegramPost] = []
    for body in render_week(events, monday=monday):
        post = _record(session, chat, body, "weekly", None, post_day=monday)
        posts.append(post)
        try:
            _deliver(session, token, post)
        except telegram.TelegramError:
            break
    return posts, True


def publish_month(
    session: Session,
    cfg: Config,
    events: list[Event],
    *,
    first: dt.date,
    chat_id: str | None = None,
    force: bool = False,
) -> tuple[list[TelegramPost], bool]:
    """Publish the calendar-month roundup, at most once for the month it covers.

    Returns (rows, was_new), like publish_week, and for the same reason: the
    roundup belongs to no single event, so it is keyed on the month's 1st
    through `uq_telegram_posts_period`. A cron that fires twice on the 1st, or a
    retry after a failed run, sends nothing the second time - which is the whole
    difference from publish_digest, whose rolling window is legitimately
    repeatable and so carries no post_day at all.

    Like publish_week and publish_digest, a part that fails stops the batch: a
    roundup with a hole in the middle still reads as a complete one.
    """
    token, chat = _chat(cfg, chat_id)

    existing = already_posted_period(session, chat, "monthly", first)
    if existing:
        if not force:
            return existing, False
        for post in existing:
            supersede(session, cfg, post)

    posts: list[TelegramPost] = []
    for body in render_month(events, first=first):
        post = _record(session, chat, body, "monthly", None, post_day=first)
        posts.append(post)
        try:
            _deliver(session, token, post)
        except telegram.TelegramError:
            break
    return posts, True


def publish_digest(
    session: Session,
    cfg: Config,
    events: list[Event],
    *,
    days: int,
    chat_id: str | None = None,
) -> list[TelegramPost]:
    """Render a window of events and send it, one message per part, in order.

    Not idempotent, and deliberately: a roundup of what is coming up is
    legitimately repeatable - next week's is a different post about an
    overlapping set of events - so digest rows carry no event_id, no post_day,
    and the partial unique index leaves them alone. Nothing schedules this, so
    the operator running it is the only thing that decides a digest goes out.

    publish_month is the scheduled sibling: same shape of post, but keyed on the
    month it covers, because "August 2026" asked for twice is one post and "the
    next 30 days" asked for twice is two.

    A part that fails stops the batch rather than skipping ahead: a digest with a
    hole in the middle still reads as a complete one, which is worse than a short
    one. Nothing is raised - the failed row is the last entry of the list that
    comes back, so `[post.status for post in posts]` is the whole story and
    `posts[-1].error` is the reason.
    """
    token, chat = _chat(cfg, chat_id)

    posts: list[TelegramPost] = []
    for body in render_digest(events, days=days):
        post = _record(session, chat, body, "digest", None)
        posts.append(post)
        try:
            _deliver(session, token, post)
        except telegram.TelegramError:
            break
    return posts


def currently_pinned(session: Session, chat_id: str) -> list[TelegramPost]:
    """Every message this pipeline believes it has pinned in a channel.

    A list rather than one row: nothing stops two runs from both pinning, and
    unpinning only the newest would strand the older one at the top forever.
    """
    stmt = (
        select(TelegramPost)
        .where(TelegramPost.chat_id == chat_id, TelegramPost.pinned_at.is_not(None))
        .order_by(TelegramPost.id)
    )
    return list(session.scalars(stmt))


def pin_post(
    session: Session, cfg: Config, post: TelegramPost, *, keep: bool = False
) -> list[TelegramPost]:
    """Pin this message and unpin whatever the bot had pinned before it.

    Returns the rows it unpinned. Pinning first and unpinning second, on purpose:
    Telegram lets several messages be pinned at once, so this order never leaves
    the channel with nothing at the top, and a failure partway leaves one message
    too many pinned rather than none.

    Only rows carrying `pinned_at` are unpinned - messages this pipeline pinned
    and recorded. A message an operator pinned by hand is invisible here and
    stays where they put it.

    In a channel this needs the `can_edit_messages` administrator right; see
    telegram.pin_message. Raising is left to the caller to decide about: the
    message is already published by the time this runs, so a channel that has
    not granted the right should cost the run its pin, not its post.
    """
    token, _ = require_telegram(cfg)
    if post.message_id is None:
        raise PublishError("cannot pin a post that was never sent")

    previous = [
        row for row in currently_pinned(session, post.chat_id) if row.id != post.id
    ]

    telegram.pin_message(token, post.chat_id, post.message_id)
    post.pinned_at = _now()
    session.commit()

    if keep:
        return []
    for row in previous:
        if row.message_id is not None:
            telegram.unpin_message(token, row.chat_id, row.message_id)
        row.pinned_at = None
    session.commit()
    return previous
