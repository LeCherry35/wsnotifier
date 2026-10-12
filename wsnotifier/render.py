"""Events -> channel posts, as Telegram HTML. Presentation only: no HTTP, no DB.

Takes an Event row or a plain dict in the skill's schema shape (`_field`). Copy
is English; a name or broadcast title in another language is printed as written
with its English (`name_en`, `title_en`) in brackets.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import zoneinfo
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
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

#: 🌍 instead of 🏆 on the level line, and after the flag in the weekly roundup.
GLOBAL_LEVELS = frozenset({"international", "world"})
GLOBE = "\U0001f30d"
CUP = "\U0001f3c6"

#: An unsettled date always carries its caveat.
CONFIDENCE_SUFFIX = {
    "confirmed": "",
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
    if last is None or last <= first:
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
    """Venue, city, country - whichever exist, most specific first."""
    parts = [_field(event, "venue"), _field(event, "city"), _field(event, "country")]
    return ", ".join(escape(str(part)) for part in parts if part)


def _region(event: Any) -> str:
    """Country, city - widest first."""
    parts = [_field(event, "country"), _field(event, "city")]
    return ", ".join(escape(str(part)) for part in parts if part)


def _venue(event: Any) -> str:
    venue = _field(event, "venue")
    return escape(str(venue)) if venue else ""


def _billing(event: Any) -> str:
    """Level · sanctioning body (or organizer)."""
    level = _field(event, "level")
    label = LEVEL_LABELS.get(str(level), str(level or "")).strip()
    body = _field(event, "sanctioning_body") or _field(event, "organizer")
    if label and body:
        return f"{escape(label)} · {escape(str(body))}"
    return escape(label) if label else escape(str(body or ""))


def _is_global(event: Any) -> bool:
    return str(_field(event, "level")) in GLOBAL_LEVELS


def _level_icon(event: Any) -> str:
    return GLOBE if _is_global(event) else CUP


def _with_english(text: str, english: Any) -> str:
    """` (english)` after already-escaped `text`, unless it is empty or the same."""
    english = str(english or "").strip()
    return f" ({escape(english)})" if english and english != text else ""


def _name_label(event: Any, *, bold: bool = False) -> str:
    """The escaped name, bold if asked, with `name_en` in brackets."""
    name = str(_field(event, "name") or "").strip()
    if not name:
        raise ValueError("cannot render an event with no name")
    label = f"<b>{escape(name)}</b>" if bold else escape(name)
    return label + _with_english(name, _field(event, "name_en"))


def _title(event: Any, emoji: str, *, source: bool = False) -> str:
    """The heading. With `source`, the name links to the event's source page."""
    label = _name_label(event, bold=True)
    source_url = _field(event, "source_url") if source else None
    if source_url:
        label = f'<a href="{escape(str(source_url))}">{label}</a>'
    return f"{emoji} {label}"


