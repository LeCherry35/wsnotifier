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
import re
import zoneinfo
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import urlparse

from wsnotifier import iwwfea
from wsnotifier.countries import flag as country_flag
from wsnotifier.countries import ioc_flag
from wsnotifier.telegram import MAX_MESSAGE_CHARS, escape, message_length

LEVEL_LABELS = {
    "local": "Local",
    "national": "National",
    "international": "International",
    "continental": "Continental",
    "world": "World Championship",
    "pro_tour": "Pro Tour",
}

#: Levels that reach beyond the host country: 🌍 instead of 🏆 on the level
#: line, and after the host flag in the weekly roundup.
GLOBAL_LEVELS = frozenset({"international", "world"})
GLOBE = "\U0001f30d"
CUP = "\U0001f3c6"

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


def _region(event: Any) -> str:
    """Country, city - widest first, the reverse of `_place`."""
    parts = [_field(event, "country"), _field(event, "city")]
    return ", ".join(escape(str(part)) for part in parts if part)


def _venue(event: Any) -> str:
    venue = _field(event, "venue")
    return escape(str(venue)) if venue else ""


def _billing(event: Any) -> str:
    """Level, and who sanctions it - the sanctioning body outranks the organizer."""
    level = _field(event, "level")
    label = LEVEL_LABELS.get(str(level), str(level or "")).strip()
    body = _field(event, "sanctioning_body") or _field(event, "organizer")
    if label and body:
        return f"{escape(label)} · {escape(str(body))}"
    return escape(label) if label else escape(str(body or ""))


def _is_global(event: Any) -> bool:
    return str(_field(event, "level")) in GLOBAL_LEVELS


def _level_icon(event: Any) -> str:
    """🌍 for an international or world event, 🏆 for every other level."""
    return GLOBE if _is_global(event) else CUP


def _name_label(event: Any, *, bold: bool = False) -> str:
    """The event's name as channel copy: escaped, with name_en riding along.

    Escaped here rather than through `_link`, which escapes its own label and
    would double-escape the name_en already appended to this one.

    `bold` emphasises the name and not the translation, which is the heading's
    shape. A roundup entry takes it flat and decides its own emphasis, because
    there the whole entry is a link or the whole entry is bold.
    """
    name = str(_field(event, "name") or "").strip()
    if not name:
        raise ValueError("cannot render an event with no name")

    label = f"<b>{escape(name)}</b>" if bold else escape(name)
    name_en = _field(event, "name_en")
    if name_en and str(name_en).strip() and str(name_en).strip() != name:
        label += f" ({escape(str(name_en).strip())})"
    return label


def _title(event: Any, emoji: str, *, source: bool = False) -> str:
    """The bold name, with name_en riding along when it differs.

    `source` makes the name the link to the event's catalogue page, which is
    what the day-of post and the final post carry instead of a `Source` line at
    the foot (`_source_lines`). It is the roundups' bargain applied one post
    further in: the name is the most obvious thing in the message to tap, and
    the line it gives back is a line the archive can use.

    The announcement does not take it. It lands months out with a registration
    link under it and nothing competing for the foot of the message, so the
    line it would save is a line it has to spare - and `_preview_url` already
    puts the source page's preview under it either way.

    An event with no `source_url` falls back to the plain bold title, the same
    fallback `render_digest_entry` makes for the same reason.
    """
    label = _name_label(event, bold=True)
    source_url = _field(event, "source_url") if source else None
    if source_url:
        label = f'<a href="{escape(str(source_url))}">{label}</a>'
    return f"{emoji} {label}"


def _event_lines(
    event: Any, *, categories: bool = True, split_place: bool = False
) -> list[str]:
    """What the competition is and where - the half every post agrees on.

    Shared by the announcement, day-of and final posts so they never describe one
    competition differently. The links under it are not shared: see below.

    The day-of and final posts pass both flags: on the day the venue earns its
    own line, and the divisions - a question of what to enter - are settled.
    """
    lines = []

    dates = format_dates(_field(event, "start_date"), _field(event, "end_date"))
    if dates:
        suffix = CONFIDENCE_SUFFIX.get(str(_field(event, "date_confidence")), "")
        lines.append(f"\U0001f4c5 {dates}{suffix}")

    if split_place:
        # The flag stands in for the pin when the country resolves to one.
        region = _region(event)
        if region:
            icon = country_flag(_field(event, "country")) or "\U0001f4cd"
            lines.append(f"{icon} {region}")
        venue = _venue(event)
        if venue:
            lines.append(f"\U0001f3df {venue}")
    else:
        place = _place(event)
        if place:
            lines.append(f"\U0001f4cd {place}")

    billing = _billing(event)
    if billing:
        lines.append(f"{_level_icon(event)} {billing}")

    divisions = (_field(event, "categories") or []) if categories else []
    if divisions:
        joined = ", ".join(escape(str(item)) for item in divisions)
        lines.append(f"\U0001f3c5 {joined}")

    if _field(event, "wakesurf_only") is False:
        lines.append("ℹ️ Multi-discipline event with a wakesurf division")

    return lines


def _towboat_lines(event: Any) -> list[str]:
    """What is pulling - the one description line the announcement does not get.

    The boat decides the shape of the wave, which is among the first things a
    rider asks about a stop, and it is a fact about the competition rather than
    a link. It still sits outside `_event_lines`, because that block is the half
    every post agrees on and this is deliberately not in the announcement: a
    post that lands months out is read to decide whether to enter, and by the
    time it goes up the boat is routinely still `To Be Advised`. On the morning
    of, it is settled and it is what a viewer wants to know.

    Empty is the ordinary answer and renders nothing, exactly as `categories`
    does. `events.towboats` is not null, so there is one spelling of "the source
    names none" and this only has to handle it once.
    """
    boats = _field(event, "towboats") or []
    if not boats:
        return []
    return ["🚤 " + ", ".join(escape(str(boat)) for boat in boats)]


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


