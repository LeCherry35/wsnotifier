"""The per-day stream table: where one day of a competition is broadcast.

`events` carried one `livestream_url` and one `start_time`, which is enough for
a one-day contest and wrong for everything longer. A three-day championship is
three broadcasts - a different video, on a different day, starting at a
different hour - so the single column held day one and lost the rest.

One row per event per day, and the day-of livestream check writes them. That is
the one place in this pipeline where an agent's answer reaches a table directly
(docs/commands.md): research runs weekly and months ahead, when there is no
broadcast to find, so the check is the only pass that can know.

Companion to `wsnotifier/watches.py`, which schedules the check, and which reads
this table to decide when a day's next look is due.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier import render
from wsnotifier.models import Event, EventStream


@dataclass(frozen=True, slots=True)
class RecordCounts:
    """What one pass of `record_check` did."""

    #: Days that had no row and now have one.
    written: int = 0
    #: Days whose row an answer this run corrected.
    updated: int = 0
    #: Entries that had nothing to store: a status outside the whitelist, or a
    #: postable status carrying no stream URL and no start time. The common
    #: case, and not a failure - most events are not streamed.
    skipped: int = 0


def total_days(event: Event) -> int:
    """How many days the competition runs. At least one.

    The same span `render._day_line` prints as "Day 2 of 3", computed the same
    way, including its tolerance for an `end_date` before the start: a
    contradiction in the row is worth one wrong span, not a crash in the ticker.
    """
    end = event.end_date or event.start_date
    if end < event.start_date:
        end = event.start_date
    return (end - event.start_date).days + 1


def day_number_for(event: Event, day: dt.date) -> int:
    """Which day of the competition `day` is, 1-based and clamped to the span.

    Clamped rather than allowed out of range, because of the targeted run:
    `wsnotifier live EVENT_ID` checks exactly the events it is named, whatever
    their dates (docs/commands.md), so an operator can ask about an event that
    starts tomorrow or ended last week. A day number of 0, or of 4 on a
    three-day event, is not a day the competition has - and the unique index
    would happily store one.

    The sweep and the ticker never exercise the clamp: they only ever ask about
    a day the event is actually running.
    """
    number = (day - event.start_date).days + 1
    return max(1, min(number, total_days(event)))


def day_for(event: Event, day_number: int) -> dt.date:
    """The calendar date of a day number. The inverse of `day_number_for`."""
    return event.start_date + dt.timedelta(days=day_number - 1)


def day_of(
    event: Event, day: dt.date, days: Mapping[uuid.UUID, dt.date] | None = None
) -> dt.date:
    """Which day this event is being answered for: the override, or the default.

    The sweep answers one day for every event it exports. The retry ladder does
    not: `watches.select_due` is deliberately unfiltered by `watch_day`, so a
    single tick can hold a watch opened yesterday in UTC - for a venue whose
    local day has not turned over - beside one opened this morning. Filing
    yesterday's answer under today's row would put it on a day the check never
    looked at, where tomorrow's post would read it as that day's stream.
    """
    if days is None:
        return day
    return days.get(event.id, day)


def _as_ids(event_ids: Iterable) -> list[uuid.UUID]:
    return [uuid.UUID(str(value)) for value in event_ids]


def select_for_day(
    session: Session, event_ids: Iterable, day: dt.date
) -> dict[uuid.UUID, EventStream]:
    """These events' rows for one date, keyed by event id.

    By date rather than by day number: every caller - the export, the day-of
    post - arrives holding a date, and the row stores one precisely so they do
    not have to work the number out to ask.
    """
    ids = _as_ids(event_ids)
    if not ids:
        return {}
    stmt = select(EventStream).where(
        EventStream.event_id.in_(ids), EventStream.stream_day == day
    )
    return {row.event_id: row for row in session.scalars(stmt)}


def select_for_events(
    session: Session, event_ids: Iterable
) -> dict[uuid.UUID, list[EventStream]]:
    """Every stored row for these events, in day order, keyed by event id.

    What the export sends the skill as `known_streams`. All of the days, not
    just the one being checked: day one's URL is real context on day two - it
    names the channel to probe - even though it is not day two's answer.
    """
    ids = _as_ids(event_ids)
    if not ids:
        return {}
    stmt = (
        select(EventStream)
        .where(EventStream.event_id.in_(ids))
        .order_by(EventStream.event_id, EventStream.day_number)
    )
    found: dict[uuid.UUID, list[EventStream]] = {}
    for row in session.scalars(stmt):
        found.setdefault(row.event_id, []).append(row)
    return found


def serialize(stream: EventStream) -> dict[str, Any]:
    """One row as the skill receives it."""
    return {
        "day_number": stream.day_number,
        "stream_day": stream.stream_day.isoformat(),
        "url": stream.url,
        "starts_at": stream.starts_at.isoformat() if stream.starts_at else None,
    }


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def upsert(
    session: Session,
    event: Event,
    *,
    day_number: int,
    url: str | None,
    starts_at: dt.datetime | None,
    existing: EventStream | None = None,
    now: dt.datetime | None = None,
) -> tuple[EventStream | None, bool]:
    """Write this day's row. Returns (row, created).

    Returns `(None, False)` for an answer with nothing in it: a row carrying
    neither a URL nor a time says nothing that the absence of a row does not
    already say, and the table's CHECK refuses it anyway.

    `stream_day` is derived here from the event and the day number, which is
    what keeps the two in step - a caller cannot pass a date that contradicts
    the number beside it.

    Replaces rather than merges. Both answers describe the same day and this one
    looked more recently; half of an earlier check plus half of this one
    describes no run that ever happened, which is the argument
    `livestream.merge_checked` makes for whole entries.
    """
    if url is None and starts_at is None:
        return None, False

    moment = now or _now()
    if existing is None:
        existing = session.scalars(
            select(EventStream).where(
                EventStream.event_id == event.id, EventStream.day_number == day_number
            )
        ).one_or_none()

    if existing is not None:
        existing.url = url
        existing.starts_at = starts_at
        existing.stream_day = day_for(event, day_number)
        existing.updated_at = moment
        return existing, False

    row = EventStream(
        event_id=event.id,
        day_number=day_number,
        stream_day=day_for(event, day_number),
        url=url,
        starts_at=starts_at,
    )
    session.add(row)
    return row, True


def record_broadcast(
    row: EventStream, broadcast: Any, *, now: dt.datetime | None = None
) -> bool:
    """Fold one `youtube.Broadcast` into this day's row. Returns whether anything moved.

    **Only ever writes forwards, and never clears a column.** That is the rule
    the whole lifecycle rests on. `youtube.probe` returns None for a timeout, a
    404 and a page whose shape has changed alike, and a row that could be walked
    backwards would let one failed request turn a post that says LIVE NOW into
    one that says the stream is scheduled. Nothing here can un-live or un-end a
    broadcast; the day's row only ever learns.

    `live_at` is stamped the FIRST time a broadcast is seen live and never
    rewritten, so it records when the stream started rather than when the probe
    last looked. Because the ticker runs quarter-hourly it is accurate to about
    that, which is the resolution the post needs.

    A `starts_at` the page states is taken only when the row has none. The
    agent's answer came off a schedule somebody published and this one is
    YouTube's own field; they usually agree, and when they do not, overwriting
    would make the post's start time jump around between ticks for no gain.
    """
    moment = now or _now()
    changed = False

    starts_at = getattr(broadcast, "starts_at", None)
    if starts_at is not None and row.starts_at is None:
        row.starts_at = starts_at
        changed = True

    if getattr(broadcast, "is_live", False) and row.live_at is None:
        row.live_at = moment
        changed = True

    if getattr(broadcast, "is_ended", False) and row.ended_at is None:
        # An ended broadcast that was never seen live still ran: the probe
        # simply never caught it in the act - a stream shorter than the tick, or
        # a first look after it finished. Without this the post would go from
        # "scheduled" straight to "finished" having never said live, and
        # `phase_of` would read a null `live_at` as though it never happened.
        row.ended_at = getattr(broadcast, "ended_at", None) or moment
        if row.live_at is None:
            row.live_at = row.starts_at or row.ended_at
        changed = True

    if changed:
        row.updated_at = moment
    return changed


def _starts_at(link: Any, links: Sequence[Any]) -> dt.datetime | None:
    """The broadcast's start, from the chosen link or from any link that has one.

    The skill puts `starts_at` on the link it read the time beside, which is not
    always the link worth watching: an announcement post routinely prints the
    schedule while the stream URL itself carries no time at all. Both describe
    the same broadcast, so a time found on either is this day's time.

    Already an instant with an offset wherever it is there at all - the skill
    emits `null` rather than a time whose zone it had to guess - so this parses
    and normalises, and never converts a naive one on a guess of its own.
    """
    candidates = [link] if link is not None else []
    candidates.extend(item for item in links if item is not link)
    for item in candidates:
        raw = str(render._field(item, "starts_at") or "").strip()
        if not raw:
            continue
        try:
            moment = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if moment.tzinfo is None:
            continue
        return moment.astimezone(dt.timezone.utc)
    return None


def record_check(
    session: Session,
    events: Sequence[Event],
    payload: dict[str, Any],
    *,
    day: dt.date,
    days: Mapping[uuid.UUID, dt.date] | None = None,
    now: dt.datetime | None = None,
) -> RecordCounts:
    """Store what the day-of check found, one row per event it answered.

    **Only a postable status earns a row** - `render.POSTABLE_STATUSES`, the
    same whitelist that puts a stream in the channel and closes a watch. The
    other three are *checked, nothing* / *checked, not yet due* / *could not
    check*, and none of them is a fact about where a broadcast is.

    **`url` comes only from an `event_stream` link.** A `likely` check carries a
    `channel` link and says so honestly: the organizer streams comparable
    events, so this is where one would appear. That is not a stream, and the
    column a post links to must not hold one (docs/commands.md). Such a check
    still earns a row if it found a start time, and otherwise earns none.

    The link is chosen by `render.best_stream_link`, so the URL stored is the
    one the post prints - permanent URL ahead of a `/@handle/live` alias, which
    matters more here than in a post: the post is read today, the row is read
    again tomorrow, when the alias resolves to a different broadcast.

    `days` is the per-event override `livestream.export_events` documents: one
    tick of the retry ladder can be answering for two different days at once.
    """
    moment = now or _now()
    by_id = {str(event.id): event for event in events}

    # One query for every stored row of every event, then pick out the day each
    # event is answering for. A per-event query would be the obvious way to
    # honour `days`, and it would be a query per event on every tick.
    wanted = {event.id: day_of(event, day, days) for event in events}
    stored = select_for_events(session, list(wanted))
    existing = {
        event_id: row
        for event_id, rows in stored.items()
        for row in rows
        if row.stream_day == wanted[event_id]
    }

    written = updated = skipped = 0
    for item in payload.get("checked", []):
        event = by_id.get(str(item.get("id")))
        if event is None:
            # `livestream.id_errors` fails the run before this is reached. Belt
            # and braces for the step-by-step commands, which an operator can
            # point at any file.
            skipped += 1
            continue

        if item.get("stream_status") not in render.POSTABLE_STATUSES:
            skipped += 1
            continue

        link = render.best_stream_link(item, ("event_stream",))
        url = (str(render._field(link, "url") or "") or None) if link else None
        starts_at = _starts_at(link, item.get("links") or [])

        row, created = upsert(
            session,
            event,
            day_number=day_number_for(event, day_of(event, day, days)),
            url=url,
            starts_at=starts_at,
            existing=existing.get(event.id),
            now=moment,
        )
        if row is None:
            skipped += 1
        elif created:
            written += 1
        else:
            updated += 1

    return RecordCounts(written=written, updated=updated, skipped=skipped)