def utc_offset_label(event: Any, day: dt.date | None) -> str:
    """The venue's clock against UTC on `day`: `UTC+8`, `UTC-7`, `UTC+5:30`.

    Empty for an event with no stored timezone, rather than a `UTC+0` nobody
    checked. Read at midday, so a run across a clock change says each day's own.
    """
    name = str(_field(event, "timezone") or "").strip()
    if not name or day is None:
        return ""
    try:
        zone = zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return ""
    offset = dt.datetime.combine(day, dt.time(12), tzinfo=zone).utcoffset()
    if offset is None:
        return ""
    minutes = int(offset.total_seconds() // 60)
    hours, rest = divmod(abs(minutes), 60)
    sign = "-" if minutes < 0 else "+"
    return f"UTC{sign}{hours}" + (f":{rest:02d}" if rest else "")


def _event_lines(
    event: Any,
    *,
    categories: bool = True,
    split_place: bool = False,
    settled: bool = False,
    offset_on: dt.date | None = None,
) -> list[str]:
    """Dates, place, level and divisions - the description every post shares.

    `split_place` (day-of and final posts) puts the country's flag before
    country, city and gives the venue its own line. `settled` (the same posts)
    drops the date's caveat: a run that has started is no longer tentative,
    whatever `date_confidence` was left at. `offset_on` (the same posts again)
    ends the place line with the venue's UTC offset on that day.
    """
    lines = []

    dates = format_dates(_field(event, "start_date"), _field(event, "end_date"))
    if dates:
        suffix = "" if settled else CONFIDENCE_SUFFIX.get(
            str(_field(event, "date_confidence")), ""
        )
        lines.append(f"\U0001f4c5 {dates}{suffix}")

    if split_place:
        region = _region(event)
        if region:
            icon = country_flag(_field(event, "country")) or "\U0001f4cd"
            offset = utc_offset_label(event, offset_on)
            lines.append(f"{icon} {region}" + (f" · {offset}" if offset else ""))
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
    """`🚤 boats` - day-of and final posts only; months out it is usually unknown."""
    boats = _field(event, "towboats") or []
    if not boats:
        return []
    return ["🚤 " + ", ".join(escape(str(boat)) for boat in boats)]


# --- links ----------------------------------------------------------------


def _registration_line(event: Any) -> list[str]:
    registration_url = _field(event, "registration_url")
    if not registration_url:
        return []
    line = f"\U0001f3ab {_link(str(registration_url), 'Registration')}"
    deadline = _as_date(_field(event, "registration_deadline"))
    if deadline:
        line += f" — closes {_day(deadline)}"
    return [line]


def _count(value: Any, singular: str, plural: str) -> str | None:
    """`68 riders`, `1 rider`; None for a missing or non-positive count."""
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return f"{value} {singular if value == 1 else plural}"


def _entry_count(event: Any) -> str:
    """` — 68 riders, 6 countries` on the start-list line; both halves or neither."""
    riders = _count(_field(event, "iwwf_ea_riders"), "rider", "riders")
    countries = _count(_field(event, "iwwf_ea_countries"), "country", "countries")
    if not riders or not countries:
        return ""
    return f" — {riders}, {countries}"


def _roster_lines(event: Any) -> list[str]:
    """Start list, judges and full results, whichever exist.

    An IWWF code (`iwwfea`, pure address functions) beats the stored
    `participants_url`; a stored `judges_url` beats the code's.
    """
    lines = []
    code = str(_field(event, "iwwf_ea_code") or "").strip()

    participants_url = iwwfea.startlist_url(code) if code else _field(
        event, "participants_url"
    )
    if participants_url:
        label = f"{_link(str(participants_url), 'Start list')}{_entry_count(event)}"
        lines.append(f"\U0001f4cb {label}")

    judges_url = _field(event, "judges_url") or (iwwfea.judges_url(code) if code else None)
    if judges_url:
        lines.append(f"⚖️ {_link(str(judges_url), 'Judges')}")

    if code and _field(event, "iwwf_ea_results_at"):
        lines.append(f"🥇 {_link(iwwfea.results_url(code), 'Full results')}")
    elif _field(event, "results_url"):
        lines.append(f"🥇 {_link(str(_field(event, 'results_url')), 'Full results')}")

    return lines


def _results_day_line(event: Any, today: dt.date) -> list[str]:
    """`📊 Current results` from day 2 on, for an event with an IWWF code.

    Not "Day N results": the timetable it links holds whatever has been ridden
    so far, today's heats included.
    """
    code = str(_field(event, "iwwf_ea_code") or "").strip()
    if not code or _as_date(_field(event, "start_date")) is None:
        return []
    number = day_number_of(event, today)
    if number < 2 or number > total_days_of(event):
        return []
    return [f"\U0001f4ca {_link(iwwfea.timetable_url(code), 'Current results')}"]


PODIUMS = "\U0001f3c6 <b>Podiums</b>"
#: Only headline divisions get a podium; the rest are behind `Full results`.
#: IWWF says `Open` and `Pro`, CWSA spells it `Professional`.
PODIUM_DIVISIONS = re.compile(r"\b(Open|Pro(fessional)?)\b", re.I)
MEDALS = {1: "\U0001f947", 2: "\U0001f948", 3: "\U0001f949"}


def _podium_lines(event: Any, banned: frozenset[str] = frozenset()) -> list[str]:
    """Each `PODIUM_DIVISIONS` final, a blank line between; a tie shares a medal.

    A rider from a `banned` country keeps the line and gets the neutral flag.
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
            flag = ioc_flag(placing.get("country"), banned)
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


def _source_lines(event: Any) -> list[str]:
    """`Source` at the foot - the announcement's; other posts link the heading."""
    source_url = _field(event, "source_url")
    if not source_url:
        return []
    return ["", _link(str(source_url), "Source")]


def render_event(event: Any) -> str:
    """The announcement: description, registration, source. No stream, no notes."""
    return "\n".join(
        [
            _title(event, "\U0001f3c4"),
            "",
            *_event_lines(event),
            *_registration_line(event),
            *_source_lines(event),
        ]
    )


# --- the roundups ---------------------------------------------------------

DIGEST_TITLE = "\U0001f3c4 <b>Coming up: next {window}</b>"
WEEK_TITLE = "\U0001f3c4 <b>This week: {window}</b>"

#: Marks an event that started before the window opened.
ALREADY_RUNNING = " (already running)"

#: Budget reserved for the title line, in UTF-16 units.
DIGEST_HEADER_ALLOWANCE = 96

DIGEST_UNDATED = "Dates to be confirmed"

#: Indent for a monthly entry's lines after the first.
ENTRY_INDENT = "   "


def _digest_date_key(event: Any) -> str:
    """The date an entry leads with, caveat included."""
    dates = format_dates(_field(event, "start_date"), _field(event, "end_date"))
    if not dates:
        return ""
    return dates + CONFIDENCE_SUFFIX.get(str(_field(event, "date_confidence")), "")


def _digest_sort_key(event: Any) -> tuple[dt.date, str, str]:
    """Soonest first; same start → shorter range first; then by name."""
    start = _as_date(_field(event, "start_date")) or dt.date.max
    return (start, _digest_date_key(event), str(_field(event, "name") or ""))


def _entry_head(event: Any, mark: str, *, globe: bool = False) -> str:
    """` • date[mark] — flag[🌍] linked name`: the first line of every entry."""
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
    """Body · level - `_billing` reversed."""
    body = _field(event, "sanctioning_body") or _field(event, "organizer")
    level = _field(event, "level")
    rank = LEVEL_LABELS.get(str(level), str(level or "")).strip()
    return " · ".join(escape(str(part)) for part in (body, rank) if part)


def render_digest_entry(event: Any, *, mark: str = "") -> str:
    """Monthly entry: head with body and level; country, city; venue; Register."""
    head = _entry_head(event, mark)
    rank = _organizer_and_rank(event)
    lines = [f"{head} — {_level_icon(event)} {rank}" if rank else head]
    lines.extend(
        f"{ENTRY_INDENT}{text}" for text in (_region(event), _venue(event)) if text
    )
    registration_url = _field(event, "registration_url")
    if registration_url:
        lines.append(f"{ENTRY_INDENT}{_link(str(registration_url), 'Register')}")
    return "\n".join(lines)


def render_week_entry(event: Any, *, mark: str = "") -> str:
    """Weekly entry: the head line alone, with 🌍 for a global event."""
    return _entry_head(event, mark, globe=True)


def _pack(
    blocks: list[tuple[str, int]], budget: int, *, gap: int = 1
) -> list[tuple[list[str], int]]:
    """Whole blocks into as few messages as fit, in order; never splits a block.

    `gap` is the newlines between blocks and counts against `budget`.
    """
    parts: list[tuple[list[str], int]] = []
    current: list[str] = []
    used = count = 0

    for text, members in blocks:
        size = message_length(text)
        if size > budget:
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
    mark: Callable[[Any], str],
    entry: Callable[..., str],
    gap: int,
) -> list[str]:
    """A window of events as few messages as fit; no events → no messages."""
    blocks = [
        (entry(event, mark=mark(event)), 1)
        for event in sorted(events, key=_digest_sort_key)
    ]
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


