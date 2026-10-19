"""Start lists and results from iwwfed-ea.net, the tournament-management site.

The sister platform to IWWF EMS, and the one that actually runs the scoring.
EMS is the calendar - it says a competition exists, where and when. This site is
what the jury types into on the day: the entry list, the panel, the heat
schedule, the scores. `known-resources.json` has long noted that every EMS event
page links out to it, but only ever to the bare homepage, "so it is of little use
per-event". That turns out to be wrong about the site and right only about the
link: the deep pages are there, and their addresses are a pure function of the
IWWF competition code.

    https://www.iwwfed-ea.net/wakesurf/26UKR003/

That is the whole trick, and it is why none of this needs an agent. Given a code
there is nothing to search for and nothing to extract that takes judgement: the
URLs are computed, "is this competition on the platform" is a 404 versus a 200,
and "are the results out" is the same question asked of the combined results
file, which does not exist until the competition is complete. The determinism
boundary `docs/iwwf.md` draws - Python does transport, the agent does extraction
- lands with nothing on the agent's side of it.

Despite the domain this is not Europe-Africa only. `26TPE006`, the Chinese Taipei
Open, is served from it, flags and all.

**Every function here answers None rather than raising.** This is read by
`wsnotifier iwwfea`, which sits in the quarter-hourly chain whose real job is
posting (`cli.cmd_iwwfea`), so a site that is down or has moved its markup must cost
the tick nothing. None means "learned nothing this time", which is a different
answer from False, and the caller stores neither.
"""

from __future__ import annotations

import html as html_module
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import NamedTuple

from . import iwwf

BASE_URL = "https://www.iwwfed-ea.net"

#: The site's own slug for the discipline, and the `S-` that prefixes a
#: competition code in a `cc=` query. Both are wakesurf's; the site runs eight
#: disciplines and each has its own pair.
DISCIPLINE = "wakesurf"
DISCIPLINE_PREFIX = "S-"

DEFAULT_TIMEOUT = 15.0

#: An IWWF competition code: two-digit year, three-letter country, three-digit
#: serial. `26UKR003`. Deliberately strict - the EMS detail page also carries a
#: site code (`TPE0003`) and a federation code, and a loose pattern picks up
#: whichever appears first.
CODE = re.compile(r"\b(\d{2}[A-Z]{3}\d{3})\b")

#: `Code: 26UKR003` on the EMS detail page. `iwwf.page_text` has already turned
#: the markup into lines by the time this runs, so the colon may be followed by
#: a newline rather than a space.
_DETAIL_CODE = re.compile(r"Code:\s*(\d{2}[A-Z]{3}\d{3})\b")

#: The EMS competition GUID out of a stored `source_url`.
_EMS_ID = re.compile(
    r"ems\.iwwf\.sport/Competitions/Details\?Id=([0-9a-fA-F-]{36})", re.I
)

#: One per rider row on the skiers list. The scoring software renders a flag for
#: every entrant, and its `alt` is the clean IOC code - which is why this counts
#: flags rather than table cells. The country *cell* beside it reads `*JPN` for a
#: foreign entrant, and stripping that asterisk is a rule we would then own; the
#: `alt` never had it.
_FLAG = re.compile(r'<img[^>]*alt="([^"]+)"[^>]*class="flag_[^"]*"[^>]*>', re.I)

#: One row of the skiers list, and one cell of one. The page is table markup from
#: the 1990s - uppercase tags, unquoted attributes, no classes on anything - so
#: rows are found by shape and their cells read positionally (`_entrant`).
_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.I | re.S)
_CELL = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.I | re.S)
_LETTER = re.compile(r"[^\W\d_]")
#: A start number in brackets, `(56)`, as a world championship prints it.
_BIB = re.compile(r"\(\d+\)")

#: The scoring software stamps the competition it scored into an HTML comment at
#: the top of every page it generates. Cheap confirmation that the page we were
#: handed is the one we asked for.
_PAGE_CODE = re.compile(r"CompetitionCode=(\S+)")


class Roster(NamedTuple):
    """How many entered, and from how many countries."""

    riders: int
    countries: int