def _count(value: Any, singular: str, plural: str) -> str | None:
    """`68 riders`, `1 rider`, and nothing at all for a missing count.

    Zero is deliberately nothing rather than "0 riders". Nothing upstream ever
    stores a zero - `iwwfea.roster` answers None rather than `Roster(0, 0)` when
    it cannot read the table - so a zero arriving here is a bug somewhere else,
    and printing it would publish that bug as a fact about the competition.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return f"{value} {singular if value == 1 else plural}"


def _entry_count(event: Any) -> str:
    """` — 68 riders, 6 countries`, the tail on the start-list line.

    Both halves or neither. `iwwfea.roster` fills the two columns together or
    leaves both null, so a line reading "68 riders" with the countries silently
    missing would mean something had gone wrong rather than that everyone came
    from the same place - and a single-country national championship is the
    commonest event in the catalogue, so "1 country" is worth saying.
    """
    riders = _count(_field(event, "iwwf_ea_riders"), "rider", "riders")
    countries = _count(_field(event, "iwwf_ea_countries"), "country", "countries")
    if not riders or not countries:
        return ""
    return f" — {riders}, {countries}"


def _roster_lines(event: Any) -> list[str]:
    """Who is riding, who is judging, and - once it is over - what happened.

    All three are routinely absent and stay absent on most events for good: a
    start list goes up a few days out at best, plenty of platforms never name a
    panel, and results are a thing only a finished competition has. Missing
    lines rather than "not published yet" placeholders, which would otherwise be
    most of the post on most days.

    Where a line can come from two places, the two are not equals.
    `events.participants_url` is what a research pass found months ago on
    whatever page it was reading; `iwwf_ea_code` is a live competition on the
    software the jury is scoring on right now, and it brings the entry counts
    with it. So the code wins where there is one, and the stored URL is the
    fallback for every event this platform does not carry - which renders
    exactly as it did before any of this existed.

    The results line is the only one of the three that is not really about
    today, which is why it is here rather than in the stream section: both
    `render_day` and `render_final` include this block, so a link stamped on the
    last afternoon survives into the post's final, permanent form for free.

    Importing `iwwfea` does not break this module's no-IO rule. Only its address
    functions are called and they are pure - the code is the whole of what had
    to be fetched, and that happened in `live-state` hours ago.
    """
    lines = []
    code = _field(event, "iwwf_ea_code")
    code = str(code).strip() if code else ""

    participants_url = iwwfea.startlist_url(code) if code else _field(
        event, "participants_url"
    )
    if participants_url:
        label = f"{_link(str(participants_url), 'Start list')}{_entry_count(event)}"
        lines.append(f"\U0001f4cb {label}")

    judges_url = _field(event, "judges_url") or (
        iwwfea.judges_url(code) if code else None
    )
    if judges_url:
        lines.append(f"⚖️ {_link(str(judges_url), 'Judges')}")

    if code and _field(event, "iwwf_ea_results_at"):
        lines.append(f"🥇 {_link(iwwfea.results_url(code), 'Full results')}")
    elif _field(event, "results_url"):
        lines.append(f"🥇 {_link(str(_field(event, 'results_url')), 'Full results')}")

    return lines


def _results_day_line(event: Any, today: dt.date) -> list[str]:
    """`📊 Day 1 results` from day 2 on, linked to `iwwfea.timetable_url`.

    Only with an IWWF code, and gated on the date alone: render does no IO, and
    a day that ran has results.
    """
    code = _field(event, "iwwf_ea_code")
    code = str(code).strip() if code else ""
    if not code or _as_date(_field(event, "start_date")) is None:
        return []
    number = day_number_of(event, today)
    if number < 2 or number > total_days_of(event):
        return []
    label = f"Day {number - 1} results"
    return [f"\U0001f4ca {_link(iwwfea.timetable_url(code), label)}"]


#: Heads the podium section of the final post.
PODIUMS = "\U0001f3c6 <b>Podiums</b>"
#: Only headline divisions get a podium; a national's age-group and amateur
#: finals would bury them. The rest are behind `Full results`.
PODIUM_DIVISIONS = re.compile(r"\b(Open|Pro)\b", re.I)
MEDALS = {1: "\U0001f947", 2: "\U0001f948", 3: "\U0001f949"}


def _podium_lines(event: Any) -> list[str]:
    """Each `PODIUM_DIVISIONS` final, in running order, a blank line between:

        Open Men Wake Surf
        🥇 Edwards Anthony 🇬🇧
        🥈 Perren Mathieu 🇨🇭
        🥉 Erba Matia 🇨🇭

    Names as the jury typed them. A tie shares its medal.
    """
    blocks = []
    for entry in _field(event, "podiums") or _field(event, "iwwf_ea_podiums") or []:
        division = str(entry.get("division") or "").strip()
        if not PODIUM_DIVISIONS.search(division):
            continue
        placings = []
        for placing in entry.get("placings") or []:
            medal = MEDALS.get(placing.get("rank"))
            name = str(placing.get("name") or "").strip()
            if not medal or not name:
                continue
            flag = ioc_flag(placing.get("country"))
            placings.append(f"{medal} {escape(name)}" + (f" {flag}" if flag else ""))
        if division and placings:
            blocks.append([escape(division), *placings])
    if not blocks:
        return []
    lines = ["", PODIUMS]
    for number, block in enumerate(blocks):
        if number:
            lines.append("")
        lines.extend(block)
    return lines


def _stream_line(
    stream: Any,
    *,
    phase: str = "scheduled",
    part: str = "",
    mirrors: Sequence[Any] = (),
) -> list[str]:
    """One stored stream row. `_stored_lines` assembles the day out of them.

    The row is what an earlier check *today* wrote, not a field a research pass
    left months ago - which is the whole reason it is worth falling back to.

    **A row with no URL renders nothing.** It is the placeholder a `scheduled`
    check writes when it knows the hour before it knows the link, and the hour
    on its own used to be printed as "Stream starts 17:00 UTC". A post makes no
    claims about timing any more (`LIFECYCLE_HEADLINES`), so a row with no link
    has nothing left to say.

    Returned without a leading icon, because the caller adds it: every line in
    the stream section is prefixed ▶️.

    `part` and `mirrors` are the shape of the day, which one row cannot see, so
    they are passed in. Their positions are `_stream_links`': the part number
    belongs to this broadcast, and the parenthesis belongs to the day and hangs
    off the first link of it - which is this row, since `_stored_lines` passes
    mirrors on part one and nowhere else.
    """
    if stream is None:
        return []
    url = _field(stream, "url")
    if not url:
        return []
    label = FINISHED_LINK_LABEL if phase == PHASE_FINISHED else "Live stream"
    return [_link(str(url), label) + part + _alternates(mirrors, main=stream)]


def _stored_lines(
    rows: Sequence[Any],
    *,
    now: dt.datetime | None = None,
    missed_after: dt.timedelta | None = None,
) -> list[str]:
    """This day's stored rows as the stream section, when the check found nothing.

    What `_stream_links` does for the check's answer, done for the table. The
    two describe the same day from opposite directions and a reader cannot tell
    which of them produced the post in front of them, so the two must not
    disagree about its shape: a day whose broadcasts the check could not resolve
    is numbered and parenthesised exactly as one it did.

    This is less of an afterthought than the word "fallback" suggests. Once the
    probe has learned anything about the day these get the section to themselves
    (`render_day`), and until the morning's check lands they are all the post has
    - four rows on one day used to be four identical `Live stream` lines with
    nothing to choose between them.

    **Only rows with a URL, and only broadcasts that happened.** The placeholder
    a `scheduled` check writes knows the hour before it knows the link, and the
    hour alone is no longer something a post says (`_stream_line`), so a row with
    nothing behind it contributes nothing rather than a bare line. A row that has
    a link and was never once seen live long after its hour is dropped for the
    matching reason: it is a waiting room nobody opened (`is_missed`), and
    sending a reader to one is worse than sending them nowhere.

    Both filters run *before* the feed is split, which is what keeps the
    numbering honest. Counting a dead broadcast in the denominator would leave a
    day printing a lone "part 2 of 2".
    """
    known = [
        row
        for row in rows
        if row is not None
        and _field(row, "url")
        # Only a broadcast something watched go dark is dropped here. A row no
        # probe could reach keeps its line (`is_missed`).
        and not is_missed(row, now=now, missed_after=missed_after)
    ]

    main, mirrors = split_feeds(sorted(known, key=broadcast_order))
    numbered = len(main) > 1 and starts_are_known(main)
    lines = []
    for number, row in enumerate(main, start=1):
        lines.extend(
            _stream_line(
                row,
                phase=phase_of(row, now=now, missed_after=missed_after),
                part=f" — part {number} of {len(main)}" if numbered else "",
                mirrors=mirrors if number == 1 else (),
            )
        )
    return lines


def _source_lines(event: Any) -> list[str]:
    """The catalogue page, at the foot. The announcement's, and only its.

    The day-of and final posts put the same URL behind their heading instead
    (`_title`): they carry an archive under the description and the foot of the
    message is the part of them under pressure. The announcement has the line to
    spare.
    """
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


# --- the lists: the digest and the weekly roundup --------------------------
#
# The two templates that carry more than one event. Where render_event
# announces a single competition, these are lists: everything inside a window,
# one line per event, soonest first, in as few messages as they fit in.


#: Bold, and formatted per part so the window it describes is in the post itself.
DIGEST_TITLE = "\U0001f3c4 <b>Coming up: next {window}</b>"
WEEK_TITLE = "\U0001f3c4 <b>This week: {window}</b>"

#: Marks an event that was already on the water before the window opened. Both
#: roundups include them - they are what is happening now - but calling them
#: part of "this week" or "the next 30 days" without saying so misreads the
#: dates.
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
    """The date an entry leads with: the range, caveat included.

    The caveat travels with the date rather than hanging off the end of the
    entry, for the same reason render_event prints it: publishing an unsettled
    date as if it were settled is the one mistake this project is built to
    avoid, and a reader scanning the left edge of the list has to be able to see
    which dates are settled without reading the rest of the line.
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

    The date key sits between the start date and the name so that two events
    starting on the same day are ordered by the whole range they print: a
    one-day cup and a week-long championship both starting Monday read better
    with the shorter one first, and the order is stable run to run.
    """
    start = _as_date(_field(event, "start_date")) or dt.date.max
    return (start, _digest_date_key(event), str(_field(event, "name") or ""))


#: Indent for a monthly entry's lines after the first. Telegram keeps leading
#: spaces; an icon per line would compete with the date.
ENTRY_INDENT = "   "


def _entry_head(event: Any, mark: str, *, globe: bool = False) -> str:
    """Date and linked name: the first line of both roundups' entries.

    The name is the link, so a roundup needs no `Source` line per event. `mark`
    is suffixed to the date - how a roundup flags an event already running when
    its window opened. The host country's flag goes before the name, outside
    the link; `globe` adds 🌍 after it for an international or world event.
    """
    label = _name_label(event)

    source_url = _field(event, "source_url")
    title = (
        f'<a href="{escape(str(source_url))}">{label}</a>'
        if source_url
        else f"<b>{label}</b>"
    )
    emoji = country_flag(_field(event, "country"))
    if globe and _is_global(event):
        emoji += GLOBE
    if emoji:
        title = f"{emoji} {title}"

    when = escape(_digest_date_key(event) or DIGEST_UNDATED)
    return f" • <b>{when}</b>{escape(mark)} — {title}"


def _organizer_and_rank(event: Any) -> str:
    """`_billing` reversed - body before level: a rider knows the series first."""
    body = _field(event, "sanctioning_body") or _field(event, "organizer")
    level = _field(event, "level")
    rank = LEVEL_LABELS.get(str(level), str(level or "")).strip()
    return " · ".join(escape(str(part)) for part in (body, rank) if part)


def render_digest_entry(event: Any, *, mark: str = "") -> str:
    """The monthly roundup's entry, read to decide what to enter.

    Up to four lines: head with body and level; country, city; venue;
    registration link. Lines with nothing to say are left out, not stubbed.
    """
    head = _entry_head(event, mark)
    rank = _organizer_and_rank(event)
    lines = [f"{head} — {_level_icon(event)} {rank}" if rank else head]
    lines.extend(
        f"{ENTRY_INDENT}{text}"
        for text in (_region(event), _venue(event))
        if text
    )

    registration_url = _field(event, "registration_url")
    if registration_url:
        lines.append(f"{ENTRY_INDENT}{_link(str(registration_url), 'Register')}")
    return "\n".join(lines)


def render_week_entry(event: Any, *, mark: str = "") -> str:
    """The weekly roundup's entry: the head line alone.

    By Monday entries have largely closed, and the rest is behind the link. The
    flag is the one hint of where, since the entry carries no place line, and
    🌍 the one hint of level.
    """
    return _entry_head(event, mark, globe=True)


def _digest_blocks(
    events: Iterable[Any],
    mark: Callable[[Any], str] | None = None,
    *,
    entry: Callable[..., str] = render_digest_entry,
) -> list[tuple[str, int]]:
    """(rendered entry, 1) per event, in reading order.

    The count lets `_grouped_post` tally events from what `_pack` returns.
    """
    return [
        (entry(event, mark=mark(event) if mark else ""), 1)
        for event in sorted(events, key=_digest_sort_key)
    ]


def _pack(
    blocks: list[tuple[str, int]], budget: int, *, gap: int = 1
) -> list[tuple[list[str], int]]:
    """Fit whole blocks into as few messages as possible, in order.

    Splits rather than truncates, and never splits an entry. `gap` is the number
    of newlines the caller joins blocks with; it counts against the budget.
    """
    parts: list[tuple[list[str], int]] = []
    current: list[str] = []
    used = count = 0

    for text, members in blocks:
        size = message_length(text)
        if size > budget:
            # Unreachable with real data (an entry is a few hundred units against
            # ~4000), but overflow must never be dropped silently.
            raise ValueError(
                "one event's entry does not fit in a single message: "
                f"{text.splitlines()[0]}"
            )
        cost = size + (gap if current else 0)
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
    entry: Callable[..., str] = render_digest_entry,
    gap: int = 1,
) -> list[str]:
    """A window of events as one channel post - or as few as they fit in.

    Returns one body per message, in send order. An empty window renders to no
    posts at all rather than to an empty message, so the caller can say "nothing
    to post" instead of publishing that fact.
    """
    blocks = _digest_blocks(events, mark, entry=entry)
    if not blocks:
        return []

    parts = _pack(blocks, part_budget - DIGEST_HEADER_ALLOWANCE, gap=gap)
    total = sum(count for _, count in parts)

    rendered = []
    for index, (texts, _) in enumerate(parts, start=1):
        title = template.format(window=window)
        if len(parts) > 1:
            title += f" ({index}/{len(parts)})"
        if index == 1:
            title += f" · {total} event" + ("" if total == 1 else "s")
        rendered.append("\n\n".join([title, ("\n" * gap).join(texts)]))
    return rendered


def render_digest(
    events: Iterable[Any],
    *,
    days: int,
    today: dt.date,
    part_budget: int = MAX_MESSAGE_CHARS,
) -> list[str]:
    """The rolling roundup: everything on the water inside the next `days`.

    The Monday post, and the longest view the channel carries. `today` is where
    the window opens, and it is a parameter rather than a clock read because the
    caller has already decided which day it is rendering - a rehearsal of next
    Monday's post has to mark carry-overs against next Monday, not against now.

    Carry-overs are included and marked, exactly as in render_week: an event in
    its second day is very much "on now" to someone reading the channel, but
    filing it under a window it started before, without a word, misreports when
    it began.

    **This is the roundup that carries registration links** - the long view, read
    to decide what to enter. render_week drops them.
    """
    def mark(event: Any) -> str:
        start = _as_date(_field(event, "start_date"))
        return ALREADY_RUNNING if start is not None and start < today else ""

    return _grouped_post(
        events,
        template=DIGEST_TITLE,
        window=f"{days} day" if days == 1 else f"{days} days",
        part_budget=part_budget,
        mark=mark,
        entry=render_digest_entry,
        gap=2,
    )


def render_week(
    events: Iterable[Any], *, monday: dt.date, part_budget: int = MAX_MESSAGE_CHARS
) -> list[str]:
    """The Monday roundup: everything on the water between Monday and Sunday.

    Carry-overs are included - a championship that began last Friday and runs to
    Tuesday is part of this week for anyone reading - but their line says
    `(already running)`, because filing them under this week's dates without a
    word would misreport when they started.

    **No registration links.** By Monday the week's entries have largely closed;
    the pinned 30-day roundup is where they live (render_digest_entry).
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
        entry=render_week_entry,
        gap=1,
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

