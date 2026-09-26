"""Riders and podiums of finished CWSA events, from thecwsa.org.

The Competitive Wake Surf Association publishes each event's results on the
event's own page, `https://thecwsa.org/events/<season>/<slug>`: one table under a
`Results` heading, a header row per division, then one row per rider with the
place, the name and a flag emoji plus the country's English name. The page is
server-rendered, so, like `iwwfea`, this needs no agent: finding the page is a
URL, and reading it is a table.

- **Season** is CWSA's, not the calendar year: the 2026 season starts in
  October 2025. `find_event_url` therefore reads the season list of the event's
  year and the next one.
- **Before results are posted** the page has no table. That reads as None, the
  same as a page that failed to load or whose markup moved: nothing learned,
  nothing stored, ask again later.
- **Only riders with points are listed** ("Only athletes with recorded points
  for this event are listed"), so the entrants are the results table.
- **Countries** come back as IOC codes (`countries.ioc_code`), which is what
  IWWF's scoring software prints, so one rider from both sources lands in the
  same country for `athletes._find` and `wsnotifier dedupe`.

Every public function answers None rather than raising. Docs: docs/results.md
§ *CWSA*.
"""

from __future__ import annotations

import datetime as dt
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import countries, iwwf, iwwf_owned
from .iwwfea import _CELL, _ROW, Entrant, _cell
from .models import Resource

BASE_URL = "https://thecwsa.org"
HOST = "thecwsa.org"

DEFAULT_TIMEOUT = 15.0

#: `/events/2026/european-championship`, and anything under it (`/judge`).
_EVENT_PATH = re.compile(r"^/events/(\d{4})/([a-z0-9][a-z0-9-]*)(?:/|$)", re.I)

_COMMENT = re.compile(r"<!--.*?-->", re.S)

#: A `<div>` holding only text: the name, the flag and country, a division.
_LEAF_DIV = re.compile(r"<div\b[^>]*>([^<]*)</div>", re.I)

_GENDER = re.compile(r"\b(male|female)\b", re.I)

#: The season list, in document order: a date group's heading, a card's name,
#: its event-page link.
_SEASON_TOKEN = re.compile(
    r'<span class="absolute[^"]*">(?P<date>[^<]+)</span>'
    r'|font-medium leading-5[^"]*"><span>(?P<name>[^<]+)</span>'
    r'|href="(?P<href>/events/\d{4}/[^"#?]+)"'
)

#: `Oct 18th - 19th, 2025`, `Sept 5th - 6th, 2026`, `Jun 7th, 2026`: the start's
#: month and day, and the first year after them.
_START = re.compile(r"([A-Z][a-z]{2})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b.*?(\d{4})", re.S)

_MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1
)}

#: How far a season card's start may be from ours and still be the same event.
DATE_SLACK = dt.timedelta(days=1)


class Results(NamedTuple):
    """One event's results page: every rider listed, and the top three per division."""

    entrants: list[Entrant]
    podiums: list[dict[str, Any]]


# --- addresses -------------------------------------------------------------


def season_url(season: int) -> str:
    return f"{BASE_URL}/events/{season}"


def event_url(season: int, slug: str) -> str:
    return f"{BASE_URL}/events/{season}/{slug}"


def slug_of(url: str | None) -> tuple[int, str] | None:
    """(season, slug) of a thecwsa.org event page, or None for any other URL."""
    parts = urllib.parse.urlsplit(url or "")
    host = (parts.hostname or "").removeprefix("www.")
    if host != HOST:
        return None
    match = _EVENT_PATH.match(parts.path)
    if match is None:
        return None
    return int(match.group(1)), match.group(2).lower()


def canonical_url(url: str | None) -> str | None:
    """The event page a thecwsa.org URL names, without sub-pages or query."""
    found = slug_of(url)
    return event_url(*found) if found else None


# --- transport -------------------------------------------------------------


def _read(url: str, *, timeout: float) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": iwwf.BROWSER_UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, "replace")


