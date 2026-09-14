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

    #: Broadcasts that had no row and now have one. A day that went out in four
    #: parts is four, not one - see `record_check`.
    written: int = 0
    #: Rows an answer this run corrected.
    updated: int = 0
    #: Entries that had nothing to store: a status outside the whitelist, or a
    #: postable status carrying no stream URL and no start time. The common
    #: case, and not a failure - most events are not streamed.
    skipped: int = 0
    #: Links the check returned that belong to a different day of the run than
    #: the one it was asked about. Filed under their own day rather than dropped,
    #: and counted because an operator should see the agent answer off-day.
    other_day: int = 0


def total_days(event: Event) -> int:
    """How many days the competition runs. At least one.

    The same span `render._day_line` prints as "Day 2 of 3", and now literally
    the same arithmetic rather than a second copy of it that had to be kept in
    step by hand.
    """
    return render.total_days_of(event)


def day_number_for(event: Event, day: dt.date) -> int:
    """Which day of the competition `day` is, 1-based and clamped to the span.

    Clamped rather than allowed out of range, because of the targeted run:
    `wsnotifier live EVENT_ID` checks exactly the events it is named, whatever
    their dates (docs/commands.md), so an operator can ask about an event that
    starts tomorrow or ended last week. A day number of 0, or of 4 on a
    three-day event, is not a day the competition has - and the index would
    happily store one.

    The sweep and the ticker never exercise the clamp: they only ever ask about
    a day the event is actually running. `render.day_number_of` is the unclamped
    version, which is what the post needs to be able to say "3 days" instead of
    "Day 0 of 3".
    """
    return max(1, min(render.day_number_of(event, day), total_days(event)))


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
) -> dict[uuid.UUID, list[EventStream]]:
    """These events' rows for one date, keyed by event id.

    A **list** per event, because a day is not one broadcast: the CWSA North
    American final of 2026-08-29 went out as four as the feed dropped and
    restarted, and each is its own row with its own start, its own `live_at` and
    its own end. This used to return one row and the other three were invisible
    to everything downstream of the check that found them.

    By date rather than by day number: every caller arrives holding a date, and
    the row stores one precisely so they do not have to work the number out.
    """
    ids = _as_ids(event_ids)
    if not ids:
        return {}
    stmt = (
        select(EventStream)
        .where(EventStream.event_id.in_(ids), EventStream.stream_day == day)
        .order_by(EventStream.event_id, EventStream.starts_at, EventStream.id)
    )
    found: dict[uuid.UUID, list[EventStream]] = {}
    for row in session.scalars(stmt):
        found.setdefault(row.event_id, []).append(row)
    return found


def select_open_between(
    session: Session, event_ids: Iterable, first: dt.date, last: dt.date
) -> dict[uuid.UUID, list[EventStream]]:
    """These events' still-running broadcasts over a span of days.

    "Open" is `url IS NOT NULL AND ended_at IS NULL`: somewhere to look, and a
    question still worth asking. `live-state` used to build that filter in
    Python over `select_for_day`; it belongs in the query, because this is the
    one selector whose whole job is to stay small.

    **A span rather than a date, and that is the point of it.** `select_for_day`
    matches `stream_day` exactly, which strands two kinds of row a day earlier
    than anyone intended: a broadcast that crossed UTC midnight is filed under
    the day it began, and a day whose ticks were missed is never revisited. Both
    are rows nothing would ever close, and a row that cannot be closed is a post
    that says LIVE NOW for good.

    Bounded by the settle window at the caller, so this is still a handful of
    rows - the ones that are open, on a couple of days, for the events in hand.
    """
    ids = _as_ids(event_ids)
    if not ids:
        return {}
    stmt = (
        select(EventStream)
        .where(
            EventStream.event_id.in_(ids),
            EventStream.stream_day >= first,
            EventStream.stream_day <= last,
            EventStream.url.is_not(None),
            EventStream.ended_at.is_(None),
        )
        .order_by(EventStream.event_id, EventStream.stream_day, EventStream.starts_at, EventStream.id)
    )
    found: dict[uuid.UUID, list[EventStream]] = {}
    for row in session.scalars(stmt):
        found.setdefault(row.event_id, []).append(row)
    return found


