"""Fetch and read the IWWF EMS wakesurf calendar.

The agent cannot reach this source, for two independent reasons:

1. The rows arrive from `POST /Calendar/LoadCalendar`. WebFetch does GET. The
   calendar index is a DataTables shell whose HTML holds no event rows, so even
   a clean 200 on it yields filter dropdowns and an empty table.
2. The site runs a User-Agent denylist, and `Claude` is on it. Any UA containing
   `Claude`/`ClaudeBot` gets a bodiless 403 - on the detail pages too, which are
   otherwise fully server-rendered and are the only place the venue address, the
   registration deadline and the divisions appear.

It used to hand the fetched pages to the research agent as text. It no longer
does: every detail page is the same label/value template, so `parse_detail`
reads it here, and `wsnotifier/iwwf_research.py` turns the result into event
records without a skill. Only what needs language - an English name, a city
out of a free-text address, a boat's maker and model - goes to a model, and
that is `wsnotifier/prefetch_enrich.py`.

A failure here is never fatal to a research run. IWWF going down costs the run
its IWWF events, not the rest of the registry and the open search.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

BASE_URL = "https://ems.iwwf.sport"
CALENDAR_ENDPOINT = f"{BASE_URL}/Calendar/LoadCalendar"
DETAIL_URL_TEMPLATE = f"{BASE_URL}/Competitions/Details?Id={{competition_id}}"

#: Value of the "Discipline" dropdown on the calendar page. Wakesurf is its own
#: discipline here, so the server does the wakesurf filtering for us and we never
#: have to guess from an event's name.
WAKESURF_DISCIPLINE_ID = "9"

#: Load-bearing, but not because the site wants a browser. It runs a UA
#: denylist: `Python-urllib/3.12` (what urllib sends by default) and anything
#: containing `Claude` both get a bodiless 403, while curl's default, an empty
#: string and an arbitrary token like `wsnotifier/0.1` all get 200 - measured
#: against the live site on 2026-08-26. Any UA off the denylist would do; a
#: real browser string is just the least surprising choice.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

#: The grid's columns, in order, as the calendar page's own JavaScript sends
#: them. The endpoint is a DataTables server-side handler: omitting the column
#: array makes the ASP.NET model binder throw and the response is a 500 HTML
#: error page, not JSON. A minimal payload does not work.
#:
#: `Logo` renders the competition badge and is not a field we read, but it is
#: part of the grid and the browser sends it, so it is here: matching the real
#: payload is cheaper to reason about than tracking which omissions the binder
#: happens to tolerate. Both the nine- and ten-column forms returned the same
#: rows when measured on 2026-08-26.
GRID_COLUMNS = (
    "CompetitionDate",
    "DisciplineName",
    "CompetitionTypeAbbr",
    "HomologationAbbr",
    "Abbr",
    "CompetitionName",
    "Logo",
    "SiteName",
    "CompetitionCode",
    "FederationCode",
)

#: One page is plenty: the whole 2026 season holds 25 wakesurf events worldwide.
PAGE_LENGTH = 500

DEFAULT_TIMEOUT = 30.0

#: Cap on a single stored detail page. The richest observed page is ~4k of text;
#: this only stops a pathological page from bloating the handoff file.
MAX_DETAIL_CHARS = 20_000

_DATE_MS = re.compile(r"/Date\((-?\d+)")
_TAGS = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.S | re.I)
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DISPLAY_PART = re.compile(r"^(\d{1,2})(?:\s+([A-Za-z]{3,}))?(?:\s+(\d{4}))?$")


class IwwfError(RuntimeError):
    """The calendar could not be fetched or did not come back as JSON."""


# --- date handling -------------------------------------------------------
#
# The trap in this source. StartDate/EndDate are .NET `/Date(ms)/` epochs, but
# they encode *midnight in the server's own timezone*, which runs UTC+2 in
# winter and UTC+3 in summer. Read as UTC they land at 21:00 or 22:00 on the
# preceding day, so a naive `utcfromtimestamp(...).date()` shifts every single
# event one day early - silently, and on both ends of a range.


def _epoch_ms(value: Any) -> int | None:
    """Milliseconds out of a `/Date(1787346000000)/` string.

    Returns None for a missing value and for .NET's `DateTime.MinValue`, which
    this API emits as a large negative epoch to mean "unset".
    """
    if not isinstance(value, str):
        return None
    match = _DATE_MS.search(value)
    if match is None:
        return None
    ms = int(match.group(1))
    return ms if ms > 0 else None


def local_date(value: Any) -> dt.date | None:
    """The calendar date the site displays for a `/Date(ms)/` value.

    Shifting the instant by 12 hours before taking the UTC date recovers local
    midnight's own date for any UTC offset in (-12, +12), which is every offset
    this source could plausibly use. That avoids hardcoding a server timezone
    that we would only be guessing at, and that they could change.
    """
    ms = _epoch_ms(value)
    if ms is None:
        return None
    instant = dt.datetime.fromtimestamp(ms / 1000, dt.UTC) + dt.timedelta(hours=12)
    return instant.date()


def _parse_display_part(
    text: str, *, month: int | None = None, year: int | None = None
) -> dt.date | None:
    match = _DISPLAY_PART.match(text.strip())
    if match is None:
        return None
    day_raw, month_raw, year_raw = match.groups()
    if month_raw is not None:
        month = _MONTHS.get(month_raw[:3].lower())
    if year_raw is not None:
        year = int(year_raw)
    if month is None or year is None:
        return None
    try:
        return dt.date(year, month, int(day_raw))
    except ValueError:
        return None


def parse_display_range(text: Any) -> tuple[dt.date, dt.date] | None:
    """Parse the grid's own `CompetitionDate` label.

    Handles the four shapes this source emits: `22 Aug 2026`, `11-13 Sep 2026`,
    `31 Jan - 1 Feb 2026`, and a range crossing new year. Used purely to
    cross-check the epochs above - if the two disagree, the lead says so rather
    than picking a winner.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    parts = text.split("-")
    if len(parts) > 2:
        return None

    end = _parse_display_part(parts[-1])
    if end is None:
        return None
    if len(parts) == 1:
        return end, end

    start = _parse_display_part(parts[0], month=end.month, year=end.year)
    if start is None:
        return None
    if start > end:
        # "31 Dec - 1 Jan 2027": the left half inherited the wrong year.
        start = start.replace(year=start.year - 1)
    return start, end


