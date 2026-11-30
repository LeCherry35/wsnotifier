"""Sending a post and recording it, as one operation.

This is the seam the pipelines will call. `telegram.py` knows how to talk to the
API and nothing about the database; `render.py` knows how an event should look
and nothing about either; this module is the only place the three meet.

The ordering below is the whole point of the module - see send_text.
"""

from __future__ import annotations

import datetime as dt
import uuid as uuid_mod
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from wsnotifier import countries, telegram
from wsnotifier import timecodes as timecodes_mod
from wsnotifier.config import Config, require_telegram
from wsnotifier.models import Event, EventStream, TelegramPost
from wsnotifier.render import (
    content_hash,
    render_day,
    render_digest,
    render_event,
    render_timecodes,
    render_week,
    run_is_over,
    zone_of,
)


class PublishError(RuntimeError):
    """Nothing to publish, or nothing to publish it to."""


#: The kinds of post a reader can comment on, and so the ones worth watching the
#: update queue for after a send. A roundup carries no comment thread anyone
#: replies to, and a chapter list *is* a comment.
COMMENTABLE = ("event", "daily")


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


def drop_banned(events: Any, banned: frozenset[str]) -> list[Event]:
    """The events of this set the channel is allowed to publish.

    Applied by the caller rather than folded into the `select_*` queries below,
    for two reasons.

    The first is that not every caller of a selector is publishing.
    `select_events_on` also feeds `cli.cmd_iwwfea`, which posts nothing. The ban
    stops at publishing - research, ingest, export, the day-of check and the
    iwwfed-ea.net pass all go on collecting these events - so that caller must
    keep seeing everything. A `banned=` argument it had to remember *not* to pass
    would put that carve-out in an absence, where nobody would find it.

    The second is the count. Every posting command reports how many events the
    ban held back, which is the project's standing idiom for an exclusion
    (`registry.Counts.skipped`, `iwwf.build_leads`): the alternative is a short
    roundup that explains itself in a debugging session rather than in the log.
    Filtering here leaves the caller holding both lists.

    The comparison is `countries.canonical`, not string equality - a ban on
    Russia must also hold an event stored as "Russian Federation" - which is
    also why this is Python rather than a WHERE clause. Every caller has a
    window of a few dozen events, so the cost is nothing.

    `publish_event` and `publish_day` do not go through here. They take an event
    id straight from an operator and reach no selector at all, so they carry
    their own guard (`_refuse_if_banned`).
    """
    if not banned:
        return list(events)
    return [event for event in events if not countries.is_banned(event.country, banned)]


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
        .where(Event.cancelled.is_(False))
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
        .where(Event.cancelled.is_(False))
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
        .where(Event.cancelled.is_(False))
        .where(Event.start_date <= sunday)
        .where(func.coalesce(Event.end_date, Event.start_date) >= monday)
        .order_by(Event.start_date, Event.name)
    )
    return list(session.scalars(stmt)), monday


def select_events_on(session: Session, day: dt.date, *, settle: int = 0) -> list[Event]:
    """Every event running on `day`, multi-day competitions included.

    The same question livestream.select_todays_events asks the database for the
    agent pipeline, but for an arbitrary date rather than SQL's `now()`, so a
    day-of post can be rehearsed for tomorrow and tested without freezing time.

    `settle` keeps an event in the answer for that many days past its last one,
    and only `post-today --refresh` passes it: a post turns into its final
    version the day after the run (`render.run_is_over`; an IWWF one can turn
    on the last evening), which is a day this query would otherwise no longer
    return the event on.

    Nothing that *starts* a conversation with the channel may use it. A finished
    event is not news, and `post-today` without `--refresh` asks with the
    default 0 for exactly that reason.
    """
    ends_after = day - dt.timedelta(days=settle)
    stmt = (
        select(Event)
        .where(Event.cancelled.is_(False))
        .where(Event.start_date <= day)
        .where(func.coalesce(Event.end_date, Event.start_date) >= ends_after)
        .order_by(Event.start_date, Event.name)
    )
    return list(session.scalars(stmt))


def local_day(event: Event, now: dt.datetime | None = None) -> dt.date:
    """Today's date at the venue. UTC for an event with no stored timezone.

    The day a day-of post is about. A run's dates are the venue's, so its post
    arrives, and moves to the next day, at the venue's midnight - not at UTC's,
    which is the middle of the competition day in Asia.
    """
    return (now or _now()).astimezone(zone_of(event)).date()


#: How far the venue's date can sit from UTC's, in days: UTC+14 is a day ahead,
#: UTC-12 a day behind.
_ZONE_SPREAD = 1


