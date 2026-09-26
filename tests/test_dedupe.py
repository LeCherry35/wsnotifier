from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select

from wsnotifier import athletes, cli, dedupe, locations
from wsnotifier.agent import AgentResult
from wsnotifier.config import Config
from wsnotifier.iwwfea import Entrant
from wsnotifier.models import Event, Location, Medal, NotDuplicate, Report, Sportsman

NOW = dt.datetime(2026, 9, 7, 9, tzinfo=dt.timezone.utc)
PROJECT_DIR = Path(__file__).resolve().parents[1]


def _event(session, *, name="Ukrainian Championships", city="Kyiv", venue="BreakWater Club", **overrides) -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    fields = dict(
        name=name,
        level="national",
        start_date=dt.date(2026, 9, 5),
        date_confidence="confirmed",
        country="Ukraine",
        city=city,
        venue=venue,
        categories=[],
        source_url=f"https://example.org/{name}",
        wakesurf_only=True,
        first_seen_report_id=report.id,
    )
    fields.update(overrides)
    event = Event(**fields)
    session.add(event)
    session.flush()
    return event


def _rider(session, name, *, birth_year=2000, teams=(), country="UKR") -> Sportsman:
    rider = Sportsman(
        name=name, country=country, birth_year=birth_year, gender="M", teams=list(teams)
    )
    session.add(rider)
    session.flush()
    return rider


def _count(session, model) -> int:
    return session.scalar(select(func.count()).select_from(model))


# --- aliases in matching -----------------------------------------------------
def test_a_rider_alias_is_found_and_not_recreated(session):
    event = _event(session, iwwf_ea_code="26UKR003")
    rider = _rider(session, "Hrytsutenko Oleksandr")
    dedupe.add_sportsman_alias(session, rider, "Hryttsutenko Oleksandr")
    session.flush()

    athletes.record_results(
        session,
        event,
        entrants=[Entrant("Hryttsutenko Oleksandr", "UKR", "Ope M Wake Surf", "", 2000, "M")],
        now=NOW,
    )

    assert _count(session, Sportsman) == 1
    assert rider.last_seen_event_id == event.id


def test_a_place_alias_resolves_a_new_spelling_and_holds_the_event(session):
    first = _event(session)
    first.location.aliases = ["Kiev"]
    session.flush()

    second = _event(session, name="Kyiv Cup", city="Kiev")
    moved, created = locations.link_locations(session)

    assert second.location_id == first.location_id
    assert (moved, created) == (0, 0)
    assert _count(session, Location) == 1


def test_a_team_alias_gives_riders_their_club(session):
    event = _event(session)
    rider = _rider(session, "Hrytsutenko Oleksandr", teams=["BreakWater"])
    assert locations.club_for(session, "BreakWater", "UKR") is None

    dedupe.add_location_alias(session, event.location, "BreakWater")
    session.flush()

    assert athletes.relink_clubs(session) == 1
    assert rider.club_id == event.location_id


def test_an_alias_naming_another_row_is_refused(session):
    _rider(session, "Hrytsutenko Volodymyr", birth_year=1970)
    rider = _rider(session, "Hrytsutenko Oleksandr")
    with pytest.raises(dedupe.AliasError):
        dedupe.add_sportsman_alias(session, rider, "hrytsutenko volodymyr")

    here = _event(session)
    there = _event(session, name="Flip Cup", venue="Flip Club")
    with pytest.raises(dedupe.AliasError):
        dedupe.add_location_alias(session, here.location, "Flip Club")
    # A city is shared by many places, so two may carry the same one.
    assert dedupe.add_location_alias(session, here.location, "Kiev") is True
    assert dedupe.add_location_alias(session, there.location, "Kiev") is True


