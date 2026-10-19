"""Offline tests for the iwwfed-ea.net reader.

Nothing here touches the network. The two fixtures are real skiers-list pages
captured 2026-09-07: `iwwfea-skiers-list.html` is the 2026 Chinese Taipei Wake
Open (48 riders, 6 countries, and foreign entrants marked `*JPN` in the country
cell), `iwwfea-skiers-list-national.html` the Ukrainian Championships (61 riders,
all UKR) - an international and a national, which are the two shapes the counts
have to read correctly.

`iwwfea-timetable.html` and `iwwfea-heat-results.html` are the European
Wakesurf Cup (26ITA019) captured on its first day, 2026-09-25: a timetable with
its qualifying heats scored and none of its finals, and the results of one of
those heats. `iwwfea-final-results.html` is a final's results page, from the
2026 Worlds (26IWWF10) on 2026-10-18: the same table with a bib between rank
and name. `iwwfea-skiers-list-bibs.html` is that competition's skiers list,
captured 2026-10-19: every row opens with the bib, `(56)`, before the name.

Everything in the module under test is stubbed at one of two seams, `_read` and
`_status`, exactly as `tests/test_iwwf.py` stubs `iwwf._read`.
"""

from __future__ import annotations

import urllib.error
from pathlib import Path

import pytest

from wsnotifier import iwwfea

FIXTURES = Path(__file__).parent / "fixtures"

TPE = "26TPE006"
UKR = "26UKR003"


@pytest.fixture
def page(monkeypatch):
    """Serve a captured page for every read, and record what was asked for."""

    def serve(name: str):
        raw = (FIXTURES / name).read_text(encoding="iso-8859-1")
        asked: list[str] = []

        def _read(url, *, timeout):
            asked.append(url)
            return raw

        monkeypatch.setattr(iwwfea, "_read", _read)
        return asked

    return serve


@pytest.fixture
def status(monkeypatch):
    """Answer a fixed status code to every HEAD, and record the URLs."""

    def serve(code: int):
        asked: list[str] = []

        def _status(url, *, timeout):
            asked.append(url)
            return code

        monkeypatch.setattr(iwwfea, "_status", _status)
        return asked

    return serve


def _explode(exc):
    def boom(url, *, timeout):
        raise exc

    return boom


# --- the addresses -------------------------------------------------------
#
# The whole module rests on these being derivable, so they are pinned against
# the real URLs observed on the site rather than against themselves.


def test_the_addresses_are_the_ones_the_site_actually_serves():
    assert iwwfea.event_url(UKR) == "https://www.iwwfed-ea.net/wakesurf/26UKR003/"
    assert iwwfea.startlist_url(UKR) == (
        "https://www.iwwfed-ea.net/competition.php"
        "?cc=S-26UKR003&page=all_skiers_list"
    )
    assert iwwfea.judges_url(UKR) == (
        "https://www.iwwfed-ea.net/competition.php?cc=S-26UKR003&page=panel"
    )
    assert iwwfea.timetable_url(UKR) == (
        "https://www.iwwfed-ea.net/competition.php?cc=S-26UKR003&page=TimeTable"
    )


def test_the_results_file_takes_its_year_from_the_code():
    """`26UKR003` lives under `/wakesurf/26/`, and nothing else supplies the 26.

    This is what keeps the address a pure function of the code rather than
    something needing the event's dates - which for a run crossing new year
    would disagree with the code anyway.
    """
    assert iwwfea.results_url(UKR) == (
        "https://www.iwwfed-ea.net/wakesurf/26/26UKR003/26UKR003.pdf"
    )
    assert iwwfea.results_url("27SUI001").endswith("/wakesurf/27/27SUI001/27SUI001.pdf")


# --- the start list ------------------------------------------------------


def test_an_international_start_list_counts_riders_and_countries(page):
    asked = page("iwwfea-skiers-list.html")

    assert iwwfea.roster(TPE) == iwwfea.Roster(riders=48, countries=6)
    assert asked == [iwwfea.startlist_url(TPE)]


def test_a_national_championship_is_one_country_not_none(page):
    """61 riders and a single country is a real answer, and the commonest one.

    Worth its own test because "1 country" is the shape most likely to look like
    a bug to somebody later and get 'fixed' into being suppressed.
    """
    page("iwwfea-skiers-list-national.html")

    assert iwwfea.roster(UKR) == iwwfea.Roster(riders=61, countries=1)