def select_events_today(
    session: Session, *, now: dt.datetime | None = None, settle: int = 0
) -> list[tuple[Event, dt.date]]:
    """Every event running today *at its venue*, with that date.

    `select_events_on` for the scheduled path, where there is no single
    "today": the query takes every event within a day of UTC's date, and each
    is then asked about its own (`local_day`). `settle` is `select_events_on`'s.
    """
    moment = now or _now()
    utc_day = moment.date()
    stmt = (
        select(Event)
        .where(Event.cancelled.is_(False))
        .where(Event.start_date <= utc_day + dt.timedelta(days=_ZONE_SPREAD))
        .where(
            func.coalesce(Event.end_date, Event.start_date)
            >= utc_day - dt.timedelta(days=_ZONE_SPREAD + settle)
        )
        .order_by(Event.start_date, Event.name)
    )
    found: list[tuple[Event, dt.date]] = []
    for event in session.scalars(stmt):
        day = local_day(event, moment)
        last = last_day_of(event)
        if last is None or event.start_date is None:
            continue
        if event.start_date <= day <= last + dt.timedelta(days=settle):
            found.append((event, day))
    return found


def last_day_of(event: Event) -> dt.date | None:
    """The final day of this event's run. None if it has no dates at all.

    `end_date` is routinely null - a one-day event stores only `start_date`, and
    the CWSA Asian Championship is one - so `coalesce(end_date, start_date)` is
    the rule everywhere, and this is that rule in Python for the callers holding
    a loaded row rather than a query.
    """
    return event.end_date or event.start_date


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


def _live_period_posts(session: Session, chat_id: str, kind: str):
    """The live roundup rows of one kind, in send order, as an unfiltered query.

    Both callers below want the same four conditions - this chat, this kind, no
    event, and a status that still describes a message in the channel - and
    differ only in what they ask of `post_day`. Writing the filter twice is how
    the two drift apart.
    """
    return (
        select(TelegramPost)
        .where(
            TelegramPost.chat_id == chat_id,
            TelegramPost.event_id.is_(None),
            TelegramPost.kind == kind,
            TelegramPost.status.notin_(("failed", "superseded")),
        )
        .order_by(TelegramPost.id)
    )


#: The scheduled roundups, which a running event's post must sit below.
ROUNDUPS = ("weekly", "monthly")


def newest_roundup(session: Session, chat_id: str) -> int | None:
    """The message id of the newest live roundup in a channel, if there is one.

    Telegram appends, and ids only grow, so a day-of post with a smaller id
    than this is above a roundup - see `update_day`.
    """
    stmt = select(func.max(TelegramPost.message_id)).where(
        TelegramPost.chat_id == chat_id,
        TelegramPost.event_id.is_(None),
        TelegramPost.kind.in_(ROUNDUPS),
        TelegramPost.status.notin_(("failed", "superseded")),
    )
    return session.scalar(stmt)