# --- merges ------------------------------------------------------------------
def test_merging_riders_moves_medals_and_keeps_every_spelling(session):
    first = _event(session)
    second = _event(session, name="Kyiv Cup", start_date=dt.date(2026, 7, 1))
    keep = _rider(session, "Hrytsutenko Oleksandr", teams=["BreakWater"])
    dup = _rider(session, "Hryttsutenko Oleksandr", birth_year=None, teams=["Flip Club"])
    dup.first_seen_event_id = second.id
    session.add_all(
        [
            Medal(event_id=first.id, sportsman_id=keep.id, division="Open Men Wake Surf", rank=1),
            # The same final twice: one survives.
            Medal(event_id=first.id, sportsman_id=dup.id, division="Open Men Wake Surf", rank=1),
            Medal(event_id=second.id, sportsman_id=dup.id, division="Open Men Wake Skim", rank=2),
        ]
    )
    session.flush()

    dedupe.merge_sportsmen(session, keep, dup)

    assert _count(session, Sportsman) == 1
    assert session.scalars(select(Medal.sportsman_id)).all() == [keep.id, keep.id]
    assert keep.aliases == ["Hryttsutenko Oleksandr"]
    assert keep.teams == ["BreakWater", "Flip Club"]
    assert keep.first_seen_event_id == second.id


def test_merging_places_moves_events_and_clubs(session):
    keep = _event(session)
    dup_event = _event(session, name="Kyiv Cup", city="Kiev", venue="Breakwater")
    rider = _rider(session, "Hrytsutenko Oleksandr")
    rider.club_id = dup_event.location_id
    dup = dup_event.location
    session.flush()

    dedupe.merge_locations(session, keep.location, dup)
    session.expire_all()

    assert dup_event.location_id == keep.location_id
    assert rider.club_id == keep.location_id
    assert sorted(keep.location.aliases) == ["Breakwater", "Kiev"]
    assert locations.link_locations(session) == (0, 0)


# --- candidates and apply -----------------------------------------------------
def test_candidates_pair_spellings_not_relatives(session):
    _event(session)
    _rider(session, "Hrytsutenko Oleksandr")
    _rider(session, "Hryttsutenko Oleksandr")
    _rider(session, "Hrytsutenko Volodymyr", birth_year=1970)
    _rider(session, "Morozov Ivan", teams=["BreakWater"])

    found = dedupe.candidates(session)

    riders = [c for c in found if c["kind"] == "rider"]
    assert [(c["a"]["name"], c["b"]["name"]) for c in riders] == [
        ("Hrytsutenko Oleksandr", "Hryttsutenko Oleksandr")
    ]
    teams = [c for c in found if c["kind"] == "team"]
    assert [(c["team"], c["place"]["venue"]) for c in teams] == [("BreakWater", "BreakWater Club")]


def test_one_name_under_two_flags_is_asked_and_a_merge_holds(session):
    event = _event(session, name="CWSA European Championship", iwwf_ea_code=None)
    _rider(session, "Scokaert Olivier", birth_year=None, country="FRA")
    _rider(session, "Olivier Scokaert", birth_year=None, country="BEL")
    _rider(session, "Olivier Scokaert", birth_year=None, country="ITA").gender = "F"
    session.flush()

    found = dedupe.candidates(session)

    assert [(c["a"]["country"], c["b"]["country"]) for c in found] == [("FRA", "BEL")]
    assert dedupe.describe(found[0]) == (
        "rider Scokaert Olivier (None, FRA) ~ Olivier Scokaert (None, BEL)"
    )

    dedupe.apply(session, found, [{"id": found[0]["id"], "same": True}])
    athletes.record_results(
        session,
        event,
        entrants=[],
        podiums=[
            {
                "division": "Professional Male Skim",
                "placings": [{"rank": 1, "name": "Olivier Scokaert", "country": "BEL"}],
            }
        ],
        source="cwsa",
        now=NOW,
    )

    kept = session.scalars(select(Sportsman).where(Sportsman.country == "FRA")).one()
    assert kept.aliases == ["Olivier Scokaert"]
    assert kept.last_seen_event_id == event.id
    assert _count(session, Sportsman) == 2  # FRA and the ITA woman


