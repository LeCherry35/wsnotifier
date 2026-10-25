"""The retry ladder: remembering that today's stream question is still open.

`wsnotifier live` asks once, in the morning, and for many events the honest
answer then is "not yet": the channel schedules the day's broadcast later. This
module is what makes the pipeline ask again (`live-due`, which calls a lane only
for an event whose channels show a video its last answer had not seen).

One watch per event per day, moved only by `wsnotifier live-due`, and closed
either by a stream being found or by the day's deadline passing. Two things
open one: the tick itself, due at once, when a day begins at the venue with no
stream link - the moment that day's post is made (`open_today`) - and the
morning sweep, for everything it could not resolve (`seed`).

**The project's timezone arithmetic lives here**, in `deadline_for`, and it
happens once per watch. Everything downstream - the ticker's query, the summary
- compares UTC timestamps, exactly as the rest of the codebase does
(docs/schedule.md). `start_instant` used to convert too; it no longer has to,
because `event_streams.starts_at` is stored as an instant already.
"""

from __future__ import annotations

import datetime as dt
import uuid
import zoneinfo
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier import streams
from wsnotifier.models import Event, EventStream, StreamWatch

#: Where an event with no stored `timezone` deadlines. Most stored rows predate
#: the column, so this is not an edge case, and UTC is what the rest of the
#: project already means by "today" (wsnotifier/livestream.py:143).
FALLBACK_ZONE = "UTC"


@dataclass(frozen=True, slots=True)
class SeedCounts:
    """What one seeding pass did."""

    #: Watches now pending - the events that will be looked at again today.
    opened: int = 0
    #: Already had a watch for this day, so this was a re-run of the sweep.
    existing: int = 0
    #: The deadline had already passed when the watch was opened, so it never
    #: became pending. Normal for a sweep run late in the day.
    expired: int = 0
    #: Resolved by this run, so no watch was needed at all.
    resolved: int = 0


def zone_for(event: Event) -> zoneinfo.ZoneInfo:
    """The event's timezone, or UTC.

    Falls back rather than raising on an unrecognised name for the same reason
    ingest stores one as null: a zone this machine's tz database does not know is
    worth one event's deadline being wrong, not the whole tick failing. Ingest
    should have caught it already; this is the second line.
    """
    name = (event.timezone or "").strip() or FALLBACK_ZONE
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return zoneinfo.ZoneInfo(FALLBACK_ZONE)


def deadline_for(event: Event, day: dt.date, hour: int) -> dt.datetime:
    """`hour`:00 on `day` at the venue, as a UTC instant.

    Converted here and stored, so the ticker never looks a zone up again. That
    conversion is the whole reason the column is a timestamptz rather than an
    hour plus a zone name: two watches deadlining at "20:00 local" in Tokyo and
    Los Angeles are sixteen hours apart, and the query that finds them both has
    no business knowing it.
    """
    local = dt.datetime.combine(day, dt.time(hour), tzinfo=zone_for(event))
    return local.astimezone(dt.timezone.utc)


def start_instant(
    stream: EventStream | Sequence[EventStream] | None,
) -> dt.datetime | None:
    """When this day's coverage starts, as a UTC instant. None if unknown.

    Unknown is still the common case: a source publishes a date months before it
    publishes a schedule, and most days never get a row at all.

    **It is this day's start, and that is the change.** This used to read
    `events.start_time`, one column describing `start_date` and nothing else, so
    on day two of a championship there was no published start to wait for and
    the watch fell back to its interval however clearly the schedule said 09:00.
    A row per day means every day of a three-day event can be waited on.

    A day is several rows now - one per broadcast - and the day starts when the
    *earliest* of them does. The ladder is waiting for the day's coverage to
    begin, not for its third part.

    No conversion: the check emits an offset or emits nothing, so `starts_at`
    was already an instant when it was stored.
    """
    if stream is None:
        return None
    rows = [stream] if isinstance(stream, EventStream) else list(stream)
    starts = [row.starts_at for row in rows if row is not None and row.starts_at]
    return min(starts) if starts else None


def first_attempt_at(
    stream: EventStream | Sequence[EventStream] | None,
    *,
    now: dt.datetime,
    retry_hours: int,
) -> dt.datetime:
    """When to look again after the morning sweep found nothing.

    The two branches of the flow, and the whole reason a start time is stored at
    all:

    - **Start time known** -> look again when the broadcast starts. A stream
      link that is going to exist at all almost always exists by then.
    - **Start time unknown** -> look again in `retry_hours`.

    A start time already in the past falls through to the interval rather than
    firing immediately: the sweep has just looked, and looking twice in the same
    minute buys nothing. That covers both the sweep that ran late and the event
    that started at 08:00.
    """
    ladder = now + dt.timedelta(hours=retry_hours)
    start = start_instant(stream)
    if start is None or start <= now:
        return ladder
    return start


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def existing_watches(
    session: Session, day: dt.date, event_ids: Iterable
) -> dict[object, StreamWatch]:
    """This day's watches for these events, keyed by event id."""
    ids = list(event_ids)
    if not ids:
        return {}
    stmt = select(StreamWatch).where(
        StreamWatch.watch_day == day, StreamWatch.event_id.in_(ids)
    )
    return {watch.event_id: watch for watch in session.scalars(stmt)}