class Entrant(NamedTuple):
    """One rider on the start list: who, from where, in what.

    `division` is the entry's category and discipline as the scoring software
    spells them, joined - `U 9 F Wake Skim`, `Open M Wake Surf`. One string
    rather than two because the only thing that reads it is an agent matching
    it against what a commentator said, and a commentator says the whole thing.
    """

    name: str
    #: None when the source printed no flag (the results agent only).
    country: str | None
    division: str
    #: The club the rider entered from, as printed. Empty on international
    #: lists, whose club column carries the rider's country code instead.
    club: str = ""
    birth_year: int | None = None
    #: `M` or `F`, the last token of the category (`Ope F`, `U 9 M`).
    gender: str | None = None
    #: The name as printed when not Latin script (results agent only): `羽原俊介`.
    printed: str | None = None
    #: The start number a world championship's list opens the row with, digits
    #: only: `56`. The final's results print it too (`Placing.bib`).
    bib: str | None = None


class Final(NamedTuple):
    """One final on the timetable.

    `division` is its name without ` Final` - `Open Men Wake Surf`. `page` is
    its results page, None until scored: the timetable's missing link is the
    only reliable "not yet", since an unscored results page is still a 200.
    """

    division: str
    page: str | None


class Placing(NamedTuple):
    """One rider on a podium. `country` is the IOC code off the flag's `alt`."""

    rank: int
    name: str
    country: str
    #: The start number a final prints before the name, digits only: `170`.
    #: Ties a medal to one start-list row when two riders share a name.
    bib: str | None = None

    def stored(self) -> dict:
        """As `events.iwwf_ea_podiums` keeps it: `bib` only when printed."""
        row = self._asdict()
        if row["bib"] is None:
            del row["bib"]
        return row


# --- addresses -----------------------------------------------------------
#
# Pure functions of the code, which is the point of the module. Nothing below
# has to be discovered, stored or kept in sync - only the code is.


def event_url(code: str) -> str:
    """The competition's landing page. What a reader should be given."""
    return f"{BASE_URL}/{DISCIPLINE}/{code}/"


def startlist_url(code: str) -> str:
    """Every entrant: name, country, category, year of birth, division."""
    return _page_url(code, "all_skiers_list")


def judges_url(code: str) -> str:
    """The jury panel for this competition - not a federation's standing roster."""
    return _page_url(code, "panel")


def timetable_url(code: str) -> str:
    """Heats by day and hour, each with a start list and, once scored, results.

    The site has no per-day results page, so this is what the day-of post links
    to for yesterday's results.
    """
    return _page_url(code, "TimeTable")


def heat_results_url(code: str, page: str) -> str:
    """One heat's results, by the page slug the timetable links to."""
    return _page_url(code, page)


def results_url(code: str) -> str:
    """The combined results file for the whole competition.

    **This 404s until the competition is complete**, which is the entire results
    feature: `results_ready` asks the web server a question that would otherwise
    need somebody to read a page and judge whether it looked finished.

    The year segment is the code's own first two digits, so this stays a pure
    function like its neighbours rather than needing the event's dates.
    """
    return f"{BASE_URL}/{DISCIPLINE}/{code[:2]}/{code}/{code}.pdf"


def _page_url(code: str, page: str) -> str:
    query = urllib.parse.urlencode({"cc": f"{DISCIPLINE_PREFIX}{code}", "page": page})
    return f"{BASE_URL}/competition.php?{query}"


# --- HTTP ----------------------------------------------------------------
#
# One seam each way, as in `wsnotifier/iwwf.py`, so the tests stub two names and
# touch no network. The browser UA is inherited from that module for the same
# reason it exists there.


def _request(url: str, *, method: str = "GET") -> urllib.request.Request:
    return urllib.request.Request(
        url, headers={"User-Agent": iwwf.BROWSER_UA}, method=method
    )


