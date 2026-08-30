"""Events -> channel posts. Presentation only: no HTTP, no database.

Takes either an Event row or a plain dict in the skill's schema shape, so the
tests can render the real agent output in tests/fixtures without a database.

One language, English. Every platform in the resources table publishes in
English and name_en is null on every stored event because the names already
are; CHANNEL_LANGUAGE stays deferred rather than becoming scaffolding around a
case that does not exist.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import itertools
from collections.abc import Callable, Iterable, Sequence
from typing import Any
from urllib.parse import urlparse

from wsnotifier.telegram import MAX_MESSAGE_CHARS, escape, message_length

LEVEL_LABELS = {
    "local": "Local",
    "national": "National",
    "continental": "Continental",
    "world": "World Championship",
    "pro_tour": "Pro Tour",
}

CONFIDENCE_SUFFIX = {
    "confirmed": "",
    # Publishing an unsettled date as if it were settled is the one mistake this
    # project is built to avoid, so the caveat travels with the date.
    "announced": " (announced)",
    "tentative": " (tentative)",
}

MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)

#: Spelled out, for the monthly roundup's title only. The abbreviations above
#: are for date ranges, where they sit beside numbers and brevity is the point;
#: a title has room to say "August 2026".
MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def _field(event: Any, name: str) -> Any:
    if isinstance(event, dict):
        return event.get(name)
    return getattr(event, name, None)


def _as_date(value: Any) -> dt.date | None:
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        return None


def _day(value: dt.date) -> str:
    return f"{value.day} {MONTHS[value.month - 1]} {value.year}"


def format_dates(start: Any, end: Any = None) -> str:
    """A human date range: one day, a span within a month, or across months."""
    first = _as_date(start)
    if first is None:
        return ""
    last = _as_date(end)
    if last is None or last == first:
        return _day(first)
    if last < first:
        # Trust the start date rather than print a backwards range.
        return _day(first)
    if (first.year, first.month) == (last.year, last.month):
        return f"{first.day}–{last.day} {MONTHS[first.month - 1]} {first.year}"
    if first.year == last.year:
        return (
            f"{first.day} {MONTHS[first.month - 1]} – "
            f"{last.day} {MONTHS[last.month - 1]} {first.year}"
        )
    return f"{_day(first)} – {_day(last)}"


def _link(url: str, label: str) -> str:
    return f'<a href="{escape(url)}">{escape(label)}</a>'


def _place(event: Any) -> str:
    """Venue, city, country - whichever exist, most specific first.

    The schema guarantees a city or a venue, never neither, and always a country.
    """
    parts = [
        _field(event, "venue"),
        _field(event, "city"),
        _field(event, "country"),
    ]
    return ", ".join(escape(str(part)) for part in parts if part)


def _billing(event: Any) -> str:
    """Level, and who sanctions it - the sanctioning body outranks the organizer."""
    level = _field(event, "level")
    label = LEVEL_LABELS.get(str(level), str(level or "")).strip()
    body = _field(event, "sanctioning_body") or _field(event, "organizer")
    if label and body:
        return f"{escape(label)} · {escape(str(body))}"
    return escape(label) if label else escape(str(body or ""))


def _title(event: Any, emoji: str) -> str:
    """The bold name, with name_en riding along when it differs."""
    name = str(_field(event, "name") or "").strip()
    if not name:
        raise ValueError("cannot render an event with no name")

    title = f"{emoji} <b>{escape(name)}</b>"
    name_en = _field(event, "name_en")
    if name_en and str(name_en).strip() and str(name_en).strip() != name:
        title += f" ({escape(str(name_en).strip())})"
    return title


def _event_lines(event: Any) -> list[str]:
    """What the competition is and where - the half every post agrees on.

    Shared by the announcement and the day-of post so the two never drift into
    describing the same competition differently. The *links* under it are not
    shared, and deliberately so: see the block below.
    """
    lines = []

    dates = format_dates(_field(event, "start_date"), _field(event, "end_date"))
    if dates:
        suffix = CONFIDENCE_SUFFIX.get(str(_field(event, "date_confidence")), "")
        lines.append(f"\U0001f4c5 {dates}{suffix}")

    place = _place(event)
    if place:
        lines.append(f"\U0001f4cd {place}")

    billing = _billing(event)
    if billing:
        lines.append(f"\U0001f3c6 {billing}")

    categories = _field(event, "categories") or []
    if categories:
        joined = ", ".join(escape(str(item)) for item in categories)
        lines.append(f"\U0001f3c5 {joined}")

    if _field(event, "wakesurf_only") is False:
        lines.append("ℹ️ Multi-discipline event with a wakesurf division")

    return lines


# --- the links, which are what each post is read for ----------------------
#
# The templates carry different links because they are read at different
# moments. An announcement lands months out, when the only useful action is to
# enter; the digest is a scan of what is coming, and entering is still the
# action. A day-of post is read on the morning of, when entries have closed and
# the questions are who is riding, who is judging and where to watch - so it
# drops registration rather than print a link that has stopped meaning anything.


def _registration_line(event: Any) -> list[str]:
    """How to enter, with its deadline when the source published one."""
    registration_url = _field(event, "registration_url")
    if not registration_url:
        return []

    line = f"\U0001f3ab {_link(str(registration_url), 'Registration')}"
    deadline = _as_date(_field(event, "registration_deadline"))
    if deadline:
        line += f" — closes {_day(deadline)}"
    return [line]


def _roster_lines(event: Any) -> list[str]:
    """Who is riding and who is judging - the day-of post's own two links.

    Both are routinely null and stay null on most events for good: a start list
    goes up a few days out at best, and plenty of platforms never name a panel
    at all. Missing lines rather than "not published yet" placeholders, which
    would be most of the post on most days.
    """
    lines = []

    participants_url = _field(event, "participants_url")
    if participants_url:
        lines.append(f"\U0001f4cb {_link(str(participants_url), 'Start list')}")

    judges_url = _field(event, "judges_url")
    if judges_url:
        lines.append(f"⚖️ {_link(str(judges_url), 'Judges')}")

    return lines


def _stream_line(stream: Any, *, phase: str = "scheduled") -> list[str]:
    """This day's stored stream row. Dropped by a caller with a fresher answer.

    The row is what an earlier check *today* wrote, not a field a research pass
    left months ago - which is the whole reason it is worth falling back to. A
    row can carry a start time and no URL yet (a `scheduled` check knows the
    hour before it knows the link), and the hour on its own is still worth
    saying: it tells a reader the broadcast is coming, and when.

    Returned without a leading icon, because the caller's branch decides it: an
    inline fallback line is prefixed 📺, the same line under a lifecycle
    headline is prefixed ▶️ like every other link in that section.
    """
    if stream is None:
        return []
    url = _field(stream, "url")
    starts_at = _start_time(_field(stream, "starts_at"))
    if url:
        label = FINISHED_LINK_LABEL if phase == PHASE_FINISHED else "Live stream"
        line = _link(str(url), label)
        # Once it is running or over, when it was due to start is no longer the
        # fact a reader wants, and the headline is already saying which.
        if starts_at and phase in (PHASE_SCHEDULED, PHASE_STARTING_SOON):
            line += f" — starts {escape(starts_at)}"
        return [line]
    if starts_at:
        return [f"Stream starts {escape(starts_at)}"]
    return []


def _source_lines(event: Any) -> list[str]:
    source_url = _field(event, "source_url")
    if not source_url:
        return []
    return ["", _link(str(source_url), "Source")]


def render_event(event: Any) -> str:
    """One channel post for one event, as parse_mode=HTML.

    Registration, because this lands months out and entering is the thing to do
    about it. The start list and the panel are not here: on the day this post is
    written they do not exist yet, and by the time they do the post is far up
    the channel.

    **No stream link either, and there is no longer one to print.** Stream URLs
    live in `event_streams`, a row per day, written by the day-of check - the
    only pass that opens a live event page on the day it runs. Months out, no
    row exists and none could: a broadcast that has not been scheduled has no
    URL to carry. Better an absent line than one that is now permanently empty.

    `notes` is deliberately absent: it is the research agent's prose for the
    operator, routinely 900+ characters explaining why a field is null, and it is
    not channel copy.
    """
    return "\n".join(
        [
            _title(event, "\U0001f3c4"),
            "",
            *_event_lines(event),
            *_registration_line(event),
            *_source_lines(event),
        ]
    )


# --- grouped lists: the digest and the weekly roundup ----------------------
#
# The two templates that carry more than one event. Where render_event
# announces a single competition, these are lists: everything inside a window,
# grouped by date, in as few messages as they fit in.


#: Bold, and formatted per part so the window it describes is in the post itself.
DIGEST_TITLE = "\U0001f3c4 <b>Coming up: next {window}</b>"
WEEK_TITLE = "\U0001f3c4 <b>This week: {window}</b>"
MONTH_TITLE = "\U0001f3c4 <b>This month: {window}</b>"

#: Marks a group that was already on the water before the window opened. The
#: weekly and monthly roundups include them - they are what is happening now -
#: but calling them part of "this week" or "this month" without saying so
#: misreads the dates.
ALREADY_RUNNING = " (already running)"

#: Set aside off the message budget for the title line and the blank line under
#: it, in UTF-16 units. The longest title this can produce - the widest window,
#: a part number and the tally - is comfortably inside it, and reserving a fixed
#: slice means the packing pass does not need to know how many parts it is about
#: to produce before it has produced them.
DIGEST_HEADER_ALLOWANCE = 96

#: A date that would not parse. The schema makes start_date non-null, so this is
#: a fallback for a hand-built dict, not a case the pipeline produces.
DIGEST_UNDATED = "Dates to be confirmed"


def _digest_date_key(event: Any) -> str:
    """The group header text: the date range, caveat included.

    The caveat is part of the key on purpose. Grouping on the bare range would
    file a tentative event under the same confident header as a confirmed one on
    the same day, and publishing an unsettled date as settled is the one mistake
    this project is built to avoid.
    """
    dates = format_dates(_field(event, "start_date"), _field(event, "end_date"))
    if not dates:
        return ""
    return dates + CONFIDENCE_SUFFIX.get(str(_field(event, "date_confidence")), "")


def _digest_sort_key(event: Any) -> tuple[dt.date, str, str]:
    """Soonest first - reading order, not posting order.

    Deliberately the reverse of publish.select_recent_events, which posts the
    furthest-off event first so the soonest one lands at the foot of the channel.
    That is about where Telegram appends messages; inside one message the reader
    starts at the top, so the soonest competition belongs there.

    The date key sits between the start date and the name so that events sharing
    a header are adjacent - two events starting the same day can still have
    different end dates, and groupby only collapses neighbours.
    """
    start = _as_date(_field(event, "start_date")) or dt.date.max
    return (start, _digest_date_key(event), str(_field(event, "name") or ""))


def render_digest_entry(event: Any) -> str:
    """One event as a single line of a grouped list.

    The name is the link, which is what keeps an entry to one line: a post about
    one event can afford a Source line of its own, a list of twenty cannot.

    Registration is the one exception, and it earns the characters: a roundup is
    read to decide what to enter, and an entry a reader has to open the source
    page to act on is an entry they mostly do not act on. It is a second link on
    the line rather than a second line, and it appears only where the source
    published a URL - which, on the events this pipeline stores, is a minority.
    The deadline stays behind on the announcement: a date per entry is what turns
    a scannable list back into a wall.
    """
    name = str(_field(event, "name") or "").strip()
    if not name:
        raise ValueError("cannot render an event with no name")

    # Escaped here rather than through _link, which escapes its own label and
    # would double-escape the name_en already appended to this one.
    label = escape(name)
    name_en = _field(event, "name_en")
    if name_en and str(name_en).strip() and str(name_en).strip() != name:
        label += f" ({escape(str(name_en).strip())})"

    source_url = _field(event, "source_url")
    title = (
        f'<a href="{escape(str(source_url))}">{label}</a>'
        if source_url
        else f"<b>{label}</b>"
    )

    registration_url = _field(event, "registration_url")
    register = (
        _link(str(registration_url), "Register") if registration_url else ""
    )

    tail = " · ".join(
        part for part in (_place(event), _billing(event), register) if part
    )
    return f" • {title} — {tail}" if tail else f" • {title}"


def _digest_blocks(
    events: Iterable[Any], mark: Callable[[Any], str] | None = None
) -> list[tuple[str, int]]:
    """(rendered block, event count) per date group, in reading order.

    A block is a header and its entries, and it is the unit the packer moves
    around: one date's events are never split across two messages.

    `mark` adds a suffix to a header from the group's first event - how the
    weekly roundup flags the competitions that were already under way.
    """
    ordered = sorted(events, key=_digest_sort_key)
    blocks = []
    for key, group in itertools.groupby(ordered, key=_digest_date_key):
        members = list(group)
        suffix = mark(members[0]) if mark else ""
        header = f"\U0001f4c5 <b>{escape(key or DIGEST_UNDATED)}</b>{escape(suffix)}"
        lines = [header, *(render_digest_entry(event) for event in members)]
        blocks.append(("\n".join(lines), len(members)))
    return blocks


def _pack(blocks: list[tuple[str, int]], budget: int) -> list[tuple[list[str], int]]:
    """Fit whole blocks into as few messages as possible, in order.

    Splitting rather than truncating: a roundup that silently drops the back half
    of the month is worse than two messages, and Telegram's limit is not
    negotiable.
    """
    parts: list[tuple[list[str], int]] = []
    current: list[str] = []
    used = count = 0

    for text, members in blocks:
        size = message_length(text)
        if size > budget:
            # Unreachable with real data: an entry runs about a hundred units,
            # or nearer two hundred once it carries a registration link, so a
            # single date would need twenty-odd events sharing it. Dropping the
            # overflow silently is still the one thing this must not do.
            raise ValueError(
                "one date's entries do not fit in a single message: "
                f"{text.splitlines()[0]}"
            )
        cost = size + (2 if current else 0)  # the blank line between blocks
        if current and used + cost > budget:
            parts.append((current, count))
            current, used, count = [], 0, 0
            cost = size
        current.append(text)
        used += cost
        count += members

    parts.append((current, count))
    return parts


def _grouped_post(
    events: Iterable[Any],
    *,
    template: str,
    window: str,
    part_budget: int,
    mark: Callable[[Any], str] | None = None,
) -> list[str]:
    """A window of events as one channel post - or as few as they fit in.

    Returns one body per message, in send order. An empty window renders to no
    posts at all rather than to an empty message, so the caller can say "nothing
    to post" instead of publishing that fact.
    """
    blocks = _digest_blocks(events, mark)
    if not blocks:
        return []

    parts = _pack(blocks, part_budget - DIGEST_HEADER_ALLOWANCE)
    total = sum(count for _, count in parts)

    rendered = []
    for index, (texts, _) in enumerate(parts, start=1):
        title = template.format(window=window)
        if len(parts) > 1:
            title += f" ({index}/{len(parts)})"
        if index == 1:
            title += f" · {total} event" + ("" if total == 1 else "s")
        rendered.append("\n\n".join([title, *texts]))
    return rendered


def render_digest(
    events: Iterable[Any], *, days: int, part_budget: int = MAX_MESSAGE_CHARS
) -> list[str]:
    """The period roundup: everything starting inside the next `days`."""
    return _grouped_post(
        events,
        template=DIGEST_TITLE,
        window=f"{days} day" if days == 1 else f"{days} days",
        part_budget=part_budget,
    )


def render_week(
    events: Iterable[Any], *, monday: dt.date, part_budget: int = MAX_MESSAGE_CHARS
) -> list[str]:
    """The Monday roundup: everything on the water between Monday and Sunday.

    Carry-overs are included - a championship that began last Friday and runs to
    Tuesday is part of this week for anyone reading - but their header says
    `(already running)`, because filing them under this week's dates without a
    word would misreport when they started.
    """
    sunday = monday + dt.timedelta(days=6)

    def mark(event: Any) -> str:
        start = _as_date(_field(event, "start_date"))
        return ALREADY_RUNNING if start is not None and start < monday else ""

    return _grouped_post(
        events,
        template=WEEK_TITLE,
        window=format_dates(monday, sunday),
        part_budget=part_budget,
        mark=mark,
    )


def render_month(
    events: Iterable[Any], *, first: dt.date, part_budget: int = MAX_MESSAGE_CHARS
) -> list[str]:
    """The 1st-of-the-month roundup: everything on the water in `first`'s month.

    A calendar month, not a rolling window, which is the whole reason this is not
    `render_digest`. "Next 30 days" posted on 1 February runs two days into
    March, and posted on 1 March stops a day short of the 31st - a roundup
    titled for a month has to cover that month and nothing else.

    Carry-overs are included and marked, exactly as in render_week: a
    championship that began on 29 July and runs to 2 August is part of August
    for anyone reading, but filing it under this month's dates without a word
    would misreport when it started.
    """
    def mark(event: Any) -> str:
        start = _as_date(_field(event, "start_date"))
        return ALREADY_RUNNING if start is not None and start < first else ""

    return _grouped_post(
        events,
        template=MONTH_TITLE,
        window=f"{MONTH_NAMES[first.month - 1]} {first.year}",
        part_budget=part_budget,
        mark=mark,
    )


# --- the day-of post ------------------------------------------------------
#
# One post per event per day it runs, carrying the livestream check's answer
# when there is one. It replaced the standalone stream notice: two messages
# about one competition on one day is one too many.

#: Which stream_status values are worth putting in a post at all. `none_found`,
#: `too_early` and `unreachable` are the check's honest answer that it has
#: nothing to say, and "we looked and found no stream", "the platform does not
#: put the link up until the morning of" and "the page would not load" are all
#: operator information rather than channel copy.
#:
#: A whitelist on purpose. A status added to the check later stays out of the
#: channel until someone decides it belongs there, which is the safe default
#: when the alternative is a post promising a stream that does not exist.
POSTABLE_STATUSES = ("confirmed", "scheduled", "likely")

STATUS_HEADLINES = {
    # Not "Streaming now", which is a stronger claim than `confirmed` makes.
    # `confirmed` is the check's word for *a URL that is this event's stream was
    # loaded*, and the skill counts a scheduled broadcast or a waiting room
    # (SKILL.md 3a) - which is what the channel `/live` probe usually lands on,
    # hours before anything is on the water. Nothing in the entry distinguishes
    # a running stream from a waiting room, so the headline says where to watch
    # and lets `starts_at`, where the check placed one, say when.
    "confirmed": "\U0001f4fa <b>Watch live</b>",
    "scheduled": "\U0001f4c5 <b>Scheduled to be streamed</b>",
    # Deliberately hedged: `likely` means nothing was found about *this* event,
    # only that the organizer demonstrably streams comparable ones. Saying more
    # than the evidence supports is the one mistake this project avoids.
    "likely": "\U0001f4e1 <b>May be streamed</b>",
}

LINK_LABELS = {
    "event_stream": "Watch",
    "channel": "Channel",
    "announcement": "Announcement",
}

# --- the broadcast lifecycle ----------------------------------------------
#
# What `wsnotifier live-state` learns from the stream URL itself, and the answer
# to the caveat on STATUS_HEADLINES["confirmed"] above: a waiting room and a
# stream in progress look identical to the agent, and do not look identical to
# YouTube. See wsnotifier/youtube.py.

#: How long before a known start the post begins to say so.
STARTING_SOON = dt.timedelta(hours=1)

PHASE_SCHEDULED = "scheduled"
PHASE_STARTING_SOON = "starting_soon"
PHASE_LIVE = "live"
PHASE_FINISHED = "finished"

#: In the order a broadcast moves through them. `telegram_posts.stream_phase`
#: stores one of these.
PHASES = (PHASE_SCHEDULED, PHASE_STARTING_SOON, PHASE_LIVE, PHASE_FINISHED)

#: Replaces STATUS_HEADLINES once the probe knows better. `scheduled` is absent
#: on purpose: it is the phase that means "nothing learned yet", and the check's
#: own headline - Watch live / Scheduled / May be streamed - is still the most
#: honest thing to say.
LIFECYCLE_HEADLINES = {
    PHASE_STARTING_SOON: "⏳ <b>Starts in an hour</b>",
    PHASE_LIVE: "\U0001f534 <b>LIVE NOW</b>",
    PHASE_FINISHED: "✅ <b>Finished</b> — replay available",
}

#: What the link is called once the broadcast is over. A YouTube live URL becomes
#: the recording at the same address, so the link is still worth having and
#: "Watch" is no longer what it does.
FINISHED_LINK_LABEL = "Watch the replay"


def _as_instant(value: Any) -> dt.datetime | None:
    """A stored timestamp as a UTC instant, from a row or from a dict.

    A real `EventStream` hands over `datetime`s; the render tests hand over the
    ISO strings the skill emits, exactly as they do for `starts_at` everywhere
    else in this module. A naive value is refused rather than assumed to be UTC,
    the same refusal `streams._starts_at` makes.
    """
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.timezone.utc) if value.tzinfo else None
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        moment = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone(dt.timezone.utc) if moment.tzinfo else None


def phase_of(stream: Any, *, now: dt.datetime | None = None) -> str:
    """Which phase this day's broadcast is in. Pure; reads only the stored row.

    Checked newest state first, so the row's own history wins over the clock: a
    broadcast that has ended is finished whatever its start time says, and one
    seen live is live even after a scheduled end that never happened.

    `starting_soon` is the only phase that depends on `now`, and it is a
    threshold rather than a countdown. That is deliberate - see `render_day` -
    because copy that changed every minute would rewrite the post every tick.
    """
    if stream is None:
        return PHASE_SCHEDULED
    if _as_instant(_field(stream, "ended_at")) is not None:
        return PHASE_FINISHED
    if _as_instant(_field(stream, "live_at")) is not None:
        return PHASE_LIVE

    starts_at = _as_instant(_field(stream, "starts_at"))
    if starts_at is None:
        return PHASE_SCHEDULED
    moment = now or dt.datetime.now(dt.timezone.utc)
    # Past its start and not yet seen live: still "starts in an hour" rather than
    # back to `scheduled`. A broadcast that is running but has not been probed
    # yet, and a broadcast running late, are the same thing to a reader.
    return PHASE_STARTING_SOON if starts_at - moment <= STARTING_SOON else PHASE_SCHEDULED

#: Link kinds in the order a reader wants them: the stream, then where it will
#: appear, then somebody saying it exists.
LINK_KINDS = ("event_stream", "channel", "announcement")


def _start_time(value: Any) -> str:
    """A stream's start time as channel copy, not as an ISO timestamp.

    The check emits `starts_at` in whatever form the source published, usually a
    full ISO datetime. "starts 2026-08-22T17:00:00+00:00" in a post is machine
    output; "starts 17:00 UTC" is the same fact for a reader. Anything that will
    not parse is passed through untouched rather than dropped - a source that
    published "after the finals" is still worth saying.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        moment = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    if moment.tzinfo is None:
        return moment.strftime("%H:%M")
    return moment.astimezone(dt.timezone.utc).strftime("%H:%M UTC")