def seed(
    session: Session,
    events: Sequence[Event],
    resolved_ids: set[str],
    *,
    day: dt.date,
    deadline_hour: int,
    retry_hours: int,
    now: dt.datetime | None = None,
) -> SeedCounts:
    """Open a watch for every event today's check could not resolve.

    `resolved_ids` are the events a stream was found for - the caller decides
    what "found" means, and it is `livestream.resolves_watch`: a broadcast's
    own link, which `likely` does not have. Those need no watch: the question
    is answered and the day-of post carries the link.

    Reads this day's `event_streams` rows for the start times, which is why the
    caller stores the check's answer *before* seeding: an event that is not
    resolved can still have had a start time found for it this very run - a
    `scheduled` broadcast with an hour and no link yet - and that hour is
    precisely when it is worth looking again.

    Idempotent by way of the unique index on (event_id, watch_day). A second
    sweep on the same day finds the watch it already opened and leaves it alone,
    a closed one included: reopening a watch the deadline has closed would
    re-ask a question the day has already answered.
    """
    moment = now or _now()
    opened = existing = expired = resolved = 0
    seen = existing_watches(session, day, [event.id for event in events])
    starts = streams.select_for_day(session, [event.id for event in events], day)

    for event in events:
        if str(event.id) in resolved_ids:
            resolved += 1
            continue
        if event.id in seen:
            existing += 1
            continue

        stream = starts.get(event.id, [])
        deadline = deadline_for(event, day, deadline_hour)
        attempt = first_attempt_at(stream, now=moment, retry_hours=retry_hours)

        # An event that starts at or after the deadline hour - an evening final,
        # a venue whose schedule runs late - would otherwise be given up on
        # before the first heat, which is the opposite of what the deadline is
        # for. `deadline_hour` bounds the *guessing*: how long to keep asking
        # when nobody published a time. It has no business overruling a start
        # time somebody did publish.
        #
        # Extended by one interval rather than to the start itself, because a
        # deadline equal to the attempt is a watch that can never be selected
        # (`select_due` wants day left on the clock). One interval is exactly
        # enough for the attempt to happen and for `record_attempt` to close the
        # watch afterwards.
        start = start_instant(stream)
        if start is not None and start >= deadline:
            deadline = start + dt.timedelta(hours=retry_hours)

        # Out of day before it began: a sweep run in the evening, or a venue far
        # enough east that 20:00 local is already behind us. Recorded as an
        # expired watch rather than skipped, because "we looked once and the day
        # was over" is a different story from "nobody ever looked".
        is_expired = deadline <= moment or attempt >= deadline
        session.add(
            StreamWatch(
                event_id=event.id,
                watch_day=day,
                state="expired" if is_expired else "pending",
                next_attempt_at=attempt,
                deadline_at=deadline,
                closed_at=moment if is_expired else None,
            )
        )
        if is_expired:
            expired += 1
        else:
            opened += 1

    return SeedCounts(opened=opened, existing=existing, expired=expired, resolved=resolved)


def open_today(
    session: Session,
    found: Sequence[tuple[Event, dt.date]],
    *,
    deadline_hour: int,
    now: dt.datetime | None = None,
) -> int:
    """Open a watch, due at once, on each event whose day has no stream link.

    `found` is every event running today at its venue, with that date
    (`publish.select_events_today`) - the events `post-today` posts, on the day
    each post is about. Called by every tick, so the first one after midnight
    at the venue searches for the day the post is about to show, and the ladder
    carries on from there. Returns how many watches were opened pending.

    A day that already has a watch, in any state, is left alone, and so is one
    with a broadcast's link filed under it - one nobody declined. Past the deadline hour the watch is
    stored `expired`, as `seed` does, which is also what stops the next tick
    from considering the day again.
    """
    if not found:
        return 0
    moment = now or _now()
    ids = [event.id for event, _ in found]
    watched = {
        (event_id, day)
        for event_id, day in session.execute(
            select(StreamWatch.event_id, StreamWatch.watch_day).where(
                StreamWatch.event_id.in_(ids)
            )
        )
    }
    linked = {
        (event_id, day)
        for event_id, day in session.execute(
            select(EventStream.event_id, EventStream.stream_day).where(
                EventStream.event_id.in_(ids),
                EventStream.url.is_not(None),
                # A declined link is not the day's link: the day is still open.
                EventStream.review_state != "declined",
            )
        )
    }

    opened = 0
    for event, day in found:
        if (event.id, day) in watched or (event.id, day) in linked:
            continue
        deadline = deadline_for(event, day, deadline_hour)
        is_expired = deadline <= moment
        session.add(
            StreamWatch(
                event_id=event.id,
                watch_day=day,
                state="expired" if is_expired else "pending",
                next_attempt_at=moment,
                deadline_at=deadline,
                closed_at=moment if is_expired else None,
            )
        )
        opened += not is_expired
    return opened