def select_open_all(
    session: Session, event_ids: Iterable
) -> dict[uuid.UUID, list[EventStream]]:
    """Every still-open broadcast of these events, whatever day it is filed under.

    The same "open" as `select_open_between` - somewhere to look, and not
    finished - without the date bounds, and the missing bounds are the point.

    `select_open_between` is the probe's working set and is deliberately narrow
    on both sides, because it runs every quarter hour. The forced close needs the
    opposite shape, because it fires on the *event's* last day and not the row's:
    a day-1 row of a five-day run leaves the probe's window three days before the
    close becomes eligible for it, so it was never a candidate to be closed and
    stayed open for good. The four Chinese Taipei rows of 2026-09-04 are still
    open in production for exactly that reason, and a row nothing can close is a
    post that can say LIVE NOW forever.

    Unbounded here is affordable because the caller has already bounded the
    events: this is only ever asked about the handful running inside the settle
    window, and only reached for those whose run has ended. The partial index
    `ix_event_streams_probeable` still serves it.
    """
    ids = _as_ids(event_ids)
    if not ids:
        return {}
    stmt = (
        select(EventStream)
        .where(
            EventStream.event_id.in_(ids),
            EventStream.url.is_not(None),
            EventStream.ended_at.is_(None),
        )
        .order_by(
            EventStream.event_id,
            EventStream.stream_day,
            EventStream.starts_at,
            EventStream.id,
        )
    )
    found: dict[uuid.UUID, list[EventStream]] = {}
    for row in session.scalars(stmt):
        found.setdefault(row.event_id, []).append(row)
    return found


def select_with_url(
    session: Session, *, since: dt.date | None = None
) -> list[tuple[Event, EventStream]]:
    """Every broadcast that has a URL, with its event. Optionally from `since` on.

    Not bounded by a caller's event ids, unlike everything else here:
    `wsnotifier transcripts` runs on an operator's machine against whatever that
    database holds and asks YouTube about each row once. The bound it does want
    is time - a caption sweep re-asks about every row it selects, and re-asking
    about three seasons of finished broadcasts every run is a lot of requests
    for a set that stopped changing long ago. `since` is a `stream_day` floor,
    and None is still the whole table.

    The event comes back alongside because nothing in this schema declares a
    relationship - every join is written out - and the caller wants to say which
    competition each line belongs to.
    """
    stmt = (
        select(Event, EventStream)
        .join(EventStream, EventStream.event_id == Event.id)
        .where(EventStream.url.is_not(None))
        .order_by(
            EventStream.stream_day,
            Event.name,
            EventStream.day_number,
            EventStream.id,
        )
    )
    if since is not None:
        stmt = stmt.where(EventStream.stream_day >= since)
    return [(event, stream) for event, stream in session.execute(stmt)]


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
        .order_by(EventStream.event_id, EventStream.day_number, EventStream.starts_at, EventStream.id)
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
    now: dt.datetime | None = None,
) -> tuple[EventStream | None, bool]:
    """Write one broadcast's row. Returns (row, created).

    Returns `(None, False)` for an answer with nothing in it: a row carrying
    neither a URL nor a time says nothing that the absence of a row does not
    already say, and the table's CHECK refuses it anyway.

    **Keyed on the URL, not on the day**, which is the change a multi-part day
    forced. One row per day meant the second, third and fourth broadcasts of a
    day that dropped and restarted overwrote each other, and the post could only
    ever link one of them. Now each broadcast is its own row and a day is however
    many rows it took.

    The exception is the row with no URL: a `scheduled` check knows the hour
    before it knows the link, and that placeholder is one per day. When the link
    finally arrives it **fills the placeholder** rather than sitting beside it -
    otherwise the day would carry a phantom broadcast with a time and nowhere to
    watch it for the rest of its life.

    `stream_day` is derived here from the event and the day number, which is what
    keeps the two in step - a caller cannot pass a date that contradicts the
    number beside it.

    A `starts_at` of None never clears a stored one. The check's answer and
    `live-state`'s reading of the watch page describe the same broadcast, and a
    later run that simply did not read a time must not unsay the one already
    known (the argument `record_broadcast` makes at greater length).
    """
    if url is None and starts_at is None:
        return None, False

    moment = now or _now()
    existing = _row_for(session, event, day_number=day_number, url=url)

    if existing is not None:
        if url is not None:
            existing.url = url
        if starts_at is not None:
            existing.starts_at = starts_at
        existing.day_number = day_number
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


def _row_for(
    session: Session, event: Event, *, day_number: int, url: str | None
) -> EventStream | None:
    """The row this answer belongs in: this broadcast, or this day's placeholder."""
    if url is not None:
        found = session.scalars(
            select(EventStream).where(
                EventStream.event_id == event.id, EventStream.url == url
            )
        ).one_or_none()
        if found is not None:
            return found

    return session.scalars(
        select(EventStream).where(
            EventStream.event_id == event.id,
            EventStream.day_number == day_number,
            EventStream.url.is_(None),
        )
    ).one_or_none()