def _read(url: str, *, timeout: float) -> str:
    with urllib.request.urlopen(_request(url), timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "iso-8859-1"
        return response.read().decode(charset, "replace")


def _status(url: str, *, timeout: float) -> int:
    """The status code of a HEAD, with 404 returned rather than raised.

    A 404 here is an answer - "not published yet" - not a failure, so it comes
    back as a number like any other. Everything else still raises, and the
    callers turn that into None.
    """
    try:
        with urllib.request.urlopen(
            _request(url, method="HEAD"), timeout=timeout
        ) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


# --- questions -----------------------------------------------------------


def has_page(code: str, *, timeout: float = DEFAULT_TIMEOUT) -> bool | None:
    """Is this competition on the platform at all?

    False is a real answer and worth storing: plenty of competitions in the
    catalogue are run on other software and will never appear here. None means
    the site could not be reached, which must not be recorded as absence.
    """
    try:
        status = _status(event_url(code), timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None
    if status == 404:
        return False
    return 200 <= status < 300


def results_ready(code: str, *, timeout: float = DEFAULT_TIMEOUT) -> bool | None:
    """Has the combined results file appeared?

    One HEAD. The file is written when the last division is scored, so a 200
    here is the competition declaring itself over in its own voice - which is
    better evidence than any date arithmetic we could do.
    """
    try:
        status = _status(results_url(code), timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None
    if status == 404:
        return False
    return 200 <= status < 300


def roster(code: str, *, timeout: float = DEFAULT_TIMEOUT) -> Roster | None:
    """How many riders entered, and from how many countries.

    None - never `Roster(0, 0)` - whenever the answer is not on the page. An
    empty entry list and a page whose markup moved look identical from here, and
    only one of them should ever reach a reader as "0 riders". Withdrawals mean
    this legitimately shrinks during a run, so it is re-read rather than
    written once.
    """
    try:
        raw = _read(startlist_url(code), timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None

    stamped = _PAGE_CODE.search(raw)
    if stamped and stamped.group(1).upper() != code.upper():
        # The wrapper served somebody else's competition. Rare enough that it
        # has not been observed, cheap enough to refuse.
        return None

    flags = _FLAG.findall(raw)
    if not flags:
        return None
    return Roster(len(flags), len({flag.strip().upper() for flag in flags}))


def entrants(code: str, *, timeout: float = DEFAULT_TIMEOUT) -> list[Entrant] | None:
    """Every rider on the start list, named.

    The same page `roster` counts, read for who rather than how many. It exists
    because the alternative source for a rider's name is a commentator saying it
    into an auto-transcript, which mangles proper nouns - and every name here is
    typed by the jury and spelled correctly.

    None on any failure, and on a page with no rows, for the reason `roster`
    gives: an empty entry list and markup that has moved look identical from
    here.
    """
    try:
        raw = _read(startlist_url(code), timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None

    stamped = _PAGE_CODE.search(raw)
    if stamped and stamped.group(1).upper() != code.upper():
        return None

    found = [entrant for row in _ROW.findall(raw) if (entrant := _entrant(row))]
    return found or None


def _entrant(row: str) -> Entrant | None:
    """One `<tr>` of the skiers list, or None if it is not a rider row.

    Read relative to the flag, not from the left. The columns are *nearly*
    fixed - name, club, flag, category, year, then the discipline - but the
    discipline's column moves: a Wake Skim entry carries it one cell further
    right than a Wake Surf entry on the same page, padded with an empty cell.
    Reading a fixed index dropped every surf rider on 26UKR003, 7 of 61.

    So: the flag locates the row, the two cells after it are category and year,
    and the discipline is the last cell with anything in it. The country comes
    off the flag's `alt` rather than the cell, exactly as `_FLAG` does and for
    the same reason - the cell reads `*JPN` for a foreign entrant and the `alt`
    never has the asterisk.

    A world championship's list opens each row with the bib, `(56)`, so the
    name and club are read past it. Reading `(56)` as the name stored 120 Worlds
    riders as numbers on 2026-10-18.

    None for the header and the spacer rows between categories, which is what a
    row with no flag is.
    """
    flag = _FLAG.search(row)
    if flag is None:
        return None

    raw_cells = _CELL.findall(row)
    flag_at = next((i for i, cell in enumerate(raw_cells) if _FLAG.search(cell)), None)
    if flag_at is None or flag_at + 3 >= len(raw_cells):
        return None

    cells = [_cell(cell) for cell in raw_cells]
    lead = 1 if _BIB.fullmatch(cells[0]) else 0
    name = cells[lead]
    category = cells[flag_at + 1]
    # From past the year: the year is the one cell after the category that is
    # always filled, and taking the last non-empty cell without skipping it
    # would read a birth year as a discipline on a row with nothing beyond it.
    discipline = next((cell for cell in reversed(cells[flag_at + 3 :]) if cell), "")
    if not name or not discipline:
        return None

    country = flag.group(1).strip().upper()
    division = " ".join(part for part in (category, discipline) if part)

    # A national list has the club after the name; an international one
    # repeats the country there.
    club = cells[lead + 1] if flag_at > lead + 1 else ""
    if club.upper() == country:
        club = ""
    year = cells[flag_at + 2]
    birth_year = int(year) if year.isdigit() and len(year) == 4 else None
    last = category.split()[-1].upper() if category.split() else ""
    gender = last if last in ("M", "F") else None
    bib = cells[0].strip("()") if lead else None
    return Entrant(name, country, division, club, birth_year, gender, bib=bib)


#: A heat's results link on the timetable. Only a scored heat has one.
_RESULTS_PAGE = re.compile(r"[?&]page=([A-Za-z0-9_]+_r)\b")

#: How a final is named on the timetable: `Open Men Wake Surf Final`.
_FINAL_SUFFIX = " Final"


def finals(code: str, *, timeout: float = DEFAULT_TIMEOUT) -> list[Final] | None:
    """Every final on the timetable, in running order.

    One GET says which finals are scored. None on failure and on a page with no
    finals, for the reason `roster` gives.
    """
    try:
        raw = _read(timetable_url(code), timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None

    stamped = _PAGE_CODE.search(raw)
    if stamped and stamped.group(1).upper() != code.upper():
        return None

    found = [final for row in _ROW.findall(raw) if (final := _final(row))]
    return found or None


def _final(row: str) -> Final | None:
    """One timetable `<tr>`, or None if it is not a final.

    Cells: gutter, hour (or `Following`), heat name, then the links.
    """
    cells = [_cell(cell) for cell in _CELL.findall(row)]
    if len(cells) < 3 or not cells[2].endswith(_FINAL_SUFFIX):
        return None
    division = cells[2][: -len(_FINAL_SUFFIX)].strip()
    if not division:
        return None
    results = _RESULTS_PAGE.search(row)
    return Final(division, results.group(1) if results else None)


def podium(
    code: str, page: str, *, timeout: float = DEFAULT_TIMEOUT
) -> list[Placing] | None:
    """The top three of one scored heat; more if there is a tie.

    A rider row starts with a rank and carries a flag, whose `alt` is the
    country (see `_FLAG`). None when there are none, as on an unscored page.
    """
    try:
        raw = _read(heat_results_url(code, page), timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None

    stamped = _PAGE_CODE.search(raw)
    if stamped and stamped.group(1).upper() != code.upper():
        return None

    placed = [placing for row in _ROW.findall(raw) if (placing := _placing(row))]
    podium = [placing for placing in placed if placing.rank <= 3]
    return podium or None


def _placing(row: str) -> Placing | None:
    flag = _FLAG.search(row)
    if flag is None:
        return None
    cells = [_cell(cell) for cell in _CELL.findall(row)]
    if len(cells) < 2 or not cells[0].isdigit():
        return None
    # A heat page has the name right after the rank; a final's puts the bib,
    # `(170)`, between them. The name is the first cell with a letter in it.
    name = next((cell for cell in cells[1:] if _LETTER.search(cell)), "")
    if not name:
        return None
    bib = next((cell.strip("()") for cell in cells[1:] if _BIB.fullmatch(cell)), None)
    return Placing(int(cells[0]), name, flag.group(1).strip().upper(), bib)


def _cell(html: str) -> str:
    """One table cell as text: tags out, entities in, whitespace collapsed.

    The trailing `*` the software puts on a discipline goes too. It marks the
    entry as guest or out-of-federation, which is a fact about the entry and not
    part of the division's name - and a commentator does not say it.
    """
    text = re.sub(r"<[^>]+>", " ", html)
    text = html_module.unescape(text).replace("\xa0", " ")
    return " ".join(text.split()).strip("*").strip()


# --- learning the code ---------------------------------------------------


def code_in(text: str | None) -> str | None:
    """The competition code stated somewhere in a page's text."""
    if not text:
        return None
    match = _DETAIL_CODE.search(text) or CODE.search(text)
    return match.group(1) if match else None


def code_from_source(
    source_url: str | None, *, timeout: float = DEFAULT_TIMEOUT
) -> str | None:
    """The IWWF code for an event, read off the EMS page it was found on.

    Every event discovered through IWWF stores that competition's EMS detail page
    as its `source_url` - `iwwf_research.build_candidate` sets it to exactly
    that - and the page states `Code: 26UKR003` in its own
    text. So the code we need is one GET away for exactly the events this module
    can serve, and needs no new field in the research skill's schema.

    An event found anywhere else returns None here and renders as it always has.
    That is the coverage limit of the whole feature and it is deliberate: the
    alternative was matching the platform's season index by country, which needs
    the IOC gazetteer `wsnotifier/countries.py` argues at length against keeping.
    """
    if not source_url:
        return None
    # The code is sometimes right there in the URL - a few catalogue pages are
    # named for it - and that costs no request at all.
    direct = CODE.search(source_url.upper())
    if direct:
        return direct.group(1)

    found = _EMS_ID.search(source_url)
    if not found:
        return None
    return code_in(iwwf.fetch_detail_text(found.group(1), timeout=timeout))