#: What a link is called when the check gave it no label of its own. There is
#: only one kind of link in a post now (`_stream_links`), so there is only one
#: word for it.
DEFAULT_LINK_LABEL = "Watch"

# --- the broadcast lifecycle ----------------------------------------------
#
# What `wsnotifier live-state` learns from the stream URL itself, and the reason
# the post waits for it: a waiting room and a stream in progress look identical
# to the agent - it loads a URL and sees a player either way - and do not look
# identical to YouTube. See wsnotifier/youtube.py.

#: How close to a known start `phase_of` calls a broadcast `starting_soon`. The
#: post says nothing at that crossing (`LIFECYCLE_HEADLINES`) - the phase is kept
#: for `telegram_posts.stream_phase` and for `phase_of_day`'s ordering.
STARTING_SOON = dt.timedelta(hours=1)

#: How far past its own stated hour a broadcast that has never been seen live is
#: taken to have never happened. See `PHASE_MISSED`.
#:
#: Deliberately generous, and the generosity is the whole of the tuning. A
#: session that runs late is the case this must not mistake, and the cost of
#: waiting too long is a link that stays up a while; the cost of not waiting
#: long enough is a link pulled out from under a stream that was about to start.
#: `cli.cmd_live_state` passes `Config.stream_missed_after_hours` in its place.
MISSED_AFTER = dt.timedelta(hours=3)

PHASE_SCHEDULED = "scheduled"
PHASE_STARTING_SOON = "starting_soon"
PHASE_LIVE = "live"
PHASE_FINISHED = "finished"

#: A broadcast that was scheduled, whose hour came and went, and which nothing
#: ever saw go live.
#:
#: **Not a phase a broadcast moves through - a verdict on one that never
#: moved at all.** YouTube lets a channel schedule a video and then stream to
#: its default key instead of binding to it, which leaves the scheduled video
#: dark for good behind a "will begin in a few moments" slate. The page loads,
#: the title is right, the hour is right, and there is nothing behind it: on
#: 2026-09-04 both day-3 links of the 2026 Chinese Taipei Wake Open were that,
#: while the competition went out on a third video carrying the channel's
#: default title.
#:
#: A post cannot tell that story and should not try. It drops the link
#: (`_stream_line`, `_stream_links`) and says nothing, which is what the section
#: already does for a day it has no broadcast for.
PHASE_MISSED = "missed"

#: In the order a broadcast moves through them. `telegram_posts.stream_phase`
#: stores one of these.
#:
#: `missed` sorts first, below even `scheduled`, and that placement is what
#: `phase_of_day`'s `max` needs: a day with one dead waiting room and one stream
#: actually on air is a live day, and any real activity has to outrank a verdict
#: about a broadcast that never began. A day *every* part of which was missed
#: comes back `missed` because there is nothing else to come back with.
PHASES = (
    PHASE_MISSED,
    PHASE_SCHEDULED,
    PHASE_STARTING_SOON,
    PHASE_LIVE,
    PHASE_FINISHED,
)

#: The only two things a post says about a broadcast, and both are things the
#: probe *watched happen* rather than expected to.
#:
#: `scheduled` and `starting_soon` are deliberately absent, and that absence is
#: the point. Neither phase knows anything: one means nothing has been learned
#: yet, and the other means a published start time has come round - which is not
#: the same as a broadcast starting. `phase_of` holds `starting_soon` once that
#: time is past, because a stream running late and one running unprobed look
#: identical from here, so any copy hung on it goes on being printed for as long
#: as the broadcast is late. "Starts in an hour" sat over the Chinese Taipei
#: day-3 post for four hours that way, on a start time YouTube had by then
#: stopped publishing at all. A link with no promise attached outlives its own
#: data; a countdown does not.
#:
#: `missed` is absent for a different reason, and a stricter one. It is the only
#: entry in `PHASES` this module *concludes* rather than reads - a threshold
#: crossed, not a stamp the probe wrote - so it is the last thing that should be
#: allowed to put words in a post. It takes the link away and stops there;
#: announcing "this stream never started" would be the post asserting an
#: inference, which is the line this table is drawn along.
#:
#: It is a better-founded inference than it was. It used to be drawn from an
#: absence - no `live_at`, which a dark stream and an unreachable one produce
#: alike - and now requires a probe that read the page after the hour had passed
#: (`_watched_past`). That makes it safe enough to keep deleting links on, which
#: it was not; it does not make it something to write a sentence about.
LIFECYCLE_HEADLINES = {
    PHASE_LIVE: "\U0001f534 <b>LIVE NOW</b>",
    PHASE_FINISHED: "✅ <b>Finished</b> — replay available",
}

#: What the link is called once the broadcast is over. A YouTube live URL becomes
#: the recording at the same address, so the link is still worth having and
#: "Watch" is no longer what it does.
FINISHED_LINK_LABEL = "Watch the replay"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def as_instant(value: Any) -> dt.datetime | None:
    """A stored timestamp as a UTC instant, from a row or from a dict.

    A real `EventStream` hands over `datetime`s; the check's JSON and the render
    tests hand over the ISO strings the skill emits. A naive value is refused
    rather than assumed to be UTC - the skill emits `null` rather than a time
    whose zone it had to guess, so a naive one that reached here is a time
    nobody placed, and placing it is exactly the guess this refuses.

    The one parser in this project. `streams._starts_at` and `_link_start` each
    had their own, which is how three modules could disagree about whether
    "2026-08-29T09:00:00" was nine in the morning or nothing at all.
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


#: Kept because `phase_of` and its tests have always spelled it this way; the
#: name below is the one new code should use.
_as_instant = as_instant


def link_start(link: Any) -> dt.datetime | None:
    """When this link's broadcast starts, as a UTC instant. None if unknown."""
    return as_instant(_field(link, "starts_at"))


def zone_of(event: Any) -> dt.tzinfo:
    """The venue's timezone, or UTC. Never raises.

    **Which zone decides which day a broadcast belongs to**, and that is the
    whole reason this exists. `stream_day` is `start_date + (n - 1)` - a calendar
    date at the venue, off the catalogue - so a broadcast has to be dated at the
    venue too. In UTC the comparison fails in both directions: a 19:00 final in
    America/Chicago is `T00:00Z` the *next* day, and an 08:00 heat in Asia/Tokyo
    is `T23:00Z` the *previous* one.

    Falls back rather than raising on a name this machine's tz database does not
    know, for the reason `watches.zone_for` gives: ingest should have caught it,
    and a zone nobody recognises is worth one event's links being dated in UTC
    rather than a crash in the ticker.
    """
    name = str(_field(event, "timezone") or "").strip()
    if not name:
        return dt.timezone.utc
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return dt.timezone.utc


# --- which day of the run -------------------------------------------------
#
# One arithmetic, used by the counter the post prints and by the day a link is
# filed under. They were separate, and a post could say "Day 2 of 2" over a link
# nothing had checked was day 2's.


def total_days_of(event: Any) -> int:
    """How many days the competition runs. At least one.

    Tolerates an `end_date` before the start the way `_day_line` always has: a
    contradiction in the row is worth one wrong span, not a crash in the ticker.
    """
    start = _as_date(_field(event, "start_date"))
    if start is None:
        return 1
    end = _as_date(_field(event, "end_date")) or start
    if end < start:
        end = start
    return (end - start).days + 1


def day_number_of(event: Any, day: dt.date) -> int:
    """Which day of the run `day` is, 1-based. May fall outside the run.

    Unclamped on purpose, unlike `streams.day_number_for`: a caller storing a row
    must not write day 0, and a caller *printing* has to be able to tell that
    today is not one of this event's days at all (`_day_line`).
    """
    start = _as_date(_field(event, "start_date"))
    if start is None:
        return 1
    return (day - start).days + 1


def day_date_of(event: Any, day_number: int) -> dt.date | None:
    """The calendar date of a day number. The inverse of `day_number_of`."""
    start = _as_date(_field(event, "start_date"))
    if start is None:
        return None
    return start + dt.timedelta(days=day_number - 1)


