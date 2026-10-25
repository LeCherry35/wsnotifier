"""A person checks every stream link before it is trusted (docs/ops.md).

The live lane can be wrong in ways no prompt rules out - on 2026-10-25 it took
three `WakeBoard, Area A` videos for the Hong Kong Wakefest's wakesurf - so
every link it stores starts `pending` (`streams.upsert`). It is still posted,
because a live link matters on the day, and the chat bot's notice asks a person
to Verify or Decline it.

Three callers, three halves of this module:

- **`app`**, after a `live` or `live-due` run commits: `notify_new_streams`
  sends the notice. After a review: `follow_up` re-opens the day's search for a
  declined link and edits the post (`wsnotifier stream-reviews`, every tick).
- **`ops`**, for the chat bot's buttons: `pending_page` and `set_review`, as
  the `wsn_ops` role - SELECT on events and event_streams, UPDATE on the two
  review columns, nothing else.
- **`wsnotifier stream-review`**: `set_review` by hand, for a mistake older
  than the card's one-step Undo.

The module-level imports stay light on purpose: `ops` imports this and has no
publisher token, no worker and no use for `publish`.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from wsnotifier import telegram
from wsnotifier.models import STREAM_REVIEW_STATES, Event, EventStream

#: What a button may move a link to, and from where. Verify and Decline act on
#: a pending link only, so a second press is a no-op; Undo (`pending`) takes a
#: reviewed link back.
FROM_STATES = {
    "verified": ("pending",),
    "declined": ("pending",),
    "pending": ("verified", "declined"),
}

#: How long after a review `follow_up` still acts on it. One tick is 15
#: minutes; a day leaves room for a container that was down for a while, and
#: everything it does is a no-op the second time.
FOLLOW_UP_WINDOW = dt.timedelta(hours=24)

#: A title longer than this is cut before escaping, so one long title cannot
#: crowd the rest out of the notice.
TITLE_CHARS = 120

#: The notice's button. The chat bot routes it (`bot.handle_press`).
MANAGE_DATA = "streams:manage"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


# --- reading -----------------------------------------------------------------
def _pending():
    return (
        select(EventStream, Event)
        .join(Event, Event.id == EventStream.event_id)
        .where(EventStream.review_state == "pending", EventStream.url.is_not(None))
    )


def pending_rows(session: Session) -> list[tuple[EventStream, Event]]:
    """Every link waiting for a person, newest first."""
    return [tuple(row) for row in session.execute(_pending().order_by(EventStream.id.desc()))]


def pending_count(session: Session) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(EventStream)
            .where(EventStream.review_state == "pending", EventStream.url.is_not(None))
        )
        or 0
    )


def next_pending(
    session: Session, before: int | None = None
) -> tuple[EventStream, Event] | None:
    """The newest pending link, or the newest one older than `before` (Skip).

    By id alone, so the cursor is one number. Ids are a sequence, so this is
    newest first, except for a placeholder that got its link late: it keeps its
    older id. The notice still marks that one NEW.
    """
    stmt = _pending()
    if before is not None:
        stmt = stmt.where(EventStream.id < before)
    row = session.execute(stmt.order_by(EventStream.id.desc()).limit(1)).first()
    return tuple(row) if row is not None else None


def describe(stream: EventStream, event: Event) -> dict[str, Any]:
    """One link as JSON: what the card shows."""

    def iso(value: Any) -> str | None:
        return value.isoformat() if value is not None else None

    return {
        "id": stream.id,
        "url": stream.url,
        "title": stream.title,
        "title_en": stream.title_en,
        "day_number": stream.day_number,
        "stream_day": iso(stream.stream_day),
        "starts_at": iso(stream.starts_at),
        "created_at": iso(stream.created_at),
        "review_state": stream.review_state,
        "reviewed_at": iso(stream.reviewed_at),
        "event": {
            "id": str(event.id),
            "name": event.name,
            "start_date": iso(event.start_date),
            "end_date": iso(event.end_date),
            "venue": event.venue,
            "city": event.city,
            "country": event.country,
        },
    }


#: How far before a card was sent a review still counts as one of its own.
#: The card's time is Telegram's and `reviewed_at` is the database's; a few
#: seconds covers two clocks that disagree, and a review that close to a card
#: opening was almost certainly made from it.
CLOCK_SLACK = dt.timedelta(seconds=5)


def reviewed_since(session: Session, since: dt.datetime) -> list[dict[str, Any]]:
    """Links verified or declined since `since`, oldest first: one card's run.

    The card asks with the moment it was sent, so the list is every link
    reviewed from it - and an Undo, which puts a link back to `pending`, takes
    it off the list by itself.
    """
    rows = session.execute(
        select(EventStream, Event)
        .join(Event, Event.id == EventStream.event_id)
        .where(
            EventStream.reviewed_at >= since - CLOCK_SLACK,
            EventStream.review_state != "pending",
        )
        .order_by(EventStream.reviewed_at, EventStream.id)
        .execution_options(populate_existing=True)
    )
    return [describe(stream, event) for stream, event in rows]


def pending_page(
    session: Session, before: int | None = None, *, since: dt.datetime | None = None
) -> dict[str, Any]:
    """`{pending, stream, reviewed}`: how many wait, the next one to show, and
    - given the card's start - what was reviewed from it."""
    row = next_pending(session, before)
    return {
        "pending": pending_count(session),
        "stream": describe(*row) if row is not None else None,
        "reviewed": reviewed_since(session, since) if since is not None else [],
    }