def is_channel_alias(url: str) -> bool:
    """A URL that resolves to whatever is live on a channel, not to one broadcast.

    `https://www.youtube.com/@wakesurf/live` is the check's most reliable find -
    it is the one channel URL the agent's tools can load - but it is an alias:
    YouTube resolves it server-side to the channel's *current or next*
    broadcast. On the day it is exactly right, and by tomorrow a day-1 post
    carrying it points at day 2, then at some other competition entirely.

    The test is the last path segment, which keeps this URL-shaped rather than a
    YouTube id parser: `/@handle/live` and `/channel/UC.../live` are aliases,
    while `/live/<video-id>` ends in the id and is permanent. Other platforms'
    channel URLs are aliases by the same logic.
    """
    return urlparse(url).path.rstrip("/").rsplit("/", 1)[-1].casefold() == "live"


#: Sorts after every real timestamp, so a link with no `starts_at` is ranked
#: last among its peers rather than first. A link the agent could not time is
#: not evidence that it came earliest.
_NO_START = dt.datetime.max.replace(tzinfo=dt.timezone.utc)


def _link_start(link: Any) -> dt.datetime:
    """This link's `starts_at` as an instant, or `_NO_START` if it has none.

    Never guesses a zone: the skill emits `null` rather than a time it had to
    place itself, and a naive one that slipped through is treated as no time at
    all rather than as UTC.
    """
    raw = str(_field(link, "starts_at") or "").strip()
    if not raw:
        return _NO_START
    try:
        moment = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return _NO_START
    if moment.tzinfo is None:
        return _NO_START
    return moment.astimezone(dt.timezone.utc)