def test_a_foreign_entrant_is_counted_under_a_clean_country_code(page):
    """The country *cell* reads `*JPN`; the flag's alt reads `JPN`.

    Counting flags rather than cells is what makes the asterisk somebody else's
    problem. If this ever counts cells again, the Taipei page reads as more
    countries than there are - JPN beside *JPN, MAS beside *MAS, and so on.
    """
    raw = (FIXTURES / "iwwfea-skiers-list.html").read_text(encoding="iso-8859-1")
    assert "*JPN" in raw, "fixture no longer contains a foreign entrant"
    page("iwwfea-skiers-list.html")

    counted = iwwfea.roster(TPE)
    assert counted is not None
    assert counted.countries == 6


def test_a_page_with_no_riders_is_none_rather_than_zero(monkeypatch):
    """An empty list and markup that moved are indistinguishable from here.

    Only one of them should ever reach a reader, and neither should reach one as
    "0 riders" - so the module refuses to answer at all.
    """
    monkeypatch.setattr(iwwfea, "_read", lambda url, *, timeout: "<html>nothing</html>")

    assert iwwfea.roster(UKR) is None


def test_a_page_stamped_with_another_competition_is_refused(monkeypatch):
    """The scoring software names what it scored, so a wrong page is catchable."""
    raw = (FIXTURES / "iwwfea-skiers-list.html").read_text(encoding="iso-8859-1")
    monkeypatch.setattr(iwwfea, "_read", lambda url, *, timeout: raw)

    assert iwwfea.roster(TPE) is not None
    assert iwwfea.roster(UKR) is None


def test_an_unreachable_start_list_is_none(monkeypatch):
    monkeypatch.setattr(iwwfea, "_read", _explode(urllib.error.URLError("down")))

    assert iwwfea.roster(UKR) is None


# --- is it there, are the results out ------------------------------------


def test_a_404_is_a_real_answer_and_a_failure_is_not(status, monkeypatch):
    """The distinction the whole probe turns on.

    False is stored - "this competition is not on that platform", "the results
    are not out" - and None is not. Collapsing them would let a site having a
    bad afternoon read as a competition that never happened.
    """
    status(404)
    assert iwwfea.has_page(UKR) is False
    assert iwwfea.results_ready(UKR) is False

    monkeypatch.setattr(iwwfea, "_status", _explode(TimeoutError("slow")))
    assert iwwfea.has_page(UKR) is None
    assert iwwfea.results_ready(UKR) is None


def test_a_200_on_the_results_file_means_the_competition_is_over(status):
    asked = status(200)

    assert iwwfea.results_ready(UKR) is True
    assert asked == [iwwfea.results_url(UKR)]


def test_has_page_asks_the_landing_page(status):
    asked = status(200)

    assert iwwfea.has_page(UKR) is True
    assert asked == [iwwfea.event_url(UKR)]


# --- learning the code ---------------------------------------------------


DETAIL_TEXT = """
2026 Ukrainian Wakesurf Championships
BreakWater Club, Kyiv   5-6 Sep 2026
Wakesurf
National competition
Code: 26UKR003
National:
Site
Country
Ukraine
Code
UKR0007
"""


def test_the_competition_code_wins_over_the_site_code():
    """Both are labelled `Code` on the EMS page and the site's comes second.

    A looser pattern than `Code:` plus the `26UKR003` shape reads `UKR0007` -
    the site code - and every address built from it 404s.
    """
    assert iwwfea.code_in(DETAIL_TEXT) == "26UKR003"


def test_no_code_in_the_text_is_none():
    assert iwwfea.code_in("Wakesurf\nNo code here\n") is None
    assert iwwfea.code_in(None) is None


def test_a_code_already_in_the_url_costs_no_request(monkeypatch):
    monkeypatch.setattr(
        iwwfea.iwwf, "fetch_detail_text", _explode(AssertionError("fetched anyway"))
    )

    assert (
        iwwfea.code_from_source("https://www.iwwfed-ea.net/wakesurf/26UKR003/") == UKR
    )


def test_an_ems_source_url_is_read_off_its_detail_page(monkeypatch):
    seen: list[str] = []

    def fetch(competition_id, *, timeout):
        seen.append(competition_id)
        return DETAIL_TEXT

    monkeypatch.setattr(iwwfea.iwwf, "fetch_detail_text", fetch)
    guid = "d7906cb1-b1cd-49da-8b48-af98f78901cb"

    assert (
        iwwfea.code_from_source(
            f"https://ems.iwwf.sport/Competitions/Details?Id={guid}"
        )
        == UKR
    )
    assert seen == [guid]


