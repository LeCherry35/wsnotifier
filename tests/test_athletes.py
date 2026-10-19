from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import func, select

from wsnotifier import athletes
from wsnotifier.iwwfea import Entrant
from wsnotifier.models import Event, Medal, Report, Sportsman

NOW = dt.datetime(2026, 9, 7, 9, tzinfo=dt.timezone.utc)

PODIUMS = [
    {
        "division": "Open Men Wake Surf",
        "placings": [
            {"rank": 1, "name": "Edwards Anthony", "country": "GBR"},
            {"rank": 2, "name": "Perren Mathieu", "country": "SUI"},
            {"rank": 2, "name": "Erba Matia", "country": "SUI"},
        ],
    },
    {
        "division": "U 9 F Wake Skim",
        "placings": [{"rank": 1, "name": "Dashkevych Aleksa", "country": "UKR"}],
    },
]

ENTRANTS = [
    Entrant("Dashkevych Aleksa", "UKR", "U 9 F Wake Skim", "Flip Club", 2017, "F"),
    Entrant("Edwards Anthony", "GBR", "Ope M Wake Surf", "", 1995, "M"),
    # The same rider entered in a second discipline: one sportsman.
    Entrant("Edwards Anthony", "GBR", "Ope M Wake Skim", "", 1995, "M"),
]


def _event(session, *, code="26UKR003", name="Ukrainian Championships", **overrides) -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    fields = dict(
        name=name,
        level="national",
        start_date=dt.date(2026, 9, 5),
        end_date=dt.date(2026, 9, 6),
        date_confidence="confirmed",
        country="Ukraine",
        city="Kyiv",
        venue="BreakWater Club",
        categories=[],
        source_url=f"https://example.org/{code}",
        wakesurf_only=True,
        first_seen_report_id=report.id,
        iwwf_ea_code=code,
        iwwf_ea_results_at=NOW,
        iwwf_ea_podiums=PODIUMS,
    )
    fields.update(overrides)
    event = Event(**fields)
    session.add(event)
    session.flush()
    return event


def _count(session, model) -> int:
    return session.scalar(select(func.count()).select_from(model))


def test_the_start_list_and_podiums_are_written(session):
    event = _event(session)

    recorded = athletes.record_results(session, event, entrants=ENTRANTS, now=NOW)

    assert recorded is not None
    # Two on the start list, two more only on a podium.
    assert _count(session, Sportsman) == 4
    assert recorded.new_riders == 4
    assert recorded.medals == 4
    assert event.athletes_recorded_at == NOW

    rider = session.scalars(
        select(Sportsman).where(Sportsman.name == "Dashkevych Aleksa")
    ).one()
    assert (rider.country, rider.birth_year, rider.gender) == ("UKR", 2017, "F")
    assert rider.teams == ["Flip Club"]
    # Flip Club is not a stored place, so the team stays a name only.
    assert rider.club_id is None
    assert rider.first_seen_event_id == rider.last_seen_event_id == event.id

    ties = session.scalars(
        select(Medal.rank).where(Medal.division == "Open Men Wake Surf").order_by(Medal.rank)
    ).all()
    assert ties == [1, 2, 2]
    assert sorted(session.scalars(select(Medal.country))) == ["GBR", "SUI", "SUI", "UKR"]


def test_a_rerun_replaces_rather_than_doubles(session):
    event = _event(session)
    athletes.record_results(session, event, entrants=ENTRANTS, now=NOW)

    again = athletes.record_results(session, event, entrants=ENTRANTS, now=NOW)

    assert again.new_riders == 0
    assert _count(session, Sportsman) == 4
    assert _count(session, Medal) == 4


def test_an_unreadable_start_list_writes_nothing(session, monkeypatch):
    event = _event(session)
    monkeypatch.setattr(athletes.iwwfea, "entrants", lambda code, **kw: None)

    assert athletes.record_results(session, event, now=NOW) is None
    assert event.athletes_recorded_at is None
    assert _count(session, Sportsman) == 0


def test_a_team_that_names_a_stored_place_becomes_the_club(session):
    event = _event(session)
    riders = [Entrant("Lytvyn Kostyantyn", "UKR", "U 9 M Wake Skim", "breakwater club", 2017, "M")]

    athletes.record_results(session, event, entrants=riders, now=NOW)

    rider = session.scalars(select(Sportsman).where(Sportsman.name == "Lytvyn Kostyantyn")).one()
    assert rider.club_id == event.location_id
    assert rider.teams == ["breakwater club"]
    assert event.location.last_seen_at == NOW


def test_teams_accumulate_across_competitions_and_last_seen_moves(session):
    first = _event(session)
    athletes.record_results(
        session,
        first,
        entrants=[Entrant("Dashkevych Aleksa", "UKR", "U 9 F Wake Skim", "Flip Club", 2017, "F")],
        now=NOW,
    )
    later = NOW + dt.timedelta(days=30)
    second = _event(session, code="26UKR009", name="Kyiv Cup", iwwf_ea_podiums=None)

    athletes.record_results(
        session,
        second,
        entrants=[
            Entrant("Dashkevych Aleksa", "UKR", "U 9 F Wake Skim", "FLIP CLUB", 2017, "F"),
            Entrant("Dashkevych Aleksa", "UKR", "U 9 F Wake Surf", "Wave Team", 2017, "F"),
        ],
        now=later,
    )

    rider = session.scalars(select(Sportsman).where(Sportsman.name == "Dashkevych Aleksa")).one()
    assert rider.teams == ["Flip Club", "Wave Team"]
    assert rider.first_seen_event_id == first.id
    assert rider.last_seen_event_id == second.id
    assert rider.last_seen_at == later