def stream_link_order(link: Any) -> tuple[int, dt.datetime]:
    """Sort key within one kind: permanent before alias, then earliest first.

    **The second half is what picks the first part of a day broadcast in
    several.** A stream that drops and restarts is several videos, each a real
    broadcast of this competition on this day - the CWSA North American final of
    2026-08-29 went out as four, from 14:43 to 22:51 - and the check reports all
    of them, deliberately, because deciding between them is not judgement about
    prose and should not be left to an agent. The one to keep is the earliest:
    it is where the day starts, it is the one a viewer scrolling back wants, and
    it is stable, whereas "the latest" changes under the post all afternoon.

    A permanent URL still beats an alias whatever the times say. `/@handle/live`
    resolves to a different competition tomorrow (`is_channel_alias`), so an
    earlier start does not redeem it.
    """
    url = str(_field(link, "url") or "")
    return (1 if is_channel_alias(url) else 0, _link_start(link))


def links_of_kind(check: Any, kind: str) -> list[Any]:
    """This check's links of one kind, permanent and earliest first."""
    links = _field(check, "links") or []
    return sorted(
        (link for link in links if _field(link, "kind") == kind), key=stream_link_order
    )


def stream_urls_of_kind(check: Any, kind: str) -> list[str]:
    """Every URL this check reported under one kind, in `stream_link_order`.

    `best_stream_link` answers "which one link"; this answers "all of them, best
    first", which is what the lifecycle wants: a day broadcast in four parts is
    four URLs to probe, and the day is not over until the last of them is
    (`cli._day_stream_urls`, `youtube.combine`).
    """
    urls: list[str] = []
    for link in links_of_kind(check, kind):
        url = str(_field(link, "url") or "").strip()
        if url and url not in urls:
            urls.append(url)
    return urls