def test_a_source_url_from_anywhere_else_costs_no_request(monkeypatch):
    """The coverage limit of the feature, asserted rather than assumed.

    An event found on an organizer's own site has no code to learn and must not
    provoke a request looking for one.
    """
    monkeypatch.setattr(
        iwwfea.iwwf, "fetch_detail_text", _explode(AssertionError("fetched anyway"))
    )

    assert iwwfea.code_from_source("https://someclub.example/comp/summer-jam") is None
    assert iwwfea.code_from_source(None) is None


def test_a_detail_page_that_cannot_be_fetched_is_none(monkeypatch):
    monkeypatch.setattr(
        iwwfea.iwwf, "fetch_detail_text", lambda competition_id, *, timeout: None
    )
    guid = "d7906cb1-b1cd-49da-8b48-af98f78901cb"

    assert (
        iwwfea.code_from_source(
            f"https://ems.iwwf.sport/Competitions/Details?Id={guid}"
        )
        is None
    )


# --- the start list, named --------------------------------------------------


def test_every_entrant_is_named_on_a_national_page(page):
    """61 riders, and the count agrees with the flags `roster` counts.

    The two functions read the same page by different routes - `roster` counts
    flag images, `entrants` reads rows - so agreement is a real check that no
    row was skipped rather than a restatement of one number.
    """
    page("iwwfea-skiers-list-national.html")

    found = iwwfea.entrants(UKR)

    assert found is not None
    assert len(found) == 61 == iwwfea.roster(UKR).riders
    assert found[0] == iwwfea.Entrant(
        "Dashkevych Aleksa", "UKR", "U 9 F Wake Skim", "Flip Club", 2017, "F"
    )


def test_the_discipline_column_moves_and_both_are_read(page):
    """The bug the positional reader had: surf and skim are not in one column.

    On 26UKR003 a Wake Skim entry carries its discipline one cell further right
    than a Wake Surf entry, padded with an empty cell. Reading a fixed index
    dropped all 7 surf riders and left the count 7 short of the flags.
    """
    page("iwwfea-skiers-list-national.html")

    divisions = {entrant.division for entrant in iwwfea.entrants(UKR)}

    assert any(division.endswith("Wake Surf") for division in divisions)
    assert any(division.endswith("Wake Skim") for division in divisions)


def test_a_foreign_entrant_keeps_a_clean_country(page):
    """`*JPN` in the cell, `JPN` on the flag. The asterisk never reaches a row.

    Same reason `_FLAG` reads the `alt` rather than the country cell beside it:
    the marker is a fact about the entry, not part of the country's name.
    """
    page("iwwfea-skiers-list.html")

    found = iwwfea.entrants(TPE)

    assert len(found) == 48
    assert all(entrant.country.isalpha() for entrant in found)
    assert "JPN" in {entrant.country for entrant in found}


def test_an_international_list_names_no_club(page):
    """Its club column repeats the rider's country, which is not a club."""
    page("iwwfea-skiers-list.html")

    found = iwwfea.entrants(TPE)

    assert {entrant.club for entrant in found} == {""}
    assert found[0].birth_year == 2012 and found[0].gender == "F"


def test_a_world_championship_list_reads_the_name_past_the_bib(page):
    """The Worlds list opens each row with the bib, `(56)`.

    Read from the left, the bib was the name and the name the club: on
    2026-10-18 that stored 120 riders as numbers.
    """
    page("iwwfea-skiers-list-bibs.html")

    found = iwwfea.entrants("26IWWF10")

    assert len(found) == 120 == iwwfea.roster("26IWWF10").riders
    assert found[0] == iwwfea.Entrant(
        "Chalaupka Luis", "AUT", "U18 M Wake Surf", "", 2010, "M", bib="56"
    )
    assert not [e.name for e in found if not any(ch.isalpha() for ch in e.name)]
    # International: the cell after the name repeats the country.
    assert {entrant.club for entrant in found} == {""}
    # Two riders of one name, told apart by bib and birth year.
    assert [(e.bib, e.birth_year) for e in found if e.name == "Solovev Andrei"] == [
        ("109", 1985),
        ("113", 2014),
    ]


def test_a_list_without_bibs_has_none(page):
    page("iwwfea-skiers-list-national.html")
    assert {entrant.bib for entrant in iwwfea.entrants(UKR)} == {None}


def test_entrants_from_a_page_that_will_not_load_is_none(monkeypatch):
    monkeypatch.setattr(iwwfea, "_read", _explode(urllib.error.URLError("down")))

    assert iwwfea.entrants(UKR) is None


