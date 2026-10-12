"""`cwsa-research`: thecwsa.org's season lists into the events table, and its guards.

The fixtures are the 2026 season list and two event pages, relabelled so the
World Championship, the Annecy Cup and one online event fall in a window
starting today. Every other card is in the past, as it is in production.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from wsnotifier import cwsa, cwsa_research, iwwf_owned
from wsnotifier.config import Config
from wsnotifier.ingest import ingest
from wsnotifier.prefetch_enrich import Enrichment
from wsnotifier.models import Event, Report

FIXTURES = Path(__file__).parent / "fixtures"
PROJECT_DIR = Path(__file__).resolve().parents[1]
WORLD = "https://thecwsa.org/events/2026/world-championship"
ANNECY = "https://thecwsa.org/events/2026/annecy-cup"
PREMIER = "https://thecwsa.org/events/2026/premier-wake-surf-championship"
TODAY = dt.datetime.now(dt.timezone.utc).date()


def _day(d: dt.date) -> str:
    suffix = "th" if 10 <= d.day % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th")
    return f"{d.day}{suffix}"


def _label(start: dt.date, end: dt.date | None = None) -> str:
    """A date label as CWSA prints it: `Oct 6th - 10th, 2026`."""
    if end is None:
        return f"{start:%b} {_day(start)}, {start.year}"
    middle = _day(end) if end.month == start.month else f"{end:%b} {_day(end)}"
    return f"{start:%b} {_day(start)} - {middle}, {end.year}"


WORLD_DATES = (TODAY + dt.timedelta(days=5), TODAY + dt.timedelta(days=9))
ANNECY_DATES = (TODAY + dt.timedelta(days=12), TODAY + dt.timedelta(days=13))


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _season() -> str:
    return (
        _read("cwsa-season-2026.html")
        .replace("Oct 6th - 10th, 2026", _label(*WORLD_DATES))
        .replace("Sept 5th - 6th, 2026", _label(*ANNECY_DATES))
        .replace(
            "May 4th - 25th, 2026",
            _label(TODAY + dt.timedelta(days=1), TODAY + dt.timedelta(days=20)),
        )
    )


@pytest.fixture
def pages() -> dict[str, str | None]:
    """URL -> HTML; None is a 404. Anything else is a test reaching too far."""
    return {
        cwsa.season_url(TODAY.year): _season(),
        cwsa.season_url(TODAY.year + 1): None,
        WORLD: _read("cwsa-event-no-results.html").replace(
            "Oct 6th - 10th, 2026", _label(*WORLD_DATES)
        ),
        ANNECY: _read("cwsa-annecy-cup.html").replace(
            "Sept 5th - 6th, 2026", _label(*ANNECY_DATES)
        ),
    }


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="claude",
        project_dir=PROJECT_DIR,
        work_dir=tmp_path,
    )


class FakeEnrich:
    def __init__(self):
        self.asked: list[dict] = []

    def __call__(self, cfg, items, log_path=None):
        self.asked += items
        if not items:
            return Enrichment(answer={})
        return Enrichment(
            answer={
                item["key"]: {
                    "name_en": None,
                    "city": item["location"].split(",")[-1].strip(),
                    "timezone": "Asia/Tokyo" if item["country"] == "Japan" else "Europe/Paris",
                    "towboats": [" ".join(item["towboat"].split()[:2])] if item["towboat"] else [],
                }
                for item in items
            },
            called=True,
        )


def _report(session, comment=None) -> Report:
    report = Report(status="running", kind="cwsa", lookahead_days=28, comment=comment)
    session.add(report)
    session.flush()
    return report


def _run(session, cfg, pages, enrich=None, **kwargs):
    return cwsa_research.run(
        session, cfg, _report(session), today=TODAY, fetch=pages.__getitem__,
        enrich=enrich or FakeEnrich(), **kwargs,
    )


def _stored(session, **overrides) -> Event:
    report = _report(session)
    fields = dict(
        name="2026 CWSA World Championship",
        level="world",
        start_date=WORLD_DATES[0],
        end_date=WORLD_DATES[1],
        timezone="Asia/Tokyo",
        date_confidence="confirmed",
        country="Japan",
        city="Ichikawa",
        venue="Edo River",
        organizer="CWSA Japan",
        sanctioning_body="Competitive Wake Surf Association (CWSA)",
        registration_url="https://thecwsa.org/register",
        categories=[],
        towboats=["Nautique G23"],
        source_url=WORLD,
        notes="The Event Schedule Outline PDF has been revised to v8.",
        wakesurf_only=True,
        first_seen_report_id=report.id,
    )
    event = Event(**(fields | overrides))
    session.add(event)
    session.flush()
    return event


def _by_url(session, url) -> Event:
    return session.scalars(select(Event).where(Event.source_url == url)).one()


# --- reading -------------------------------------------------------------


def test_a_first_run_stores_the_events_in_the_window(session, cfg, pages):
    enrich = FakeEnrich()
    outcome = _run(session, cfg, pages, enrich)
    session.flush()

    assert {e["name"] for e in outcome.payload["new_events"]} == {
        "2026 CWSA World Championship",
        "Annecy Cup",
    }
    assert outcome.online == 1  # "Drop & 45", skipped
    assert len(enrich.asked) == 2
    world = _by_url(session, WORLD)
    assert (world.level, world.venue, world.city, world.country) == (
        "world", "Edo River", "Ichikawa", "Japan",
    )
    assert (world.start_date, world.end_date) == WORLD_DATES
    assert world.sanctioning_body == cwsa_research.SANCTIONING_BODY
    assert world.organizer is None and world.notes is None and world.registration_url is None
    assert world.towboats == ["Nautique G23"]
    assert _by_url(session, ANNECY).level == "pro_tour"  # Bronze
    assert "cwsa cards: " in outcome.summary()


def test_a_stored_event_keeps_what_cwsa_does_not_publish(session, cfg, pages):
    """The churn the agent lane had: organizer, notes and registration_url."""
    stored = _stored(session)
    enrich = FakeEnrich()
    outcome = _run(session, cfg, pages, enrich)
    session.flush()

    assert str(stored.id) in outcome.payload["verified_unchanged"]
    assert [i["key"] for i in enrich.asked] == ["2026/annecy-cup"]  # the new one only
    assert stored.organizer == "CWSA Japan"
    assert stored.notes.startswith("The Event Schedule")
    assert stored.registration_url == "https://thecwsa.org/register"


def test_a_spelling_difference_is_not_a_correction(session, cfg, pages):
    stored = _stored(session, venue="EDO RIVER")
    outcome = _run(session, cfg, pages)
    assert str(stored.id) in outcome.payload["verified_unchanged"]


def test_a_moved_date_and_a_new_boat_are_corrections(session, cfg, pages):
    stored = _stored(session, start_date=WORLD_DATES[0] - dt.timedelta(days=1), towboats=["Axis A24"])
    outcome = _run(session, cfg, pages)
    (change,) = [c for c in outcome.payload["changed_events"] if c["id"] == str(stored.id)]
    assert change == {
        "id": str(stored.id),
        "start_date": WORLD_DATES[0].isoformat(),
        "towboats": ["Nautique G23"],
    }


def test_an_agent_found_row_is_adopted(session, cfg, pages):
    stored = _stored(session, source_url="https://cwsajapan.com/world-championship-2026")
    outcome = _run(session, cfg, pages)
    session.flush()
    assert outcome.adopted
    assert stored.source_url == WORLD
    assert iwwf_owned.is_prefetched_url(stored.source_url)


def test_a_postponed_card_cancels_the_stored_event_and_reinstates_it_later(session, cfg, pages):
    premier = _stored(
        session,
        name="Premier Wake Surf Championship",
        source_url=PREMIER,
        country="United States",
        start_date=TODAY + dt.timedelta(days=40),
        end_date=None,
    )
    outcome = _run(session, cfg, pages)
    assert premier.cancelled and outcome.cancelled == ["Premier Wake Surf Championship"]

    pages[cwsa.season_url(TODAY.year)] = _season().replace("Postponed - Until 2027", "Upcoming")
    outcome = _run(session, cfg, pages)
    assert not premier.cancelled and "Premier Wake Surf Championship" in outcome.reinstated


def test_dry_run_writes_nothing(session, cfg, pages):
    outcome = _run(session, cfg, pages, dry_run=True)
    assert len(outcome.payload["new_events"]) == 2
    assert session.scalars(select(Event)).first() is None


# --- the guards ----------------------------------------------------------


def test_a_season_list_with_no_cards_raises(session, cfg, pages):
    pages[cwsa.season_url(TODAY.year)] = "<html><body>New design</body></html>"
    with pytest.raises(cwsa.CwsaError, match="no cards"):
        _run(session, cfg, pages)


def test_a_missing_current_season_raises_and_a_missing_next_one_does_not(session, cfg, pages):
    pages[cwsa.season_url(TODAY.year)] = None
    with pytest.raises(cwsa.CwsaError, match="404"):
        _run(session, cfg, pages)


def test_an_event_page_without_its_block_raises(session, cfg, pages):
    pages[WORLD] = "<html><body>Maintenance</body></html>"
    with pytest.raises(cwsa.CwsaError, match="Dates/Location"):
        _run(session, cfg, pages)


def test_half_the_cards_of_the_last_run_raises(session, cfg, pages):
    _report(session, comment=f"CWSA: ...\ncwsa cards: {TODAY.year}=60")
    with pytest.raises(cwsa.CwsaError, match="against 60"):
        _run(session, cfg, pages)


def test_the_count_is_compared_per_season(session, cfg, pages):
    _report(session, comment=f"cwsa cards: {TODAY.year - 1}=60 {TODAY.year}=24")
    assert _run(session, cfg, pages).cards == {TODAY.year: 24}


def test_a_stored_event_missing_from_the_lists_is_reported_not_cancelled(session, cfg, pages):
    gone = _stored(
        session,
        name="Vanished Cup",
        source_url="https://thecwsa.org/events/2026/vanished-cup",
        start_date=TODAY + dt.timedelta(days=3),
        end_date=None,
    )
    outcome = _run(session, cfg, pages)
    assert outcome.missing == ["Vanished Cup"]
    assert not gone.cancelled


# --- ownership -----------------------------------------------------------


def _agent_payload(**arrays) -> dict:
    return {
        "new_events": arrays.get("new", []),
        "changed_events": arrays.get("changed", []),
        "verified_unchanged": arrays.get("verified", []),
        "report": {"comment": "", "suggested_sources": []},
    }


def test_the_agent_cannot_touch_an_owned_cwsa_event(session, cfg, pages):
    stored = _stored(session)
    record = {name: getattr(stored, name) for name in Event.SCHEMA_FIELDS}
    record |= {
        "start_date": stored.start_date.isoformat(),
        "end_date": stored.end_date.isoformat(),
        "source_url": "https://cwsajapan.com/world-championship-2026",
    }
    payload = _agent_payload(
        new=[record],
        changed=[{"id": str(stored.id), "organizer": "CWSA"}],
        verified=[str(stored.id)],
    )
    counts = ingest(session, payload, _report(session), protect=iwwf_owned.PREFETCH_HOSTS)
    assert (counts.new, counts.changed, counts.verified) == (0, 0, 0)
    assert len(counts.owned_skipped) == 3
    assert stored.organizer == "CWSA Japan"


def test_without_cwsa_owned_the_agent_may_correct_it(session, cfg, pages):
    stored = _stored(session)
    payload = _agent_payload(changed=[{"id": str(stored.id), "organizer": "CWSA"}])
    counts = ingest(session, payload, _report(session), protect=iwwf_owned.IWWF_HOSTS)
    assert counts.changed == 1 and counts.owned_skipped == ()


def test_the_covered_list_follows_the_run(session, cfg, pages, tmp_path):
    _stored(session)
    path = tmp_path / "covered.json"
    assert iwwf_owned.write_covered(session, path) == 1
    assert json.loads(path.read_text(encoding="utf-8"))[0]["source_url"] == WORLD
    assert iwwf_owned.write_covered(session, path, iwwf_owned.IWWF_HOSTS) == 0


# --- inside `research` ---------------------------------------------------

from tests.test_iwwf_research import _agent_event, _fake_agent, _resource_row, wired  # noqa: E402,F401


@pytest.fixture
def research(wired, monkeypatch, pages):
    """`cmd_research` with EMS empty, thecwsa.org served from `pages`, and alerts recorded."""
    from wsnotifier import iwwf_research

    monkeypatch.setattr(
        iwwf_research.iwwf, "fetch_leads", lambda today, days: {"leads": [], "details_failed": 0}
    )
    monkeypatch.setattr(cwsa, "read_page", lambda url, **kw: pages[url])
    monkeypatch.setattr("wsnotifier.prefetch_enrich.enrich", FakeEnrich())
    alerts: list[tuple] = []
    monkeypatch.setattr(
        wired.alerts_mod, "notify_source_failure", lambda cfg, p, m, **kw: alerts.append((p, m))
    )
    wired.alerts_seen = alerts
    return wired


def test_research_owns_cwsa_when_its_step_reads_the_site(research, monkeypatch, session, cfg):
    cli = research
    _resource_row(session)  # the CWSA row, still `web`
    seen: dict = {}
    # The agent's search lane finds the World Championship on a Japanese page.
    copy = _agent_event(
        name="2026 CWSA World Championship", country="Japan", city="Ichikawa",
        start_date=WORLD_DATES[0].isoformat(), source_url="https://cwsajapan.com/wc",
    )
    monkeypatch.setattr(
        cli, "_research_agent", _fake_agent(cfg, {"new_events": [copy], "report": {"comment": "ok"}}, seen)
    )

    assert cli.cmd_research(cfg, None) == cli.EXIT_OK

    assert WORLD in {entry["source_url"] for entry in seen["covered"]}
    report = session.scalars(select(Report).order_by(Report.id.desc())).first()
    assert report.status == "ok"
    assert report.new_count == 2  # both from CWSA; the agent's copy is dropped
    assert "CWSA: " in report.comment and "cwsa cards: " in report.comment
    assert cli.alerts_seen == []


def test_research_gives_the_agent_cwsa_back_when_the_site_breaks(research, monkeypatch, session, cfg, pages):
    cli = research
    _resource_row(session)
    from wsnotifier.models import Resource

    # After rollout the row is `prefetch`, and makes no lane of its own.
    session.scalars(select(Resource)).one().fetch_method = "prefetch"
    session.flush()
    pages[cwsa.season_url(TODAY.year)] = "<html><body>Redesigned</body></html>"
    seen: dict = {}
    monkeypatch.setattr(
        cli, "_research_agent", _fake_agent(cfg, {"new_events": [], "report": {"comment": "ok"}}, seen)
    )

    assert cli.cmd_research(cfg, None) == cli.EXIT_OK

    assert [(e["name"], e["fetch"]) for e in seen["registry"]] == [("CWSA calendar", "web")]
    assert seen["covered"] == []
    assert cli.alerts_seen and cli.alerts_seen[0][0] == "cwsa-source"


def test_a_crash_in_the_cwsa_step_falls_back_like_a_guard(research, monkeypatch, session, cfg):
    """A parser bug is not a guard, but it must cost CWSA, never the weekly run."""
    cli = research
    _resource_row(session)
    from wsnotifier.models import Resource

    session.scalars(select(Resource)).one().fetch_method = "prefetch"
    session.flush()

    def broken(*args, **kwargs):
        raise IndexError("list index out of range")

    monkeypatch.setattr(cli.cwsa_research_mod, "read_cards", broken)
    seen: dict = {}
    monkeypatch.setattr(
        cli, "_research_agent", _fake_agent(cfg, {"new_events": [], "report": {"comment": "ok"}}, seen)
    )

    assert cli.cmd_research(cfg, None) == cli.EXIT_OK

    assert [(e["name"], e["fetch"]) for e in seen["registry"]] == [("CWSA calendar", "web")]
    assert cli.alerts_seen and "crashed" in cli.alerts_seen[0][1]


@pytest.mark.parametrize(
    "last_line, country",
    [("Florida, USA", "United States"), ("Chiba, Japan", "Japan"), ("Somewhere, Atlantis", "Atlantis")],
)
def test_a_card_country_is_built_under_its_one_name(last_line, country):
    """What resolves is stored as `ingest` would; what does not is left for it to refuse."""
    card = cwsa.Card(name="Premier", start=TODAY, url=PREMIER)
    page = {"location": ["Lake Silver, Winter Haven", last_line], "start": TODAY, "end": None}

    assert cwsa_research.build_candidate(card, page).record["country"] == country
