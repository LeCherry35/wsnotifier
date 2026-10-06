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
#: its tier, its location line, its status badge, its event-page link. Read
#: with every `<svg>` removed, so the tier's icon does not sit between.
_SEASON_TOKEN = re.compile(
    r'<span class="absolute[^"]*">(?P<date>[^<]+)</span>'
    r'|font-medium leading-5[^"]*"><span>(?P<name>[^<]+)</span>'
    r'|inline-flex items-center gap-1"><span>(?P<tier>[^<]+)</span>'
    r'|leading-snug"><span>(?P<location>[^<]+)</span>'
    r'|data-slot="badge"[^>]*>(?P<status>[^<]+)</span>'
    r'|href="(?P<href>/events/\d{4}/[^"#?]+)"'
)

_SVG = re.compile(r"<svg\b.*?</svg>", re.S | re.I)

#: `Oct 6th - 10th, 2026`, `Oct 19th - Nov 20th, 2025`, `Jun 7th, 2026`: the
#: start's month and day, the end's month (when it differs) and day, the year.
_RANGE = re.compile(
    r"(?P<m1>[A-Z][a-z]{2})[a-z]*\.?\s+(?P<d1>\d{1,2})(?:st|nd|rd|th)?"
    r"(?:\s*-\s*(?:(?P<m2>[A-Z][a-z]{2})[a-z]*\.?\s+)?(?P<d2>\d{1,2})(?:st|nd|rd|th)?)?"
    r"\s*,\s*(?P<year>\d{4})"
)

#: An event page's label/value block: `Dates`, `Level`, `Location`, `Towboat`.
_LABEL = re.compile(r'<span class="font-semibold text-3xl[^"]*">\s*([A-Za-z]+)\s*</span>')
_TEXT = re.compile(r">([^<>]+)<")

#: Flags and other pictographs in front of a location line.
_PICTOGRAPH = re.compile("[\U0001F000-\U0001FFFF☀-➿️]")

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
    end: dt.date | None = None
    #: CWSA's tier: Diamond, Platinum, Gold, Silver or Bronze.
    tier: str | None = None
    #: The location line, flag removed: `Edo River, Ichikawa, Chiba, Japan`.
    location: str | None = None
    #: `Upcoming`, `Completed`, `Postponed - Until 2027`.
    status: str | None = None

    @property
    def online(self) -> bool:
        return (self.location or "").casefold() == "online"

    @property
    def postponed(self) -> bool:
        return (self.status or "").casefold().startswith("postponed")


class CwsaError(RuntimeError):
    """thecwsa.org could not be read, or no longer reads the way the parser expects."""


def season(season: int, *, timeout: float = DEFAULT_TIMEOUT) -> list[Card] | None:
    raw = _fetch(season_url(season), timeout)
    return parse_season(raw) if raw is not None else None


def read_page(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> str | None:
    """A page's HTML; None for a 404. Raises `CwsaError` for any other failure.

    The strict sibling of `_fetch`, for `cwsa_research`: there a page that did
    not load is a broken run to alert on, not "no results yet".
    """
    try:
        return _read(url, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise CwsaError(f"{url}: HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise CwsaError(f"{url}: {exc}") from exc


def _location(text: str) -> str:
    return " ".join(_PICTOGRAPH.sub("", text).split())


def parse_season(raw: str) -> list[Card]:
    cards: list[Card] = []
    dates: tuple[dt.date | None, dt.date | None] = (None, None)
    card: dict[str, Any] = {}
    for match in _SEASON_TOKEN.finditer(_SVG.sub("", _COMMENT.sub("", raw))):
        kind = match.lastgroup
        if kind == "date":
            dates = parse_dates(match.group("date"))
        elif kind == "name":
            card = {"name": _cell(match.group("name"))}
        elif kind == "href":
            if card.get("name"):
                cards.append(
                    Card(
                        card["name"],
                        dates[0],
                        BASE_URL + match.group("href"),
                        end=dates[1],
                        tier=card.get("tier"),
                        location=card.get("location"),
                        status=card.get("status"),
                    )
                )
            card = {}
        elif card:
            card[kind] = _location(_cell(match.group(kind)))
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


def parse_dates(text: str) -> tuple[dt.date | None, dt.date | None]:
    """(start, end) of a CWSA date label; end is None for a one-day event.

    The year is printed once, after the end. A range across New Year starts in
    the year before it.
    """
    match = _RANGE.search(text)
    if match is None:
        return _start_date(text), None
    m1 = _MONTHS.get(match.group("m1").lower())
    m2 = _MONTHS.get((match.group("m2") or match.group("m1")).lower())
    if m1 is None or m2 is None:
        return None, None
    year = int(match.group("year"))
    try:
        start = dt.date(year - (m1 > m2), m1, int(match.group("d1")))
        end = dt.date(year, m2, int(match.group("d2"))) if match.group("d2") else None
    except ValueError:
        return None, None
    return start, end


def parse_event(raw: str) -> dict[str, Any] | None:
    """An event page's `Dates`, `Level`, `Location` lines and `Towboat`.

    None when the block is missing or has no `Dates` or `Location`: the
    markup moved, and `cwsa_research` alerts on it.
    """
    page = _SVG.sub("", _COMMENT.sub("", raw))
    labels = list(_LABEL.finditer(page))
    found: dict[str, list[str]] = {}
    for i, label in enumerate(labels):
        end = labels[i + 1].start() if i + 1 < len(labels) else page.find("</section>", label.end())
        segment = page[label.end() : end if end > 0 else None]
        texts = [_location(_cell(t)) for t in _TEXT.findall(segment)]
        found[label.group(1).casefold()] = [t for t in texts if t]
    if not found.get("dates") or not found.get("location"):
        return None
    start, end = parse_dates(" ".join(found["dates"]))
    if start is None:
        return None
    return {
        "start": start,
        "end": end,
        "level": (found.get("level") or [None])[0],
        "location": found["location"],
        "towboat": (found.get("towboat") or [None])[0],
    }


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