def best_stream_link(check: Any, kinds: Sequence[str] = LINK_KINDS) -> Any | None:
    """The one link that best answers "where do I watch this", or None.

    One ordering rule, used by everything that has to pick a link: the post
    (`_stream_links`), the row the day-of check stores (`streams.record_check`),
    and the cron summary (`livestream.render_summary`). They used to each have
    their own, which is how the post and the stored row could disagree about
    which of two URLs was the stream.

    `kinds` is the caller's question. The post will settle for an announcement;
    `event_streams.url` will not, and passes `("event_stream",)` - a channel is
    where a stream is expected to appear, which is a different claim from being
    one (docs/commands.md).
    """
    for kind in kinds:
        group = links_of_kind(check, kind)
        if group:
            return group[0]
    return None


def _stream_links(check: Any, *, phase: str = "scheduled") -> list[str]:
    """Rendered links, streams first, at most three.

    A check can carry a long tail of announcement URLs the agent read on its way
    to an answer; the first three in priority order are the ones a viewer needs.

    **One `event_stream` link, and the permanent one where there is a choice.**
    An agent that finds a broadcast twice - once by video id, once through the
    channel's `/live` alias - reports both, and labels both with the title it
    read, so printing them both puts the same line in the post twice pointing at
    the same stream. Preferring the non-alias also keeps the post correct after
    today: see `is_channel_alias`. An alias-only check still gets its alias,
    which is the common case and beats no link at all.
    """
    ordered = []
    for kind in LINK_KINDS:
        group = links_of_kind(check, kind)
        ordered.extend(group[:1] if kind == "event_stream" else group)

    # A URL reported under two kinds - a channel that is also the stream - is
    # one place to watch, not two.
    seen: set[str] = set()
    deduped = []
    for link in ordered:
        url = str(_field(link, "url") or "")
        if url in seen:
            continue
        seen.add(url)
        deduped.append(link)

    rendered = []
    for link in deduped[:3]:
        url = _field(link, "url")
        if not url:
            continue
        kind = str(_field(link, "kind") or "")
        label = str(_field(link, "label") or "").strip() or LINK_LABELS.get(kind, "Link")
        # The broadcast is over and this link is the recording now. Only the
        # stream itself: a channel or an announcement is not a replay.
        if phase == PHASE_FINISHED and kind == "event_stream":
            label = FINISHED_LINK_LABEL
        line = _link(str(url), label)
        starts_at = _start_time(_field(link, "starts_at"))
        # Suppressed once it is running or over, for the reason `_stream_line`
        # gives: the headline has already said which, and "starts 17:00" beside
        # "LIVE NOW" reads as a contradiction.
        if starts_at and phase in (PHASE_SCHEDULED, PHASE_STARTING_SOON):
            line += f" — starts {escape(starts_at)}"
        rendered.append(line)
    return rendered