def work_waiting(session: Session, *, now: dt.datetime | None = None) -> bool:
    """Whether any pending watch needs this tick at all.

    The ticker's pre-flight, and it is asked *before* the advisory lock rather
    than after it. Both day-of cron lines fire on the same minute, they share
    one lock, and the sweep stands down when it finds it held - so a tick that
    took the lock and only then discovered it had nothing due would cost the day
    its morning sweep. That is not hypothetical: on 2026-09-03 the ticker won
    the 07:00 race, found nothing due because the sweep is what opens the day's
    watches, and the sweep exited having seeded nothing and asked nobody.

    One condition rather than two, and an invariant is what allows that. A watch
    is stored `pending` only while its next attempt falls strictly before its
    deadline - `seed`, `record_attempt` and `defer` all close it outright
    otherwise - so a pending watch whose deadline has passed has a next attempt
    in the past too. `next_attempt_at <= now` therefore covers both the watch to
    re-check and the watch to close, and it is exactly what
    `ix_stream_watches_due` indexes.

    Deliberately a superset of `select_due` and never a substitute for it:
    everything inside the lock reads the clock again and runs its own query.
    This answers only whether it is worth taking the lock to look.
    """
    moment = now or _now()
    stmt = (
        select(StreamWatch.id)
        .where(StreamWatch.state == "pending")
        .where(StreamWatch.next_attempt_at <= moment)
        .limit(1)
    )
    return session.scalar(stmt) is not None


def expire_overdue(session: Session, *, now: dt.datetime | None = None) -> int:
    """Close every pending watch whose deadline has passed. Returns how many.

    Run at the top of the ticker rather than lazily, so a watch that has run out
    of day stops being selected, and so that `SELECT * FROM stream_watches` tells
    an operator reading it the truth.
    """
    moment = now or _now()
    stmt = select(StreamWatch).where(
        StreamWatch.state == "pending", StreamWatch.deadline_at <= moment
    )
    watches = list(session.scalars(stmt))
    for watch in watches:
        watch.state = "expired"
        watch.closed_at = moment
    return len(watches)


def select_due(session: Session, *, now: dt.datetime | None = None) -> list[StreamWatch]:
    """Pending watches that have come due, soonest-armed first.

    Deliberately not filtered by `watch_day`: a watch is due when its own clock
    says so, and pinning the query to today's UTC date would drop the one
    belonging to an event whose local day has not turned over yet.
    """
    moment = now or _now()
    stmt = (
        select(StreamWatch)
        .where(StreamWatch.state == "pending")
        .where(StreamWatch.next_attempt_at <= moment)
        .where(StreamWatch.deadline_at > moment)
        .order_by(StreamWatch.next_attempt_at, StreamWatch.id)
    )
    return list(session.scalars(stmt))


def select_by_event_ids(session: Session, event_ids: Iterable) -> list[StreamWatch]:
    """The still-open watches for these events.

    Takes event ids rather than watch ids because the caller is holding the
    agent's answers, which are keyed on the event. Filtered to `pending` so a
    watch closed while the agent was running - by a deadline that passed
    mid-run - is not reopened by its own result.
    """
    ids = [uuid.UUID(str(value)) for value in event_ids]
    if not ids:
        return []
    stmt = select(StreamWatch).where(
        StreamWatch.state == "pending", StreamWatch.event_id.in_(ids)
    )
    return list(session.scalars(stmt))


def defer(
    watch: StreamWatch, *, retry_hours: int, now: dt.datetime | None = None
) -> None:
    """Push a watch out one interval after a run that learned nothing.

    Deliberately not `record_attempt`: no attempt was made. A tick that failed
    before the agent answered checked nothing, so nothing is counted and no
    status is recorded - only the clock moves.

    It moves at all because a watch left due is picked up by the very next tick.
    An agent that is broken rather than unlucky would otherwise be called every
    few minutes until the deadline, failing every time; deferring caps that at
    what an ordinary day's ladder would have spent.

    Past the deadline it closes, exactly as a re-arm does.
    """
    moment = now or _now()
    following = moment + dt.timedelta(hours=retry_hours)
    if following >= watch.deadline_at:
        watch.state = "expired"
        watch.closed_at = moment
        return
    watch.next_attempt_at = following


def record_attempt(
    watch: StreamWatch,
    status: str | None,
    *,
    resolved: bool,
    retry_hours: int,
    now: dt.datetime | None = None,
) -> None:
    """Close a watch that found its stream, or re-arm one that did not.

    A re-armed watch whose next attempt would land past the deadline is closed
    now rather than left pending for a tick that would immediately expire it.
    Same outcome, one fewer agent call.
    """
    moment = now or _now()
    watch.attempts += 1
    watch.last_status = status

    if resolved:
        watch.state = "resolved"
        watch.closed_at = moment
        return

    following = moment + dt.timedelta(hours=retry_hours)
    if following >= watch.deadline_at:
        watch.state = "expired"
        watch.closed_at = moment
        return
    watch.next_attempt_at = following
