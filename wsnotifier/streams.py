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
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wsnotifier import leads, render, youtube
from wsnotifier.models import Event, EventStream, Resource

#: How long a broadcast may sit `upcoming` past its scheduled start before that
#: schedule is a placeholder rather than a time. A real stream that starts late
#: does so by minutes; CWSA's batch-scheduled DAY3 was still waiting eleven
#: hours after the start YouTube printed for it, and a day from airing.
STALE_SCHEDULE = dt.timedelta(hours=2)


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
    #: Links whose `starts_at` was judged a placeholder (`placeholder_starts`)
    #: and neither dated them nor was stored.
    distrusted: int = 0
    #: Stored broadcasts this run re-filed under a different day, as
    #: `"<title or url> day 2→3"`. Allowed - it is how a correction lands - and
    #: listed because a wrong one puts a link under the wrong day of a post.
    moves: tuple[str, ...] = ()
    #: Broadcasts that actually began on a date the run does not cover, as
    #: `"<title or url> began 2026-10-11"`. Not filed: either it is another
    #: competition's video or the event's dates are wrong, and an operator is
    #: who can tell which.
    outside: tuple[str, ...] = ()
    #: Ids of the rows that became `pending` links this run - a new broadcast, or
    #: a placeholder that got its first URL. What the chat bot's notice marks NEW
    #: (`stream_review.notify_new_streams`). Real ids: `record_check` flushes.
    new_links: tuple[int, ...] = ()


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


def _not_declined(stmt, include_declined: bool):
    """Leave out the links a person declined, unless asked for them.

    A declined row is kept so the lane cannot add it again, and everything that
    drives the work - posts, watches, the lane's `known_streams`, transcripts -
    must act as if it were not there.
    """
    if include_declined:
        return stmt
    return stmt.where(EventStream.review_state != "declined")


def select_for_day(
    session: Session, event_ids: Iterable, day: dt.date, *, include_declined: bool = False
) -> dict[uuid.UUID, list[EventStream]]:
    """These events' rows for one date, keyed by event id.

    A **list** per event, because a day is not one broadcast: the CWSA North
    American final of 2026-08-29 went out as four as the feed dropped and
    restarted, and each is its own row with its own start and title. This used to return one row and the other three were invisible
    to everything downstream of the check that found them.

    By date rather than by day number: every caller arrives holding a date, and
    the row stores one precisely so they do not have to work the number out.
    """
    ids = _as_ids(event_ids)
    if not ids:
        return {}
    stmt = _not_declined(
        select(EventStream)
        .where(EventStream.event_id.in_(ids), EventStream.stream_day == day)
        .order_by(EventStream.event_id, EventStream.starts_at, EventStream.id),
        include_declined,
    )
    found: dict[uuid.UUID, list[EventStream]] = {}
    for row in session.scalars(stmt):
        found.setdefault(row.event_id, []).append(row)
    return found