def test_apply_merges_aliases_and_remembers_a_no(session):
    event = _event(session)
    _event(session, name="Other", city="Lviv", venue="Lake")
    _rider(session, "Hrytsutenko Oleksandr")
    _rider(session, "Hryttsutenko Oleksandr")
    _rider(session, "Morozov Ivan", teams=["BreakWater"])
    found = dedupe.candidates(session)
    ids = {c["kind"]: c["id"] for c in found if c.get("place", {}).get("city") != "Lviv"}

    result = dedupe.apply(
        session,
        found,
        [
            {"id": ids["rider"], "same": True},
            {"id": ids["team"], "same": True},
            {"id": ids["place"], "same": False},
            {"id": "c999", "same": True},
        ],
    )

    assert (result.riders_merged, result.aliases, result.distinct) == (1, 1, 1)
    assert result.clubs_linked == 1
    assert result.skipped == ["c999: not a candidate"]
    assert _count(session, Sportsman) == 2
    assert "BreakWater" in event.location.aliases
    assert _count(session, NotDuplicate) == 1
    # Asked once: neither the merged pair nor the "no" comes back.
    assert [c["kind"] for c in dedupe.candidates(session)] == []


def test_a_failing_pair_costs_only_itself(session):
    _rider(session, "Hrytsutenko Oleksandr")
    _rider(session, "Hryttsutenko Oleksandr")
    _rider(session, "Hrytsutenko Oleksander")
    found = dedupe.candidates(session)
    assert len(found) == 3

    # All three say "same": the third finds its pair already one row.
    result = dedupe.apply(session, found, [{"id": c["id"], "same": True} for c in found])

    assert result.riders_merged == 2
    assert len(result.skipped) == 1
    assert _count(session, Sportsman) == 1


# --- the command ------------------------------------------------------------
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


@pytest.fixture
def wired(monkeypatch, engine, session):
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
    return session


def _agent(monkeypatch, cfg, verdicts=None):
    calls = []

    def run(cfg_, log_path=None):
        calls.append(1)
        found = json.loads(cfg_.dedupe_candidates_path.read_text(encoding="utf-8"))
        answer = verdicts if verdicts is not None else [
            {"id": c["id"], "same": True} for c in found
        ]
        cfg_.dedupe_output_path.write_text(json.dumps({"verdicts": answer}), encoding="utf-8")
        return AgentResult(0, 1.0, False, None, "ok", "")

    monkeypatch.setattr(cli.agent_mod, "run_dedupe_agent", run)
    return calls


def test_nothing_to_ask_costs_no_agent(wired, cfg, monkeypatch):
    calls = _agent(monkeypatch, cfg)
    assert cli.cmd_dedupe(cfg, cli.build_parser().parse_args(["dedupe"])) == 0
    assert calls == []
    assert json.loads(cfg.dedupe_candidates_path.read_text(encoding="utf-8")) == []


def test_dry_run_and_review_apply_nothing_and_from_output_does(wired, cfg, monkeypatch):
    _rider(wired, "Hrytsutenko Oleksandr")
    _rider(wired, "Hryttsutenko Oleksandr")
    calls = _agent(monkeypatch, cfg)
    parse = cli.build_parser().parse_args

    assert cli.cmd_dedupe(cfg, parse(["dedupe", "--dry-run"])) == 0
    assert calls == []
    assert cli.cmd_dedupe(cfg, parse(["dedupe", "--review"])) == 0
    assert calls == [1] and _count(wired, Sportsman) == 2

    assert cli.cmd_dedupe(cfg, parse(["dedupe", "--from-output"])) == 0
    assert calls == [1] and _count(wired, Sportsman) == 1


def test_alias_command_links_clubs(wired, cfg):
    event = _event(wired)
    rider = _rider(wired, "Morozov Ivan", teams=["BreakWater"])
    args = cli.build_parser().parse_args(
        ["alias", "location", str(event.location_id), "BreakWater"]
    )

    assert cli.cmd_alias(cfg, args) == 0
    assert rider.club_id == event.location_id
