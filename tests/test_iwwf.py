"""Offline tests for the IWWF fetcher, against a captured grid response.

Nothing here touches the network. `tests/fixtures/iwwf-calendar.json` is a real
`POST /Calendar/LoadCalendar` response for the whole 2026 season (25 wakesurf
competitions), captured 2026-08-21.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from wsnotifier import iwwf

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def rows() -> list[dict]:
    raw = json.loads((FIXTURES / "iwwf-calendar.json").read_text(encoding="utf-8"))
    return raw["data"]


# --- the day-shift regression -------------------------------------------


def test_epoch_is_not_read_as_utc():
    """`/Date(1787346000000)/` is 21 Aug 21:00 UTC but the site shows 22 Aug.

    The epochs encode midnight in a UTC+2/+3 server timezone. Reading them as
    UTC lands on the previous day, which is the whole reason local_date exists.
    """
    value = "/Date(1787346000000)/"
    naive_utc = dt.datetime.fromtimestamp(1787346000, dt.UTC).date()

    assert naive_utc == dt.date(2026, 8, 21)
    assert iwwf.local_date(value) == dt.date(2026, 8, 22)


def test_every_fixture_row_matches_the_sites_own_date_label(rows):
    """The strongest check available: epochs against the grid's printed label.

    If a future change to local_date reintroduces an off-by-one, or the server
    moves timezone, this fails on all 25 rows at once.
    """
    checked = 0
    for row in rows:
        displayed = iwwf.parse_display_range(row["CompetitionDate"])
        assert displayed is not None, f"unparsed label {row['CompetitionDate']!r}"
        assert iwwf.local_date(row["StartDate"]) == displayed[0]
        assert iwwf.local_date(row["EndDate"]) == displayed[1]
        checked += 1
    assert checked == 25


def test_local_date_survives_a_negative_utc_offset():
    """The 12-hour shift has to work either side of UTC, not just east of it."""
    # 2026-06-15 05:00 UTC = midnight local at UTC-5.
    assert iwwf.local_date("/Date(1781499600000)/") == dt.date(2026, 6, 15)


def test_min_value_epoch_is_none():
    """.NET DateTime.MinValue means "unset", not the year 1."""
    assert iwwf.local_date("/Date(-62135596800000)/") is None
    assert iwwf.local_date(None) is None
    assert iwwf.local_date("not a date") is None


# --- display label parsing ----------------------------------------------


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("22 Aug 2026", (dt.date(2026, 8, 22), dt.date(2026, 8, 22))),
        ("11-13 Sep 2026", (dt.date(2026, 9, 11), dt.date(2026, 9, 13))),
        ("31 Jan - 1 Feb 2026", (dt.date(2026, 1, 31), dt.date(2026, 2, 1))),
        ("9-17 Oct 2026", (dt.date(2026, 10, 9), dt.date(2026, 10, 17))),
        # Year has to be carried back, not forward, across new year.
        ("30 Dec - 2 Jan 2027", (dt.date(2026, 12, 30), dt.date(2027, 1, 2))),
    ],
)
def test_display_ranges(label, expected):
    assert iwwf.parse_display_range(label) == expected


@pytest.mark.parametrize("label", ["", None, "sometime in spring", "1-2-3 Jan 2026"])
def test_unparseable_labels_are_none(label):
    assert iwwf.parse_display_range(label) is None


# --- lead building -------------------------------------------------------


def test_cancelled_events_are_dropped(rows):
    leads, dropped = iwwf.build_leads(rows, dt.date(2026, 1, 1), dt.date(2026, 12, 31))
    assert dropped["cancelled"] == 1
    assert len(leads) == 24
    assert all("CANCEL" not in lead["name"].upper() for lead in leads)


def test_the_window_is_reapplied_locally(rows):
    """The server matches any overlap, so it returns events starting earlier.

    Without the local filter those reach the agent and violate SKILL.md's
    "no start_date in the past" rule.
    """
    start, end = dt.date(2026, 8, 21), dt.date(2026, 9, 18)
    leads, dropped = iwwf.build_leads(rows, start, end)

    assert dropped["out_of_window"] == 24 - len(leads)
    assert len(leads) == 7
    for lead in leads:
        assert start <= dt.date.fromisoformat(lead["start_date"]) <= end


def test_leads_carry_the_fields_the_agent_needs(rows):
    leads, _ = iwwf.build_leads(rows, dt.date(2026, 9, 11), dt.date(2026, 9, 13))
    france = next(lead for lead in leads if lead["country_code"] == "FRA")

    assert france["name"] == "Championnat de France de WAKESURF 2026"
    assert france["start_date"] == "2026-09-11"
    assert france["end_date"] == "2026-09-13"
    assert france["dates_agree"] is True
    assert france["discipline"] == "Wakesurf"
    assert france["competition_code"] == "26FRA049"
    assert france["site_name"] == "Aix'N'Ride"
    assert france["detail_url"] == (
        "https://ems.iwwf.sport/Competitions/Details"
        f"?Id={france['competition_id']}"
    )
    # Filled in by fetch_leads, not by build_leads.
    assert france["detail_text"] is None


def test_names_keep_their_original_characters(rows):
    """SKILL.md forbids translating or normalising a name. Round trip proves it."""
    leads, _ = iwwf.build_leads(rows, dt.date(2026, 1, 1), dt.date(2026, 12, 31))
    names = {lead["name"] for lead in leads}
    assert any("’" in name for name in names), "curly apostrophe must survive"
    assert "Campionati Assoluti Wakesurf 2026" in names


def test_leads_are_sorted_by_date_then_name(rows):
    leads, _ = iwwf.build_leads(rows, dt.date(2026, 1, 1), dt.date(2026, 12, 31))
    keys = [(lead["start_date"], lead["name"]) for lead in leads]
    assert keys == sorted(keys)


def test_a_row_without_a_name_or_start_date_is_unusable():
    assert iwwf.build_lead({"CompetitionName": "X", "StartDate": None}) is None
    assert iwwf.build_lead({"StartDate": "/Date(1787346000000)/"}) is None


def test_an_end_before_the_start_is_dropped_not_kept():
    lead = iwwf.build_lead(
        {
            "Id": "abc",
            "CompetitionName": "Backwards Cup",
            "StartDate": "/Date(1787346000000)/",  # 22 Aug 2026
            "EndDate": "/Date(1786741200000)/",  # 15 Aug 2026
        }
    )
    assert lead is not None
    assert lead["start_date"] == "2026-08-22"
    assert lead["end_date"] is None


def test_dates_agree_is_none_when_the_label_cannot_be_parsed():
    """Unknown is not the same as disagreement, and must not read as one."""
    lead = iwwf.build_lead(
        {
            "Id": "abc",
            "CompetitionName": "Mystery Cup",
            "StartDate": "/Date(1787346000000)/",
            "CompetitionDate": "TBC",
        }
    )
    assert lead["dates_agree"] is None


def test_attachment_filenames_are_collected(rows):
    leads, _ = iwwf.build_leads(rows, dt.date(2026, 8, 22), dt.date(2026, 8, 22))
    austria = leads[0]
    assert any(name.endswith(".pdf") for name in austria["attachments"])


# --- page text and output ------------------------------------------------


def test_page_text_drops_scripts_and_styles():
    text = iwwf.page_text(
        "<html><head><style>body{color:red}</style>"
        "<script>var x = 1 < 2;</script></head>"
        "<body><h1>Aix&#39;N&#39;Ride</h1><p>11-13 Sep 2026</p></body></html>"
    )
    assert "color:red" not in text
    assert "var x" not in text
    assert "Aix'N'Ride" in text
    assert "11-13 Sep 2026" in text


def test_calendar_body_sends_all_nine_columns_and_dd_mm_yyyy():
    """A partial column array makes the endpoint return a 500 HTML error page."""
    import urllib.parse

    body = urllib.parse.parse_qs(
        iwwf._calendar_body(dt.date(2026, 8, 21), dt.date(2026, 9, 18)).decode()
    )
    assert body["startdate"] == ["21/08/2026"]
    assert body["enddate"] == ["18/09/2026"]
    assert body["discipline"] == [iwwf.WAKESURF_DISCIPLINE_ID]
    for index, column in enumerate(iwwf.GRID_COLUMNS):
        assert body[f"columns[{index}][name]"] == [column]


def test_bad_json_from_the_calendar_raises_iwwf_error(monkeypatch):
    monkeypatch.setattr(iwwf, "_read", lambda *a, **k: "<html>500</html>")
    with pytest.raises(iwwf.IwwfError, match="did not return JSON"):
        iwwf.fetch_calendar_rows(dt.date(2026, 8, 21), dt.date(2026, 9, 18))


def test_fetch_by_id_returns_only_the_asked_ids_cancelled_ones_as_ids(monkeypatch, rows):
    """Out-of-window and cancelled rows `build_leads` drops, looked up by id."""
    windows = []

    def calendar(start, end, **kwargs):
        windows.append((start, end))
        return rows

    monkeypatch.setattr(iwwf, "fetch_calendar_rows", calendar)
    monkeypatch.setattr(iwwf, "fetch_detail_text", lambda competition_id, **kwargs: "page")
    cancelled = "4D3F6F3F-EDE4-4DB6-A9C1-92AA2F36FF54"
    worlds = "b4b2d3a5-6fb6-4ad1-9579-ad760b660aca"
    unknown = "00000000-0000-0000-0000-000000000000"

    found = iwwf.fetch_by_id({cancelled, worlds, unknown}, dt.date(2026, 1, 1))

    assert windows == [(dt.date(2026, 1, 1), dt.date(2026, 1, 1) + dt.timedelta(days=iwwf.RECHECK_DAYS))]
    assert found["cancelled"] == [cancelled.lower()]
    assert [lead["competition_id"] for lead in found["leads"]] == [worlds]
    assert found["leads"][0]["detail_text"] == "page"
    assert found["details_failed"] == 0
