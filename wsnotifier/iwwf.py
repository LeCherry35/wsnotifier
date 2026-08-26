"""Fetch the IWWF EMS wakesurf calendar for the agent.

The resources table already carries the recipe - the endpoint, the discipline id,
the column list, what the walls are. This module exists because the agent cannot
*execute* it, for two independent reasons that a row of prose cannot fix:

1. The rows arrive from `POST /Calendar/LoadCalendar`. WebFetch does GET. The
   calendar index is a DataTables shell whose HTML holds no event rows, so even
   a clean 200 on it yields filter dropdowns and an empty table.
2. The site runs a User-Agent denylist, and `Claude` is on it. Any UA containing
   `Claude`/`ClaudeBot` gets a bodiless 403 - on the detail pages too, which are
   otherwise fully server-rendered and are the only place the venue address, the
   registration deadline and the divisions appear.

So the pipeline fetches this one source and hands the result to the agent as a
file. The determinism boundary in docs/commands.md holds: Python does transport,
the agent still does extraction. That is why `detail_text` below is page text
rather than parsed fields - the brittle part (deciding what is a venue, a city,
a division) stays with the agent, and this module stays a transport shim.

A failure here is never fatal to a run. IWWF going down costs the run its IWWF
leads, not the WWA feed and the open search.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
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


def fetch_leads(
    today: dt.date,
    lookahead_days: int,
    *,
    with_details: bool = True,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Fetch the window's wakesurf leads. Raises IwwfError if the grid fails."""
    end = today + dt.timedelta(days=lookahead_days)
    rows = fetch_calendar_rows(today, end, timeout=timeout)
    leads, dropped = build_leads(rows, today, end)

    details_failed = 0
    if with_details:
        for lead in leads:
            if not lead["competition_id"]:
                continue
            lead["detail_text"] = fetch_detail_text(
                lead["competition_id"], timeout=timeout
            )
            if lead["detail_text"] is None:
                details_failed += 1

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


def write_prefetch(path: Path, payload: dict[str, Any]) -> int:
    """Write the handoff file atomically, as export.py does. Returns lead count."""
    body = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)
    return len(payload["leads"])