def _running_before(day: dt.date) -> Callable[[Any], str]:
    def mark(event: Any) -> str:
        start = _as_date(_field(event, "start_date"))
        return ALREADY_RUNNING if start is not None and start < day else ""

    return mark


def render_digest(
    events: Iterable[Any],
    *,
    days: int,
    today: dt.date,
    part_budget: int = MAX_MESSAGE_CHARS,
) -> list[str]:
    """Everything on the water in the next `days` from `today`, with registration."""
    return _grouped_post(
        events,
        template=DIGEST_TITLE,
        window=f"{days} day" if days == 1 else f"{days} days",
        part_budget=part_budget,
        mark=_running_before(today),
        entry=render_digest_entry,
        gap=2,
    )


def render_week(
    events: Iterable[Any], *, monday: dt.date, part_budget: int = MAX_MESSAGE_CHARS
) -> list[str]:
    """Everything on the water Monday to Sunday, one line each."""
    return _grouped_post(
        events,
        template=WEEK_TITLE,
        window=format_dates(monday, monday + dt.timedelta(days=6)),
        part_budget=part_budget,
        mark=_running_before(monday),
        entry=render_week_entry,
        gap=1,
    )


# --- dates and days -------------------------------------------------------


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def as_instant(value: Any) -> dt.datetime | None:
    """A datetime or ISO string as a UTC instant. A naive time is refused, not guessed."""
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