def phase_of(
    stream: Any,
    *,
    now: dt.datetime | None = None,
    missed_after: dt.timedelta | None = None,
) -> str:
    """Which phase this day's broadcast is in. Pure; reads only the stored row.

    Checked newest state first, so the row's own history wins over the clock: a
    broadcast that has ended is finished whatever its start time says, and one
    seen live is live even after a scheduled end that never happened.

    The last two phases are the ones that depend on `now`, and both are
    thresholds rather than countdowns. That is deliberate - see `render_day` -
    because copy that changed every minute would rewrite the post every tick.

    **`starting_soon` no longer runs on forever.** It used to be where a
    broadcast past its hour and never seen live stayed for good, on the argument
    that a stream running late and one running unprobed look identical from
    here. They do - for an hour or two. Past `missed_after` they stop looking
    alike: a broadcast that was going to start has started, and one still
    sitting behind its slate has been stood up (`PHASE_MISSED`).

    **But the clock alone was never enough, and used to be all this asked.** Two
    rows past `missed_after` with a null `live_at` are the same row to a reader
    of this function, and they can mean opposite things: one was watched all
    afternoon and stayed dark, the other was never successfully looked at. Read
    as a verdict, the second becomes a link deleted out from under a stream that
    is on air, which is what happened on 2026-09-09. `last_probed_at` is what
    separates them, and `_watched_past` is where it is read. This is still the
    one phase concluded rather than read straight off the row - but it is now
    concluded from something that was read, rather than from an absence.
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
    deadline = starts_at + (MISSED_AFTER if missed_after is None else missed_after)
    # Long past its hour, never once seen live, and *something actually looked
    # after the hour had passed*. The last of those three is the newest and the
    # one that was missing.
    #
    # `youtube.probe_page` answers None for a timeout, a 404, an interstitial and
    # a page whose shape has moved alike, so a run of failed requests leaves a row
    # that cannot be told from one watched all afternoon and dark throughout. This
    # used to read that silence as proof the broadcast never started. On
    # 2026-09-09 the Nautique Masters day-1 post lost its link that way while the
    # stream was on air: the URL was right, the parser was right, and nothing had
    # written to the row all day.
    #
    # Without the evidence the verdict is `starting_soon` and the link stays up.
    # That is the cheaper error by design - see `config.stream_missed_after_hours`,
    # which already argues that pulling a link out from under a stream about to
    # begin is the worse of the two - and it is the honest one: a broadcast nobody
    # could look at is not a broadcast that failed to start.
    if moment > deadline and _watched_past(stream, deadline):
        return PHASE_MISSED
    # Past its start and not yet seen live: still "starts in an hour" rather than
    # back to `scheduled`. A broadcast that is running but has not been probed
    # yet, and a broadcast running late, are the same thing to a reader.
    return PHASE_STARTING_SOON if starts_at - moment <= STARTING_SOON else PHASE_SCHEDULED


def _watched_past(stream: Any, deadline: dt.datetime) -> bool:
    """Did a probe successfully read this page at or after `deadline`?

    Not merely "has this row ever been probed". A row read once when it was
    stored and unreadable from then on *has* been looked at, but every look
    predates the window and says nothing about whether the stream came up. That
    is not a hypothetical: the row behind the 2026-09-09 incident had exactly one
    contact, hours before its start, and a weaker test would still have deleted
    its link. `missed` claims "at the deadline it was still dark", and only an
    observation from at or after the deadline supports that claim.

    What this costs: with a healthy quarter-hourly tick the verdict lands within
    fifteen minutes of the deadline rather than on the instant. Invisible in a
    post that is only refreshed every fifteen minutes anyway.
    """
    probed = _as_instant(_field(stream, "last_probed_at"))
    return probed is not None and probed >= deadline


def phase_of_day(
    streams: Iterable[Any],
    *,
    now: dt.datetime | None = None,
    missed_after: dt.timedelta | None = None,
) -> str:
    """Which phase this day's coverage is in, across every part of it.

    A day is not one broadcast. The CWSA North American final of 2026-08-29 went
    out as four, and each part has its own row with its own `live_at` and
    `ended_at`, so the day's phase is an answer about the set:

    - **live** while any part is running. Part one having ended says nothing
      about the day when part two is on air.
    - **finished** only once every part that has a URL has ended. This is the
      rule that stopped the old single-row version from calling a day over the
      moment its first part dropped.
    - otherwise the clock, off the earliest part still to come, exactly as
      `phase_of` does for one row.

    An empty set is `scheduled`, which is also what `phase_of(None)` says: no row
    means nothing has been learned, not that nothing will happen.

    A day comes back `missed` only when every part of it was: `PHASES` sorts that
    verdict below `scheduled` precisely so the `max` below lets one live feed
    speak for a day whose other half was a waiting room nobody opened.
    """
    rows = [row for row in streams if row is not None]
    if not rows:
        return PHASE_SCHEDULED

    if any(
        as_instant(_field(row, "live_at")) is not None
        and as_instant(_field(row, "ended_at")) is None
        for row in rows
    ):
        return PHASE_LIVE

    with_url = [row for row in rows if _field(row, "url")]
    if with_url and all(
        as_instant(_field(row, "ended_at")) is not None for row in with_url
    ):
        return PHASE_FINISHED

    # Nothing running and not everything over: fall back to the clock, and to the
    # part that has not finished yet. A day whose first part ended at noon and
    # whose second starts at 17:00 is "starts in an hour" at 16:30, not finished.
    pending = [row for row in rows if as_instant(_field(row, "ended_at")) is None]
    # The furthest along, not the earliest: a part due in twenty minutes makes
    # the day "starting soon" however many later parts are still hours out.
    return max(
        (
            phase_of(row, now=now, missed_after=missed_after)
            for row in pending or rows
        ),
        key=PHASES.index,
        default=PHASE_SCHEDULED,
    )

def is_missed(
    row: Any,
    *,
    now: dt.datetime | None = None,
    missed_after: dt.timedelta | None = None,
) -> bool:
    """Was this broadcast scheduled, long past its hour, and never once seen live?

    The one place the `PHASE_MISSED` question is asked, so the post's two link
    sections cannot come to different answers about the same video.

    **A stored row, or nothing.** The verdict is built on an absence - no
    `live_at` - so it may only be passed something that would have been stamped.
    `event_streams` rows are probed every quarter hour and are exactly that; the
    check's own links are not, and never carry a `live_at` however well their
    broadcast went. Handing one here would call every link with a start in the
    past a no-show. `None` is the honest answer for a link nothing has stored
    yet, and it answers False: no row is no evidence, not evidence of absence.

    **And only a URL something was actually watching.** Same argument one step
    further in. `live-state` follows a permanent YouTube URL and refuses
    everything else - a channel alias, because it resolves to whatever that
    channel is showing now, and any other platform, because there is no reader
    for it (`youtube.probe`, `cli.cmd_live_state`). Such a row can never be
    stamped live however well its broadcast goes, so judging it would quietly
    delete a working Facebook link three hours after its start.

    **And only a row something actually did watch.** The two fences above ask
    whether this kind of row *could* have been probed. They were the whole of the
    protection, and they let through the case that matters most: a row that could
    have been probed and was not, or was and the page would not load. Both leave
    the same null `live_at` as a broadcast that never began. `phase_of` now
    demands a successful read from at or after the deadline before it will pass
    this verdict, so an absence of looking can no longer be mistaken for an
    absence of life.
    """
    if row is None:
        return False
    url = str(_field(row, "url") or "")
    if not url or is_channel_alias(url) or platform_of(row) != "youtube":
        return False
    return phase_of(row, now=now, missed_after=missed_after) == PHASE_MISSED


#: Link kinds in the order a reader wants them: the stream, then where it will
#: appear, then somebody saying it exists.
LINK_KINDS = ("event_stream", "channel", "announcement")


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
    """This link's `starts_at` as an instant, or `_NO_START` if it has none."""
    return link_start(link) or _NO_START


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


# --- which day a link belongs to ------------------------------------------
#
# `stream_link_order` above ranks the links of one day. It has no opinion about
# *which* day, and on 2026-08-30 that cost the CWSA European Championship its
# day-2 post: the check reported day 1's broadcast alongside day 2's, "earliest
# first" preferred day 1, and the post said "Watch live" over a recording that
# had ended the previous evening.
#
# So every `event_stream` link is dated before it is ranked. Nothing is thrown
# away - yesterday's broadcast is a real broadcast of this competition and the
# post carries it as a replay - it is simply filed under the day it went out on.

#: An explicit day number in a broadcast's own title. `Day 1`, `DAY 2`, `day 03`.
#: Deliberately nothing looser: "Finals" and "Final Day" are the same claim on a
#: final day and prose the rest of the time, and a net that guessed at those
#: would file a correctly-dated broadcast under the wrong day.
_LABELLED_DAY = re.compile(r"(?<![\w-])day\s*0*(\d{1,2})\b", re.IGNORECASE)


def labelled_day(link: Any) -> int | None:
    """The day number this link's own label claims, or None.

    The channel's own words: CWSA titles its broadcasts `2026 CWSA European
    Championship - Day 1`, and `SKILL.md` §3a already tells the agent to read
    them. This is the same reading, done deterministically, and it is the only
    place in the pipeline that reads a string for meaning - which is why it is
    outranked by any real timestamp below.
    """
    match = _LABELLED_DAY.search(str(_field(link, "label") or ""))
    return int(match.group(1)) if match else None


def link_number(link: Any, *, event: Any) -> int | None:
    """The day of the run this link says it is, or None.

    The check's own field, and the only one of `link_day`'s witnesses that is a
    statement rather than a reading: `SKILL.md` asks for it on every broadcast
    whose day is known, which is how a day-3 premiere found on day 1 arrives
    knowing it is day 3.

    A number outside `1..total_days_of(event)` is refused. It could only produce
    a date outside the run, which `streams.record_check` would drop on the floor
    - and falling through to the title or to today files the link somewhere a
    reader can at least see it.
    """
    number = _field(link, "day_number")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    return number if 1 <= number <= total_days_of(event) else None


def link_day(link: Any, *, event: Any, zone: dt.tzinfo) -> dt.date | None:
    """Which day of the run this link's broadcast belongs to. None if unknowable.

    Three witnesses, weakest last. **The timestamp is the calendar and the title
    is the organiser's day count**, so a `starts_at` wins wherever there is one:
    a broadcast titled "Day 1" that actually went out today is today's, whatever
    the title says about the schedule it was named for.

    Between them sits the check's own `day_number` for the link - the day it says
    that broadcast is, which is not the day the entry was asked about. It is a
    deliberate claim where `labelled_day` is a regex over prose, so it outranks
    it; a number outside the run is ignored rather than trusted, since the day it
    would name has no row that could honestly hold it.

    `None` is not a failure. A `/@handle/live` alias carries no time, no day and
    no label, and it is the most common link the check finds; the post treats an
    undatable link as today's, which is what it should be - the alias resolves to
    whatever is on the channel *now*.
    """
    moment = link_start(link)
    if moment is not None:
        return moment.astimezone(zone).date()

    number = link_number(link, event=event)
    if number is None:
        number = labelled_day(link)
    if number is not None:
        return day_date_of(event, number)
    return None


def links_by_day(
    check: Any, *, event: Any, zone: dt.tzinfo, today: dt.date
) -> dict[dt.date, list[Any]]:
    """This check's `event_stream` links, bucketed by the day each went out on.

    Each bucket is in `stream_link_order`, so a day broadcast in four parts comes
    back as four links in the order they went out. That is the best order
    available here and not the last word on it: the links' own hours are all
    there is at this point, and a link the check gave none goes to the back, so
    `_stream_links` sorts the day again once the stored rows can be read
    (`broadcast_order`). Links that cannot be dated are filed under `today` - see
    `link_day`.

    Only `event_stream`. A `channel` link is where a stream is expected to appear
    and an `announcement` routinely prints the whole schedule; neither is a claim
    about one day, and bucketing them would file the schedule under whichever day
    it happened to mention first.
    """
    buckets: dict[dt.date, list[Any]] = {}
    for link in links_of_kind(check, "event_stream"):
        day = link_day(link, event=event, zone=zone) or today
        buckets.setdefault(day, []).append(link)

    for day, links in buckets.items():
        links.sort(key=stream_link_order)
        # An agent that finds a broadcast twice - once by video id, once through
        # the channel's `/live` alias - reports both, and the alias is not a
        # second part of the day. It adds nothing beside a permanent URL for the
        # same day, and by tomorrow it points at some other competition
        # (`is_channel_alias`). An alias-only day keeps its alias: that is the
        # common case, and it beats no link at all.
        permanent = [link for link in links if not is_channel_alias(str(_field(link, "url") or ""))]
        buckets[day] = permanent or links
    return buckets


