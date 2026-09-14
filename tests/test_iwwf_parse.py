"""EMS detail pages to event fields, offline.

`tests/fixtures/iwwf-leads.sample.json` is a real prefetch from 2026-08-27:
seven wakesurf competitions with the text of each one's detail page. Between
them they cover every shape the template takes - a jury and none, a deadline
and none, a boat, an undecided boat and no boat, a street address for an area,
and a combined wakeboard weekend admitted to only in prose.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wsnotifier import iwwf, iwwf_research

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def leads() -> dict[str, dict]:
    raw = json.loads((FIXTURES / "iwwf-leads.sample.json").read_text(encoding="utf-8"))
    return {lead["competition_code"]: lead for lead in raw["leads"]}


def _detail(leads, code):
    return iwwf.parse_detail(leads[code]["detail_text"])


def test_every_fixture_page_parses(leads):
    for code, lead in leads.items():
        detail = iwwf.parse_detail(lead["detail_text"])
        assert detail is not None, code
        # The competition code, not the site code the page also labels `Code`.
        assert detail["code"] == code
        assert detail["disciplines"] == ["Surf", "Skim"]
        assert "IWWF" not in detail["age_groups"]


def test_france_reads_every_label(leads):
    detail = _detail(leads, "26FRA049")

    assert detail["type"] == "National Championships"
    assert detail["rating"] == "3 STAR"
    assert detail["age_groups"] == ["30+", "40+", "Ama", "Open", "U12", "U14", "U18"]
    assert detail["deadline"] == "2026-09-07"
    assert detail["open_to_foreign"] is True
    assert detail["cash_prize"] is False
    assert detail["jury"] is True
    assert detail["site"] == "Aix'N'Ride"
    assert detail["country"] == "France"
    assert detail["area"] == "Baie de Mémard Chemin de la Roselière 73100 Aix-les-Bains"
    assert detail["organizer"] == "RAVOIRE stephanie + FFSNW"
    assert detail["towboat"] == "TIGE"


def test_a_label_with_no_value_is_none_not_the_next_label(leads):
    """`Deadline` then `Divisions`: the page printed no deadline."""
    italy = _detail(leads, "26ITA011")
    assert italy["deadline"] is None
    assert italy["towboat"] is None


def test_a_worlds_entry_link_is_not_an_age_group(leads):
    """The 2026 Worlds page closes its age groups with an `Intention To Enter` link."""
    text = leads["26FRA049"]["detail_text"].replace(
        "U18\nEntries", "U18\nIntention To Enter\nEntries", 1
    )
    assert iwwf.parse_detail(text)["age_groups"][-1] == "U18"


def test_no_data_is_no_jury(leads):
    assert _detail(leads, "26TPE006")["jury"] is False
    assert _detail(leads, "26UKR003")["jury"] is False


def test_the_information_block_is_kept(leads):
    assert "Wakeboard" in _detail(leads, "26CHN003")["information"]
    assert _detail(leads, "26GRE013")["information"] is None


def test_not_a_detail_page_is_none():
    assert iwwf.parse_detail(None) is None
    assert iwwf.parse_detail("IWWF\nEvent Management System\nNews") is None


# --- records -------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "level"),
    [
        ("World Championships", "world"),
        ("Confederation Championships", "continental"),
        ("National Championships", "national"),
        ("National competition", "national"),
        ("International competition", "international"),
        ("NatCH", "national"),
        ("INTER", "international"),
        ("GSRT", "local"),
        (None, "local"),
    ],
)
def test_level_is_iwwfs_own_type(value, level):
    assert iwwf_research.level_for(value) == level


def test_a_record_carries_what_the_page_states(leads):
    record = iwwf_research.build_candidate(leads["26FRA049"]).record

    assert record["name"] == "Championnat de France de WAKESURF 2026"
    assert record["level"] == "national"
    assert record["country"] == "France"
    assert record["venue"] == "Aix'N'Ride"
    assert record["sanctioning_body"] == "IWWF"
    assert record["registration_deadline"] == "2026-09-07"
    assert record["judges_url"] == leads["26FRA049"]["detail_url"]
    assert record["categories"] == ["Surf", "Skim", "30+", "40+", "Ama", "Open", "U12", "U14", "U18"]
    assert record["date_confidence"] == "confirmed"
    assert record["wakesurf_only"] is True
    assert record["notes"] == (
        "National Championships (3 STAR homologation), open to foreign skiers, "
        "no cash prize. Competition code 26FRA049."
    )
    # A boat is named, so it waits for the model rather than being guessed here.
    assert "towboats" not in record
    assert "city" not in record


def test_no_jury_is_no_judges_url(leads):
    assert iwwf_research.build_candidate(leads["26TPE006"]).record["judges_url"] is None


def test_an_undecided_boat_is_no_boat(leads):
    assert iwwf_research.build_candidate(leads["26CHN003"]).record["towboats"] == []
    assert iwwf_research.build_candidate(leads["26ITA011"]).record["towboats"] == []


def test_a_combined_weekend_is_not_wakesurf_only(leads):
    """Shijiazhuang lists wakeboard purses in its information block."""
    assert iwwf_research.build_candidate(leads["26CHN003"]).record["wakesurf_only"] is False


def test_an_unrated_homologation_is_left_out_of_the_notes(leads):
    notes = iwwf_research.build_candidate(leads["26GRE013"]).record["notes"]
    assert notes.startswith("National competition, closed to foreign skiers")


def test_a_pending_approval_is_tentative(leads):
    lead = dict(leads["26GRE013"], is_pending_approval=True)
    record = iwwf_research.build_candidate(lead).record
    assert record["date_confidence"] == "tentative"
    assert "pending IWWF approval" in record["notes"]


def test_without_a_detail_page_only_grid_fields_are_claimed(leads):
    lead = dict(leads["26FRA049"], detail_text=None)
    record = iwwf_research.build_candidate(lead).record
    assert set(record) == {
        "name", "start_date", "end_date", "date_confidence", "level", "venue",
        "source_url", "sanctioning_body",
    }
    assert record["level"] == "national"


@pytest.mark.parametrize(
    ("stored", "raw", "still"),
    [
        (["Nautique G23"], "G-23 Super Air Nautique 2018", True),
        (["Tige"], "TIGE", True),
        (["Axis T220"], "AXIS T220", True),
        (["Axix A24"], "AXIS A24", False),
        (["MasterCraft X22"], "Nautique G23", False),
        ([], "TIGE", False),
        (["Tige"], "To Be Advised", False),
    ],
)
def test_a_stored_boat_is_re_asked_only_when_the_page_moved(stored, raw, still):
    assert iwwf_research.boats_still_match(stored, raw) is still