def link_start(link: Any) -> dt.datetime | None:
    """When this link's or row's broadcast starts, as a UTC instant."""
    return as_instant(_field(link, "starts_at"))


def link_started(link: Any) -> dt.datetime | None:
    """When this link's or row's broadcast actually began, if YouTube has said."""
    return as_instant(_field(link, "started_at"))


def zone_of(event: Any) -> dt.tzinfo:
    """The venue's timezone, or UTC if unset or unknown.

    A broadcast belongs to the day it starts on at the venue, because the run's
    dates are the venue's.
    """
    name = str(_field(event, "timezone") or "").strip()
    if not name:
        return dt.timezone.utc
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return dt.timezone.utc


def total_days_of(event: Any) -> int:
    """How many days the competition runs; at least one."""
    start = _as_date(_field(event, "start_date"))
    if start is None:
        return 1
    end = max(_as_date(_field(event, "end_date")) or start, start)
    return (end - start).days + 1


def day_number_of(event: Any, day: dt.date) -> int:
    """Which day of the run `day` is, 1-based and unclamped."""
    start = _as_date(_field(event, "start_date"))
    if start is None:
        return 1
    return (day - start).days + 1


def day_date_of(event: Any, day_number: int) -> dt.date | None:
    """The date of a day number; the inverse of `day_number_of`."""
    start = _as_date(_field(event, "start_date"))
    if start is None:
        return None
    return start + dt.timedelta(days=day_number - 1)


def _last_day(event: Any) -> dt.date | None:
    return _as_date(_field(event, "end_date")) or _as_date(_field(event, "start_date"))


# --- the livestream check's links -----------------------------------------

#: Check statuses whose links reach a post. A whitelist: a new status stays out
#: of the channel until someone decides otherwise.
POSTABLE_STATUSES = ("confirmed", "scheduled", "likely")

#: Link kinds, best answer to "where do I watch" first.
LINK_KINDS = ("event_stream", "channel", "announcement")

#: A link's text when nothing named the broadcast.
DEFAULT_LINK_LABEL = "Watch"

_NO_START = dt.datetime.max.replace(tzinfo=dt.timezone.utc)

Start = Callable[[Any], "dt.datetime | None"]


def is_channel_alias(url: str) -> bool:
    """A URL that resolves to whatever a channel is showing now (`/@handle/live`).

    Right on the day and wrong by tomorrow; `/live/<video-id>` is permanent.
    """
    return urlparse(url).path.rstrip("/").rsplit("/", 1)[-1].casefold() == "live"


def stream_link_order(link: Any, start: Start = link_start) -> tuple[int, dt.datetime]:
    """Sort key: permanent URLs before aliases, then earliest start, unknown last."""
    url = str(_field(link, "url") or "")
    return (1 if is_channel_alias(url) else 0, start(link) or _NO_START)


def links_of_kind(check: Any, kind: str) -> list[Any]:
    """This check's links of one kind, in `stream_link_order`."""
    links = _field(check, "links") or []
    return sorted(
        (link for link in links if _field(link, "kind") == kind), key=stream_link_order
    )


#: `Day 2`, `DAY 02` in a broadcast's title or label - nothing looser.
_LABELLED_DAY = re.compile(r"(?<![\w-])day\s*0*(\d{1,2})\b", re.IGNORECASE)


def labelled_day(link: Any) -> int | None:
    """The day number the link's title or label names, or None."""
    for key in ("title", "label"):
        match = _LABELLED_DAY.search(str(_field(link, key) or ""))
        if match:
            return int(match.group(1))
    return None


def link_number(link: Any, *, event: Any) -> int | None:
    """The check's `day_number` for this link, if it falls inside the run."""
    number = _field(link, "day_number")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    return number if 1 <= number <= total_days_of(event) else None


#: One broadcast that has aired, as `(the N its title names, the day of the run
#: it aired on)`. See `anchors_of`.
Anchor = tuple[int, int]


def anchors_of(broadcasts: Iterable[Any], *, event: Any, zone: dt.tzinfo) -> list[Anchor]:
    """The broadcasts that say how this run's titles count its days.

    A broadcaster's `Day 1` is its first day on air, which is the run's first
    date only when every day is streamed: the 2026 IWWF Worlds opened on 9
    October and `Day 1` went out on the 12th, and CWSA's `DAY1`-`DAY4` covered
    days 2-5 of five. A broadcast that has actually started and is titled
    `Day N` states the difference, and `anchored_day` applies it to the ones
    that have not aired yet.
    """
    found = []
    for item in broadcasts:
        started = link_started(item)
        label = labelled_day(item)
        if started is None or label is None:
            continue
        found.append((label, day_number_of(event, started.astimezone(zone).date())))
    return found


