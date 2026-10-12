"""IWWF research end to end against a real database, with EMS and the model faked.

What matters:

- **A second run of an unchanged calendar changes nothing and asks nothing.**
  The whole point of moving this out of the agent was to stop a weekly re-read
  from producing a weekly re-interpretation.
- **A moved fact is one field**, not a rewritten record.
- **A page that failed to load deletes nothing.**
- **A competition already stored from another source is adopted**, not
  inserted a second time.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select

from wsnotifier import iwwf, iwwf_owned, iwwf_research, iwwfea, render
from wsnotifier.config import Config
from wsnotifier.prefetch_enrich import Enrichment
from wsnotifier.models import Event, Report

FIXTURES = Path(__file__).parent / "fixtures"
PROJECT_DIR = Path(__file__).resolve().parents[1]
FIXTURE_FIRST_DAY = dt.date(2026, 9, 1)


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


def _today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


@pytest.fixture
def leads_payload() -> dict:
    """The captured calendar, moved so its first competition starts tomorrow.

    Owned-row lookups and the covered list are relative to the database's own
    clock, so a fixture pinned to September 2026 would age out of them.
    """
    raw = json.loads((FIXTURES / "iwwf-leads.sample.json").read_text(encoding="utf-8"))
    shift = (_today() + dt.timedelta(days=1)) - FIXTURE_FIRST_DAY
    for lead in raw["leads"]:
        for key in ("start_date", "end_date"):
            if lead[key]:
                lead[key] = (dt.date.fromisoformat(lead[key]) + shift).isoformat()
    return raw


@pytest.fixture(autouse=True)
def on_iwwfed_ea(monkeypatch) -> dict:
    """Every code is on iwwfed-ea unless a test says otherwise in `pages`."""
    pages: dict[str, bool | None] = {}
    monkeypatch.setattr(iwwfea, "has_page", lambda code, **kwargs: pages.get(code, True))
    return pages


class FakeEnrich:
    """Answers from the item alone, and remembers what it was asked."""

    def __init__(self, fail: bool = False):
        self.calls: list[list[dict]] = []
        self.fail = fail

    def __call__(self, cfg, items, log_path=None):
        self.calls.append(items)
        if not items:
            return Enrichment(answer={})
        if self.fail:
            return Enrichment(answer=None, called=True)
        return Enrichment(
            answer={
                item["key"]: {
                    "name_en": None,
                    "city": (item["area"] or "").split()[-1] or None,
                    "timezone": "Europe/Paris",
                    "towboats": [item["towboat"].title()] if item["towboat"] else [],
                }
                for item in items
            },
            called=True,
        )

    @property
    def asked(self) -> list[dict]:
        return [item for call in self.calls for item in call]


def _report(session) -> Report:
    report = Report(status="running", kind="iwwf", lookahead_days=28)
    session.add(report)
    session.flush()
    return report


def _run(session, cfg, leads_payload, enrich):
    return iwwf_research.run(
        session, cfg, _report(session), fetch=lambda today, days: leads_payload, enrich=enrich
    )


def _by_code(session, code) -> Event:
    return session.scalars(select(Event).where(Event.iwwf_ea_code == code)).one()


def test_a_first_run_stores_every_competition_with_one_model_call(session, cfg, leads_payload):
    enrich = FakeEnrich()
    outcome = _run(session, cfg, leads_payload, enrich)
    session.flush()

    assert len(outcome.payload["new_events"]) == 7
    assert len(enrich.calls) == 1
    assert session.scalar(select(func.count()).select_from(Event)) == 7

    france = _by_code(session, "26FRA049")
    assert france.city == "Aix-les-Bains"
    assert france.towboats == ["Tige"]
    assert france.sanctioning_body == "IWWF"


def test_an_unchanged_calendar_is_all_verified_and_asks_nothing(session, cfg, leads_payload):
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    again = FakeEnrich()
    outcome = _run(session, cfg, copy.deepcopy(leads_payload), again)

    assert outcome.payload["new_events"] == []
    assert outcome.payload["changed_events"] == []
    assert len(outcome.payload["verified_unchanged"]) == 7
    assert again.asked == []


def test_a_moved_deadline_is_a_one_field_correction(session, cfg, leads_payload):
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    moved = copy.deepcopy(leads_payload)
    for lead in moved["leads"]:
        if lead["competition_code"] == "26FRA049":
            lead["detail_text"] = lead["detail_text"].replace("07/09/2026", "01/09/2026")
    outcome = _run(session, cfg, moved, FakeEnrich())
    session.flush()

    france = _by_code(session, "26FRA049")
    assert outcome.payload["changed_events"] == [
        {"id": str(france.id), "registration_deadline": "2026-09-01"}
    ]
    assert france.registration_deadline == dt.date(2026, 9, 1)


def test_a_page_that_did_not_load_clears_nothing(session, cfg, leads_payload):
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    broken = copy.deepcopy(leads_payload)
    for lead in broken["leads"]:
        lead["detail_text"] = None
    outcome = _run(session, cfg, broken, FakeEnrich())

    assert outcome.payload["new_events"] == []
    assert outcome.payload["changed_events"] == []
    france = _by_code(session, "26FRA049")
    assert france.registration_deadline is not None
    assert france.towboats == ["Tige"]


def test_a_failed_model_call_stores_no_guess(session, cfg, leads_payload):
    outcome = _run(session, cfg, leads_payload, FakeEnrich(fail=True))
    session.flush()

    assert outcome.enrich_failed
    france = _by_code(session, "26FRA049")
    assert france.city is None
    assert france.timezone is None
    assert france.towboats == []
    # Venue still gives it a location.
    assert france.venue == "Aix'N'Ride"


def test_a_row_found_elsewhere_is_adopted_not_duplicated(session, cfg, leads_payload):
    pettenasco = next(l for l in leads_payload["leads"] if l["competition_code"] == "26ITA010")
    start = dt.date.fromisoformat(pettenasco["start_date"])
    report = _report(session)
    fissw = Event(
        name="Campionati di Categoria 2026 - Wake Surf",
        level="national",
        start_date=start - dt.timedelta(days=1),
        end_date=dt.date.fromisoformat(pettenasco["end_date"]),
        date_confidence="announced",
        country="Italy",
        city="Pettenasco",
        venue=None,
        categories=[],
        towboats=[],
        source_url="https://fissw.com/gara/campionati-di-categoria-2026-wake-surf/",
        wakesurf_only=True,
        first_seen_report_id=report.id,
    )
    session.add(fissw)
    session.flush()

    outcome = _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    assert len(outcome.adopted) == 1
    assert len(outcome.payload["new_events"]) == 6
    session.refresh(fissw)
    assert fissw.source_url == pettenasco["detail_url"]
    assert fissw.start_date == start
    assert fissw.iwwf_ea_code == "26ITA010"


def test_the_covered_file_comes_from_the_table(session, cfg, leads_payload, tmp_path):
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    path = tmp_path / "iwwf-covered.json"
    assert iwwf_owned.write_covered(session, path) == 7
    covered = json.loads(path.read_text(encoding="utf-8"))
    assert {entry["source_url"] for entry in covered} == {
        lead["detail_url"] for lead in leads_payload["leads"]
    }
    assert list(tmp_path.glob("*.tmp")) == []


def test_ems_down_raises_and_writes_nothing(session, cfg):
    def down(today, days):
        raise iwwf.IwwfError("calendar unreachable")

    with pytest.raises(iwwf.IwwfError):
        iwwf_research.run(session, cfg, _report(session), fetch=down, enrich=FakeEnrich())
    assert session.scalar(select(func.count()).select_from(Event)) == 0


@pytest.mark.parametrize("answer", [False, None])
def test_a_code_iwwfed_ea_does_not_have_is_not_stored(
    session, cfg, leads_payload, on_iwwfed_ea, answer
):
    # EMS gives every competition a code, scored on iwwfed-ea or not. Stored, it
    # would link a start list that is not there and keep every other results
    # path away from the event. Unreachable (None) is no better than absent.
    on_iwwfed_ea["26FRA049"] = answer
    france_lead = next(l for l in leads_payload["leads"] if l["competition_code"] == "26FRA049")
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    france = session.scalars(
        select(Event).where(Event.source_url == france_lead["detail_url"])
    ).one()
    assert france.iwwf_ea_code is None
    assert not any("Start list" in line for line in render._roster_lines(france))
    assert _by_code(session, "26ITA010").iwwf_ea_code == "26ITA010"


def test_a_code_is_stored_once_iwwfed_ea_has_the_page(session, cfg, leads_payload, on_iwwfed_ea):
    on_iwwfed_ea["26FRA049"] = False
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    on_iwwfed_ea["26FRA049"] = True
    _run(session, cfg, copy.deepcopy(leads_payload), FakeEnrich())
    session.flush()

    assert _by_code(session, "26FRA049").iwwf_ea_code == "26FRA049"


# --- stored competitions that leave the window ---------------------------


def _without(leads_payload, code):
    """The calendar with one competition gone from the window, and that lead."""
    trimmed = copy.deepcopy(leads_payload)
    lead = next(l for l in trimmed["leads"] if l["competition_code"] == code)
    trimmed["leads"].remove(lead)
    return trimmed, lead


def _run_missing(session, cfg, leads_payload, fetch_by_id):
    return iwwf_research.run(
        session,
        cfg,
        _report(session),
        fetch=lambda today, days: leads_payload,
        fetch_by_id=fetch_by_id,
        enrich=FakeEnrich(),
    )


def test_a_competition_postponed_past_the_window_gets_its_new_dates(session, cfg, leads_payload):
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    trimmed, france = _without(leads_payload, "26FRA049")
    moved = dict(france)
    new_start = dt.date.fromisoformat(france["start_date"]) + dt.timedelta(days=90)
    moved["start_date"] = new_start.isoformat()
    moved["end_date"] = (new_start + dt.timedelta(days=2)).isoformat()
    asked = []

    def fetch_by_id(ids, today):
        asked.append(ids)
        return {"leads": [moved], "cancelled": [], "details_failed": 0}

    outcome = _run_missing(session, cfg, trimmed, fetch_by_id)
    session.flush()

    assert asked == [{france["competition_id"].lower()}]
    assert outcome.recheck.asked == 1
    stored = _by_code(session, "26FRA049")
    assert stored.start_date == new_start
    assert not stored.cancelled


def test_a_cancelled_competition_is_flagged_and_left_out_of_posts(session, cfg, leads_payload):
    from wsnotifier import publish

    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    trimmed, france = _without(leads_payload, "26FRA049")
    outcome = _run_missing(
        session,
        cfg,
        trimmed,
        lambda ids, today: {
            "leads": [], "cancelled": [france["competition_id"]], "details_failed": 0
        },
    )
    session.flush()

    stored = _by_code(session, "26FRA049")
    assert stored.cancelled
    assert outcome.recheck.cancelled == [stored.name]
    assert "cancelled on EMS" in outcome.summary()
    assert stored not in publish.select_upcoming_events(session, 60)
    assert len(publish.select_upcoming_events(session, 60)) == 6

    # EMS lists it again: the flag comes off, no second row.
    outcome = _run(session, cfg, copy.deepcopy(leads_payload), FakeEnrich())
    session.flush()
    assert not _by_code(session, "26FRA049").cancelled
    assert outcome.reinstated == [stored.name]


def test_a_failed_recheck_costs_only_the_recheck(session, cfg, leads_payload):
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    def down(ids, today):
        raise iwwf.IwwfError("calendar unreachable")

    trimmed, _ = _without(leads_payload, "26FRA049")
    outcome = _run_missing(session, cfg, trimmed, down)

    assert outcome.recheck.failed == "calendar unreachable"
    assert len(outcome.payload["verified_unchanged"]) == 6
    assert not _by_code(session, "26FRA049").cancelled


def test_a_competition_gone_from_ems_is_left_and_named(session, cfg, leads_payload):
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()

    trimmed, france = _without(leads_payload, "26FRA049")
    before = _by_code(session, "26FRA049").start_date
    outcome = _run_missing(
        session, cfg, trimmed, lambda ids, today: {"leads": [], "cancelled": [], "details_failed": 0}
    )

    stored = _by_code(session, "26FRA049")
    assert outcome.recheck.not_on_ems == [stored.name]
    assert stored.start_date == before
    assert not stored.cancelled


def _merged_away(session, code) -> tuple[Event, str]:
    """The row as `dedupe --events` leaves it: the keeper's own EMS id, and the
    merged one remembered in `merged_source_urls`."""
    keeper = _by_code(session, code)
    old_url = keeper.source_url
    keeper.source_url = "https://ems.iwwf.sport/Competitions/Details?Id=" + "a" * 8 + "-0000-0000-0000-" + "0" * 12
    keeper.merged_source_urls = [old_url]
    session.flush()
    return keeper, old_url


def _nothing_by_id(ids, today):
    return {"leads": [], "cancelled": [], "details_failed": 0}


def test_a_merged_ems_id_back_on_the_calendar_updates_the_keeper(session, cfg, leads_payload):
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()
    keeper, _ = _merged_away(session, "26FRA049")
    kept_url = keeper.source_url

    outcome = _run_missing(session, cfg, copy.deepcopy(leads_payload), _nothing_by_id)
    session.flush()

    assert outcome.payload["new_events"] == []
    assert session.scalar(select(func.count()).select_from(Event)) == 7
    assert keeper.source_url == kept_url


def test_both_ids_on_the_calendar_leave_the_merged_one_out(session, cfg, leads_payload):
    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()
    keeper, _ = _merged_away(session, "26FRA049")
    both = copy.deepcopy(leads_payload)
    france = next(l for l in both["leads"] if l["competition_code"] == "26FRA049")
    twin = copy.deepcopy(france)
    twin["competition_id"] = iwwf_owned.competition_id(keeper.source_url)
    twin["detail_url"] = keeper.source_url
    both["leads"].append(twin)

    outcome = _run_missing(session, cfg, both, _nothing_by_id)
    session.flush()

    assert outcome.merged_skipped == [france["name"]]
    assert "merged duplicate still on EMS" in outcome.summary()
    assert session.scalar(select(func.count()).select_from(Event)) == 7


# --- the agent's side: ingest(protect=PREFETCH_HOSTS) ------------------------


def _agent_payload(**arrays) -> dict:
    return {
        "new_events": arrays.get("new", []),
        "changed_events": arrays.get("changed", []),
        "verified_unchanged": arrays.get("verified", []),
        "report": {"comment": "agent", "suggested_sources": []},
    }


def _agent_event(**overrides) -> dict:
    record = {name: None for name in Event.SCHEMA_FIELDS}
    record |= {
        "name": "Wakesurf Fest",
        "level": "local",
        "start_date": (_today() + dt.timedelta(days=20)).isoformat(),
        "date_confidence": "announced",
        "country": "Italy",
        "city": "Lezzeno",
        "categories": [],
        "towboats": [],
        "source_url": "https://fissw.com/gara/wakesurf-fest/",
        "wakesurf_only": True,
    }
    return record | overrides


def test_the_agent_cannot_correct_or_verify_an_iwwf_event(session, cfg, leads_payload):
    from wsnotifier.ingest import ingest

    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()
    france = _by_code(session, "26FRA049")
    pettenasco = _by_code(session, "26ITA010")

    counts = ingest(
        session,
        _agent_payload(
            changed=[{"id": str(france.id), "sanctioning_body": "FFSNW"}],
            verified=[str(pettenasco.id)],
        ),
        _report(session),
        protect=iwwf_owned.PREFETCH_HOSTS,
    )
    session.flush()

    assert (counts.changed, counts.verified) == (0, 0)
    assert len(counts.owned_skipped) == 2
    assert france.sanctioning_body == "IWWF"


def test_the_agent_cannot_add_an_iwwf_competition_twice(session, cfg, leads_payload):
    from wsnotifier.ingest import ingest

    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()
    pettenasco = _by_code(session, "26ITA010")

    from_ems = _agent_event(name="Anything", source_url=pettenasco.source_url)
    # FISSW's page for the same championship, a day earlier than EMS has it.
    from_fissw = _agent_event(
        name="Campionati di Categoria 2026 - Wake Surf",
        start_date=(pettenasco.start_date - dt.timedelta(days=1)).isoformat(),
        end_date=pettenasco.end_date.isoformat(),
        city="Pettenasco",
        source_url="https://fissw.com/gara/campionati-di-categoria-2026-wake-surf/",
    )
    # A different Italian event the same weekend survives.
    unrelated = _agent_event(start_date=pettenasco.start_date.isoformat())

    counts = ingest(
        session,
        _agent_payload(new=[from_ems, from_fissw, unrelated]),
        _report(session),
        protect=iwwf_owned.PREFETCH_HOSTS,
    )

    assert counts.new == 1
    assert len(counts.owned_skipped) == 2
    assert any("likely duplicate of owned" in line for line in counts.owned_skipped)


def test_without_protection_ingest_is_unchanged(session, cfg, leads_payload):
    from wsnotifier.ingest import ingest

    _run(session, cfg, leads_payload, FakeEnrich())
    session.flush()
    france = _by_code(session, "26FRA049")

    counts = ingest(
        session,
        _agent_payload(changed=[{"id": str(france.id), "notes": "edited"}]),
        _report(session),
    )
    assert counts.changed == 1
    assert counts.owned_skipped == ()


# --- the research pipeline -----------------------------------------------


@pytest.fixture
def wired(monkeypatch, engine, session):
    """`cmd_research`'s plumbing, pointed at the test's rolled-back session."""
    import contextlib

    from wsnotifier import cli

    monkeypatch.setattr(cli, "make_engine", lambda cfg: engine)

    class _Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return session

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cli, "make_session_factory", lambda eng: _Factory())
    monkeypatch.setattr(session, "commit", session.flush)
    monkeypatch.setattr(session, "rollback", lambda: None)

    @contextlib.contextmanager
    def _lock(eng, *args, **kwargs):
        yield True

    monkeypatch.setattr(cli, "advisory_lock", _lock)
    return cli


def _fake_agent(cfg, output: dict, seen: dict):
    """`cli._research_agent`, the agent step: one search lane holding `output`'s
    new events, and a judgement that makes each its own new competition."""
    from wsnotifier import agent as agent_mod

    def run_agent(cfg_, tag):
        seen["covered"] = json.loads(cfg_.iwwf_covered_path.read_text(encoding="utf-8"))
        seen["registry"] = json.loads(cfg_.registry_path.read_text(encoding="utf-8"))
        cfg_.findings_dir.mkdir(parents=True, exist_ok=True)
        for stale in cfg_.findings_dir.glob("*.json"):
            stale.unlink()
        findings = {
            "source": {"name": "open web search", "url": None, "status": "ok"},
            "candidates": output["new_events"],
            "report": {"comment": "", "suggested_sources": []},
        }
        (cfg_.findings_dir / "search.json").write_text(json.dumps(findings), encoding="utf-8")
        judgement = {
            "groups": [
                {"members": [["search", i]], "match": None}
                for i in range(len(output["new_events"]))
            ],
            "comment": output["report"]["comment"],
        }
        cfg_.merge_path.write_text(json.dumps(judgement), encoding="utf-8")
        return agent_mod.AgentResult(
            exit_code=0, duration_seconds=1.0, timed_out=False, cost_usd=None,
            result_text="ok", stderr="",
        )

    return run_agent


def _cwsa_down(monkeypatch):
    from wsnotifier import cli, cwsa

    def down(*args, **kwargs):
        raise cwsa.CwsaError("thecwsa.org unreachable")

    monkeypatch.setattr(cli.cwsa_research_mod, "run", down)


def _resource_row(session):
    from wsnotifier.models import Resource

    session.add(
        Resource(
            name="CWSA calendar",
            source_url="https://thecwsa.org/events/2026",
            organization_type="federation",
            resource_type="calendar",
            scope="international",
            trust="high",
            fetch_method="web",
            access="open",
            wakesurf_coverage="dedicated",
        )
    )
    session.flush()


def test_research_runs_iwwf_first_and_hands_the_agent_the_covered_list(
    wired, monkeypatch, session, cfg, leads_payload
):
    cli = wired
    _resource_row(session)
    _cwsa_down(monkeypatch)
    monkeypatch.setattr(iwwf_research.iwwf, "fetch_leads", lambda today, days: leads_payload)
    monkeypatch.setattr(iwwf_research.prefetch_enrich, "enrich", FakeEnrich())
    seen: dict = {}
    agent_new = _agent_event()
    monkeypatch.setattr(cli, "_research_agent", _fake_agent(cfg, _agent_payload(new=[agent_new]), seen)
    )

    assert cli.cmd_research(cfg, None) == cli.EXIT_OK

    assert len(seen["covered"]) == 7
    report = session.scalars(select(Report).order_by(Report.id.desc())).first()
    assert report.status == "ok"
    assert report.new_count == 8  # seven from IWWF, one from the agent
    assert report.comment.startswith("IWWF: 7 competition(s)")


def test_research_still_writes_the_covered_list_when_ems_is_down(
    wired, monkeypatch, session, cfg, leads_payload
):
    cli = wired
    _resource_row(session)
    _cwsa_down(monkeypatch)
    monkeypatch.setattr(iwwf_research.iwwf, "fetch_leads", lambda today, days: leads_payload)
    monkeypatch.setattr(iwwf_research.prefetch_enrich, "enrich", FakeEnrich())
    iwwf_research.run(session, cfg, _report(session), enrich=FakeEnrich(),
                      fetch=lambda today, days: leads_payload)
    session.flush()

    def down(today, days):
        raise iwwf.IwwfError("calendar unreachable")

    monkeypatch.setattr(iwwf_research.iwwf, "fetch_leads", down)
    seen: dict = {}
    monkeypatch.setattr(cli, "_research_agent", _fake_agent(cfg, _agent_payload(), seen))

    assert cli.cmd_research(cfg, None) == cli.EXIT_OK
    assert len(seen["covered"]) == 7


def _held_in(leads_payload, name, country):
    """The calendar with one competition's `Country` line rewritten."""
    payload = copy.deepcopy(leads_payload)
    lead = next(lead for lead in payload["leads"] if lead["name"] == name)
    lead["detail_text"] = lead["detail_text"].replace("Country\nItaly\n", f"Country\n{country}\n")
    return payload


ITALIAN = "Campionati Assoluti Wakesurf 2026"


def test_a_federation_name_is_stored_as_its_country(session, cfg, leads_payload):
    """EMS prints "Hong Kong, China" under Country; the row says China."""
    hong_kong = _held_in(leads_payload, ITALIAN, "Hong Kong, China")
    _run(session, cfg, hong_kong, FakeEnrich())
    session.flush()

    event = session.scalars(select(Event).where(Event.name == ITALIAN)).one()
    assert event.country == "China"

    again = FakeEnrich()
    outcome = _run(session, cfg, copy.deepcopy(hong_kong), again)
    assert outcome.payload["changed_events"] == [], "the same page is not a correction"
    assert again.asked == []


def test_a_country_ems_misprints_skips_that_competition_and_says_so(session, cfg, leads_payload):
    outcome = _run(session, cfg, _held_in(leads_payload, ITALIAN, "Atlantis"), FakeEnrich())
    session.flush()

    assert session.scalar(select(func.count()).select_from(Event)) == 6
    assert outcome.counts.bad_countries == (f"new {ITALIAN!r}: country 'Atlantis'",)
    assert "Unrecognised country, not stored" in outcome.summary()