def get_stream(session: Session, stream_id: int) -> tuple[EventStream, Event] | None:
    row = session.execute(
        select(EventStream, Event)
        .join(Event, Event.id == EventStream.event_id)
        .where(EventStream.id == stream_id)
        .execution_options(populate_existing=True)
    ).first()
    return tuple(row) if row is not None else None


# --- writing -----------------------------------------------------------------
class ReviewError(ValueError):
    """A state no button can set."""


def set_review(
    session: Session, stream_id: int, state: str, *, now: dt.datetime | None = None
) -> bool:
    """Move one link to `state` if it is in a state that allows it. True if it moved.

    One conditional UPDATE, so two presses racing each other move the row once.
    `reviewed_at` is stamped on every move, Undo included: it is what tells
    `follow_up` to refresh the post. The caller commits.
    """
    if state not in STREAM_REVIEW_STATES or state not in FROM_STATES:
        raise ReviewError(f"not a review state: {state!r}")
    result = session.execute(
        update(EventStream)
        .where(
            EventStream.id == stream_id,
            EventStream.url.is_not(None),
            EventStream.review_state.in_(FROM_STATES[state]),
        )
        .values(review_state=state, reviewed_at=now or _now())
        # Rows already loaded in this session see the change too.
        .execution_options(synchronize_session="fetch")
    )
    return bool(result.rowcount)


def review(
    session: Session,
    stream_id: int,
    state: str,
    *,
    now: dt.datetime | None = None,
    since: dt.datetime | None = None,
) -> dict[str, Any]:
    """`set_review`, committed, and what the card needs next.

    `{changed, pending, stream, next, reviewed}`: `stream` is this link as it
    is now, `next` the next older pending link - what the card turns into -
    and `reviewed` everything reviewed since the card's start, this included.
    """
    changed = set_review(session, stream_id, state, now=now)
    session.commit()
    row = get_stream(session, stream_id)
    following = next_pending(session, stream_id)
    return {
        "changed": changed,
        "pending": pending_count(session),
        "stream": describe(*row) if row is not None else None,
        "next": describe(*following) if following is not None else None,
        "reviewed": reviewed_since(session, since) if since is not None else [],
    }