def best_stream_link(check: Any, kinds: Sequence[str] = LINK_KINDS) -> Any | None:
    """The one link that best answers "where do I watch this", or None.

    **The cron summary's, and only its** (`livestream.render_summary`). The post
    and `event_streams.url` both go through `links_by_day`, which is
    `event_stream`-only, so neither has a use for a function that will settle for
    something else.

    `kinds` is the caller's question, and the reason this still takes the wider
    default: an operator reading the log needs to see what a `likely` check
    actually found, channel and announcement links included, and the line prints
    the kind beside the URL so there is no mistaking one for a broadcast. That is
    the whole of what those two kinds are good for: a reader never sees them
    (`_stream_links`), and they propose no platform either (docs/commands.md).
    """
    for kind in kinds:
        group = links_of_kind(check, kind)
        if group:
            return group[0]
    return None


# --- a day carried in two places at once ----------------------------------
#
# `stream_link_order` above ranks one day's broadcasts and `link_day` files them
# under the right day, and between them they still answer only one of the two
# questions a day with several broadcasts raises. The check is told to report
# both cases and cannot be asked to tell them apart - `collector-brief.md`: "A
# day on YouTube and mirrored on Facebook is two links; a feed that dropped and
# restarted is four." The first is one broadcast in two places, the second is
# two broadcasts in one, and calling a mirror `part 2 of 2` tells a reader to
# watch both halves of something that has no halves.
#
# Nothing stored says which it is, so the answer is read off the clock: parts
# follow one another, mirrors run together.

#: The check's own vocabulary, which is `resources.stream_platforms`'s too.
#: `other` is deliberately absent - a federation's own player has a name, and it
#: is its host rather than the word "other".
PLATFORM_LABELS = {
    "youtube": "YouTube",
    "facebook": "Facebook",
    "instagram": "Instagram",
    "twitch": "Twitch",
    "tiktok": "TikTok",
    "vimeo": "Vimeo",
    "telegram": "Telegram",
    "vk": "VK",
}

#: How a URL is read back into that vocabulary, for the rows that have no link
#: beside them. Matched on the host and on any subdomain of it, so
#: `m.youtube.com` and `www.youtube.com` both land.
PLATFORM_HOSTS = {
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "facebook.com": "facebook",
    "fb.com": "facebook",
    "fb.watch": "facebook",
    "instagram.com": "instagram",
    "twitch.tv": "twitch",
    "tiktok.com": "tiktok",
    "vimeo.com": "vimeo",
    "t.me": "telegram",
    "telegram.me": "telegram",
    "vk.com": "vk",
    "vkvideo.ru": "vk",
}

#: What a mirror is called when neither its link nor its host names anything.
ANOTHER_FEED = "another feed"

#: What a mirror is called when naming its platform would only repeat the link
#: the parenthesis hangs off. The 2026 Chinese Taipei run went out as ten
#: broadcasts on one YouTube channel and read `(also on YouTube, YouTube 2)` -
#: the name of the platform the reader was already looking at, twice.
SAME_PLATFORM_FEED = "feed"

#: Introduces the mirrors, on the day's first link. `ALSO_ON` sends a reader
#: somewhere named; `ALSO` heads a parenthesis in which nothing is named,
#: because every other feed runs where this one does.
ALSO_ON = "also on"
ALSO = "also"

#: How many mirrors the parenthesis will name. A day found on five platforms is
#: a day the check searched well, and a reader still only needs somewhere to
#: watch it; past this the parenthesis is longer than the link it hangs off.
MAX_ALTERNATES = 3

#: How close two starts have to be to be the same start. Sized against the case
#: it has to tell apart: the CWSA North American final of 2026-08-29 dropped and
#: restarted at 14:43, 15:43, 16:23 and 20:00 UTC - forty minutes apart at the
#: closest - while a simulcast reaches its second platform within a few minutes
#: of its first. A gap in between is rare and reads as a part, which is the
#: safer of the two wrong answers: it is what this printed before.
PARALLEL_WINDOW = dt.timedelta(minutes=15)