def anchored_day(link: Any, *, event: Any, anchors: Sequence[Anchor]) -> dt.date | None:
    """The day a `Day N` title means, counted from a broadcast that has aired.

    From the anchor whose own N is nearest, so a rest day in the middle of a run
    moves only the days after it. None without a `Day N` or without an anchor.
    """
    label = labelled_day(link)
    if label is None or not anchors:
        return None
    near_label, near_day = min(anchors, key=lambda a: (abs(a[0] - label), a[0]))
    return day_date_of(event, label + (near_day - near_label))


def link_day(
    link: Any,
    *,
    event: Any,
    zone: dt.tzinfo,
    trust_start: bool = True,
    anchors: Sequence[Anchor] = (),
) -> dt.date | None:
    """The day of the run a link's broadcast belongs to, or None.

    In order: when it actually began (`started_at`, a fact nothing outranks);
    `starts_at` at the venue; a `Day N` counted from a sibling that has aired
    (`anchored_day`); the check's `day_number`; a `Day N` counted from the
    run's first date. A timestamp beats a title: it is the calendar, the title
    is a schedule - unless `trust_start` is False, because
    `streams.placeholder_starts` judged that clock a placeholder (YouTube's
    batch-scheduled premieres carry one).
    """
    started = link_started(link)
    if started is not None:
        return started.astimezone(zone).date()
    moment = link_start(link) if trust_start else None
    if moment is not None:
        return moment.astimezone(zone).date()
    anchored = anchored_day(link, event=event, anchors=anchors)
    if anchored is not None:
        return anchored
    number = link_number(link, event=event)
    if number is None:
        number = labelled_day(link)
    return day_date_of(event, number) if number is not None else None


def links_by_day(
    check: Any,
    *,
    event: Any,
    zone: dt.tzinfo,
    today: dt.date,
    distrusted: Collection[str] = frozenset(),
    anchors: Sequence[Anchor] = (),
) -> dict[dt.date, list[Any]]:
    """The check's `event_stream` links by the day each belongs to.

    Undatable links go under `today`. An alias is dropped from a day that also
    has a permanent URL. `distrusted` names the URLs whose `starts_at` must not
    date them (`streams.placeholder_starts`); `anchors` are the run's
    broadcasts that have aired (`anchors_of`).
    """
    buckets: dict[dt.date, list[Any]] = {}
    for link in links_of_kind(check, "event_stream"):
        trust = str(_field(link, "url") or "") not in distrusted
        found = link_day(
            link, event=event, zone=zone, trust_start=trust, anchors=anchors
        )
        buckets.setdefault(found or today, []).append(link)
    for day, links in buckets.items():
        permanent = [
            link for link in links if not is_channel_alias(str(_field(link, "url") or ""))
        ]
        buckets[day] = permanent or links
    return buckets


def best_stream_link(check: Any, kinds: Sequence[str] = LINK_KINDS) -> Any | None:
    """The first link of the first kind present - for the operator's run summary."""
    for kind in kinds:
        group = links_of_kind(check, kind)
        if group:
            return group[0]
    return None


# --- one day's broadcasts: parts and mirrors -------------------------------

#: Two starts this close are one broadcast in two places (a mirror); further
#: apart they are parts of the day. Real restarts are 40+ minutes apart.
PARALLEL_WINDOW = dt.timedelta(minutes=15)

#: A mirror's link text: `feed 2`, `feed 3`.
FEED = "feed"
MAX_ALTERNATES = 3

#: Most lines today's section prints.
MAX_STREAM_LINKS = 6


def runs_alongside(first: dt.datetime | None, second: dt.datetime | None) -> bool:
    """Do two broadcasts start within `PARALLEL_WINDOW`? Unknown starts: no."""
    if first is None or second is None:
        return False
    return abs(first - second) <= PARALLEL_WINDOW


def split_feeds(
    broadcasts: Sequence[Any], start: Start = link_start
) -> tuple[list[Any], list[Any]]:
    """(the day's parts, its mirrors), from broadcasts in `stream_link_order`.

    Greedy: each broadcast joins the first feed whose last member it does not
    start alongside. The first feed is the day; the rest are mirrors.
    """
    chains: list[list[Any]] = []
    for item in broadcasts:
        for chain in chains:
            if not runs_alongside(start(chain[-1]), start(item)):
                chain.append(item)
                break
        else:
            chains.append([item])
    main = chains[0] if chains else []
    return main, [item for chain in chains[1:] for item in chain]