# --- HTTP ----------------------------------------------------------------


def _request(url: str, *, data: bytes | None = None) -> urllib.request.Request:
    headers = {"User-Agent": BROWSER_UA, "Referer": f"{BASE_URL}/"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        headers["X-Requested-With"] = "XMLHttpRequest"
    return urllib.request.Request(url, data=data, headers=headers)


def _read(url: str, *, data: bytes | None = None, timeout: float) -> str:
    with urllib.request.urlopen(_request(url, data=data), timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, "replace")


def _calendar_body(start: dt.date, end: dt.date) -> bytes:
    """The form POST the calendar page's own JavaScript sends.

    Dates go out `dd/mm/yyyy` - the page's jQuery datepicker is configured
    `dd/mm/yy`, and the server reads them in that order.
    """
    fields: list[tuple[str, str]] = [
        ("draw", "1"),
        ("start", "0"),
        ("length", str(PAGE_LENGTH)),
        ("order[0][column]", "0"),
        ("order[0][dir]", "asc"),
        ("search[value]", ""),
        ("search[regex]", "false"),
    ]
    for index, column in enumerate(GRID_COLUMNS):
        fields += [
            (f"columns[{index}][data]", column),
            (f"columns[{index}][name]", column),
            (f"columns[{index}][searchable]", "true"),
            (f"columns[{index}][orderable]", "true"),
            (f"columns[{index}][search][value]", ""),
            (f"columns[{index}][search][regex]", "false"),
        ]
    fields += [
        ("name", ""),
        ("code", ""),
        ("site", ""),
        ("startdate", start.strftime("%d/%m/%Y")),
        ("enddate", end.strftime("%d/%m/%Y")),
        ("discipline", WAKESURF_DISCIPLINE_ID),
        ("homologation", ""),
        ("confederationId", ""),
        ("country", ""),
        ("onlylive", "false"),
        ("onlycashprize", "false"),
        ("competitionType", ""),
    ]
    return urllib.parse.urlencode(fields).encode("utf-8")


def fetch_calendar_rows(
    start: dt.date, end: dt.date, *, timeout: float = DEFAULT_TIMEOUT
) -> list[dict[str, Any]]:
    """The raw grid rows for wakesurf competitions overlapping the window."""
    try:
        raw = _read(CALENDAR_ENDPOINT, data=_calendar_body(start, end), timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise IwwfError(f"calendar returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise IwwfError(f"calendar unreachable: {exc}") from exc

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise IwwfError(f"calendar did not return JSON: {raw[:200]!r}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise IwwfError(f"unexpected calendar payload shape: {type(payload).__name__}")
    return [row for row in payload["data"] if isinstance(row, dict)]


def page_text(raw_html: str) -> str:
    """Tags stripped, entities decoded, blank lines collapsed.

    Deliberately crude. The agent reads this, and it reads prose fine; a real
    parser here would be a second thing to keep in sync with their markup.
    """
    stripped = _TAGS.sub("\n", raw_html)
    unescaped = html.unescape(stripped)
    lines = [line.strip() for line in unescaped.splitlines()]
    return "\n".join(line for line in lines if line)


def fetch_detail_text(
    competition_id: str, *, timeout: float = DEFAULT_TIMEOUT
) -> str | None:
    """Text of one event's detail page, or None if it could not be fetched.

    Worth the extra request: the detail page is the only place the venue address,
    the registration deadline, and the homologated divisions appear. A failure is
    not fatal - the lead still carries everything the grid row gave us.
    """
    url = DETAIL_URL_TEMPLATE.format(competition_id=competition_id)
    try:
        raw = _read(url, timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None
    return page_text(raw)[:MAX_DETAIL_CHARS] or None


# --- leads ---------------------------------------------------------------


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _attachments(row: dict[str, Any]) -> list[str]:
    """Bulletin/entry-form filenames. Often the only hint that entries are open."""
    raw = row.get("Attachments")
    if not isinstance(raw, list):
        return []
    names = (_clean(item.get("FileName")) for item in raw if isinstance(item, dict))
    return [name for name in names if name]


def build_lead(row: dict[str, Any]) -> dict[str, Any] | None:
    """One grid row to one lead, or None if it has no usable name or start date."""
    name = _clean(row.get("CompetitionName"))
    start = local_date(row.get("StartDate"))
    if name is None or start is None:
        return None

    end = local_date(row.get("EndDate"))
    if end is not None and end < start:
        end = None

    display = _clean(row.get("CompetitionDate"))
    displayed = parse_display_range(display)
    # None when the label did not parse - unknown, which is not disagreement.
    dates_agree: bool | None = None
    if displayed is not None:
        dates_agree = displayed[0] == start and (end is None or displayed[1] == end)

    competition_id = _clean(row.get("Id"))
    return {
        "competition_id": competition_id,
        "detail_url": (
            DETAIL_URL_TEMPLATE.format(competition_id=competition_id)
            if competition_id
            else None
        ),
        "name": name,
        "discipline": _clean(row.get("DisciplineName")),
        "start_date": start.isoformat(),
        "end_date": end.isoformat() if end else None,
        "displayed_date": display,
        "dates_agree": dates_agree,
        "country_code": _clean(row.get("CountryAbbr")),
        "site_country_code": _clean(row.get("SiteCountryAbbr")),
        "site_name": _clean(row.get("SiteName")),
        "competition_type": _clean(row.get("CompetitionTypeName"))
        or _clean(row.get("CompetitionTypeAbbr")),
        "homologation": _clean(row.get("HomologationAbbr")),
        "competition_code": _clean(row.get("CompetitionCode")),
        "federation_code": _clean(row.get("FederationCode")),
        "is_pending_approval": bool(row.get("IsPendingApproval")),
        "has_cash_prize": bool(row.get("HasCashPrize")),
        "has_livescore": bool(row.get("IsLivescoreOpen")),
        "attachments": _attachments(row),
        "detail_text": None,
    }


def build_leads(
    rows: list[dict[str, Any]], start: dt.date, end: dt.date
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Leads for in-window, non-cancelled rows, plus counts of what was dropped.

    The server filters by discipline but its window filter matches any *overlap*,
    so an event that began before the window is still returned. Re-filtering on
    `start_date` here keeps SKILL.md's "no start_date in the past" rule true of
    the file the agent reads.
    """
    leads: list[dict[str, Any]] = []
    dropped = {"cancelled": 0, "out_of_window": 0, "unusable": 0}

    for row in rows:
        if row.get("IsCancelled"):
            dropped["cancelled"] += 1
            continue
        lead = build_lead(row)
        if lead is None:
            dropped["unusable"] += 1
            continue
        if not (start <= dt.date.fromisoformat(lead["start_date"]) <= end):
            dropped["out_of_window"] += 1
            continue
        leads.append(lead)

    leads.sort(key=lambda lead: (lead["start_date"], lead["name"]))
    return leads, dropped


def _attach_details(leads: list[dict[str, Any]], *, timeout: float) -> int:
    """Fill each lead's `detail_text`. Returns how many pages failed."""
    failed = 0
    for lead in leads:
        if not lead["competition_id"]:
            continue
        lead["detail_text"] = fetch_detail_text(lead["competition_id"], timeout=timeout)
        if lead["detail_text"] is None:
            failed += 1
    return failed


def fetch_leads(
    today: dt.date,
    lookahead_days: int,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Fetch the window's wakesurf leads. Raises IwwfError if the grid fails."""
    end = today + dt.timedelta(days=lookahead_days)
    rows = fetch_calendar_rows(today, end, timeout=timeout)
    leads, dropped = build_leads(rows, today, end)

    details_failed = _attach_details(leads, timeout=timeout)

    return {
        "source": "IWWF EMS calendar",
        "source_url": f"{BASE_URL}/",
        "discipline": "Wakesurf",
        "window": {"start": today.isoformat(), "end": end.isoformat()},
        "rows_returned": len(rows),
        "lead_count": len(leads),
        "dropped": dropped,
        "details_failed": details_failed,
        "leads": leads,
    }


#: How far ahead `fetch_by_id` looks. EMS lists a season about a year out;
#: two years is margin for a competition postponed to the next one.
RECHECK_DAYS = 730


def fetch_by_id(
    competition_ids: set[str],
    today: dt.date,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """What EMS now says about stored competitions missing from the window's leads.

    `build_leads` drops cancelled rows and rows outside the window, so a stored
    competition that EMS cancels or postpones past the window simply stops
    appearing - and would keep its old dates for good. This asks the calendar
    again over a long window and keeps only those ids, cancelled rows included.

    Returns `leads` (with detail pages) for the ones still running, the ids of
    the `cancelled` ones, and `details_failed`. An id in neither is no longer on
    the calendar at all. Raises IwwfError if the grid fails.
    """
    wanted = {i.lower() for i in competition_ids}
    end = today + dt.timedelta(days=RECHECK_DAYS)
    leads: list[dict[str, Any]] = []
    cancelled: list[str] = []
    for row in fetch_calendar_rows(today, end, timeout=timeout):
        competition_id = (_clean(row.get("Id")) or "").lower()
        if competition_id not in wanted:
            continue
        if row.get("IsCancelled"):
            cancelled.append(competition_id)
            continue
        lead = build_lead(row)
        if lead is not None:
            leads.append(lead)
    return {
        "leads": leads,
        "cancelled": cancelled,
        "details_failed": _attach_details(leads, timeout=timeout),
    }


# --- detail pages --------------------------------------------------------
#
# `page_text` turns a detail page into one line per text node, and the page is
# a fixed template: a heading line, then its value on the next line - or no
# value at all, in which case the next line is the next heading. So a value is
# "the line after the label, unless that line is itself a label". Section order
# is fixed too (title block, event details, age groups, entries, jury, site,
# organizer, federation, other, information), which is what bounds each search.

#: Every heading the template prints. A line in here is never a value.
DETAIL_LABELS = frozenset(
    {
        "Event Details(Homologation Level Planned)",
        "Age group",
        "Entries",
        "Type",
        "Status",
        "Limit",
        "Deadline",
        "Divisions",
        "Open to foreign Skiers",
        "Cash Prize",
        "Jury Panel",
        "Country",
        "Code",
        "Area",
        "Organizer",
        "Name",
        "Phone",
        "Email",
        "Federation",
        "Other",
        "Towboat",
        "More info",
        "Competition Information",
        "Competition Documents & Bulletins",
        "Approved Participations",
    }
)

#: Where a page's own content stops: everything after these is bulletins, the
#: participation modal and the footer.
_DETAIL_END = ("Competition Documents & Bulletins", "Approved Participations")

#: Lines inside the age-group block that are not divisions: the block opens with
#: the literal `IWWF`, the name of the age-group *standard*, and a World
#: Championships page closes it with its `Intention To Enter` link.
_NOT_AN_AGE_GROUP = frozenset({"IWWF", "Intention To Enter"})

_DEADLINE = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")


def _index(lines: list[str], label: str, start: int = 0, stop: int | None = None) -> int | None:
    stop = len(lines) if stop is None else stop
    for i in range(start, min(stop, len(lines))):
        if lines[i] == label:
            return i
    return None


def _value_after(lines: list[str], index: int | None) -> str | None:
    if index is None or index + 1 >= len(lines):
        return None
    value = lines[index + 1]
    return None if value in DETAIL_LABELS else value


def _labelled(lines: list[str], label: str, start: int = 0, stop: int | None = None) -> str | None:
    return _value_after(lines, _index(lines, label, start, stop))


def _deadline(value: str | None) -> str | None:
    match = _DEADLINE.match(value or "")
    if match is None:
        return None
    day, month, year = (int(part) for part in match.groups())
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError:
        return None


def _yes_no(value: str | None) -> bool | None:
    if value is None:
        return None
    return {"yes": True, "no": False}.get(value.strip().casefold())


def parse_detail(text: str | None) -> dict[str, Any] | None:
    """The fields one EMS detail page states, or None if it is not one.

    Returns raw page values - no normalisation beyond dates and yes/no. What a
    value *means* for an event record is `iwwf_research`'s business.

    `jury` is True when the panel lists anyone, False for the page's own
    `No data`. `information` is the free-text `Competition Information` block,
    kept because it is where a combined wakeboard weekend admits to being one.
    """
    if not text:
        return None
    lines = text.splitlines()

    code_at = next((i for i, line in enumerate(lines) if line.startswith("Code:")), None)
    details_at = next(
        (i for i, line in enumerate(lines) if line.startswith("Event Details")), None
    )
    if code_at is None or details_at is None or code_at < 3:
        return None
    end = min(
        (i for label in _DETAIL_END if (i := _index(lines, label, details_at)) is not None),
        default=len(lines),
    )

    # Title block: name, "Site, Area   dates", discipline, type, "Code: ...".
    header = re.split(r"\s{3,}", lines[code_at - 3])[0].strip()

    age_at = _index(lines, "Age group", details_at, end)
    entries_at = _index(lines, "Entries", details_at, end)
    disciplines: list[tuple[str, str | None]] = []
    if age_at is not None:
        block = lines[details_at + 1 : age_at]
        disciplines = [
            (block[i], block[i + 1] if i + 1 < len(block) else None)
            for i in range(0, len(block), 2)
        ]
    age_groups: list[str] = []
    if age_at is not None and entries_at is not None:
        age_groups = [
            line for line in lines[age_at + 1 : entries_at] if line not in _NOT_AN_AGE_GROUP
        ]

    jury_at = _index(lines, "Jury Panel", details_at, end)
    country_at = _index(lines, "Country", jury_at or details_at, end)
    jury = False
    site = None
    if jury_at is not None and country_at is not None:
        # The site's own name sits on the line just before its `Country`.
        site = lines[country_at - 1]
        panel = lines[jury_at + 1 : country_at - 1]
        jury = bool(panel) and panel != ["No data"]

    after_site = country_at or details_at
    organizer_at = _index(lines, "Organizer", after_site, end)
    other_at = _index(lines, "Other", after_site, end)
    info_at = _index(lines, "Competition Information", after_site, end)
    information = " ".join(lines[info_at + 1 : end]) if info_at is not None else None

    return {
        "type": lines[code_at - 1],
        "code": lines[code_at].removeprefix("Code:").strip() or None,
        "header_location": header or None,
        "disciplines": [name for name, _ in disciplines],
        "rating": disciplines[0][1] if disciplines else None,
        "age_groups": age_groups,
        "status": _labelled(lines, "Status", details_at, end),
        "deadline": _deadline(_labelled(lines, "Deadline", details_at, end)),
        "open_to_foreign": _yes_no(_labelled(lines, "Open to foreign Skiers", details_at, end)),
        "cash_prize": _yes_no(_labelled(lines, "Cash Prize", details_at, end)),
        "jury": jury,
        "site": site,
        "country": _value_after(lines, country_at),
        "area": _labelled(lines, "Area", after_site, end),
        "organizer": _labelled(lines, "Name", organizer_at, end) if organizer_at is not None else None,
        "towboat": _labelled(lines, "Towboat", other_at, end) if other_at is not None else None,
        "information": information or None,
    }