# --- the notice ----------------------------------------------------------------
def short_day(value: dt.date | None) -> str:
    """`Sat 24 Oct`."""
    if value is None:
        return "?"
    return f"{value:%a} {value.day} {value:%b}"


def _cut(text: str, limit: int = TITLE_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def notice_line(stream: EventStream, event: Event, *, new: bool) -> str:
    """One pending link: the event, its day, and the link under its own title."""
    esc = telegram.escape
    label = _cut(stream.title or stream.url or "")
    english = f" ({esc(_cut(stream.title_en))})" if stream.title_en else ""
    mark = "🆕 NEW" if new else "•"
    return (
        f"{mark} <b>{esc(_cut(event.name or '?'))}</b> · day {stream.day_number} "
        f"({short_day(stream.stream_day)}) · "
        f'<a href="{esc(stream.url or "")}">{esc(label)}</a>{english}'
    )


def notice_text(
    rows: Sequence[tuple[EventStream, Event]], new_ids: Iterable[int]
) -> str:
    """The whole notice, within Telegram's 4096 UTF-16 units.

    New links first, then the rest of the pending list. Lines are added while
    they fit, always leaving room for the longest tail this list could need,
    the way `alerts.audit_message` measures.
    """
    fresh = set(new_ids)
    ordered = [r for r in rows if r[0].id in fresh] + [r for r in rows if r[0].id not in fresh]
    head = f"📺 <b>{len(fresh)} new stream link(s)</b> · {len(rows)} waiting for review"
    foot = "<i>Manage to verify or decline them one by one.</i>"
    widest_tail = f"… and {len(ordered)} more"

    def size(lines: list[str], tail: str = "") -> int:
        return telegram.message_length("\n".join([head, *lines, *([tail] if tail else []), foot]))

    lines: list[str] = []
    for stream, event in ordered:
        line = notice_line(stream, event, new=stream.id in fresh)
        if size([*lines, line], widest_tail) > telegram.MAX_MESSAGE_CHARS:
            break
        lines.append(line)
    rest = len(ordered) - len(lines)
    tail = [f"… and {rest} more"] if rest else []
    return "\n".join([head, *lines, *tail, foot])


def manage_button() -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "Manage", "callback_data": MANAGE_DATA}]]}


def notify_new_streams(cfg: Any, factory: Any, new_ids: Iterable[int]) -> bool:
    """Tell the chat bot's users that links are waiting. Never raises.

    Called once the run's transaction is committed, with a session of its own,
    so the rows it lists are the ones that are there. True if a chat got it.
    """
    from wsnotifier import alerts

    ids = list(new_ids)
    if not ids or not cfg.alerts_enabled:
        return False
    try:
        with factory() as session:
            rows = pending_rows(session)
        if not rows:
            return False
        return alerts.send(cfg, notice_text(rows, ids), manage_button())
    except Exception as exc:  # noqa: BLE001 - a notice must never fail the run
        alerts._warn(f"notify_new_streams: {exc!r}")
        return False


# --- after a review (app) --------------------------------------------------------
@dataclass(frozen=True, slots=True)
class FollowUp:
    """What one `follow_up` pass did."""

    reopened: tuple[str, ...] = ()
    refreshed: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


def recently_reviewed(
    session: Session, *, now: dt.datetime, window: dt.timedelta = FOLLOW_UP_WINDOW
) -> list[tuple[EventStream, Event]]:
    return [
        tuple(row)
        for row in session.execute(
            select(EventStream, Event)
            .join(Event, Event.id == EventStream.event_id)
            .where(EventStream.reviewed_at >= now - window)
            .order_by(EventStream.reviewed_at)
            .execution_options(populate_existing=True)
        )
    ]