def _unique(items: Iterable[Any]) -> list[Any]:
    """Items with a URL, first of each URL kept."""
    seen: set[str] = set()
    found = []
    for item in items:
        url = str(_field(item, "url") or "").strip()
        if url and url not in seen:
            seen.add(url)
            found.append(item)
    return found


def _alternates(mirrors: Sequence[Any]) -> str:
    """` (feed 2, feed 3)` as links, or "" with no mirrors."""
    if not mirrors:
        return ""
    rendered = [
        _link(str(_field(item, "url")), f"{FEED} {position}")
        for position, item in enumerate(list(mirrors)[:MAX_ALTERNATES], start=2)
    ]
    return " (" + ", ".join(rendered) + ")"


def _title_label(row: Any) -> str:
    """`<a>title</a> (title_en)`, or `DEFAULT_LINK_LABEL` when it has no title."""
    url = str(_field(row, "url"))
    title = str(_field(row, "title") or "").strip()
    if title:
        return _link(url, title) + _with_english(title, _field(row, "title_en"))
    return _link(url, DEFAULT_LINK_LABEL)


#: The heading's claim, and the mark on the link it is made about.
LIVE_NOW = "\U0001f534 LIVE NOW"
LIVE_MARK = "\U0001f534"
STREAM_MARK = "▶️"

#: How recent the API's last "on air" must be for a post to repeat it.
#: `wsnotifier stream-times` asks every half hour, so one missed read still
#: leaves the claim standing and two take it down.
LIVE_FRESH = dt.timedelta(minutes=45)


def is_live(row: Any, now: dt.datetime) -> bool:
    """Is this broadcast on air, as far as anything can vouch for?

    Only on YouTube's own word (`live_seen_at`, stamped by
    `streams.sync_times` while the Data API says `live`), only while that word
    is recent, and never once the broadcast has an end. The old LIVE NOW rested
    on a watch-page probe a bot-walled host could not make, said it nine hours
    late and kept saying it after the stream was over. This one goes quiet when
    the reads stop: no key, no quota or no network is no claim.
    """
    seen = as_instant(_field(row, "live_seen_at"))
    if seen is None or _field(row, "ended_at") is not None:
        return False
    return now - seen <= LIVE_FRESH


def _stream_links(today_rows: Sequence[Any], now: dt.datetime | None = None) -> list[str]:
    """Today's section: one line per part, mirrors as `(feed N)` on the first.

    Each line opens with `STREAM_MARK`, or `LIVE_MARK` for a part on air at
    `now` (`is_live`); without a `now` none is.
    """
    main, mirrors = split_feeds(_broadcasts_of(today_rows))
    return [
        (LIVE_MARK if now is not None and is_live(row, now) else STREAM_MARK)
        + " "
        + _title_label(row)
        + (_alternates(mirrors) if part == 1 else "")
        for part, row in enumerate(main[:MAX_STREAM_LINKS], start=1)
    ]


# --- the day-of post, and the record it becomes ---------------------------

EARLIER_DAYS = "\U0001f4fc <b>Earlier days</b>"
ALL_DAYS = "\U0001f4fc <b>All days</b>"
ONE_DAY_REPLAY = "\U0001f4fc <b>Replay</b>"
NO_STREAM = "no stream found"


def _day_line(event: Any, today: dt.date) -> str:
    """`▶️ Day 2 of 3`, `— final day` on the last, `Today` for a one-day event."""
    total = total_days_of(event)
    if _as_date(_field(event, "start_date")) is None or total == 1:
        return "▶️ Today"
    number = day_number_of(event, today)
    if number < 1 or number > total:
        return f"▶️ {total} days"
    if number == total:
        return f"▶️ Day {number} of {total} — final day"
    return f"▶️ Day {number} of {total}"


def _finished_line(event: Any) -> str:
    total = total_days_of(event)
    if _as_date(_field(event, "start_date")) is None or total == 1:
        return "\U0001f3c1 Finished"
    return f"\U0001f3c1 Finished — {total} days"


def _rows_by_day(streams: Iterable[Any]) -> dict[dt.date, list[Any]]:
    buckets: dict[dt.date, list[Any]] = {}
    for row in streams:
        day = _as_date(_field(row, "stream_day")) if row is not None else None
        if day is not None:
            buckets.setdefault(day, []).append(row)
    return buckets


