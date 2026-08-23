"""Events -> channel posts. Presentation only: no HTTP, no database.

Takes either an Event row or a plain dict in the skill's schema shape, so the
tests can render the real agent output in tests/fixtures without a database.

One language, English. Every source in sources.yaml publishes in English and
name_en is null on all ten stored events because the names already are;
CHANNEL_LANGUAGE (docs/todo.md) stays deferred rather than becoming scaffolding
around a case that does not exist.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from typing import Any

from wsnotifier.telegram import escape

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


def render_event(event: Any) -> str:
    """One channel post for one event, as parse_mode=HTML.

    `notes` is deliberately absent: it is the research agent's prose for the
    operator, routinely 900+ characters explaining why a field is null, and it is
    not channel copy.
    """
    name = str(_field(event, "name") or "").strip()
    if not name:
        raise ValueError("cannot render an event with no name")

    title = f"\U0001f3c4 <b>{escape(name)}</b>"
    name_en = _field(event, "name_en")
    if name_en and str(name_en).strip() and str(name_en).strip() != name:
        title += f" ({escape(str(name_en).strip())})"

    lines = [title, ""]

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

    registration_url = _field(event, "registration_url")
    if registration_url:
        line = f"\U0001f3ab {_link(str(registration_url), 'Registration')}"
        deadline = _as_date(_field(event, "registration_deadline"))
        if deadline:
            line += f" — closes {_day(deadline)}"
        lines.append(line)

    livestream_url = _field(event, "livestream_url")
    if livestream_url:
        lines.append(f"\U0001f4fa {_link(str(livestream_url), 'Live stream')}")

    source_url = _field(event, "source_url")
    if source_url:
        lines.append("")
        lines.append(_link(str(source_url), "Source"))

    return "\n".join(lines)


#: Which stream_status values are worth a channel post at all. `none_found` and
#: `unreachable` are the check's honest answer that it has nothing to say, and
#: "we looked and found no stream" is operator information, not channel copy.
POSTABLE_STATUSES = ("confirmed", "scheduled", "likely")

STATUS_HEADLINES = {
    "confirmed": "\U0001f534 <b>Streaming now</b>",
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


def _stream_links(check: Any) -> list[str]:
    """Rendered links, streams first, at most three.

    A check can carry a long tail of announcement URLs the agent read on its way
    to an answer; the first three in priority order are the ones a viewer needs.
    """
    links = _field(check, "links") or []
    ordered = [
        link
        for kind in ("event_stream", "channel", "announcement")
        for link in links
        if _field(link, "kind") == kind
    ]

    rendered = []
    for link in ordered[:3]:
        url = _field(link, "url")
        if not url:
            continue
        kind = str(_field(link, "kind") or "")
        label = str(_field(link, "label") or "").strip() or LINK_LABELS.get(kind, "Link")
        line = _link(str(url), label)
        starts_at = _start_time(_field(link, "starts_at"))
        if starts_at:
            line += f" — starts {escape(starts_at)}"
        rendered.append(line)
    return rendered


def render_livestream(event: Any, check: Any) -> str:
    """One channel post: is this event being streamed, and where.

    Takes the stored event and that event's entry from the livestream check, so
    the identity of the competition comes from the database and only the stream
    answer comes from the agent.

    `note` is deliberately absent, for the same reason `render_event` drops
    `notes`: it is the agent's prose for the operator, routinely several hundred
    characters of why a page could not be read, and it is not channel copy.
    """
    status = str(_field(check, "stream_status") or "")
    if status not in POSTABLE_STATUSES:
        raise ValueError(f"stream_status {status!r} is not worth a channel post")

    name = str(_field(event, "name") or "").strip()
    if not name:
        raise ValueError("cannot render an event with no name")

    title = f"\U0001f4fa <b>{escape(name)}</b>"
    name_en = _field(event, "name_en")
    if name_en and str(name_en).strip() and str(name_en).strip() != name:
        title += f" ({escape(str(name_en).strip())})"

    lines = [title, "", STATUS_HEADLINES[status], ""]

    dates = format_dates(_field(event, "start_date"), _field(event, "end_date"))
    if dates:
        lines.append(f"\U0001f4c5 {dates}")

    place = _place(event)
    if place:
        lines.append(f"\U0001f4cd {place}")

    billing = _billing(event)
    if billing:
        lines.append(f"\U0001f3c6 {billing}")

    links = _stream_links(check)
    if links:
        lines.append("")
        lines.extend(f"▶️ {line}" for line in links)

    source_url = _field(event, "source_url")
    if source_url:
        lines.append("")
        lines.append(_link(str(source_url), "Source"))

    return "\n".join(lines)


def content_hash(text: str) -> str:
    """Stable fingerprint of a rendered post, stored on the row.

    Lets a later pass ask "has this event's post changed since we published it?"
    without keeping a second copy of the text to diff against.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