def test_entrants_from_somebody_elses_competition_is_none(page):
    """The same stamp check `roster` makes, for the same reason."""
    page("iwwfea-skiers-list-national.html")

    assert iwwfea.entrants(TPE) is None


# --- finals and podiums --------------------------------------------------

ITA = "26ITA019"


def test_every_final_is_read_off_the_timetable_in_running_order(page):
    asked = page("iwwfea-timetable.html")

    finals = iwwfea.finals(ITA)

    assert asked == [iwwfea.timetable_url(ITA)]
    assert len(finals) == 14
    assert finals[0] == iwwfea.Final("Amateur Women Combined", None)
    assert finals[-1].division == "Open Men Wake Skim"
    # Qualifications, LCQs, briefings and ceremonies are not finals.
    assert all("Heat" not in final.division for final in finals)


def test_an_unscored_final_has_no_results_page(page):
    """The first day's capture: every qualifier scored, no final yet."""
    page("iwwfea-timetable.html")
    assert all(final.page is None for final in iwwfea.finals(ITA))


def test_a_scored_final_carries_its_results_page():
    row = (
        '<td align="left" width="36">&nbsp;</td>'
        '<td align="left"><b>&nbsp;Following</b></td>'
        '<td align="left">&nbsp;Open Men Wake Surf Final</td>'
        '<td align="left">&nbsp;</td>'
        '<td align=LEFT>&nbsp;<a href="/competition.php?cc=S-26ITA019'
        '&page=men_wake_surf_final_startlist">start list</a>&nbsp</td>'
        '<td align=LEFT>&nbsp;<a href="/competition.php?cc=S-26ITA019'
        '&page=men_wake_surf_final_startlist_r">results</a>&nbsp</td>'
    )
    assert iwwfea._final(row) == iwwfea.Final(
        "Open Men Wake Surf", "men_wake_surf_final_startlist_r"
    )


def test_a_timetable_that_will_not_load_is_none(monkeypatch):
    monkeypatch.setattr(iwwfea, "_read", _explode(urllib.error.URLError("down")))
    assert iwwfea.finals(ITA) is None


def test_the_podium_is_the_top_three_with_clean_country_codes(page):
    asked = page("iwwfea-heat-results.html")

    podium = iwwfea.podium(ITA, "men_s1_wake_surf_qualifications_startlist_r")

    assert asked == [
        iwwfea.heat_results_url(ITA, "men_s1_wake_surf_qualifications_startlist_r")
    ]
    assert podium == [
        iwwfea.Placing(1, "Edwards Anthony", "GBR"),
        iwwfea.Placing(2, "Perren Mathieu", "SUI"),
        iwwfea.Placing(3, "Erba Matia", "SUI"),
    ]


def test_a_final_reads_the_name_past_the_bib(page):
    """A final's results page puts the bib, `(170)`, between rank and name.

    Captured from the 2026 Worlds (26IWWF10), Open Men Wake Skim final.
    """
    page("iwwfea-final-results.html")

    assert iwwfea.podium("26IWWF10", "men_wake_skim_final_startlist_r") == [
        iwwfea.Placing(1, "Lambert Jett", "USA", "170"),
        iwwfea.Placing(2, "Stewart Tyler", "USA", "171"),
        iwwfea.Placing(3, "Scokaert Olivier", "FRA", "70"),
    ]


def test_a_tie_on_the_podium_is_kept(monkeypatch):
    def row(rank, name, country):
        return (
            f"<tr><td>{rank}</td><td>{name}</td><td>{country}</td>"
            f'<td><img src="/flags/all_flags.gif" alt="{country}" '
            f'class="flag_{country.lower()}"></td><td>70,00</td></tr>'
        )

    raw = "".join(
        [row(1, "A", "GBR"), row(2, "B", "SUI"), row(2, "C", "GER"), row(4, "D", "ITA")]
    )
    monkeypatch.setattr(iwwfea, "_read", lambda url, *, timeout: raw)

    assert [p.rank for p in iwwfea.podium(ITA, "x_r")] == [1, 2, 2]


def test_an_unscored_results_page_is_none(monkeypatch):
    """The site answers 200 with an empty table, never 404."""
    monkeypatch.setattr(
        iwwfea, "_read", lambda url, *, timeout: "<table><tr><td>Name</td></tr></table>"
    )
    assert iwwfea.podium(ITA, "men_wake_surf_final_startlist_r") is None