def _broadcasts_of(rows: Sequence[Any]) -> list[Any]:
    """One day's distinct stored broadcasts, first part first."""
    return _unique(sorted(rows, key=stream_link_order))


def archived(broadcasts: Iterable[Any]) -> list[Any]:
    """Broadcasts worth linking once the run is over: not channel aliases."""
    return [b for b in broadcasts if not is_channel_alias(str(_field(b, "url") or ""))]


def _earlier_line(
    event: Any,
    day: dt.date,
    broadcasts: Sequence[Any],
    *,
    every_part: bool,
    numbered: bool = True,
) -> str:
    """`▶️ 12.10 — replay`, or `part 1 (feed 2), part 2`; `no stream found` if empty.

    Labelled by the date, not `Day N`: a broadcaster numbers its days from its
    first stream, so the video a `Day 4` of ours linked was titled `Day 1`
    (the 2026 IWWF Worlds, three familiarization days before it), and a date
    is the one label both counts agree on.

    Without `every_part` only the first part is kept, and no mirrors.
    """
    label = f"{day.day:02d}.{day.month:02d}"
    items, mirrors = split_feeds(list(broadcasts))
    if not every_part:
        items, mirrors = items[:1], []

    if not items:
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
        parts[0] += _alternates(mirrors)
        links = ", ".join(parts)
    return f"▶️ {escape(label)} — {links}" if numbered else f"▶️ {links}"


def run_is_over(event: Any, *, today: dt.date, now: dt.datetime | None = None) -> bool:
    """Has the venue's calendar passed the last day, with `today` at or past it?

    Or, on the last day, has iwwfed-ea.net published the combined results file
    (`iwwf_ea_results_at`)? That is the competition saying it is over, so the
    post turns final that evening rather than the next morning.

    Undated events never finish. `today` below the last day (a `--day` re-render)
    keeps the running post.
    """
    last = _last_day(event)
    if last is None or today < last:
        return False
    if _field(event, "iwwf_ea_results_at") is not None:
        return True
    return (now or _now()).astimezone(zone_of(event)).date() > last


def render_day(
    event: Any,
    *,
    today: dt.date,
    streams: Iterable[Any] = (),
    now: dt.datetime | None = None,
    banned: frozenset[str] = frozenset(),
) -> str:
    """The event's one post for its whole run, as it reads on `today`.

    Description, day counter, start list and judges; today's broadcasts by
    title; earlier days as replays. `streams` is every stored row of the event,
    and the only place its links come from. Once `run_is_over`, `render_final`
    instead.

    **Stored rows only.** The livestream check's output file used to replace
    today's rows. It knew nothing the table does not - `streams.record_check`
    stores every `event_stream` link it carries - but it kept a correction made
    to the table out of the post until the next morning's check overwrote it.
    That is how DAY3 and DAY4 stayed `feed 2` and `feed 3` of the 2026-10-07
    CWSA post after their rows had been moved to their own days.

    **`LIVE NOW` opens the first line while a broadcast is on air** (`is_live`),
    and that part's own line is marked. Whichever day the broadcast is filed
    under: one that began before midnight at the venue is still the event on
    air.

    `now` decides `run_is_over` and how recent an "on air" still counts; the
    rest of the body depends on the data, never on the clock, so the refresh
    edits a post only when something changed.
    """
    if run_is_over(event, today=today, now=now):
        return render_final(event, streams=streams, banned=banned)

    moment = now or _now()
    streams = list(streams)
    rows = _rows_by_day(streams)
    section = _stream_links(rows.get(today, []), moment)

    title = _title(event, "\U0001f3c4", source=True)
    if any(row is not None and is_live(row, moment) for row in streams):
        title = f"{LIVE_NOW} · {title}"

    head = [
        title,
        "",
        _day_line(event, today),
        *_event_lines(
            event, categories=False, split_place=True, settled=True, offset_on=today
        ),
        *_towboat_lines(event),
        *_roster_lines(event),
        *_results_day_line(event, today),
    ]
    if section:
        head.append("")
        head.extend(section)

    past = sorted(day for day in rows if day < today)
    earlier = {day: _broadcasts_of(rows[day]) for day in past}
    return _fit(head, event, {day: found for day, found in earlier.items() if found})