def _fetch(url: str, timeout: float) -> str | None:
    try:
        return _read(url, timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


# --- an event's results ----------------------------------------------------


def results(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> Results | None:
    """The riders and podiums on this event page; None if unreadable or not posted."""
    raw = _fetch(url, timeout)
    return parse_results(raw) if raw is not None else None


def parse_results(raw: str) -> Results | None:
    raw = _COMMENT.sub("", raw)
    heading = re.search(r">\s*Results\s*<", raw)
    if heading is None:
        return None
    start = raw.find("<table", heading.end())
    end = raw.find("</table>", start)
    if start < 0 or end < 0:
        return None

    entrants: list[Entrant] = []
    podiums: dict[str, list[dict[str, Any]]] = {}
    division = ""
    for row in _ROW.findall(raw[start:end]):
        cells = _CELL.findall(row)
        if len(cells) == 1:
            # A division heading. Its name is the first text-only div; the
            # rest is the "ABP Details" button.
            leaves = [_cell(leaf) for leaf in _LEAF_DIV.findall(cells[0])]
            division = next((leaf for leaf in leaves if leaf), division)
            continue
        placed = _rider(cells, division)
        if placed is None:
            continue
        place, entrant = placed
        entrants.append(entrant)
        if 1 <= place <= 3:
            podiums.setdefault(entrant.division, []).append(
                {"name": entrant.name, "country": entrant.country, "rank": place}
            )
    if not entrants:
        return None
    return Results(
        entrants,
        [{"division": d, "placings": placings} for d, placings in podiums.items()],
    )


def _rider(cells: list[str], division: str) -> tuple[int, Entrant] | None:
    """(place, entrant) for one rider row, or None for a header or unreadable row.

    The division is the heading's, not the row's own cell: a combined division
    ranks a skim rider and a surf rider together, and the place belongs to it.
    """
    if len(cells) < 3:
        return None
    place = _cell(cells[0])
    if not place.isdigit():
        return None
    leaves = [_cell(leaf) for leaf in _LEAF_DIV.findall(cells[1])]
    leaves = [leaf for leaf in leaves if leaf]
    if len(leaves) < 2:
        return None
    name = leaves[0]
    country = country_code(leaves[1])
    division = division or _cell(cells[2])
    if not name or not country or not division:
        return None
    gender = _GENDER.search(division)
    return int(place), Entrant(
        name=name,
        country=country,
        division=division,
        gender=None if gender is None else gender.group(1)[0].upper(),
    )


def country_code(text: str) -> str | None:
    """The IOC code for `🇷🇺 Russia`: the flag's letters, else the name."""
    letters = "".join(
        chr(ord("A") + ord(c) - 0x1F1E6) for c in text if 0x1F1E6 <= ord(c) <= 0x1F1FF
    )
    if len(letters) == 2:
        code = countries.ioc_code(letters)
        if code:
            return code
    name = "".join(c for c in text if ord(c) < 0x1F000).strip()
    alpha_2 = countries.iso2(name)
    return countries.ioc_code(alpha_2) if alpha_2 else None


# --- finding the page ------------------------------------------------------


class Card(NamedTuple):
    """One entry of a season list."""

    name: str
    start: dt.date | None
    url: str


def season(season: int, *, timeout: float = DEFAULT_TIMEOUT) -> list[Card] | None:
    raw = _fetch(season_url(season), timeout)
    return parse_season(raw) if raw is not None else None


def parse_season(raw: str) -> list[Card]:
    cards: list[Card] = []
    start: dt.date | None = None
    name = ""
    for match in _SEASON_TOKEN.finditer(_COMMENT.sub("", raw)):
        if match.group("date"):
            start = _start_date(match.group("date"))
        elif match.group("name"):
            name = _cell(match.group("name"))
        elif name:
            cards.append(Card(name, start, BASE_URL + match.group("href")))
            name = ""
    return cards


def _start_date(text: str) -> dt.date | None:
    match = _START.search(text)
    if match is None:
        return None
    month = _MONTHS.get(match.group(1).lower())
    if month is None:
        return None
    try:
        return dt.date(int(match.group(3)), month, int(match.group(2)))
    except ValueError:
        return None


def find_event_url(
    name: str, start_date: dt.date, *, timeout: float = DEFAULT_TIMEOUT
) -> str | None:
    """The one event page on the season lists for this name and start date.

    Same start (a day's slack) and a distinctive word in common, or the same
    name when neither has a distinctive word ("CWSA European Championship").
    None for no match, two matches, or no list that could be read. The next
    season's list is a 404 until CWSA publishes it, so a missing one is skipped.
    """
    ours = iwwf_owned.distinctive_words(name)
    hits: set[str] = set()
    read = 0
    for year in (start_date.year, start_date.year + 1):
        cards = season(year, timeout=timeout)
        if cards is None:
            continue
        read += 1
        for card in cards:
            if card.start is None or abs(card.start - start_date) > DATE_SLACK:
                continue
            theirs = iwwf_owned.distinctive_words(card.name)
            if ours & theirs or (not ours and not theirs and _plain(name) == _plain(card.name)):
                hits.add(card.url)
    return hits.pop() if read and len(hits) == 1 else None


def _plain(name: str) -> str:
    return " ".join(w for w in iwwf_owned._fold(name).split() if not w.isdigit())


# --- which events ----------------------------------------------------------


def resource_ids(session: Session) -> frozenset[Any]:
    """Ids of the `resources` rows on thecwsa.org, for `looks_cwsa`."""
    return frozenset(
        r.id
        for r in session.scalars(select(Resource))
        if HOST in (r.source_url or "") + (r.homepage_url or "")
    )


def looks_cwsa(event: Any, cwsa_resource_ids: frozenset[Any] = frozenset()) -> bool:
    """Is this a CWSA event: on a thecwsa.org page, found there, or sanctioned by it?"""
    if slug_of(getattr(event, "results_url", None)) or slug_of(event.source_url):
        return True
    if event.resource_id is not None and event.resource_id in cwsa_resource_ids:
        return True
    text = " ".join(filter(None, (event.sanctioning_body, event.organizer, event.name)))
    return "cwsa" in text.lower() or "competitive wake surf association" in text.lower()


def page_for(event: Any, *, lookup: bool = True, timeout: float = DEFAULT_TIMEOUT) -> str | None:
    """The CWSA event page for this event: stored, its source, or the season lists."""
    for url in (getattr(event, "results_url", None), event.source_url):
        found = canonical_url(url)
        if found:
            return found
    if not lookup or event.start_date is None:
        return None
    return find_event_url(event.name, event.start_date, timeout=timeout)