def _host_of(url: str) -> str:
    """The bare host of a URL, without credentials, port or a leading `www.`."""
    host = urlparse(url).netloc.casefold().split("@")[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def platform_of(item: Any) -> str:
    """Which platform this broadcast runs on, in the check's own vocabulary.

    The link's own `platform` first - the check's schema requires it on every
    link, in the same enum `resources.stream_platforms` uses - and the URL's
    host otherwise, because a stored `event_streams` row carries a URL and
    nothing else. `record_check` keeps the URL and the hour and throws the rest
    away, so the archive has only ever had the host to go on.
    """
    named = str(_field(item, "platform") or "").strip().casefold()
    if named:
        return named

    host = _host_of(str(_field(item, "url") or ""))
    for suffix, platform in PLATFORM_HOSTS.items():
        if host == suffix or host.endswith(f".{suffix}"):
            return platform
    return "other"


def platform_name(item: Any) -> str:
    """What to call this broadcast's platform in a post.

    A platform the vocabulary knows gets its own name. Anything else gets its
    host, which is more use to a reader than the word "other" - `(also on
    live.iwwf.sport)` at least says where they are being sent.

    Whether a mirror is named at all is `_alternates`': one running on the same
    platform as the link it hangs off is numbered instead, because the name
    would only repeat what the reader is already looking at.
    """
    platform = platform_of(item)
    if platform in PLATFORM_LABELS:
        return PLATFORM_LABELS[platform]
    return _host_of(str(_field(item, "url") or "")) or ANOTHER_FEED


def broadcast_window(item: Any) -> tuple[dt.datetime | None, dt.datetime | None]:
    """When this broadcast ran, as `(start, end)`. Either half may be unknown.

    `live_at` outranks `starts_at` for the start, because a published hour is a
    plan and the probe's stamp is what happened. `ended_at` is the only end
    there is: a broadcast on air has none, and neither has one nothing probed.

    A link from the check carries `starts_at` and nothing else, which is why
    `_stream_links` folds in the stored row before asking.
    """
    start = as_instant(_field(item, "live_at")) or as_instant(
        _field(item, "starts_at")
    )
    return start, as_instant(_field(item, "ended_at"))


def broadcast_order(
    item: Any,
    window: Callable[
        [Any], tuple[dt.datetime | None, dt.datetime | None]
    ] = broadcast_window,
) -> tuple[int, dt.datetime]:
    """`stream_link_order`, asked through a window rather than off the link.

    The same rule - permanent before alias, then earliest first - but the start
    comes from whatever the caller can see rather than from the link's own
    `starts_at`, which is all a link has.

    **A day is ordered by the best time anybody has for it.** `links_by_day`
    sorts the bucket as it fills it, before any stored row is in reach, so a
    broadcast the check gave no hour goes to the back and stays there. That was
    invisible while an unknown start also suppressed the numbering, and stopped
    being invisible the moment `live-state` began filling those hours in: the
    2026 Chinese Taipei day-3 row learned it started at 23:15, which turned the
    numbering back on over a sequence still sorted as though it had no time at
    all, and the post said "part 1 of 2" over the afternoon again. So the two
    questions are answered from one source - `_stream_links` re-sorts through
    the same window it uses for `split_feeds` and `starts_are_known`.

    The default window prefers `live_at` to `starts_at`, which is the better
    answer where there is one: when a broadcast went out outranks when it was
    due.
    """
    url = str(_field(item, "url") or "")
    return (1 if is_channel_alias(url) else 0, window(item)[0] or _NO_START)


def runs_alongside(
    first: tuple[dt.datetime | None, dt.datetime | None],
    second: tuple[dt.datetime | None, dt.datetime | None],
) -> bool:
    """Do these two broadcasts demonstrably run at the same time?

    Proof of simultaneity is required, and there are two kinds of it: two starts
    close enough to be the same start (`PARALLEL_WINDOW`), or a start that falls
    before the other broadcast had ended.

    **A start nobody knows is not proof of anything, and answers no.** That is
    the load-bearing half. Most mornings the check has a `/@handle/live` alias
    with no time on it and the probe has stamped nothing yet, and a day that
    guessed "mirror" there would print one link and fold the rest of its
    coverage into a parenthesis. Answering no leaves that day rendering exactly
    as it did before any of this existed, which is the right thing to fall back
    to.
    """
    if first[0] is None or second[0] is None:
        return False

    earlier, later = sorted((first, second), key=lambda window: window[0])
    if later[0] - earlier[0] <= PARALLEL_WINDOW:
        return True
    return earlier[1] is not None and later[0] < earlier[1]


def feeds(
    broadcasts: Sequence[Any],
    window: Callable[
        [Any], tuple[dt.datetime | None, dt.datetime | None]
    ] = broadcast_window,
) -> list[list[Any]]:
    """One day's broadcasts split into feeds: the day itself first, mirrors after.

    A feed is a sequence of broadcasts that follow one another - the parts of a
    day whose stream dropped and came back. Two feeds are two places the same
    hours are being carried.

    Greedy, over `broadcasts` in `stream_link_order`, which is already permanent
    before alias and earliest first: each broadcast joins the first feed whose
    latest member it does *not* run alongside, and opens a new feed only when it
    overlaps every one of them. So the first feed is the longest run of
    consecutive broadcasts reachable from the earliest - the day as it actually
    ran - and everything after it mirrors some part of that.

    No broadcasts is no feeds, not one empty feed; every caller reads the first
    one and would otherwise have to check twice.
    """
    chains: list[list[Any]] = []
    for item in broadcasts:
        for chain in chains:
            if not runs_alongside(window(chain[-1]), window(item)):
                chain.append(item)
                break
        else:
            chains.append([item])
    return chains


def split_feeds(
    broadcasts: Sequence[Any],
    window: Callable[
        [Any], tuple[dt.datetime | None, dt.datetime | None]
    ] = broadcast_window,
) -> tuple[list[Any], list[Any]]:
    """`feeds`, as the pair every caller actually wants: the day, and its mirrors."""
    chains = feeds(broadcasts, window)
    main = chains[0] if chains else []
    return main, [item for chain in chains[1:] for item in chain]


def starts_are_known(
    broadcasts: Sequence[Any],
    window: Callable[
        [Any], tuple[dt.datetime | None, dt.datetime | None]
    ] = broadcast_window,
) -> bool:
    """Whether these broadcasts can be put in an order a post can defend.

    **`part 1 of 2` is a claim about sequence, and this is what earns it.**
    `stream_link_order` sorts by start and sends a broadcast with no start to the
    back (`_NO_START`), which is right - an unknown hour is not evidence of an
    early one - but it means that where only some of a day is timed, "earliest
    first" quietly degrades into "the one with a time first". The 2026 Chinese
    Taipei day-3 post went out that way: the afternoon session was numbered part
    1 over the morning one, because the check had given the afternoon an hour and
    the morning none.

    So a day is numbered only when every broadcast in it states when it began or
    was due, and otherwise the post prints the links and says nothing about their
    order. That is the honest half of the same instinct `runs_alongside` follows
    - a start nobody knows proves nothing - applied to the question it was
    already deciding by accident.

    Takes the same `window` its callers pass `feeds`, so a link whose stored row
    knows better is read through the row.
    """
    return all(window(item)[0] is not None for item in broadcasts)


def _alternates(mirrors: Sequence[Any], main: Any = None) -> str:
    """The parenthesis: the other places this day is being carried, named.

    Named rather than numbered, because the name is the choice being offered -
    somebody without a Facebook account wants to know that is what the second
    link is before they tap it.

    **A name is only a choice while there is another platform to choose.** A day
    carried three times on one YouTube channel offered none, and said so at
    length: the 2026 Chinese Taipei final read `(also on YouTube, YouTube 2)` on
    a link that was itself YouTube. So a mirror running where `main` runs is
    numbered instead - `feed 2`, `feed 3` - and the parenthesis drops to `ALSO`,
    which promises a reader another way in rather than another place to go.
    `main` is the link this hangs off; omitting it names every mirror, which is
    what this did before there was anything to compare against.

    Mixed days keep both readings. A YouTube day mirrored on Facebook and on
    YouTube again reads `(also on Facebook, feed 3)`: the counter runs over every
    mirror, named or not, so the number is the reader's *n*-th way into the day
    counting the main link as the first.

    **The number tells links apart; it does not count feeds.** `split_feeds`
    flattens every chain after the first, so a mirror that itself dropped and
    restarted arrives as two entries and takes two numbers. That is the same job
    the number already did for two mirrors resolving to one name - two Facebook
    pages carrying the same final - which stay numbered apart here, since
    printing one word twice leaves a reader unable to tell which they opened.

    No mirrors renders to the empty string rather than to `()`, so a caller can
    append it unconditionally.
    """
    if not mirrors:
        return ""

    here = platform_of(main) if main is not None else None
    used: dict[str, int] = {}
    rendered = []
    named = False
    # From 2: the link the parenthesis hangs off is the day's first feed, and
    # these are the ways in after it.
    for position, item in enumerate(list(mirrors)[:MAX_ALTERNATES], start=2):
        if here is not None and platform_of(item) == here:
            label = f"{SAME_PLATFORM_FEED} {position}"
        else:
            name = platform_name(item)
            used[name] = used.get(name, 0) + 1
            label = name if used[name] == 1 else f"{name} {used[name]}"
            named = True
        rendered.append(_link(str(_field(item, "url")), label))
    lead = ALSO_ON if named else f"{ALSO}:"
    return f" ({lead} " + ", ".join(rendered) + ")"


#: How many link lines today's section will print. A day that dropped and
#: restarted several times is the widest real case; past that the check has found
#: the same broadcast several ways and the tail is not what a viewer needs.
MAX_STREAM_LINKS = 6


def _stream_links(
    today_links: Sequence[Any],
    *,
    phase: str = "scheduled",
    rows: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
    missed_after: dt.timedelta | None = None,
) -> list[str]:
    """Rendered links for today: every part of today's broadcast, and nothing else.

    `today_links` is this day's bucket out of `links_by_day` - **every** part of
    it, because a day that dropped and restarted is several real broadcasts and a
    viewer who joins after the first one cut out needs the others. What it is
    emphatically not is another day's video: that is the whole point of dating
    the links first, and yesterday's goes in the replay section instead.

    **Only broadcasts.** `links_by_day` hands over `event_stream` links alone,
    and this adds nothing to them. It used to append the check's `channel` and
    `announcement` links after the day's own - on the theory that they were
    worth having when the stream itself was thin - but nothing ever tested for
    thin, so they were appended always. The Chinese Taipei day-3 post carried
    two YouTube channels underneath two working video links that needed no help.
    A channel is where a stream is *expected* to appear and an announcement is
    somebody saying it will happen (`docs/commands.md`, on why neither proposes
    a platform either); neither is a place to watch this competition today, and
    a reader offered one has been given an errand rather than a stream. A day
    with no broadcast now renders no lines, and `render_day` prints no section.

    **A day in parts is numbered when the order is known, and each part says
    what it is doing.** Four lines carrying the same video title - which is what
    a restarted feed produces, because YouTube titles every part alike - tell a
    reader nothing about which one to open. `rows` is this day's stored rows
    keyed by URL, so each part is labelled from its own `live_at`/`ended_at`
    rather than from the day's: the parts that have finished say so and offer the
    recording, and the one on air keeps the channel's own title. The numbering is
    the one thing here that has to be earned, and `starts_are_known` is what
    earns it - a day only some of whose broadcasts state an hour is printed as
    links with no sequence over them.

    **A broadcast that never started does not get a line either.** A channel can
    schedule a video and then stream to its default key instead of binding to
    it, which leaves the scheduled one dark behind a slate that says it will
    begin in a few moments - and goes on saying so for good. It loads, its title
    is right and its hour is right, so nothing upstream of here can tell it from
    a stream about to begin; only the clock can, and `is_missed` is where that is
    read. The link comes out rather than staying up as something for a reader to
    tap and find nothing behind.

    **A mirror is not a part, and does not get a line.** A day carried on two
    platforms at once is one broadcast in two places, and numbering the second
    one `part 2 of 2` tells a reader to watch both halves of something that has
    no halves. `split_feeds` separates the two cases off the clock, the day's
    own feed keeps the numbered lines, and the other places it is running hang
    off the first line in parentheses - which is what they are to a viewer, a
    choice rather than a sequence.

    **Still one line per URL.** An agent that finds a broadcast twice - once by
    video id, once through the channel's `/live` alias - reports both and labels
    both with the title it read, and `stream_link_order` has already put the
    permanent one first, which is what keeps the post correct after today (see
    `is_channel_alias`).
    """
    # One broadcast found twice is one place to watch, not two - and one that
    # never went out is no place to watch at all. Both are settled here, before
    # the day is split into feeds, so a dead waiting room cannot be counted into
    # a "part 2 of 2" or picked as the line the mirrors hang off.
    seen: set[str] = set()
    deduped = []
    for link in today_links:
        url = str(_field(link, "url") or "").strip()
        if not url or url in seen:
            continue
        # A row nothing could read is not a waiting room nobody opened; it is a
        # room nobody checked, and its link stays up (`is_missed`).
        if is_missed((rows or {}).get(url), now=now, missed_after=missed_after):
            continue
        seen.add(url)
        deduped.append(link)

    # A link knows when its broadcast was *due*; the row knows when it started
    # and when it stopped. Ask the row wherever there is one, which is what lets
    # a mirror that joined an hour in still be recognised as a mirror.
    def window(link: Any) -> tuple[dt.datetime | None, dt.datetime | None]:
        row = (rows or {}).get(str(_field(link, "url") or ""))
        return broadcast_window(link if row is None else row)

    # Re-ordered before it is split, because the bucket arrived in
    # `stream_link_order` - the links' own hours, sorted before any row was in
    # reach - and `feeds` reads its input as already ranked.
    deduped.sort(key=lambda link: broadcast_order(link, window))

    main, mirrors = split_feeds(deduped, window)
    parts = len(main)
    # Over the whole feed, not the six lines below: `parts` is the untruncated
    # count, so the denominator claims to know about every one of them.
    numbered = parts > 1 and starts_are_known(main, window)

    rendered = []
    for part, link in enumerate(main[:MAX_STREAM_LINKS], start=1):
        url = str(_field(link, "url"))
        label = str(_field(link, "label") or "").strip() or DEFAULT_LINK_LABEL

        # This part's own phase, in the order of what actually knows it. A row is
        # the probe's answer about this very broadcast. Failing that, a part
        # whose published start is still ahead of us has demonstrably not begun,
        # whatever its neighbours are doing - which is what stops part 4 of a
        # live day being labelled as though it were on air.
        #
        # A start already behind us is deliberately not used: it says only that
        # the broadcast was due, and a part that is running but unprobed and one
        # running late look identical from here (`phase_of`).
        own = phase
        row = (rows or {}).get(url)
        starts = link_start(link)
        if row is not None:
            own = phase_of(row, now=now, missed_after=missed_after)
        elif starts is not None and starts > (now or _now()):
            own = phase_of(link, now=now, missed_after=missed_after)

        # The broadcast is over and this link is the recording now.
        if own == PHASE_FINISHED:
            label = FINISHED_LINK_LABEL

        line = _link(url, label)
        # `part` counts the day's own feed, which is why the mirrors were taken
        # out above: a day on YouTube and Facebook used to read "part 1 of 2".
        if numbered:
            line += f" — part {part} of {parts}"
        # On the first line and nowhere else. The mirrors are another way into
        # the same day, not into this part of it, and the first link is the one
        # a reader who is not going to read further will be looking at. It is
        # also what the mirrors are named against: one running here needs no
        # name, only a number (`_alternates`).
        if part == 1:
            line += _alternates(mirrors, main=link)
        rendered.append(line)
    return rendered


def _day_line(event: Any, today: dt.date) -> str:
    """Where in its run the competition is today.

    A one-day event gets "Today" rather than "Day 1 of 1", which reads like a
    counter that lost its second half.
    """
    if _as_date(_field(event, "start_date")) is None:
        return "▶️ Today"

    total = total_days_of(event)
    if total == 1:
        return "▶️ Today"

    number = day_number_of(event, today)
    if number < 1 or number > total:
        # Called for a day the event is not running. Say the span and nothing
        # more rather than print "Day 0 of 3".
        return f"▶️ {total} days"
    if number == total:
        return f"▶️ Day {number} of {total} — final day"
    return f"▶️ Day {number} of {total}"


#: Heads the replay section. Not "Replays": a day whose broadcast is still up as
#: an archive and a day nobody found a link for are both under it, and the
#: heading has to be true of the second.
EARLIER_DAYS = "\U0001f4fc <b>Earlier days</b>"


def rows_on(streams: Iterable[Any], day: dt.date) -> list[Any]:
    """The stored rows for one day of the run.

    What `publish` and `cli` need out of an event's whole set: the phase and the
    probe are both questions about today, and only the post reads further back.
    """
    return _rows_by_day(streams).get(day, [])


def _rows_by_day(streams: Iterable[Any]) -> dict[dt.date, list[Any]]:
    """Stored rows bucketed by the day they are about, ignoring the undated."""
    buckets: dict[dt.date, list[Any]] = {}
    for row in streams:
        if row is None:
            continue
        day = _as_date(_field(row, "stream_day"))
        if day is not None:
            buckets.setdefault(day, []).append(row)
    return buckets


def _broadcasts_of(links: Sequence[Any], rows: Sequence[Any]) -> list[Any]:
    """Every distinct broadcast known for one day, first part first.

    Links and rows describe the same broadcasts from two directions - this run's
    check and what earlier runs stored - and both answer to `_field`, so one sort
    orders the pair. The links come first on a tie because they carry the label
    the channel published; a row carries a URL and nothing else.

    Rows with no URL are dropped: a `scheduled` check writes one to record an
    hour before it knows a link, and there is nothing to link to.
    """
    ordered = sorted([*links, *rows], key=stream_link_order)
    seen: set[str] = set()
    found = []
    for item in ordered:
        url = str(_field(item, "url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        found.append(item)
    return found


def _earlier_line(
    event: Any,
    day: dt.date,
    broadcasts: Sequence[Any],
    *,
    every_part: bool,
    numbered: bool = True,
) -> str:
    """One day of the run, as one line: its number and its recordings.

    One line rather than one per part, because this is the archive and the post
    is read for today. Every part is still reachable - they are separate links on
    the same line - which is what "part 3 of that day" needs and what a single
    "replay" link cannot give.

    `broadcasts` may be empty, which only the final post asks for. The running
    post drops a day nothing was found for; the final one lists it as
    `no stream found`, so a reader counting the days is not left wondering
    whether day 2 is missing from the list or was never streamed at all.

    `numbered` is off for a one-day competition, whose single line *is* the
    section - "Day 1" there reads like a counter that lost its second half, which
    is the objection `_day_line` already makes to "Day 1 of 1".

    A day carried in two places is not a day in two parts here either
    (`split_feeds`), and by the time a day reaches the archive the probe has
    usually stamped every row, so this is where that reading is at its most
    reliable. Both the parts and the mirrors go when `every_part` does: this is
    the archive of a post that has overrun, and one link per day is what the
    section is being cut back to.

    **The parenthesis hangs off the first part, as it does everywhere else.**
    Squeezing a whole day onto one line put it after the last one instead, where
    `part 1, part 2 (also on Facebook)` reads as a claim about part 2 - and where
    a numbered feed would read as a third part, which is the reading this whole
    section exists to refuse. One rule, so a reader who learns it in today's
    block can carry it down the post.
    """
    number = day_number_of(event, day)
    label = f"Day {number}" if number >= 1 else _day(day)
    items, mirrors = split_feeds(list(broadcasts))
    if not every_part:
        items, mirrors = items[:1], []

    if not items:
        # No parts, so nothing for a parenthesis to hang off - and no mirrors
        # either, since an empty day splits into empty feeds.
        links = NO_STREAM
    else:
        parts = (
            [_link(str(_field(items[0], "url")), "replay")]
            if len(items) == 1
            else [
                _link(str(_field(item, "url")), f"part {index}")
                for index, item in enumerate(items, start=1)
            ]
        )
        parts[0] += _alternates(mirrors, main=items[0])
        links = ", ".join(parts)
    if not numbered:
        return f"▶️ {links}"
    return f"▶️ {escape(label)} — {links}"


# --- the final post -------------------------------------------------------
#
# What the one message becomes once the competition is over. The day counter and
# the stream headline are both questions about *today*, and there is no today any
# more: what is left is the record of a run, and a reader arriving next week
# wants every day of it rather than whichever one the last tick was rendering.


#: Heads the final post's list of days. Not `EARLIER_DAYS`: once the run is over
#: there is no later day for these to be earlier than, and the final day belongs
#: in the list with the rest rather than in a headline above it.
ALL_DAYS = "\U0001f4fc <b>All days</b>"

#: The same section for a one-day competition, which has no days to enumerate.
ONE_DAY_REPLAY = "\U0001f4fc <b>Replay</b>"

#: What a day with no surviving broadcast is called in the final post.
NO_STREAM = "no stream found"


def archived(broadcasts: Iterable[Any]) -> list[Any]:
    """The broadcasts still worth linking to once the run is over.

    A `/@handle/live` alias is not one. It resolves to whatever is on the channel
    *now*, so the morning after the final it points at somebody else's
    competition and by next month at nothing at all - the right link while a day
    is on air and the wrong one in an archive, which is the distinction
    `is_channel_alias` exists to draw.

    Used for both halves of the final post, deliberately. A day whose only link
    was an alias has nothing to offer a reader, and is listed as `no stream found`
    rather than pointed at a page about something else; and `run_is_over` skips
    the same row for the matching reason - `live-state` refuses to probe an alias,
    so nothing was ever going to close it, and a row that cannot be closed must
    not be able to hold the post open for good.
    """
    return [
        item
        for item in broadcasts
        if not is_channel_alias(str(_field(item, "url") or ""))
    ]


def run_is_over(
    event: Any,
    *,
    today: dt.date,
    streams: Iterable[Any] = (),
    now: dt.datetime | None = None,
) -> bool:
    """Is this competition finished - the run *and* every broadcast of it?

    The switch between the two posts, and the whole of it: `render_day` asks this
    first and hands over to `render_final` when the answer is yes. Pure, and a
    function of the stored rows rather than of anything the caller believes, so
    the post reaches its final version by the same route as every other change to
    it - the body renders differently, the `content_hash` moves, `update_day`
    edits the message in place and notifies nobody.

    Four conditions, and the last is the one worth reading twice.

    - **Dates.** An event with no dates never finishes: there is no last day to be
      past, and freezing a post on a guess is worse than leaving it running.
    - **`today` has reached the last day.** The post is written for a reader on a
      particular day, and it cannot be final for one who is still inside the run.
      This is what keeps the wall clock below from overriding the caller: an
      operator re-rendering day 2 of a finished run with `--day` gets day 2's
      post, not a post about the ending.
    - **Every broadcast is closed.** One row still open is a day that may yet come
      back on air. `phase_of_day`'s rule applies unchanged - a row with no URL is
      the placeholder a `scheduled` check writes, not an open broadcast - and an
      alias is a row nothing will ever close (`archived`).
    - **The last day has settled.** *Either* the last day put out a broadcast of
      its own and that broadcast is over - the moment this was asked for, minutes
      after the final stream closes - *or* the calendar has passed the last day.
      The second branch is not redundant: a final day with no stream of its own
      would otherwise satisfy everything above at breakfast, and the post would
      read "Finished" while the competition was still on the water.

    Dated at the venue, like everything else here that asks which day it is
    (`zone_of`, `link_day`): the run's dates are the catalogue's, and the
    catalogue's dates are local.
    """
    last = _as_date(_field(event, "end_date")) or _as_date(_field(event, "start_date"))
    if last is None or today < last:
        return False

    broadcasts = archived(
        row for row in streams if row is not None and _field(row, "url")
    )
    if any(as_instant(_field(row, "ended_at")) is None for row in broadcasts):
        return False

    if any(_as_date(_field(row, "stream_day")) == last for row in broadcasts):
        return True

    return (now or _now()).astimezone(zone_of(event)).date() > last


def _finished_line(event: Any) -> str:
    """Where the run got to, in place of `_day_line`'s counter.

    A one-day event gets a bare "Finished" rather than "Finished - 1 day", for
    the same reason `_day_line` gives it "Today" rather than "Day 1 of 1".
    """
    total = total_days_of(event)
    if _as_date(_field(event, "start_date")) is None or total == 1:
        return "\U0001f3c1 Finished"
    return f"\U0001f3c1 Finished — {total} days"


def render_day(
    event: Any,
    *,
    today: dt.date,
    check: Any = None,
    streams: Iterable[Any] = (),
    now: dt.datetime | None = None,
    missed_after: dt.timedelta | None = None,
) -> str:
    """The event's post: this competition is on today, and here is where.

    **One post per event, not one per day.** A three-day championship used to put
    three messages in the channel, each showing one day and forgetting the two
    before it. This is the one message, edited as the run goes on: the counter
    moves, today's broadcast takes the headline, and the days already run stay
    underneath as replays. `publish.update_day` decides what that edit costs a
    reader - silent for a new part, a re-send for a new day or a stream going
    live.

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
    and `streams` is **every** stored `event_streams` row for the event, not just
    today's - the days already run are only in the table, because the check's
    output file is overwritten every morning.

    For today the check replaces the rows rather than joining them: both describe
    the same day, the check looked more recently, and printing both invites the
    reader to pick the wrong one. A check with nothing to say - `none_found`,
    `too_early`, `unreachable` - falls back to what is stored.

    **Every link is dated before any of it is printed** (`links_by_day`). A check
    that hands back yesterday's broadcast alongside today's no longer wins the
    headline with it: yesterday's drops to the replay section where it is
    correct, and the reader is not sent to a recording that ended last night
    under the words "Watch live".

    **The name is the link to the source page and there is no `Source` line.**
    The roundups have always done it this way, and on a post that carries an
    archive of every day already run the foot of the message is worth more than
    the heading is. `publish._preview_url` already asked Telegram to preview
    that same URL, so the two now say one thing rather than two.

    **And it carries the boat** (`_towboat_lines`), which the announcement does
    not: months out it is routinely still `To Be Advised`, and on the morning of
    it is settled and it is what decides the shape of the wave.

    `note` is deliberately absent, for the same reason `render_event` drops
    `notes`: it is the agent's prose for the operator, routinely several hundred
    characters of why a page could not be read, and it is not channel copy.

    **Nothing here is a function of the clock.** `now` reaches `phase_of_day`
    and nothing else, and the two phases that depend on it print no copy - so
    the body changes when the *probe* learns something and at no other time.
    That is load-bearing, not an accident: `publish.update_day` re-sends a post
    whose `content_hash` has moved and the ticker renders every event every
    quarter of an hour, so a live countdown ("starts in 43 minutes") would
    rewrite the post forever. Start times are absent for a second reason as
    well - they came off a schedule somebody published, and the Chinese Taipei
    day-3 broadcast was still `upcoming` four hours after the one this post had
    been printing (`LIFECYCLE_HEADLINES`).

    **Once the run is over this is not the post any more.** `run_is_over` says
    when, and `render_final` takes over: the counter and the headline are both
    about today, and a finished competition has no today. Branching here rather
    than at the callers is what makes that transition cost nothing - it is a
    change of body like any other, so `update_day` notices it through
    `content_hash` and edits the message in place, and nobody is notified about a
    competition that has already happened.
    """
    if run_is_over(event, today=today, streams=streams, now=now):
        return render_final(event, streams=streams, check=check)

    zone = zone_of(event)
    rows = _rows_by_day(streams)

    status = str(_field(check, "stream_status") or "") if check is not None else ""
    buckets = (
        links_by_day(check, event=event, zone=zone, today=today)
        if status in POSTABLE_STATUSES
        else {}
    )

    today_rows = rows.get(today, [])
    phase = phase_of_day(today_rows, now=now, missed_after=missed_after)
    # Keyed by URL so each part of the day can be labelled from its own row:
    # `record_check` stores a row per broadcast, and the one on air is not the
    # one that ended at 15:37.
    by_url = {
        str(_field(row, "url")): row for row in today_rows if _field(row, "url")
    }
    links = (
        _stream_links(
            buckets.get(today, []),
            phase=phase,
            rows=by_url,
            now=now,
            missed_after=missed_after,
        )
        if status in POSTABLE_STATUSES
        else []
    )
    # This morning's check, or failing that whatever an earlier one stored. Both
    # are `event_stream` URLs - `record_check` refuses to put anything else in
    # the column - so the two agree about what a line in this section is.
    section = links or _stored_lines(
        today_rows, now=now, missed_after=missed_after
    )
    # None for `scheduled` and `starting_soon`, which is the whole of the copy
    # for those phases: the links stand on their own until the probe has
    # something to say (`LIFECYCLE_HEADLINES`).
    headline = LIFECYCLE_HEADLINES.get(phase)

    head = [
        _title(event, "\U0001f3c4", source=True),
        "",
        _day_line(event, today),
        *_event_lines(event, categories=False, split_place=True),
        *_towboat_lines(event),
        *_roster_lines(event),
        *_results_day_line(event, today),
    ]
    # No links, no section - not a headline over nothing. A day the check could
    # not resolve says so by having nothing to show, which is the honest shape:
    # every alternative on offer was a promise about a stream nobody had found.
    #
    # A day whose every broadcast was stood up arrives here empty for the same
    # reason and takes the same shape (`is_missed`). It is the one case where
    # the section *shrinks* as the day goes on, and it should: the post carried
    # links while they were still plausible and stops carrying them once they
    # demonstrably lead nowhere.
    if section:
        head.append("")
        if headline:
            head.append(headline)
        head.extend(f"▶️ {line}" for line in section)

    # Days that have already run, oldest first, so the archive reads forwards.
    # Days *ahead* of today are deliberately absent: a day-2 broadcast scheduled
    # while day 1 is on air is tomorrow's headline, not today's footnote.
    past = sorted(day for day in set(rows) | set(buckets) if day < today)
    earlier = {
        day: _broadcasts_of(buckets.get(day, []), rows.get(day, [])) for day in past
    }
    earlier = {day: found for day, found in earlier.items() if found}

    # No `Source` line: the heading is the link now, which is a line this post
    # would rather spend on the archive.
    return _fit(head, event, earlier, [])


def render_final(
    event: Any, *, streams: Iterable[Any] = (), check: Any = None
) -> str:
    """The event's post once it is over: what ran, and where to watch it back.

    The same message, edited one last time. `render_day` moved it through the run
    - the counter, today's broadcast in the headline, the days already gone
    underneath - and all three are answers to "what is on today", which is not
    the question a reader has about a competition that finished last week.

    So the counter becomes `🏁 Finished — 3 days`, and the headline section goes
    entirely. `🔴 LIVE NOW` is a statement about a broadcast in progress, and
    `✅ Finished — replay available` is redundant beside a list that is nothing
    but replays.

    In their place, **every day of the run**, day 1 first - not only the days that
    happened to be past on the final tick, which is what `EARLIER_DAYS` meant. A
    day nobody found a stream for is listed too, as `no stream found`: a reader
    counting three days and finding two lines cannot tell a gap in the coverage
    from a gap in the list.

    **Unless no day has one, and then the section goes as well.** That reasoning
    is about a gap in a list, and a run nobody carried has no list for anything
    to be missing from - only a heading over the same three words repeated. The
    running post has always said nothing about a day it found nothing for, and
    this is the same silence held to the end.

    The description above it is the announcement's, unchanged, because a post
    somebody opens from a search months later still has to say what the
    competition was. The start list and the judging panel stay for the same
    reason - by then they are near enough the results - and registration is
    absent, as it is in every day-of post.

    The heading link and the towboat line come across from `render_day`
    unchanged, and they have to: this is the same Telegram message one edit
    later, and a post that reshaped itself at the end of the run would tell a
    reader who had it open that something had happened.

    `check` is still read, and still only for its links: a broadcast the morning's
    check found and nothing stored is a real recording, and `_broadcasts_of`
    merges the two sources the way the archive section always has. Its *status* is
    not read at all - it is a forecast, and there is nothing left to forecast.

    **There is no `now`, and the absence is the point.** It matters as much as
    the fixed copy inside each phase does in `render_day`, and for the same
    reason: the ticker renders every event every quarter of an hour, so a final
    post whose text moved would be rewritten forever. Whether an event has
    *reached* this post is a question about the clock (`run_is_over`); what the
    post says, once it has, is not. It does not move again.
    """
    zone = zone_of(event)
    last = _as_date(_field(event, "end_date")) or _as_date(_field(event, "start_date"))
    rows = _rows_by_day(streams)

    status = str(_field(check, "stream_status") or "") if check is not None else ""
    # Undatable links file under the last day rather than under `today`: there is
    # no today, and the run's final day is the least wrong home for a link whose
    # own evidence never said which day it belonged to.
    buckets = (
        links_by_day(check, event=event, zone=zone, today=last)
        if status in POSTABLE_STATUSES and last is not None
        else {}
    )

    total = total_days_of(event)
    days = [day_date_of(event, number) for number in range(1, total + 1)]
    days = [day for day in days if day is not None]
    if not days:
        # No `start_date` to count from, so the shape of the run is unknown and
        # the only days that exist are the ones something was found on.
        days = sorted(set(rows) | set(buckets))

    found = {
        day: archived(_broadcasts_of(buckets.get(day, []), rows.get(day, [])))
        for day in days
    }

    head = [
        _title(event, "\U0001f3c4", source=True),
        "",
        _finished_line(event),
        *_event_lines(event, categories=False, split_place=True),
        *_towboat_lines(event),
        *_roster_lines(event),
        *_podium_lines(event),
    ]
    numbered = len(days) > 1
    if not numbered or not any(found.values()):
        # Nothing was found on any day of the run, so there is no list to keep
        # honest and the section is a heading over nothing but the words "no
        # stream found", once per day. A competition nobody carried says so by
        # having no replay section at all, exactly as the running post does.
        #
        # A one-day competition takes the same branch whether or not it was
        # streamed: its section is one line, so there is never a list for a
        # missing day to leave a gap in.
        found = {day: broadcasts for day, broadcasts in found.items() if broadcasts}
    return _fit(
        head,
        event,
        found,
        [],
        heading=ALL_DAYS if numbered else ONE_DAY_REPLAY,
        numbered=numbered,
    )


def _fit(
    head: Sequence[str],
    event: Any,
    earlier: Mapping[dt.date, Sequence[Any]],
    tail: Sequence[str],
    *,
    heading: str = EARLIER_DAYS,
    numbered: bool = True,
) -> str:
    """The post, inside Telegram's limit, giving up the least useful part first.

    A run long enough to overrun is a run whose oldest days matter least, so the
    archive is what gives: first every day drops to its opening part, then the
    oldest days collapse into a count. Today's section is never touched, and
    nothing is ever dropped silently - a reader is told how many days are not
    listed, which is the same bargain `_pack` strikes for the roundups.
    """
    def assemble(lines: Sequence[str]) -> str:
        return "\n".join([*head, *(["", heading] if lines else []), *lines, *tail])

    days = list(earlier)
    for every_part in (True, False):
        lines = [
            _earlier_line(
                event, day, earlier[day], every_part=every_part, numbered=numbered
            )
            for day in days
        ]
        body = assemble(lines)
        if message_length(body) <= MAX_MESSAGE_CHARS:
            return body

    for dropped in range(1, len(days) + 1):
        kept = days[dropped:]
        lines = [
            f"▶️ … and {dropped} earlier day" + ("" if dropped == 1 else "s"),
            *(
                _earlier_line(
                    event, day, earlier[day], every_part=False, numbered=numbered
                )
                for day in kept
            ),
        ]
        body = assemble(lines)
        if message_length(body) <= MAX_MESSAGE_CHARS:
            return body

    # Nothing left to give up: the description itself is over the limit, which no
    # real event produces (`test_every_day_of_a_real_event_fits_telegrams_limit`).
    return assemble([])


#: Heads the chapter list. The stopwatch, not the film reel `EARLIER_DAYS`
#: takes: this is about where in a broadcast to land, not which one to open.
CHAPTERS = "⏱ <b>Chapters</b>"


def stamp(seconds: float) -> str:
    """`H:MM:SS`. Hours are never zero-padded; these are long broadcasts."""
    whole = int(seconds)
    return f"{whole // 3600}:{whole // 60 % 60:02d}:{whole % 60:02d}"


def watch_url(stream: Any, timecode: Any) -> str | None:
    """The broadcast's URL wound to this chapter, or None if it has no URL.

    `&t=` on a `watch?v=` URL and `?t=` on the `/live/` and `youtu.be` shapes,
    which is the whole of the difference. YouTube accepts a bare integer on all
    three.
    """
    url = str(_field(stream, "url") or "")
    if not url:
        return None
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}t={int(_field(timecode, 'offset_seconds') or 0)}"


def _chapter_line(stream: Any, timecode: Any) -> str:
    """One chapter: the stamp as the link, the label, and the rider if known."""
    at = stamp(int(_field(timecode, "offset_seconds") or 0))
    label = escape(str(_field(timecode, "label") or "").strip())
    url = watch_url(stream, timecode)
    head = _link(url, at) if url else at

    rider = _field(timecode, "rider")
    tail = f" — {escape(str(rider).strip())}" if rider and str(rider).strip() else ""
    return f"{head} {label}{tail}"


def render_timecodes(
    event: Any,
    stream: Any,
    timecodes: Sequence[Any],
    *,
    part_budget: int = MAX_MESSAGE_CHARS,
) -> list[str]:
    """One broadcast's chapters as channel copy - one body per message.

    Sent as a comment under the event's post, so the heading names the day
    rather than the competition: the message a reader is looking at is already
    attached to the one that says which competition this is.

    Splitting reuses `_pack`, the roundups' bargain: a broadcast with enough
    chapters to overrun becomes two messages rather than a truncated one. A
    real run measures about a tenth of the budget, so it is insurance.
    """
    if not timecodes:
        return []

    day = _field(stream, "day_number") or 1
    total = total_days_of(event)
    where = "Broadcast" if total == 1 else f"Day {day} of {total}"

    blocks = [(_chapter_line(stream, timecode), 1) for timecode in timecodes]
    parts = _pack(blocks, part_budget - DIGEST_HEADER_ALLOWANCE)

    rendered = []
    for index, (lines, _) in enumerate(parts, start=1):
        title = f"{CHAPTERS} · {where}"
        if len(parts) > 1:
            title += f" ({index}/{len(parts)})"
        rendered.append("\n\n".join([title, "\n".join(lines)]))
    return rendered


def content_hash(text: str) -> str:
    """Stable fingerprint of a rendered post, stored on the row.

    Lets a later pass ask "has this event's post changed since we published it?"
    without keeping a second copy of the text to diff against.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