def forget(session: Session, event_id: Any, url: str) -> bool:
    """Delete one stored broadcast. Returns whether there was one.

    The escape hatch `record_check` needs now that it is additive. A part that
    yesterday's check reported and today's does not is history rather than a
    mistake, so nothing deletes rows on its own - which means a link the agent
    got wrong would otherwise sit in the post for the life of the event.
    """
    row = session.scalars(
        select(EventStream).where(
            EventStream.event_id == uuid.UUID(str(event_id)), EventStream.url == url
        )
    ).one_or_none()
    if row is None:
        return False
    session.delete(row)
    return True


def record_probe(
    row: EventStream, *, read: bool, now: dt.datetime | None = None
) -> None:
    """Record that `live-state` looked at this broadcast, and whether it saw a page.

    Separate from `record_broadcast` because an attempt and a reading are
    different facts with different rules. A reading only ever moves the row
    forwards and only on news; an attempt is rewritten every quarter hour for as
    long as the row is open. Folding the two together would also leave no way to
    record the case this function exists for - a probe that came back with
    nothing, where there is no `Broadcast` to fold at all.

    Kept out of `record_check` for the same reason from the other direction: the
    agent's answer is a claim about where a stream will be, not a look at the
    page, and it must never stamp `last_probed_at`. `render.phase_of` is about to
    delete links on the strength of this column, so what may write it matters.

    **Never touches `updated_at`.** That column means "a later check corrected
    this row", and is what the export and the MCP reader use to find rows whose
    answer moved. A probe that learned nothing corrected nothing, however many
    times it looked.

    Returns None rather than a bool: there is no "did anything change" question
    to ask here, because every successful probe writes.
    """
    moment = now or _now()
    if read:
        row.last_probed_at = moment
        row.probe_failures = 0
    else:
        row.probe_failures = (row.probe_failures or 0) + 1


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

    if getattr(broadcast, "is_ended", False):
        changed = close(row, ended_at=getattr(broadcast, "ended_at", None), now=moment) or changed

    if changed:
        row.updated_at = moment
    return changed


def close(
    row: EventStream, *, ended_at: dt.datetime | None = None, now: dt.datetime | None = None
) -> bool:
    """Mark one broadcast over. Returns whether anything moved.

    The single closing path, so however a row is closed it is closed the same
    way: by the probe reading an `endTimestamp` off the page, by `live-state`
    giving up on a run the settle window has outlived, or by an operator running
    `stream-end`. `ended_at` is the instant the page stated when there is one and
    `now` when there is not - a forced close knows the broadcast is over without
    knowing when it ended, and recording the moment we concluded it is honest.

    Forwards only, like everything else here: a row that already has an end
    keeps the one it has, and this returns False.
    """
    moment = now or _now()
    if row.ended_at is not None:
        return False

    row.ended_at = ended_at or moment
    # An ended broadcast that was never seen live still ran: the probe simply
    # never caught it in the act - a stream shorter than the tick, or a first
    # look after it finished. Without this the post would go from "scheduled"
    # straight to "finished" having never said live, and `phase_of` would read a
    # null `live_at` as though it never happened.
    if row.live_at is None:
        row.live_at = row.starts_at or row.ended_at
    row.updated_at = moment
    return True


def select_by_url(session: Session, event_id: Any, url: str) -> EventStream | None:
    """One stored broadcast of one event, by its URL. None if there is none.

    What `stream-end` needs and `forget` does inline: the caller has to tell "no
    such broadcast" from "that one is already over", and a bare bool cannot say
    which. Handing back the row lets the command report either.
    """
    return session.scalars(
        select(EventStream).where(
            EventStream.event_id == uuid.UUID(str(event_id)), EventStream.url == url
        )
    ).one_or_none()