def select_with_url(
    session: Session, *, since: dt.date | None = None, include_declined: bool = False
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
    stmt = _not_declined(stmt, include_declined)
    return [(event, stream) for event, stream in session.execute(stmt)]


def select_for_events(
    session: Session, event_ids: Iterable, *, include_declined: bool = False
) -> dict[uuid.UUID, list[EventStream]]:
    """Every stored row for these events, in day order, keyed by event id.

    What the export hands the lanes as `known_streams`. All of the days, not
    just the one being checked: day one's URL is real context on day two - it
    names the channel to read - even though it is not day two's answer.
    """
    ids = _as_ids(event_ids)
    if not ids:
        return {}
    stmt = _not_declined(
        select(EventStream)
        .where(EventStream.event_id.in_(ids))
        .order_by(EventStream.event_id, EventStream.day_number, EventStream.starts_at, EventStream.id),
        include_declined,
    )
    found: dict[uuid.UUID, list[EventStream]] = {}
    for row in session.scalars(stmt):
        found.setdefault(row.event_id, []).append(row)
    return found


def serialize(stream: EventStream) -> dict[str, Any]:
    """One row as the export writes it into `known_streams`."""
    return {
        "day_number": stream.day_number,
        "stream_day": stream.stream_day.isoformat(),
        "url": stream.url,
        "title": stream.title,
        "starts_at": stream.starts_at.isoformat() if stream.starts_at else None,
        # In UTC whatever the session's zone: a lane reads this beside the
        # videos' own times, which are.
        "started_at": (
            stream.started_at.astimezone(dt.timezone.utc).isoformat()
            if stream.started_at
            else None
        ),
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
    title: str | None = None,
    title_en: str | None = None,
    now: dt.datetime | None = None,
    clear_start: bool = False,
    started_at: dt.datetime | None = None,
    ended_at: dt.datetime | None = None,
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

    A None never clears a stored value - not `starts_at`, not `title`, not
    `title_en`. Every check describes the same broadcast, and a later run that
    simply did not read a time or a title must not unsay the one already known.
    `clear_start` is the one exception, and it is not a None: it is
    `placeholder_starts` saying the stored time is known to be wrong.

    **A row that knows when it actually began is pinned.** `started_at` is
    YouTube saying when the broadcast went on air (`youtube_api.py`), and the
    day it is filed under follows from that. An answer that does not carry one
    cannot move such a row or change its start: that answer is a title or a
    lane's reading of it, and on 2026-10-12 one of those re-filed the IWWF
    Worlds' `Day 1`, on air on day 4, under day 1.
    """
    if url is None and starts_at is None and started_at is None:
        return None, False
    if started_at is not None:
        starts_at = started_at

    moment = now or _now()
    existing = _row_for(session, event, day_number=day_number, url=url)

    if existing is not None:
        pinned = existing.started_at is not None and started_at is None
        # Only a time this same broadcast gave. A URL-less placeholder row's
        # hour came from an announcement, which the stale schedule says nothing
        # about.
        if pinned:
            pass
        elif clear_start and url is not None and existing.url == url:
            existing.starts_at = None
        elif starts_at is not None:
            existing.starts_at = starts_at
        if started_at is not None:
            existing.started_at = started_at
        if ended_at is not None:
            existing.ended_at = ended_at
        if url is not None:
            if existing.url is None:
                # A placeholder getting its first link is a new link to check.
                existing.review_state = "pending"
                existing.reviewed_at = None
            existing.url = url
        if title is not None:
            existing.title = title
        if title_en is not None:
            existing.title_en = title_en
        if not pinned:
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
        started_at=started_at,
        ended_at=ended_at,
        title=title,
        title_en=title_en,
        review_state="pending",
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


def _text(link: Any, key: str) -> str | None:
    """One of the link's text fields, stripped, or None when it says nothing."""
    return str(render._field(link, key) or "").strip() or None


def placeholder_starts(
    item: Any,
    *,
    event: Any,
    zone: dt.tzinfo,
    now: dt.datetime,
    videos: Mapping[str, Mapping[str, Any]] | None = None,
) -> frozenset[str]:
    """The `event_stream` URLs whose `starts_at` is a placeholder, not a time.

    `render.link_day` lets a link's timestamp outrank its `day_number` and its
    title, which is right for a time somebody meant and wrong for one YouTube
    filled in. On 2026-10-07 CWSA had batch-scheduled Day2, DAY3 and DAY4 within
    three minutes of each other on Oct 6; all three were filed under day 2, and
    the post showed DAY3 and DAY4 as `feed 2` and `feed 3` of Day2.

    Two signals, either one enough, and neither fetches anything - this host
    cannot open a watch page:

    - **A stale schedule.** The pipeline's own read of that video
      (`videos`, by video id, from `channel_streams` / `youtube_search`) says
      `upcoming`, and the link's start is more than `STALE_SCHEDULE` gone. A
      broadcast still waiting hours after its start never had that start.
    - **A clock before the day its title names.** `Day 3` in the title, a
      start on day 2 at the venue. Placeholders are scheduled ahead, so only
      this direction counts: `Day 1` airing on calendar day 2 is a run whose
      stored dates include a practice day, and its clock is right.

    - **Two days on one date.** Broadcasts titled `Day 3` and `Day 4` both
      scheduled for the same date at the venue: at most one of those clocks was
      meant, and nothing here says which.

    Distrusting a real time costs only that time: the link is then dated by its
    `day_number` or title, which for a late start is the same day. Trusting a
    placeholder files a broadcast under the wrong day.

    **A broadcast that has actually begun is never one of these.** Its
    `started_at` is not a schedule, and `render.link_day` reads it first.
    """
    distrusted = set()
    scheduled: dict[dt.date, dict[int, list[str]]] = {}
    for link in render.links_of_kind(item, "event_stream"):
        url = str(render._field(link, "url") or "")
        moment = render.link_start(link)
        if not url or moment is None or render.link_started(link) is not None:
            continue
        if _stale_schedule(url, moment, videos=videos, now=now) or _before_titled_day(
            link, moment, event=event, zone=zone
        ):
            distrusted.add(url)
            continue
        label = render.labelled_day(link)
        if label is not None:
            day = moment.astimezone(zone).date()
            scheduled.setdefault(day, {}).setdefault(label, []).append(url)
    for labels in scheduled.values():
        if len(labels) > 1:
            distrusted.update(url for urls in labels.values() for url in urls)
    return frozenset(distrusted)


def _stale_schedule(
    url: str,
    moment: dt.datetime,
    *,
    videos: Mapping[str, Mapping[str, Any]] | None,
    now: dt.datetime,
) -> bool:
    video_id = youtube.video_id(url)
    video = (videos or {}).get(video_id) if video_id else None
    if video is None or video.get("state") != youtube.UPCOMING:
        return False
    return moment < now - STALE_SCHEDULE


def _before_titled_day(
    link: Any, moment: dt.datetime, *, event: Any, zone: dt.tzinfo
) -> bool:
    # `render`'s arithmetic rather than this module's: the run summary passes
    # the exported record, a dict, rather than an `Event`.
    number = render.labelled_day(link)
    if number is None or not 1 <= number <= render.total_days_of(event):
        return False
    titled = render.day_date_of(event, number)
    return titled is not None and moment.astimezone(zone).date() < titled


def _starts_at(
    links: Sequence[Any],
    *,
    day: dt.date,
    zone: dt.tzinfo,
    distrusted: Collection[str] = frozenset(),
) -> dt.datetime | None:
    """A start time for this day, from any link that published one.

    The check puts `starts_at` on the link it read the time beside, which is not
    always the link worth watching: an announcement post routinely prints the
    schedule while the stream URL itself carries no time at all. Both describe
    the same broadcast, so a time found on either is this day's time.

    **Bounded to this day, and that is the fix.** The same announcement that
    prints today's hour usually prints the whole schedule, and taking the first
    time off it filed day 3's start against day 1 - which then armed the retry
    ladder at an hour two days away and printed it in the post. A time is this
    day's only if it falls on this day at the venue.

    Already an instant with an offset wherever it is there at all - the check
    emits `null` rather than a time whose zone it had to guess - and
    `render.link_start` refuses a naive one rather than reading it as UTC.
    """
    for item in links:
        if str(render._field(item, "url") or "") in distrusted:
            continue
        moment = render.link_start(item)
        if moment is not None and moment.astimezone(zone).date() == day:
            return moment
    return None


@dataclass(frozen=True, slots=True)
class Filed:
    """One `event_stream` link as `record_check` stores it: which day, and what."""

    day_number: int
    stream_day: dt.date
    url: str | None
    starts_at: dt.datetime | None
    title: str | None
    title_en: str | None
    #: The link's own start was a placeholder (`placeholder_starts`), so a time
    #: stored for this URL earlier is cleared rather than kept.
    clear_start: bool = False
    #: When YouTube says it actually began and ended, off the pipeline's own
    #: read of the video. A broadcast with a `started_at` is filed by it.
    started_at: dt.datetime | None = None
    ended_at: dt.datetime | None = None


@dataclass(frozen=True, slots=True)
class Filing:
    """`file_links`' answer for one check entry."""

    broadcasts: tuple[Filed, ...]
    #: The URLs whose start was judged a placeholder.
    placeholders: frozenset[str]
    #: Links dated to a day of the run other than the one being answered.
    other_day: int
    #: Links that actually began on a date outside the run, and were not filed.
    outside: tuple[str, ...] = ()

    @property
    def distrusted(self) -> int:
        return len(self.placeholders)


def read_times(item: Any, videos: Mapping[str, Mapping[str, Any]] | None) -> dict[str, Any]:
    """The entry with each link's times as the pipeline itself read them.

    A lane copies `starts_at` off the video it was handed, and can only copy
    what it was handed that run; `videos` is every read the pipeline holds, by
    video id, the stored broadcasts' included (`livestream.videos_by_id`). So a
    link's `starts_at`, and the `started_at` and `ended_at` no lane emits, are
    taken from there when the video is there. A link whose video is not is left
    as the lane wrote it.
    """
    links = []
    for link in _field_list(item, "links"):
        video_id = youtube.video_id(str(render._field(link, "url") or ""))
        video = (videos or {}).get(video_id) if video_id else None
        if video is None or not isinstance(link, Mapping):
            links.append(link)
            continue
        read = dict(link)
        for key in ("started_at", "ended_at"):
            read[key] = video.get(key)
        if video.get("starts_at"):
            read["starts_at"] = video["starts_at"]
        links.append(read)
    return {**dict(item), "links": links}


def dated(
    item: Any,
    *,
    event: Any,
    today: dt.date,
    now: dt.datetime,
    videos: Mapping[str, Mapping[str, Any]] | None = None,
    stored: Iterable[Any] = (),
) -> tuple[dict[dt.date, list[Any]], frozenset[str]]:
    """The entry's `event_stream` links by day, and the starts set aside.

    The one place a link is given a day: `file_links` stores what this decides
    and `livestream.render_summary` prints it, so the log names the day the row
    is under. `stored` is the event's broadcasts already known - rows, or the
    export's `known_streams` - and with the entry's own links it is where
    `render.anchors_of` finds a broadcast that has aired.
    """
    zone = render.zone_of(event)
    read = read_times(item, videos)
    placeholders = placeholder_starts(read, event=event, zone=zone, now=now, videos=videos)
    anchors = render.anchors_of(
        [*stored, *render.links_of_kind(read, "event_stream")], event=event, zone=zone
    )
    buckets = render.links_by_day(
        read,
        event=event,
        zone=zone,
        today=today,
        distrusted=placeholders,
        anchors=anchors,
    )
    return buckets, placeholders


def file_links(
    item: Any,
    *,
    event: Any,
    today: dt.date,
    now: dt.datetime,
    videos: Mapping[str, Mapping[str, Any]] | None = None,
    stored: Iterable[Any] = (),
) -> Filing:
    """Which day each of the entry's `event_stream` links belongs to, and what is
    stored for it. No database: `record_check` writes what this decides, and the
    render tests run a check through it to build the rows a post is made from,
    so the two can never disagree about a day.

    `render`'s date arithmetic throughout, so an exported record (a dict) works
    as well as an `Event`. `stored` is the event's broadcasts already known
    (`dated`).
    """
    zone = render.zone_of(event)
    buckets, placeholders = dated(
        item, event=event, today=today, now=now, videos=videos, stored=stored
    )
    # Every link, not only the streams: an announcement is where a day's hour
    # is usually printed (`_starts_at`).
    links = _field_list(read_times(item, videos), "links")
    first = render.day_date_of(event, 1)
    last = render.day_date_of(event, render.total_days_of(event))

    filed = []
    outside = []
    for found, group in buckets.items():
        if first is not None and last is not None and not first <= found <= last:
            # Dated outside the competition. Whatever it is, it is not a day of
            # this run, and there is no row it could honestly occupy. One that
            # actually began then is worth a line: a title cannot be that wrong,
            # so either the video or the event's dates are.
            outside += [
                f"{_text(link, 'title') or render._field(link, 'url')} began {found.isoformat()}"
                for link in group
                if render.link_started(link) is not None
            ]
            continue
        number = day_number_for(event, found)
        for link in group:
            url = str(render._field(link, "url") or "") or None
            started_at = render.link_started(link)
            placeholder = started_at is None and url in placeholders
            # Only a lone broadcast may borrow a time from another link. Give
            # part 2 part 1's hour and the post says the day starts twice.
            starts_at = None if placeholder else render.link_start(link)
            if starts_at is None and len(group) == 1:
                starts_at = _starts_at(links, day=found, zone=zone, distrusted=placeholders)
            filed.append(
                Filed(
                    day_number=number,
                    stream_day=render.day_date_of(event, number) or found,
                    url=url,
                    starts_at=starts_at,
                    title=_text(link, "title"),
                    title_en=_text(link, "title_en"),
                    clear_start=placeholder and starts_at is None,
                    started_at=started_at,
                    ended_at=render.as_instant(render._field(link, "ended_at")),
                )
            )
    return Filing(
        broadcasts=tuple(filed),
        placeholders=placeholders,
        other_day=sum(len(group) for found, group in buckets.items() if found != today),
        outside=tuple(outside),
    )


def _field_list(item: Any, key: str) -> list[Any]:
    return list(render._field(item, key) or [])


def record_check(
    session: Session,
    events: Sequence[Event],
    payload: dict[str, Any],
    *,
    day: dt.date,
    days: Mapping[uuid.UUID, dt.date] | None = None,
    now: dt.datetime | None = None,
    videos: Mapping[str, Mapping[str, Any]] | None = None,
) -> RecordCounts:
    """Store what the day-of check found, one row per broadcast it reported.

    **Every `event_stream` link earns a row, whatever the status says.** The
    status answers for the day the check was asked about; a link is a fact about
    a broadcast, and the two can honestly disagree - a lane reports every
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
    mentioned today is history, not a correction. `forget` is the deliberate way
    to remove one.

    `days` is the per-event override `livestream.export_events` documents: one
    tick of the retry ladder can be answering for two different days at once.

    **A placeholder start dates nothing and is stored nowhere**
    (`placeholder_starts`; `videos` is the pipeline's own read of the
    channels, by video id, and None only costs the stale-schedule signal). Such
    a link is filed by its `day_number` or title, and a time it stored earlier
    is cleared - the one way this function ever unsays a value.

    **A broadcast that has actually begun is filed by that** (`dated`,
    `upsert`): `videos` carries YouTube's own `started_at` when the pipeline
    has an API key, and neither a title nor a lane's `day_number` outranks it.
    One that began outside the run's dates is not filed and is named in
    `outside`.
    """
    moment = now or _now()
    by_id = {str(event.id): event for event in events}
    known = select_for_events(session, [event.id for event in events])

    written = updated = skipped = other_day = distrusted_count = 0
    moves: list[str] = []
    outside: list[str] = []
    fresh: list[EventStream] = []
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
        filing = file_links(
            item,
            event=event,
            today=wanted,
            now=moment,
            videos=videos,
            stored=known.get(event.id, []),
        )
        distrusted_count += filing.distrusted
        other_day += filing.other_day
        outside += filing.outside

        rows = 0
        for broadcast in filing.broadcasts:
            before = (
                _row_for(session, event, day_number=broadcast.day_number, url=broadcast.url)
                if broadcast.url is not None
                else None
            )
            was_day = before.day_number if before is not None else None
            was_linked = before is not None and before.url is not None
            row, created = upsert(
                session,
                event,
                day_number=broadcast.day_number,
                url=broadcast.url,
                starts_at=broadcast.starts_at,
                title=broadcast.title,
                title_en=broadcast.title_en,
                now=moment,
                clear_start=broadcast.clear_start,
                started_at=broadcast.started_at,
                ended_at=broadcast.ended_at,
            )
            if row is None:
                continue
            if row.url is not None and not was_linked and row.review_state == "pending":
                fresh.append(row)
            # The row's own day afterwards, not the answer's: a pinned row
            # (`upsert`) stays where it is whatever the answer said.
            if (
                was_day is not None
                and was_day != row.day_number
                and before.url == broadcast.url
            ):
                moves.append(f"{row.title or broadcast.url} day {was_day}→{row.day_number}")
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
            starts_at=_starts_at(
                links, day=wanted, zone=zone, distrusted=filing.placeholders
            ),
            now=moment,
        )
        if row is None:
            skipped += 1
        elif created:
            written += 1
        else:
            updated += 1

    # New rows have no id until they are flushed, and the notice needs ids.
    session.flush()
    return RecordCounts(
        written=written,
        updated=updated,
        skipped=skipped,
        other_day=other_day,
        distrusted=distrusted_count,
        moves=tuple(moves),
        outside=tuple(outside),
        new_links=tuple(dict.fromkeys(row.id for row in fresh)),
    )


# --- the API's own pass ------------------------------------------------------

#: How far either side of its run an event's broadcasts are still asked about:
#: a day before, for a stream that opens the evening before at the venue, and
#: two after, for a final that ran past midnight and a recording still being
#: processed.
SYNC_DAYS_BEFORE = 1
SYNC_DAYS_AFTER = 2


@dataclass(frozen=True, slots=True)
class SyncCounts:
    """What one `sync_times` pass did."""

    #: Rows the API was asked about, and rows it answered for.
    asked: int = 0
    answered: int = 0
    #: Rows on air at this read.
    live: int = 0
    #: Rows that learned when they began, or that they ended, this pass.
    started: int = 0
    ended: int = 0
    #: Rows re-filed under the day they aired, in `RecordCounts.moves`' format.
    moves: tuple[str, ...] = ()
    #: Rows that began on a date the run does not cover; left where they were.
    outside: tuple[str, ...] = ()
    #: Stored links the API no longer returns, or returns as not public.
    gone: tuple[str, ...] = ()
    #: Rows the API called live with no audience at every read (`empty_broadcasts`).
    empty: tuple[str, ...] = ()


def select_to_sync(
    session: Session, *, today: dt.date, since: dt.date | None = None
) -> list[tuple[Event, EventStream]]:
    """Every stored broadcast of an event near its run, with the event.

    Near is `SYNC_DAYS_BEFORE` before the first day to `SYNC_DAYS_AFTER` past
    the last; `since` reaches back further, for a backfill. All of an event's
    rows, the finished ones too: `sync_times` asks the API only about the
    unfinished, and checks every one's day.
    """
    last = func.coalesce(Event.end_date, Event.start_date)
    floor = min(since, today) if since is not None else today
    stmt = (
        select(Event, EventStream)
        .join(EventStream, EventStream.event_id == Event.id)
        .where(
            EventStream.url.is_not(None),
            Event.cancelled.is_(False),
            Event.start_date <= today + dt.timedelta(days=SYNC_DAYS_BEFORE),
            last >= floor - dt.timedelta(days=SYNC_DAYS_AFTER),
        )
        .order_by(Event.start_date, Event.name, EventStream.day_number, EventStream.id)
    )
    return [(event, stream) for event, stream in session.execute(stmt)]


#: How many reads in a row must find a "live" broadcast with no viewers, and
#: how far apart, before it is taken as not on air (`empty_broadcasts`).
AUDIENCE_READS = 3
AUDIENCE_GAP = dt.timedelta(minutes=5)


def _no_audience(video: Any) -> bool:
    return video is not None and video.state == youtube.LIVE and video.viewers == 0


def empty_broadcasts(
    answered: Mapping[str, Any] | None,
    *,
    ask: Callable[[list[str]], Mapping[str, Any] | None],
    reads: int = AUDIENCE_READS,
    gap: dt.timedelta = AUDIENCE_GAP,
    sleep: Callable[[float], None] = time.sleep,
) -> frozenset[str]:
    """The video ids the API calls live but nobody has watched for `reads` reads.

    YouTube keeps a broadcast its organiser never ended `live` for hours after
    the picture stops: the Lake Biwa DAY2 of 2026-11-07 ended at 11:27 UTC and
    read live until 18:00, and the next day's post opened with LIVE NOW eight
    hours before that day went on air. Its viewer count is what gives it away.

    `answered` is the first read. Each id it shows live with 0 viewers is asked
    again (`ask`, i.e. `youtube_api.videos`) `reads - 1` times, `gap` apart, and
    leaves the set as soon as a read shows an audience, a hidden count or the
    broadcast no longer live. A read that fails proves nothing: no id is kept.
    """
    left = [vid for vid, video in (answered or {}).items() if _no_audience(video)]
    for _ in range(reads - 1):
        if not left:
            break
        sleep(gap.total_seconds())
        again = ask(left)
        if again is None:
            return frozenset()
        left = [vid for vid in left if _no_audience(again.get(vid))]
    return frozenset(left)


def ids_to_ask(pairs: Sequence[tuple[Event, EventStream]]) -> list[str]:
    """The video ids `sync_times` needs an answer for: broadcasts not yet over."""
    found: dict[str, None] = {}
    for _, row in pairs:
        video_id = youtube.video_id(row.url or "")
        if video_id and row.ended_at is None:
            found[video_id] = None
    return list(found)


def _refile(event: Event, row: EventStream, started: dt.datetime) -> tuple[str, str] | None:
    """Put a row on the day it aired. `("move" | "outside", line)`, or None."""
    day = started.astimezone(render.zone_of(event)).date()
    label = row.title or row.url
    if not event.start_date <= day <= day_for(event, total_days(event)):
        return "outside", f"{label} began {day.isoformat()}"
    number = day_number_for(event, day)
    if row.day_number == number and row.stream_day == day:
        return None
    line = f"{label} day {row.day_number}→{number}"
    row.day_number = number
    row.stream_day = day
    return "move", line


def sync_times(
    session: Session,
    pairs: Sequence[tuple[Event, EventStream]],
    answered: Mapping[str, Any] | None,
    *,
    now: dt.datetime | None = None,
    empty: Collection[str] = frozenset(),
) -> SyncCounts:
    """Bring stored broadcasts up to date with what YouTube says of each.

    `answered` is `youtube_api.videos` for `ids_to_ask(pairs)`, by video id.
    For every row it answers for: `started_at` and `ended_at` are stored,
    `starts_at` becomes the actual start, `live_seen_at` is stamped while the
    broadcast is on air, and a title the row lacks is filled. A live broadcast
    in `empty` (`empty_broadcasts`) is not on air: its `live_seen_at` is
    cleared, so LIVE NOW goes at the next refresh rather than 45 minutes on.

    **Then every row that knows when it began is put on that day** - the ones
    answered for now and the ones answered for long ago alike, so a change to
    the event's dates cannot leave a row on a day it did not air. This is the
    step that undoes a row filed by its title: CWSA's `DAY4`, filed under day 4
    of five and on air on day 5.

    `answered` None is the API not answering: nothing is asked of it and only
    the day check runs. Commits nothing.
    """
    moment = now or _now()
    asked = set(ids_to_ask(pairs)) if answered is not None else set()
    got = live = started = ended = 0
    moves: list[str] = []
    outside: list[str] = []
    gone: list[str] = []
    silent: list[str] = []

    for event, row in pairs:
        video_id = youtube.video_id(row.url or "")
        if video_id in asked:
            video = (answered or {}).get(video_id)
            if video is None or not video.public:
                gone.append(f"{event.name}: {row.url}")
            if video is not None:
                got += 1
                if video.started_at is not None and row.started_at != video.started_at:
                    started += row.started_at is None
                    row.started_at = video.started_at
                    row.starts_at = video.started_at
                    row.updated_at = moment
                if video.ended_at is not None and row.ended_at is None:
                    row.ended_at = video.ended_at
                    row.updated_at = moment
                    ended += 1
                if video.state == youtube.LIVE and video_id in empty:
                    if row.live_seen_at is not None:
                        row.live_seen_at = None
                        row.updated_at = moment
                    silent.append(f"{event.name}: {row.title or row.url}")
                elif video.state == youtube.LIVE:
                    row.live_seen_at = moment
                    live += 1
                if video.title and not row.title:
                    row.title = video.title

        if row.started_at is None:
            continue
        outcome = _refile(event, row, row.started_at)
        if outcome is None:
            continue
        if outcome[0] == "move":
            row.updated_at = moment
            moves.append(outcome[1])
        else:
            outside.append(f"{event.name}: {outcome[1]}")

    return SyncCounts(
        asked=len(asked),
        answered=got,
        live=live,
        started=started,
        ended=ended,
        moves=tuple(moves),
        outside=tuple(outside),
        gone=tuple(gone),
        empty=tuple(silent),
    )


@dataclass(frozen=True, slots=True)
class ChannelCounts:
    """What one `record_channels` pass did."""

    #: Channels newly added to a resource's `youtube_channels_url`.
    added: int = 0
    #: Found streams whose event has no resource to add a channel to.
    unlinked: int = 0
    #: Found streams whose channel could not be named.
    unnamed: int = 0


def add_channel(resource: Resource, url: str) -> bool:
    """Append one canonical channel URL to the resource, once. True if added."""
    current = list(resource.youtube_channels_url or [])
    if url in current:
        return False
    resource.youtube_channels_url = [*current, url]
    return True


def record_channels(
    session: Session,
    payload: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
    *,
    fetch: Any = None,
) -> ChannelCounts:
    """Add the YouTube channel of every found stream to its event's resource.

    `records` is the export, where the prefetched videos name their channel
    (`leads.channel_for`); a link in none of them costs `fetch` one oEmbed read.
    Commits nothing.
    """
    fetch = youtube.oembed_owner if fetch is None else fetch
    by_id = {str(record.get("id")): record for record in records}
    events = {
        str(event.id): event
        for event in session.scalars(
            select(Event).where(Event.id.in_(_as_ids(by_id)))
        )
    }
    added = unlinked = unnamed = 0
    for item in payload.get("checked") or []:
        record = by_id.get(str(item.get("id")), {})
        event = events.get(str(item.get("id")))
        for link in item.get("links") or []:
            if not isinstance(link, Mapping) or link.get("kind") != "event_stream":
                continue
            if not youtube.is_youtube(str(link.get("url") or "")):
                continue
            if event is None or event.resource_id is None:
                unlinked += 1
                continue
            found = leads.channel_for(link, record, fetch=fetch)
            if found is None:
                unnamed += 1
                continue
            resource = session.get(Resource, event.resource_id)
            if resource is not None and add_channel(resource, found[0]):
                added += 1
    return ChannelCounts(added=added, unlinked=unlinked, unnamed=unnamed)


def backfill_channels(
    session: Session, *, fetch: Any = None
) -> list[tuple[str, str]]:
    """Every stored YouTube stream's channel onto its event's resource.

    Returns `(resource name, channel)` for each channel added. Idempotent.
    `fetch` names a video's channel; oEmbed by default, which still answers
    where YouTube bot-walls the watch page. Commits nothing.
    """
    fetch = youtube.oembed_owner if fetch is None else fetch
    added: list[tuple[str, str]] = []
    rows = session.execute(
        select(EventStream.url, Event.resource_id)
        .join(Event, Event.id == EventStream.event_id)
        .where(EventStream.url.is_not(None), Event.resource_id.is_not(None))
        .order_by(EventStream.id)
    )
    for url, resource_id in rows:
        if not youtube.is_youtube(url):
            continue
        found = fetch(url)
        channel = leads.canonical(found[0]) if found else None
        resource = session.get(Resource, resource_id)
        if channel is not None and resource is not None and add_channel(resource, channel):
            added.append((resource.name, channel))
    return added