def render_final(
    event: Any,
    *,
    streams: Iterable[Any] = (),
    banned: frozenset[str] = frozenset(),
) -> str:
    """The post once the run is over: `🏁 Finished`, podiums, every day's replays.

    Every day is listed, `no stream found` included - unless no day has a
    broadcast, or the event ran one day, when only days with one are. Does not
    read the clock, so it never changes again on its own.
    """
    rows = _rows_by_day(streams)
    days = [day_date_of(event, n) for n in range(1, total_days_of(event) + 1)]
    days = [day for day in days if day is not None] or sorted(rows)
    found = {day: archived(_broadcasts_of(rows.get(day, []))) for day in days}

    head = [
        _title(event, "\U0001f3c4", source=True),
        "",
        _finished_line(event),
        *_event_lines(
            event,
            categories=False,
            split_place=True,
            settled=True,
            offset_on=_last_day(event),
        ),
        *_towboat_lines(event),
        *_roster_lines(event),
        *_podium_lines(event, banned),
    ]
    numbered = len(days) > 1
    if not numbered or not any(found.values()):
        found = {day: broadcasts for day, broadcasts in found.items() if broadcasts}
    return _fit(
        head,
        event,
        found,
        heading=ALL_DAYS if numbered else ONE_DAY_REPLAY,
        numbered=numbered,
    )


def _fit(
    head: Sequence[str],
    event: Any,
    earlier: Mapping[dt.date, Sequence[Any]],
    *,
    heading: str = EARLIER_DAYS,
    numbered: bool = True,
) -> str:
    """`head` plus the day archive, inside Telegram's limit.

    Gives up the archive first: every day to its first part, then the oldest
    days into `… and N earlier days`.
    """
    def assemble(lines: Sequence[str]) -> str:
        return "\n".join([*head, *(["", heading] if lines else []), *lines])

    def line(day: dt.date, every_part: bool) -> str:
        return _earlier_line(event, day, earlier[day], every_part=every_part, numbered=numbered)

    days = list(earlier)
    for every_part in (True, False):
        body = assemble([line(day, every_part) for day in days])
        if message_length(body) <= MAX_MESSAGE_CHARS:
            return body

    for dropped in range(1, len(days) + 1):
        body = assemble(
            [
                f"▶️ … and {dropped} earlier day" + ("" if dropped == 1 else "s"),
                *(line(day, False) for day in days[dropped:]),
            ]
        )
        if message_length(body) <= MAX_MESSAGE_CHARS:
            return body
    return assemble([])


# --- chapters -------------------------------------------------------------

CHAPTERS = "⏱ <b>Chapters</b>"


def stamp(seconds: float) -> str:
    """`H:MM:SS`, hours unpadded."""
    whole = int(seconds)
    return f"{whole // 3600}:{whole // 60 % 60:02d}:{whole % 60:02d}"


def watch_url(stream: Any, timecode: Any) -> str | None:
    """The broadcast's URL wound to this chapter (`t=`), or None without a URL."""
    url = str(_field(stream, "url") or "")
    if not url:
        return None
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}t={int(_field(timecode, 'offset_seconds') or 0)}"


def _chapter_line(stream: Any, timecode: Any) -> str:
    """The stamp as the link, the label, and ` — rider` if known."""
    at = stamp(int(_field(timecode, "offset_seconds") or 0))
    label = escape(str(_field(timecode, "label") or "").strip())
    url = watch_url(stream, timecode)
    head = _link(url, at) if url else at
    rider = str(_field(timecode, "rider") or "").strip()
    return f"{head} {label}" + (f" — {escape(rider)}" if rider else "")


def render_timecodes(
    event: Any,
    stream: Any,
    timecodes: Sequence[Any],
    *,
    part_budget: int = MAX_MESSAGE_CHARS,
) -> list[str]:
    """One broadcast's chapters, one body per message (split like the roundups)."""
    if not timecodes:
        return []

    day = _field(stream, "day_number") or 1
    total = total_days_of(event)
    where = "Broadcast" if total == 1 else f"Day {day} of {total}"

    parts = _pack(
        [(_chapter_line(stream, timecode), 1) for timecode in timecodes],
        part_budget - DIGEST_HEADER_ALLOWANCE,
    )
    rendered = []
    for index, (lines, _) in enumerate(parts, start=1):
        title = f"{CHAPTERS} · {where}"
        if len(parts) > 1:
            title += f" ({index}/{len(parts)})"
        rendered.append("\n\n".join([title, "\n".join(lines)]))
    return rendered


def content_hash(text: str) -> str:
    """SHA-256 of a rendered post, stored to tell whether it has changed."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