def reopen_search(
    session: Session,
    event: Event,
    day: dt.date,
    declined_at: dt.datetime,
    *,
    deadline_hour: int,
    now: dt.datetime,
) -> bool:
    """Open the day's search again after its link was declined. True if it did.

    Only today's (at the venue): a later day opens its own watch when it begins
    (`watches.open_today`, which no longer counts a declined link), and an
    earlier one is over. Only when nothing else links the day, before its
    deadline, and only a watch closed before the decline - one the search
    closed again since is not re-opened a second time.
    """
    from wsnotifier import publish, watches
    from wsnotifier.models import StreamWatch

    if day != publish.local_day(event, now):
        return False
    other = session.scalar(
        select(func.count())
        .select_from(EventStream)
        .where(
            EventStream.event_id == event.id,
            EventStream.stream_day == day,
            EventStream.url.is_not(None),
            EventStream.review_state != "declined",
        )
    )
    if other:
        return False

    watch = session.scalars(
        select(StreamWatch).where(StreamWatch.event_id == event.id, StreamWatch.watch_day == day)
    ).one_or_none()
    if watch is None:
        deadline = watches.deadline_for(event, day, deadline_hour)
        if deadline <= now:
            return False
        session.add(
            StreamWatch(
                event_id=event.id,
                watch_day=day,
                state="pending",
                next_attempt_at=now,
                deadline_at=deadline,
            )
        )
        return True
    if watch.state == "pending" or watch.deadline_at <= now:
        return False
    if watch.closed_at is not None and watch.closed_at >= declined_at:
        return False
    watch.state = "pending"
    watch.next_attempt_at = now
    watch.closed_at = None
    return True


def follow_up(cfg: Any, session: Session, *, now: dt.datetime | None = None) -> FollowUp:
    """Act on the reviews of the last day: re-open searches, edit posts.

    Re-opening is for links declined now. Every reviewed event's post is
    re-rendered - an undone decline puts its link back - and `update_day`
    edits only when the text changed, so a second tick costs nothing. A post
    that cannot be edited is reported and the rest carry on. The caller
    commits.
    """
    from wsnotifier import publish, streams
    from wsnotifier.config import ConfigError, require_telegram
    from wsnotifier.telegram import TelegramError

    moment = now or _now()
    rows = recently_reviewed(session, now=moment)
    reopened: list[str] = []
    refreshed: list[str] = []
    failed: list[str] = []

    declined: dict[tuple[Any, dt.date], tuple[Event, dt.datetime]] = {}
    for stream, event in rows:
        if stream.review_state != "declined":
            continue
        key = (event.id, stream.stream_day)
        when = stream.reviewed_at
        if key not in declined or when > declined[key][1]:
            declined[key] = (event, when)
    for (_, day), (event, when) in declined.items():
        if reopen_search(
            session, event, day, when, deadline_hour=cfg.stream_deadline_hour, now=moment
        ):
            reopened.append(f"{event.name} {day.isoformat()}")
    session.flush()

    events = {event.id: event for _, event in rows}
    if not events:
        return FollowUp(tuple(reopened))
    try:
        _, chat = require_telegram(cfg)
        if cfg.telegram_comments:
            # As `post-today` does first: an edit on a new day at the venue
            # re-sends the post, and whether readers commented under the old
            # one decides if it is deleted (`publish.supersede`).
            publish.collect_comments(session, cfg)
    except (ConfigError, TelegramError) as exc:
        return FollowUp(tuple(reopened), (), (f"posts not refreshed: {exc}",))
    for event in events.values():
        if publish.day_post_for(session, chat, event.id) is None:
            continue
        last = publish.last_day_of(event)
        local = publish.local_day(event, moment)
        day = min(local, last) if last is not None else local
        try:
            _, outcome = publish.update_day(
                session,
                cfg,
                event.id,
                day=day,
                streams=streams.select_for_events(session, [event.id]).get(event.id, []),
            )
        except (publish.PublishError, TelegramError) as exc:
            failed.append(f"{event.name}: {exc}")
            continue
        if outcome != "unchanged":
            refreshed.append(f"{event.name}: {outcome}")
    return FollowUp(tuple(reopened), tuple(refreshed), tuple(failed))