def last_post(session: Session, chat_id: str) -> TelegramPost | None:
    """The newest message of ours still in a channel, posts kept for their
    comments included."""
    stmt = (
        select(TelegramPost)
        .where(
            TelegramPost.chat_id == chat_id,
            TelegramPost.message_id.is_not(None),
            or_(TelegramPost.status == "sent", TelegramPost.kept_at.is_not(None)),
        )
        .order_by(TelegramPost.message_id.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


def already_posted_period(
    session: Session, chat_id: str, kind: str, post_day: dt.date
) -> list[TelegramPost]:
    """Live posts covering a period rather than an event - the Monday roundups.

    A list, because a roundup too long for one message is several rows for the
    same week, and replacing it means retiring all of them.
    """
    stmt = _live_period_posts(session, chat_id, kind).where(
        TelegramPost.post_day == post_day
    )
    return list(session.scalars(stmt))


def select_banned_posts(
    session: Session, chat_id: str, banned: frozenset[str]
) -> list[tuple[TelegramPost, Event]]:
    """The live posts in one channel about an event now banned.

    What `drop_banned` cannot reach. Adding a country to BANNED_COUNTRIES stops
    the next post; it says nothing about the ones already in the channel, and a
    ban whose first day leaves the offending event pinned at the top is not a
    ban. This is the query behind `wsnotifier retire-banned`.

    One channel, like every other post command, rather than a sweep of the
    table. `telegram_posts` outlives any single configuration - a development
    machine restored from production's database holds rows for a channel its bot
    was never in - and a delete aimed at a chat the caller is not configured for
    can only fail. Scoping to the chat is what makes "nothing to retire" the
    honest answer there instead of a Forbidden.

    The event rides along with each row because the caller is about to delete a
    message and should be able to say which competition it was about.

    Live posts only - the same `failed`/`superseded` predicate `already_posted`
    uses, for the same reason: neither describes a message that is in the
    channel, and superseding one twice would be an error about nothing. The one
    exception is a replaced post that was left up for its comments (`kept_at`):
    its message is still there, so it is in the answer too.

    Roundups are out of reach here and always will be: `weekly`, `monthly` and
    `digest` rows carry no `event_id`, because they belong to a period rather
    than to any one competition. They correct themselves on the next scheduled
    run, now that every selection is filtered.
    """
    if not banned:
        return []
    stmt = (
        select(TelegramPost, Event)
        .join(Event, TelegramPost.event_id == Event.id)
        .where(TelegramPost.chat_id == chat_id)
        .where(
            or_(
                TelegramPost.status.notin_(("failed", "superseded")),
                TelegramPost.kept_at.is_not(None),
            )
        )
        .order_by(TelegramPost.id)
    )
    return [
        (post, event)
        for post, event in session.execute(stmt)
        if countries.is_banned(event.country, banned)
    ]


def supersede(
    session: Session, cfg: Config, post: TelegramPost, *, keep: bool = False
) -> None:
    """Delete the live message this row describes, and retire the row.

    Deleting before retiring, for the same reason send_text records before
    sending: if the delete fails the row still describes what is in the channel.
    A message Telegram no longer knows about ("message to delete not found") is
    the outcome we wanted, so that one refusal is not an error.

    The row is kept rather than deleted - it is the record of a message that was
    live - but `superseded` is outside the unique index, so the slot is free.

    `keep` retires the row and leaves the message where it is, stamped
    `kept_at`: deleting a channel post deletes its comment thread, and a post
    readers answered is theirs as much as ours (`has_reader_comments`). Without
    it, a row kept earlier loses its message like any other.
    """
    if keep:
        post.kept_at = _now()
    else:
        token, _ = require_telegram(cfg)
        if post.message_id is not None:
            try:
                telegram.delete_message(token, post.chat_id, post.message_id)
            except telegram.TelegramError as exc:
                if telegram.NOT_DELETED not in str(exc).lower():
                    raise
        post.kept_at = None
    post.status = "superseded"
    session.commit()


def has_reader_comments(post: TelegramPost) -> bool:
    """Has anyone commented under this post's message? See `collect_comments`."""
    return post.message_id is not None and (post.reader_comments or 0) > 0


def _count_comments(session: Session, comments: Iterable[telegram.Comment]) -> int:
    """Add the comments seen in the update queue to the posts they hang under.

    Returns how many were matched. A comment under a thread no row knows - a
    post sent before the thread was captured, a message in some other chat - is
    dropped, which is all that can be done with it.
    """
    counted = 0
    for comment in comments:
        stmt = select(TelegramPost).where(
            TelegramPost.discussion_chat_id == str(comment.chat_id),
            TelegramPost.discussion_message_id == comment.thread_id,
        )
        for post in session.scalars(stmt):
            post.reader_comments = (post.reader_comments or 0) + 1
            counted += 1
    if counted:
        session.commit()
    return counted


def collect_comments(session: Session, cfg: Config) -> int:
    """Read the update queue and count the reader comments in it.

    Returns how many were counted. The Bot API has no way to ask whether a post
    has comments; they arrive once, as updates, and leave the queue after 24
    hours. So the quarter-hourly `post-today` reads the queue before it decides
    anything, and what it finds is on the row by the time a post is replaced
    (`supersede`). The auto-forwards met on the way are stored like any other
    (`_adopt`).

    Best effort, like `link_discussion`: a queue that cannot be read costs this
    run its count and nothing else.
    """
    token, _ = require_telegram(cfg)
    try:
        forwards, comments = telegram.drain_updates(token)
    except telegram.TelegramError:
        return 0
    _adopt(session, forwards)
    return _count_comments(session, comments)


def _adopt(session: Session, forwards: Iterable[telegram.ForwardedPost]) -> int:
    """Store the auto-forwards that belong to posts we were not asking about.

    An update is offered once. A drain aimed at one post routinely turns up the
    forwards of others - a morning `post-today` sends five - and dropping them
    would mean those five can never be commented on again. Returns how many rows
    were matched, for the caller's log.

    Only rows with nothing stored are touched: a mapping already on the row is
    the one a comment is hanging under, and a stale forward must not move it.
    """
    linked = 0
    for forward in forwards:
        stmt = select(TelegramPost).where(
            TelegramPost.message_id == forward.origin_message_id,
            TelegramPost.discussion_message_id.is_(None),
            TelegramPost.status.notin_(("failed", "superseded")),
        )
        for post in session.scalars(stmt):
            if not forward.is_copy_of(post.chat_id, forward.origin_message_id):
                continue
            post.discussion_chat_id = str(forward.chat_id)
            post.discussion_message_id = forward.message_id
            linked += 1
    if linked:
        session.commit()
    return linked


def link_discussion(
    session: Session,
    cfg: Config,
    post: TelegramPost,
    *,
    rounds: int = telegram.FORWARD_ROUNDS,
    wait: int = telegram.FORWARD_WAIT,
) -> bool:
    """Find and store where this post's comments live. True if it was found.

    A Telegram comment is a message in the channel's linked discussion group,
    replying to the copy Telegram forwards there by itself. The Bot API never
    returns that copy's id: it arrives as an update carrying
    `is_automatic_forward` and expires after 24 hours. So the id is caught at
    send time and kept on the row, and `publish_timecodes` - run by hand days
    after the event - reads it rather than hunting for it.

    Best effort, deliberately. A channel with no linked group, a bot that is not
    in the group, a bot whose privacy mode hides the forward: none of those are
    reasons for the post itself to fail, and the post is already live by the time
    this runs. The failure surfaces later, loudly, when something tries to
    comment - and `wsnotifier link-discussion` sets the pair by hand.
    """
    if post.message_id is None:
        return False

    token, _ = require_telegram(cfg)
    try:
        found, others, comments = telegram.find_forwarded(
            token, post.chat_id, post.message_id, rounds=rounds, wait=wait
        )
    except telegram.TelegramError:
        # A 409 (webhook set) or a network fault. Nothing about the post that
        # was just sent is wrong; only its comment thread is unknown.
        return False

    _adopt(session, others)
    # This drain consumed them, so nothing else will ever see them.
    _count_comments(session, comments)
    if found is None:
        return False

    post.discussion_chat_id = str(found.chat_id)
    post.discussion_message_id = found.message_id
    session.commit()
    return True


def set_discussion(
    session: Session, post: TelegramPost, chat_id: str, message_id: int
) -> None:
    """Record a comment thread by hand - the escape hatch behind `link-discussion`.

    For the posts the capture above could not reach: everything published before
    this feature existed, and anything sent while the bot was out of the group.
    The forwards those produced are long gone from the update queue, and the id
    is recoverable by eye - open the post's comments, copy a link to the thread's
    first message, and its trailing number is what goes here.
    """
    post.discussion_chat_id = chat_id
    post.discussion_message_id = message_id
    session.commit()


def discussion_target(session: Session, cfg: Config, post: TelegramPost) -> tuple[str, int]:
    """(group chat, message to reply to) for commenting under `post`.

    One retry drain first, for a post sent earlier the same day whose forward is
    still in the queue - the capture at send time can miss it when the bot joined
    the group late, or when the send happened on a machine that never polled.

    A PublishError rather than a fallback to an in-channel reply. A reply is a
    second message in the feed, which is the shape this exists to get away from,
    and a silent downgrade would hide a discussion group that is misconfigured.
    """
    if post.discussion_message_id is None:
        link_discussion(session, cfg, post)

    if post.discussion_chat_id is None or post.discussion_message_id is None:
        raise PublishError(
            f"{post.kind} message {post.message_id} in {post.chat_id} has no comment "
            f"thread stored: the bot must be in the channel's discussion group when "
            f"the post is sent, or set it by hand with `wsnotifier link-discussion`"
        )
    return post.discussion_chat_id, post.discussion_message_id


def _record(
    session: Session,
    chat: str,
    body: str,
    kind: str,
    event_id: uuid_mod.UUID | None,
    *,
    post_day: dt.date | None = None,
    part: int = 1,
    stream_id: int | None = None,
) -> TelegramPost:
    """Claim the slot: insert the row and commit it, before anything is sent.

    Split out of send_text so a caller sending several messages in a row can
    hold on to the row even when the send fails - see publish_digest.

    `part` counts a split roundup's messages from 1 and is part of the period
    index's key, so a window too big for one message can be stored as the several
    rows it is actually sent as.
    """
    post = TelegramPost(
        chat_id=chat,
        kind=kind,
        status="sending",
        event_id=event_id,
        post_day=post_day,
        part=part,
        body=body,
        content_hash=content_hash(body),
        stream_id=stream_id,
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
    reply_to: int | None = None,
) -> TelegramPost:
    """Send the message this row describes and stamp the outcome on it.

    A failed send keeps its row: it is evidence, and the index ignores `failed`
    so a retry is free.

    Always without a sound. Every message the channel gets comes through here,
    and none of them is worth a phone buzzing: a post arrives at the venue's
    midnight, which is any hour of the reader's day.
    """
    try:
        sent = telegram.send_message(
            token,
            post.chat_id,
            post.body,
            preview_url=preview_url,
            reply_to=reply_to,
            disable_notification=True,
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
    post = _record(session, chat, body, kind, event_id, post_day=post_day)
    sent = _deliver(session, token, post, preview_url=preview_url)
    if cfg.telegram_comments and sent.kind in COMMENTABLE and sent.status == "sent":
        # The one moment the auto-forward can be caught. It is offered once and
        # leaves the queue after 24 hours, so a chapter list posted next week
        # depends on this call having happened - see link_discussion.
        link_discussion(session, cfg, sent)
    return sent


def _refuse_if_banned(cfg: Config, event: Event) -> None:
    """Stop a post about a country the channel refuses to promote.

    The selectors above cover every scheduled path, because every scheduled path
    goes through one. This covers the two that start from an event id an
    operator typed - `publish_event` and `publish_day` - which reach no selector
    at all and would otherwise be the one way round the ban.

    A PublishError rather than a quiet skip: somebody named this event, and
    "posted nothing, said nothing" is the wrong answer to that. `cli` already
    prints it and exits non-zero.
    """
    if countries.is_banned(event.country, cfg.banned_countries):
        raise PublishError(
            f"{event.name} is held in {event.country}, which BANNED_COUNTRIES "
            f"keeps out of the channel"
        )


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
    _refuse_if_banned(cfg, event)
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
    if existing is not None:
        _carry(session, cfg, event, existing, post)
    return post, True


def publish_day(
    session: Session,
    cfg: Config,
    event_id: Any,
    *,
    day: dt.date,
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

    `streams` is every stored `event_streams` row for the event - what the
    livestream checks found, on today and on the days already run - and the only
    source of the post's links (`render.render_day`). The competition's identity
    comes from the stored event.
    """
    _, chat = _chat(cfg, chat_id)
    event = load_event(session, event_id)
    _refuse_if_banned(cfg, event)
    identifier = event.id

    existing = day_post_for(session, chat, identifier)
    if existing is not None:
        if not force:
            return existing, False
        supersede(session, cfg, existing, keep=has_reader_comments(existing))

    post = send_text(
        session,
        cfg,
        render_day(
            event, today=day, streams=streams, now=now, banned=cfg.banned_countries
        ),
        chat_id=chat,
        kind="daily",
        event_id=identifier,
        post_day=day,
        preview_url=_preview_url(event),
    )
    if existing is not None:
        _carry(session, cfg, event, existing, post)
    return post, True


def refresh_final(
    session: Session, cfg: Config, event: Event, *, chat_id: str | None = None
) -> str:
    """Re-render a finished event's final post after its results were recorded.

    A silent in-place edit (`update_day` on the last day); `skipped` when the
    event never had a post. Returns `update_day`'s outcome.
    """
    from wsnotifier import streams as streams_mod

    last = last_day_of(event)
    if last is None:
        return "skipped"
    streams = streams_mod.select_for_events(session, [event.id]).get(event.id, [])
    _, outcome = update_day(
        session, cfg, event.id, day=last, streams=streams, chat_id=chat_id
    )
    return outcome


def update_day(
    session: Session,
    cfg: Config,
    event_id: Any,
    *,
    day: dt.date,
    streams: Any = (),
    chat_id: str | None = None,
    now: dt.datetime | None = None,
) -> tuple[TelegramPost | None, str]:
    """Bring one event's post up to date with what is known now.

    Returns (row, outcome) where outcome is `sent`, `edited`, `replaced`,
    `unchanged`, or `skipped` - the last with no row, for a day already past
    that has no post to move.

    The test is `content_hash` (`render.content_hash`): render the post as it
    would be written now, and compare the fingerprint against the one stored
    when it was last written. A run that changed nothing sends nothing, so the
    ticker can call this on every tick for every event and cost the channel
    nothing.

    **Every change is an edit in place, except two that send the post again.**
    An edit keeps the message's id, its position and its shared links - which
    is right for a stream link found at 15:00. A message cannot be moved,
    though, and a running event's post belongs at the foot of the channel, so
    it is sent again, as a new message, when:

    - **the run reaches a new day.** `day` is the venue's date
      (`local_day`), so this is the first call after midnight there;
    - **a roundup has landed below it** (`newest_roundup`). The Monday
      roundups go out at UTC's midnight, hours after an Asian venue's, and
      would otherwise sit under the championship that is on.

    Either way it is still one live post for the event. The message it
    replaces is deleted - unless readers commented under it, when it stays
    where it is, as it read (`supersede`'s `keep`): deleting a post deletes
    its comment thread. Our own chapter lists are sent again under the new
    post (`carry_timecodes`).

    Neither re-send fires once the run is over: `cli.cmd_post_today` clamps
    the day it renders to the last day of the run, and a finished event's post
    is a record, not something to keep in view. The post's last change is the
    one that turns it into `render.render_final`, an edit like any other. A row
    whose message_id is null describes a send that never landed, and there is
    nothing to edit, so it is replaced.
    """
    token, chat = _chat(cfg, chat_id)
    event = load_event(session, event_id)
    identifier = event.id
    body = render_day(
        event, today=day, streams=streams, now=now, banned=cfg.banned_countries
    )

    existing = day_post_for(session, chat, identifier)
    if existing is None:
        # No post for this event yet: the run's first day has begun at the
        # venue, or an earlier send failed and heals here rather than leave the
        # event silent all day.
        #
        # Not for a day already gone: the refresh reaches the day after a run so
        # the post can go final, and a first post then would announce a finished
        # competition.
        if day < local_day(event, now):
            return None, "skipped"

        post = send_text(
            session,
            cfg,
            body,
            chat_id=chat,
            kind="daily",
            event_id=identifier,
            post_day=day,
            preview_url=_preview_url(event),
        )
        return post, "sent"

    # Forwards only. A `--day` in the past - an operator re-rendering yesterday -
    # must not announce that the run has moved on to a day it has already left.
    new_day = existing.post_day is not None and day > existing.post_day
    newest = newest_roundup(session, chat)
    buried = (
        existing.message_id is not None
        and newest is not None
        and existing.message_id < newest
        and (existing.post_day is None or day >= existing.post_day)
        and not run_is_over(event, today=day, now=now)
    )
    resend = new_day or buried or existing.message_id is None

    if (
        not resend
        and existing.content_hash == content_hash(body)
        and existing.post_day == day
    ):
        return existing, "unchanged"

    if resend:
        supersede(session, cfg, existing, keep=has_reader_comments(existing))
        post = send_text(
            session,
            cfg,
            body,
            chat_id=chat,
            kind="daily",
            event_id=identifier,
            post_day=day,
            preview_url=_preview_url(event),
        )
        _carry(session, cfg, event, existing, post)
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
    # Which day this message is now showing. Only ever forwards: a re-render of
    # an earlier day corrects the text without rewinding what the post is about.
    existing.post_day = max(existing.post_day or day, day)
    existing.edited_at = _now()
    existing.error = None
    session.commit()
    return existing, "edited"


def already_posted_stream(
    session: Session, chat_id: str | Sequence[str], stream_id: int
) -> list[TelegramPost]:
    """The live chapter posts for one broadcast. Mirrors `uq_telegram_posts_stream`.

    A list, because a chapter list too long for one message is several rows for
    the same broadcast and replacing it means retiring all of them.

    Several chats may be asked about at once, and `publish_timecodes` does: a
    chapter list now lives in the discussion group, and the ones sent before it
    did are rows in the channel. Looking only where the next one would go would
    post a second copy of chapters that are already published.
    """
    chats = [chat_id] if isinstance(chat_id, str) else list(chat_id)
    stmt = (
        select(TelegramPost)
        .where(
            TelegramPost.chat_id.in_(chats),
            TelegramPost.stream_id == stream_id,
            TelegramPost.kind == "timecodes",
            TelegramPost.status.notin_(("failed", "superseded")),
        )
        .order_by(TelegramPost.id)
    )
    return list(session.scalars(stmt))


def publish_timecodes(
    session: Session,
    cfg: Config,
    stream: Any,
    event: Event,
    timecodes: Any,
    *,
    chat_id: str | None = None,
    force: bool = False,
) -> tuple[list[TelegramPost], bool]:
    """Publish one broadcast's chapters as a comment under that event's post.

    Returns (rows, was_new), like the other publishers: a second call is a
    reported no-op, and `force` retires the live messages and sends again.

    A comment, not a reply in the channel: the message goes to the linked
    discussion group and replies to the copy Telegram auto-forwarded there, which
    is exactly what a person commenting on the post does. So these rows carry the
    *group's* chat id rather than the channel's - which is what `supersede` needs
    for `--force` to delete the right message.

    There must be something to comment under. An event with no live post, or a
    post whose comment thread was never captured, is a PublishError: a chapter
    list detached from the broadcast it belongs to is the outcome the feature
    exists to avoid.
    """
    token, chat = _chat(cfg, chat_id)
    _refuse_if_banned(cfg, event)

    target = day_post_for(session, chat, event.id) or already_posted(
        session, chat, event.id, "event"
    )
    if target is None or target.message_id is None:
        raise PublishError(f"{event.name} has no live post in {chat} to comment under")

    group, thread = discussion_target(session, cfg, target)

    existing = already_posted_stream(session, (group, chat), stream.id)
    if existing:
        if not force:
            return existing, False
        for post in existing:
            supersede(session, cfg, post)

    bodies = render_timecodes(event, stream, timecodes)
    posts: list[TelegramPost] = []
    for part, body in enumerate(bodies, start=1):
        post = _record(
            session, group, body, "timecodes", event.id, part=part, stream_id=stream.id
        )
        posts.append(post)
        try:
            # Every part replies to the thread's root, not to the part before it,
            # so they sit together under the post rather than in a chain.
            _deliver(session, token, post, reply_to=thread)
        except telegram.TelegramError:
            break
    return posts, True


def carry_timecodes(
    session: Session, cfg: Config, event: Event, old: TelegramPost, new: TelegramPost
) -> list[TelegramPost]:
    """Move the event's chapter comments from `old` to `new`, which replaced it.

    Returns the chapter rows sent under `new`.

    A comment replies to the copy Telegram forwarded of one channel message, and
    deleting that message takes its thread with it. `update_day` re-sends the
    day-of post on every new day of a run and when a roundup lands below it, so
    without this a chapter list lasts until the next midnight - and its rows go
    on saying `sent`, so `post-timecodes` believes it is still there. A post
    left up for its readers' comments loses its chapters to the new one too.

    No column records which post a chapter row replied to, and none is needed:
    `publish_timecodes` comments under the day-of post when there is one and the
    announcement otherwise, so every live chapter row for the event in the old
    post's group hung under the old post or under an announcement that has since
    lost the job. Either way `new` is where it belongs - provided `new` is where
    `publish_timecodes` would comment now. A forced announcement re-send while a
    day-of post is live is not, and moves nothing.

    The old rows are retired before anything is sent. Their thread root is gone,
    so they describe orphans whatever happens next, and retiring them is what
    lets a plain `post-timecodes` heal a carry that fails half way.
    """
    group = old.discussion_chat_id
    if group is None:
        return []
    target = day_post_for(session, new.chat_id, event.id) or already_posted(
        session, new.chat_id, event.id, "event"
    )
    if target is None or target.id != new.id:
        return []

    stale = list(
        session.scalars(
            select(TelegramPost)
            .where(
                TelegramPost.chat_id == group,
                TelegramPost.event_id == event.id,
                TelegramPost.kind == "timecodes",
                TelegramPost.status.notin_(("failed", "superseded")),
            )
            .order_by(TelegramPost.id)
        )
    )
    streams: list[int] = []
    for post in stale:
        supersede(session, cfg, post)
        # A forgotten broadcast orphans its rows (SET NULL): nothing to re-post.
        if post.stream_id is not None and post.stream_id not in streams:
            streams.append(post.stream_id)

    carried: list[TelegramPost] = []
    for stream_id in streams:
        stream = session.get(EventStream, stream_id)
        chapters = timecodes_mod.for_comment(
            timecodes_mod.select_for_stream(session, stream_id)
        )
        if stream is None or not chapters:
            # A re-run that found nothing worth a comment. Retiring was the answer.
            continue
        posts, _ = publish_timecodes(
            session, cfg, stream, event, chapters, chat_id=new.chat_id
        )
        carried.extend(posts)
    return carried


def _carry(
    session: Session, cfg: Config, event: Event, old: TelegramPost, new: TelegramPost
) -> None:
    """`carry_timecodes`, as best effort behind a post that is already live.

    The post went out; a thread that cannot be found or a comment Telegram
    refuses is no reason to report the post as failed. The failure is written on
    the new post's `error` instead - the same place `update_day` puts a refused
    edit - and `post-timecodes` sends the chapters again once the thread is
    known, because the stale rows were retired before anything was tried.
    """
    try:
        carry_timecodes(session, cfg, event, old, new)
    except (PublishError, telegram.TelegramError) as exc:
        new.error = f"chapters not carried: {exc}"[:8000]
        session.commit()


def _publish_period(
    session: Session,
    cfg: Config,
    bodies: list[str],
    *,
    kind: str,
    post_day: dt.date,
    chat_id: str | None = None,
    force: bool = False,
) -> tuple[list[TelegramPost], bool]:
    """Publish a roundup, at most once for the period it covers.

    Returns (rows, was_new). The two Monday roundups - the week and the month
    ahead - differ in what they say and in nothing about how they are sent, so
    they share this: keyed on the day the period starts through
    `uq_telegram_posts_period`, so a cron that fires twice on a Monday, or a
    retry after a failed run, sends nothing the second time. `force` retires the
    live one and sends it again.

    A part that fails stops the batch rather than skipping ahead: a roundup with
    a hole in the middle still reads as a complete one, which is worse than a
    short one.
    """
    token, chat = _chat(cfg, chat_id)

    existing = already_posted_period(session, chat, kind, post_day)
    if existing:
        if not force:
            return existing, False
        for post in existing:
            supersede(session, cfg, post)

    posts: list[TelegramPost] = []
    for part, body in enumerate(bodies, start=1):
        post = _record(session, chat, body, kind, None, post_day=post_day, part=part)
        posts.append(post)
        try:
            _deliver(session, token, post)
        except telegram.TelegramError:
            break
    return posts, True


def publish_week(
    session: Session,
    cfg: Config,
    events: list[Event],
    *,
    monday: dt.date,
    chat_id: str | None = None,
    force: bool = False,
) -> tuple[list[TelegramPost], bool]:
    """Publish the Monday roundup of this week, at most once for the week.

    Keyed on the week's Monday rather than on any single event - the roundup
    belongs to none of them.
    """
    return _publish_period(
        session,
        cfg,
        render_week(events, monday=monday),
        kind="weekly",
        post_day=monday,
        chat_id=chat_id,
        force=force,
    )


def plan_month(
    session: Session,
    chat_id: str,
    bodies: list[str],
    *,
    monday: dt.date,
    force: bool = False,
) -> tuple[str, list[TelegramPost]]:
    """What publishing this week's month-ahead roundup would do, and to which rows.

    `already`: this week has one. `edit`: the channel's last post is a roundup,
    so nothing happened since and it is brought up to date where it is. `send`:
    anything else, and the older roundup stays as it was. A forced re-send also
    edits once the post is too old to delete. Asks Telegram nothing.
    """
    current = already_posted_period(session, chat_id, "monthly", monday)
    if current:
        if not force:
            return "already", current
        oldest = min(post.sent_at or post.created_at for post in current)
        if _now() - oldest < telegram.DELETE_WINDOW:
            return "send", []
        if not _editable(current, bodies):
            raise PublishError(
                f"the roundup for the week of {monday.isoformat()} is too old to delete "
                f"and no longer has the same number of parts, so it cannot be replaced"
            )
        return "edit", current

    newer = session.scalars(
        _live_period_posts(session, chat_id, "monthly").where(TelegramPost.post_day > monday)
    ).first()
    if newer is not None:
        raise PublishError(
            f"a newer roundup is already posted, for the week of {newer.post_day.isoformat()}"
        )

    last = last_post(session, chat_id)
    if (
        last is None
        or last.kind != "monthly"
        or last.status != "sent"
        or last.post_day is None
    ):
        return "send", []
    posts = already_posted_period(session, chat_id, "monthly", last.post_day)
    return ("edit", posts) if _editable(posts, bodies) else ("send", [])


def _editable(posts: list[TelegramPost], bodies: list[str]) -> bool:
    return len(posts) == len(bodies) and all(
        post.status == "sent" and post.message_id is not None for post in posts
    )


def edit_period(
    session: Session,
    cfg: Config,
    posts: list[TelegramPost],
    bodies: list[str],
    *,
    post_day: dt.date,
) -> str:
    """Rewrite a roundup in place and key it to `post_day`.

    Returns `edited`, `unchanged`, or `gone` when a part was deleted from the
    channel; that part's row is retired. The edit is sent even when the text is
    the same: its answer is the only way to learn the message is still there.
    Any other refusal is raised, with `post_day` left where it was.
    """
    token, _ = require_telegram(cfg)
    outcome = "unchanged"
    gone = False
    for post, body in zip(posts, bodies, strict=True):
        try:
            telegram.edit_message_text(token, post.chat_id, post.message_id, body)
        except telegram.TelegramError as exc:
            reason = str(exc).lower()
            if telegram.NOT_FOUND_TO_EDIT in reason:
                post.status = "superseded"
                post.pinned_at = None
                session.commit()
                gone = True
                continue
            if telegram.NOT_MODIFIED not in reason:
                post.error = str(exc)[:8000]
                session.commit()
                raise
        else:
            outcome = "edited"
            post.edited_at = _now()
        post.body = body
        post.content_hash = content_hash(body)
        post.error = None
        session.commit()

    if gone:
        return "gone"
    for post in posts:
        post.post_day = post_day
    session.commit()
    return outcome


def publish_month(
    session: Session,
    cfg: Config,
    events: list[Event],
    *,
    monday: dt.date,
    days: int,
    today: dt.date | None = None,
    chat_id: str | None = None,
    force: bool = False,
) -> tuple[list[TelegramPost], str]:
    """Publish the month-ahead roundup, at most once for the week it goes out in.

    The pinned post: everything on the water inside the next `days`, issued every
    Monday. A rolling window rather than a calendar month, because a roundup
    pinned on the 1st is describing five days by the 25th - and keyed on the
    week's Monday, so the Monday cron firing twice posts once.

    `monday` is the key and `today` is where the window opens. They are the same
    day on the scheduled run and deliberately separable off it: rehearsing next
    Monday's post renders the window that Monday will see.

    Returns (rows, outcome): `sent`, `edited`, `unchanged` or `already`. Which
    one is `plan_month`'s decision; a post found deleted is sent again.
    """
    _, chat = _chat(cfg, chat_id)
    bodies = render_digest(events, days=days, today=today or monday)
    action, posts = plan_month(session, chat, bodies, monday=monday, force=force)
    if action == "already":
        return posts, "already"
    if action == "edit":
        outcome = edit_period(session, cfg, posts, bodies, post_day=monday)
        if outcome != "gone":
            return posts, outcome
        if already_posted_period(session, chat, "monthly", monday):
            raise PublishError(
                f"part of the roundup for the week of {monday.isoformat()} is gone from "
                f"{chat} and the rest is too old to delete"
            )
    posts, _ = _publish_period(
        session, cfg, bodies, kind="monthly", post_day=monday, chat_id=chat, force=force
    )
    return posts, "sent"


def publish_digest(
    session: Session,
    cfg: Config,
    events: list[Event],
    *,
    days: int,
    today: dt.date | None = None,
    chat_id: str | None = None,
) -> list[TelegramPost]:
    """Render a window of events and send it, one message per part, in order.

    Not idempotent, and deliberately: a roundup of what is coming up is
    legitimately repeatable - asked for on a Wednesday it is a different post
    about an overlapping set of events - so digest rows carry no event_id, no
    post_day, and the partial unique index leaves them alone. Nothing schedules
    this, so the operator running it is the only thing that decides one goes out.

    publish_month is the scheduled sibling: the same post, over the same rolling
    window, keyed on the Monday it goes out in - because "the next 30 days"
    asked for twice on one Monday is one post, and asked for on two different
    days is two.

    A part that fails stops the batch rather than skipping ahead: a digest with a
    hole in the middle still reads as a complete one, which is worse than a short
    one. Nothing is raised - the failed row is the last entry of the list that
    comes back, so `[post.status for post in posts]` is the whole story and
    `posts[-1].error` is the reason.
    """
    token, chat = _chat(cfg, chat_id)

    posts: list[TelegramPost] = []
    for body in render_digest(events, days=days, today=today or _now().date()):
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

    telegram.pin_message(token, post.chat_id, post.message_id)
    post.pinned_at = _now()
    session.commit()

    return [] if keep else unpin_others(session, cfg, post)


def unpin_others(session: Session, cfg: Config, post: TelegramPost) -> list[TelegramPost]:
    """Unpin everything the bot had pinned in this channel except `post`."""
    token, _ = require_telegram(cfg)
    previous = [
        row for row in currently_pinned(session, post.chat_id) if row.id != post.id
    ]
    for row in previous:
        if row.message_id is not None:
            telegram.unpin_message(token, row.chat_id, row.message_id)
        row.pinned_at = None
    session.commit()
    return previous