def _day_line(event: Any, today: dt.date) -> str:
    """Where in its run the competition is today.

    A one-day event gets "Today" rather than "Day 1 of 1", which reads like a
    counter that lost its second half.
    """
    start = _as_date(_field(event, "start_date"))
    if start is None:
        return "▶️ Today"
    end = _as_date(_field(event, "end_date")) or start
    if end < start:
        end = start

    total = (end - start).days + 1
    if total == 1:
        return "▶️ Today"

    number = (today - start).days + 1
    if number < 1 or number > total:
        # Called for a day the event is not running. Say the span and nothing
        # more rather than print "Day 0 of 3".
        return f"▶️ {total} days"
    if number == total:
        return f"▶️ Day {number} of {total} — final day"
    return f"▶️ Day {number} of {total}"


def render_day(
    event: Any,
    *,
    today: dt.date,
    check: Any = None,
    stream: Any = None,
    now: dt.datetime | None = None,
) -> str:
    """The day-of post: this competition is on today, and here is where.

    The announcement's *description* with a day counter above it, so a reader
    meeting the event for the first time on its final day still gets the whole
    picture, and a reader who saw yesterday's post can tell the two apart at a
    glance.

    The links differ from the announcement's, because the day changes what is
    worth linking to. **Registration is gone**: entries closed, and a live entry
    form on the morning of the event is at best noise and at worst a reader
    filling one in. In its place go the start list and the judging panel, which
    is what a start list is for - both usually go up in the days before, so this
    is the first post that can carry them at all.

    `check` is this event's entry from the livestream check, when there is one,
    and `stream` is this day's stored `event_streams` row. The check replaces
    the row rather than joining it: both describe the same day, the check looked
    more recently, and printing both invites the reader to pick the wrong one. A
    check with nothing to say - `none_found`, `too_early`, `unreachable` - falls
    back to the row.

    The row is a better fallback than the stored `livestream_url` this used to
    read. That column was whatever a research pass wrote, possibly a season
    earlier, and on day two of a championship it was day one's link. A row is
    this day's, written by an earlier check on this same day.

    `note` is deliberately absent, for the same reason `render_event` drops
    `notes`: it is the agent's prose for the operator, routinely several hundred
    characters of why a page could not be read, and it is not channel copy.

    `now` decides only the `starting_soon` threshold, and the copy inside every
    phase is fixed. **That is load-bearing, not an accident.** `publish.update_day`
    re-sends a post whose `content_hash` has moved, and the ticker renders every
    event every quarter of an hour - so a live countdown ("starts in 43 minutes")
    would change the hash on every tick and rewrite the post forever. The post
    moves when the broadcast does, and at no other time.
    """
    phase = phase_of(stream, now=now)
    status = str(_field(check, "stream_status") or "") if check is not None else ""
    links = _stream_links(check, phase=phase) if status in POSTABLE_STATUSES else []
    stored = _stream_line(stream, phase=phase) if not links else []
    headline = LIFECYCLE_HEADLINES.get(phase)

    # The stored row is an inline afterthought while nothing is known about the
    # broadcast, and gets the headline section to itself once something is: an
    # event the check never resolved still earns its LIVE NOW off the row alone.
    section = links or (stored if headline else [])

    lines = [
        _title(event, "\U0001f3c4"),
        "",
        _day_line(event, today),
        *_event_lines(event),
        *_roster_lines(event),
        *(f"\U0001f4fa {line}" for line in (stored if not section else [])),
    ]

    if section:
        lines.append("")
        lines.append(headline or STATUS_HEADLINES[status])
        lines.extend(f"▶️ {line}" for line in section)

    lines.extend(_source_lines(event))
    return "\n".join(lines)


def content_hash(text: str) -> str:
    """Stable fingerprint of a rendered post, stored on the row.

    Lets a later pass ask "has this event's post changed since we published it?"
    without keeping a second copy of the text to diff against.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