def test_a_name_in_another_word_order_is_the_same_rider(session):
    # IWWF prints the surname first, CWSA the given name; accents come and go.
    first = _event(session, iwwf_ea_podiums=None)
    athletes.record_results(
        session,
        first,
        entrants=[
            Entrant("Vetsch Adina", "SUI", "Ope F Wake Skim", "", 1998, "F"),
            Entrant("Cantin François", "FRA", "Vet M Wake Skim", "", 1980, "M"),
        ],
        now=NOW,
    )
    second = _event(session, code="", name="CWSA European Championship", iwwf_ea_podiums=None)

    recorded = athletes.record_results(
        session,
        second,
        entrants=[],
        podiums=[
            {
                "division": "Outlaw Female Skim",
                "placings": [{"rank": 1, "name": "Adina Vetsch", "country": "SUI"}],
            },
            {
                "division": "Masters Male Combined",
                "placings": [{"rank": 2, "name": "Francois Cantin", "country": "fra"}],
            },
        ],
        source="cwsa",
        now=NOW,
    )

    assert recorded.new_riders == 0
    assert _count(session, Sportsman) == 2
    assert {r.last_seen_event_id for r in session.scalars(select(Sportsman))} == {second.id}


def test_one_name_under_two_flags_stays_two_riders(session):
    first = _event(session, iwwf_ea_podiums=None)
    athletes.record_results(
        session,
        first,
        entrants=[Entrant("Scokaert Olivier", "FRA", "Ope M Wake Skim", "", None, "M")],
        now=NOW,
    )
    second = _event(session, code="", name="CWSA European Championship", iwwf_ea_podiums=None)

    athletes.record_results(
        session,
        second,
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

    # Only `dedupe` may judge those one person.
    assert sorted(session.scalars(select(Sportsman.country))) == ["BEL", "FRA"]


def test_a_medal_keeps_the_flag_of_its_own_podium(session):
    first = _event(session, iwwf_ea_podiums=None)
    athletes.record_results(
        session,
        first,
        entrants=[Entrant("Scokaert Olivier", "FRA", "Ope M Wake Skim", "", None, "M")],
        now=NOW,
    )
    # What a `dedupe` merge of the two flags leaves behind.
    rider = session.scalars(select(Sportsman)).one()
    rider.aliases = ["Olivier Scokaert"]
    second = _event(session, code="", name="CWSA European Championship", iwwf_ea_podiums=None)

    athletes.record_results(
        session,
        second,
        entrants=[],
        podiums=[
            {
                "division": "Professional Male Skim",
                "placings": [{"rank": 1, "name": "Olivier Scokaert", "country": "bel"}],
            }
        ],
        source="cwsa",
        now=NOW,
    )

    assert session.scalars(select(Sportsman.country)).all() == ["FRA"]
    medal = session.scalars(select(Medal)).one()
    assert (medal.sportsman_id, medal.country) == (rider.id, "BEL")


def test_ready_needs_a_code_and_the_results_file(session):
    assert athletes.ready(_event(session))
    assert not athletes.ready(_event(session, code="26UKR010", iwwf_ea_results_at=None))
    done = _event(session, code="26UKR011", athletes_recorded_at=NOW)
    assert not athletes.ready(done)
    assert athletes.ready(done, force=True)


# --- names that are not names ---------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["Hung Chi-Jui", "Sereda Vasyl'", "Ivlev-Yorke Ignatius", "Müller Jörg", "李梦蝶", "O'Neil  Kate"],
)
def test_a_name_is_letters_joined_by_space_hyphen_or_apostrophe(name):
    assert not athletes.bad_name(name)


@pytest.mark.parametrize(
    "name", ["(56)", "Rider 2", "Kee Chuan Jia, Marcus", "J. Smith", "", "  ", "---", "-Kate", None]
)
def test_anything_else_is_not_a_name(name):
    assert athletes.bad_name(name)


def test_one_bad_start_list_name_stores_nothing_for_the_event(session):
    """The 2026 Worlds shape: a bib read as the name. The whole event is refused."""
    event = _event(session)
    entrants = [*ENTRANTS, Entrant("(56)", "AUT", "U18 M Wake Surf", "Chalaupka Luis", 2010, "M")]

    with pytest.raises(athletes.BadRiderNames) as refused:
        with session.begin_nested():
            athletes.record_results(session, event, entrants=entrants, now=NOW)

    assert refused.value.names == [("(56)", "start list")]
    assert refused.value.event_name == event.name
    assert _count(session, Sportsman) == 0
    assert _count(session, Medal) == 0
    assert event.athletes_recorded_at is None


def test_one_bad_podium_name_stores_nothing_for_the_event(session):
    event = _event(session)
    podiums = [{"division": "Open Men Wake Skim", "placings": [{"rank": 1, "name": "(170)", "country": "USA"}]}]

    with pytest.raises(athletes.BadRiderNames) as refused:
        with session.begin_nested():
            athletes.record_results(session, event, entrants=ENTRANTS, podiums=podiums, now=NOW)

    assert refused.value.names == [("(170)", "podium Open Men Wake Skim")]
    assert _count(session, Sportsman) == 0
    assert event.podiums is None
    assert event.athletes_recorded_at is None