def _starts_at(
    links: Sequence[Any], *, day: dt.date, zone: dt.tzinfo
) -> dt.datetime | None:
    """A start time for this day, from any link that published one.

    The skill puts `starts_at` on the link it read the time beside, which is not
    always the link worth watching: an announcement post routinely prints the
    schedule while the stream URL itself carries no time at all. Both describe
    the same broadcast, so a time found on either is this day's time.

    **Bounded to this day, and that is the fix.** The same announcement that
    prints today's hour usually prints the whole schedule, and taking the first
    time off it filed day 3's start against day 1 - which then armed the retry
    ladder at an hour two days away and printed it in the post. A time is this
    day's only if it falls on this day at the venue.

    Already an instant with an offset wherever it is there at all - the skill
    emits `null` rather than a time whose zone it had to guess - and
    `render.link_start` refuses a naive one rather than reading it as UTC.
    """
    for item in links:
        moment = render.link_start(item)
        if moment is not None and moment.astimezone(zone).date() == day:
            return moment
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
    """Store what the day-of check found, one row per broadcast it reported.

    **Every `event_stream` link earns a row, whatever the status says.** The
    status answers for the day the check was asked about; a link is a fact about
    a broadcast, and the two can honestly disagree - `SKILL.md` asks for every
    day of the run, so a day-3 premiere is found on a day-1 sweep that is
    otherwise `none_found`. Throwing it away for the sake of the day's verdict
    would discard the one thing that sweep found.

    **A status-only entry still needs a postable one** - `render.POSTABLE_STATUSES`,
    the same whitelist that puts a stream in the channel and closes a watch. That
    is the placeholder at the bottom: a row carrying an hour and no link, which
    `none_found` and `unreachable` have no business writing.

    **`url` comes only from an `event_stream` link.** A `likely` check carries a
    `channel` link and says so honestly: the organizer streams comparable
    events, so this is where one would appear. That is not a stream, and the
    column a post links to must not hold one (docs/commands.md). Such a check
    still earns a row if it found a start time, and otherwise earns none.

    **Every part of the day is stored, and every part is dated first.** Two
    changes that go together. A day that dropped and restarted is several
    broadcasts and the post now carries all of them, so all of them are stored;
    and `render.links_by_day` decides which day each belongs to, so a check that
    hands back yesterday's video files it under yesterday instead of overwriting
    today. That is the failure this was written for: on 2026-08-30 the European
    Championship's day-2 answer carried day 1's broadcast, `best_stream_link`
    preferred it for starting earlier, and the day-2 post linked it as live.

    A link for another day of the same run is stored under *that* day rather than
    dropped - it is a real broadcast of this competition and the post shows it as
    a replay - and counted in `other_day` so the operator sees the check answered
    off-day. A link dated outside the run entirely is not a day of it, and is
    skipped.

    **Additive.** Nothing here deletes a row. A part reported yesterday and not
    mentioned today is history, not a correction, for the same reason
    `record_broadcast` never walks a column backwards. `forget` is the deliberate
    way to remove one.

    `days` is the per-event override `livestream.export_events` documents: one
    tick of the retry ladder can be answering for two different days at once.
    """
    moment = now or _now()
    by_id = {str(event.id): event for event in events}

    written = updated = skipped = other_day = 0
    for item in payload.get("checked", []):
        event = by_id.get(str(item.get("id")))
        if event is None:
            # `livestream.id_errors` fails the run before this is reached. Belt
            # and braces for the step-by-step commands, which an operator can
            # point at any file.
            skipped += 1
            continue

        wanted = day_of(event, day, days)
        zone = render.zone_of(event)
        links = item.get("links") or []
        buckets = render.links_by_day(item, event=event, zone=zone, today=wanted)
        other_day += sum(
            len(group) for found, group in buckets.items() if found != wanted
        )

        rows = 0
        for found, group in buckets.items():
            if not (event.start_date <= found <= day_for(event, total_days(event))):
                # Dated outside the competition. Whatever it is, it is not a day
                # of this run, and there is no row it could honestly occupy.
                continue
            number = day_number_for(event, found)
            for link in group:
                url = str(render._field(link, "url") or "") or None
                # Only a lone broadcast may borrow a time from another link. Give
                # part 2 part 1's hour and the post says the day starts twice.
                starts_at = render.link_start(link)
                if starts_at is None and len(group) == 1:
                    starts_at = _starts_at(links, day=found, zone=zone)
                row, created = upsert(
                    session,
                    event,
                    day_number=number,
                    url=url,
                    starts_at=starts_at,
                    now=moment,
                )
                if row is None:
                    continue
                rows += 1
                written += created
                updated += not created

        if rows:
            continue

        # No stream link for any day, but a postable status can still have found
        # the hour - the `scheduled` case, where the placeholder row is the whole
        # answer and the retry ladder is what it is for. The other three statuses
        # mean *checked, nothing* / *checked, not yet due* / *could not check*,
        # and none of them is a fact about where or when a broadcast is.
        if item.get("stream_status") not in render.POSTABLE_STATUSES:
            skipped += 1
            continue

        row, created = upsert(
            session,
            event,
            day_number=day_number_for(event, wanted),
            url=None,
            starts_at=_starts_at(links, day=wanted, zone=zone),
            now=moment,
        )
        if row is None:
            skipped += 1
        elif created:
            written += 1
        else:
            updated += 1

    return RecordCounts(
        written=written, updated=updated, skipped=skipped, other_day=other_day
    )
