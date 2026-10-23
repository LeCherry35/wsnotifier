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


# --- riders with no country --------------------------------------------------

JAPAN = [
    {
        "division": "Open Women's Wakesurf SKIM",
        "placings": [
            {"rank": 1, "name": "Yuka Kagawa", "country": "JPN"},
            # WWA Japan prints no flags, and Lapikova's is not Japan's.
            {"rank": 2, "name": "Yana Lapikova", "country": None},
            {"rank": 3, "name": "Moeko Sasaki", "country": "JPN"},
        ],
    }
]


def _rider(session, name, country) -> Sportsman:
    rider = Sportsman(name=name, country=country, teams=[], last_seen_at=NOW)
    session.add(rider)
    session.flush()
    return rider


def test_a_placing_with_no_country_keeps_its_step(session):
    event = _event(session, code=None, iwwf_ea_podiums=None)

    recorded = athletes.record_results(
        session, event, entrants=[], podiums=JAPAN, source="agent", now=NOW
    )

    assert recorded.medals == 3
    medal = session.scalars(select(Medal).where(Medal.rank == 2)).one()
    assert medal.country is None
    assert session.get(Sportsman, medal.sportsman_id).country is None


def test_no_country_finds_the_one_rider_of_that_name_elsewhere(session):
    known = _rider(session, "Yana Lapikova", "RUS")
    event = _event(session, code=None, iwwf_ea_podiums=None)

    athletes.record_results(session, event, entrants=[], podiums=JAPAN, source="agent", now=NOW)

    medal = session.scalars(select(Medal).where(Medal.rank == 2)).one()
    assert medal.sportsman_id == known.id
    # The medal says what this page printed; the rider keeps the flag.
    assert medal.country is None
    assert known.country == "RUS"


def test_no_country_does_not_choose_between_two_flags(session):
    _rider(session, "Yana Lapikova", "RUS")
    _rider(session, "Yana Lapikova", "UKR")
    event = _event(session, code=None, iwwf_ea_podiums=None)

    athletes.record_results(session, event, entrants=[], podiums=JAPAN, source="agent", now=NOW)

    medal = session.scalars(select(Medal).where(Medal.rank == 2)).one()
    assert session.get(Sportsman, medal.sportsman_id).country is None
    # Twice over is still one no-country row: the identity index holds NULL.
    again = _event(session, code=None, iwwf_ea_podiums=None, name="Round 5")
    athletes.record_results(session, again, entrants=[], podiums=JAPAN, source="agent", now=NOW)
    names = select(func.count()).where(Sportsman.name == "Yana Lapikova")
    assert session.scalar(names.select_from(Sportsman)) == 3


def test_a_later_flag_fills_a_rider_stored_without_one(session):
    unflagged = _rider(session, "Yana Lapikova", None)
    event = _event(session)

    athletes.record_results(
        session, event, entrants=[Entrant("Lapikova Yana", "RUS", "Open F Wake Skim", "", None, "F")],
        now=NOW,
    )

    assert unflagged.country == "RUS"
    assert session.scalar(select(func.count()).select_from(Sportsman).where(
        Sportsman.name.ilike("%lapikova%"))) == 1


def test_an_entrant_with_no_country_is_stored(session):
    event = _event(session, code=None, iwwf_ea_podiums=None)

    athletes.record_results(
        session,
        event,
        entrants=[Entrant("Ito Ren", None, "Open Men's Wakesurf SURF", "", None, None)],
        podiums=[{"division": "x", "placings": [{"rank": 1, "name": "Ito Ren", "country": None}]}],
        source="agent",
        now=NOW,
    )

    rider = session.scalars(select(Sportsman).where(Sportsman.name == "Ito Ren")).one()
    assert rider.country is None


# --- participants against podiums ---------------------------------------------


def test_no_participants_leaves_every_podium_rider_unlisted():
    assert athletes.roster_gaps([], JAPAN) == ["Yuka Kagawa", "Yana Lapikova", "Moeko Sasaki"]


def test_a_podium_rider_matches_in_another_word_order_and_country_only_when_known():
    entrants = [
        Entrant("Kagawa Yuka", "JPN", "", "", None, None),
        Entrant("Yana Lapikova", "RUS", "", "", None, None),
        Entrant("Moeko Sasaki", "KOR", "", "", None, None),
    ]
    # Lapikova has no flag on the podium, so any entrant flag fits; Sasaki's
    # do not agree.
    assert athletes.roster_gaps(entrants, JAPAN) == ["Moeko Sasaki"]


def test_the_recorded_result_says_where_participants_fall_short(session):
    event = _event(session)

    recorded = athletes.record_results(session, event, entrants=ENTRANTS, now=NOW)

    # The two SUI podium riders are not on the start list.
    assert recorded.unlisted == ("Perren Mathieu", "Erba Matia")
    assert recorded.entrants == 3
    assert recorded.gaps() == [
        "2 podium rider(s) not among 3 participant(s): Perren Mathieu, Erba Matia"
    ]
    assert recorded.gaps(listed=5)[-1] == "results page lists 5 rider(s), 3 given"


def test_a_full_start_list_has_no_gaps(session):
    event = _event(session, iwwf_ea_podiums=PODIUMS[1:])

    recorded = athletes.record_results(session, event, entrants=ENTRANTS, now=NOW)

    assert recorded.unlisted == ()
    assert recorded.gaps(listed=3) == []


# --- names printed in another script -----------------------------------------


def _japan(name, printed, country="JPN"):
    return [
        {
            "division": "Open Men's Wakesurf SURF",
            "placings": [{"rank": 1, "name": name, "name_printed": printed, "country": country}],
        }
    ]


def test_a_second_romanization_of_the_same_kanji_is_the_same_rider(session):
    event = _event(session, code=None, iwwf_ea_podiums=None)
    entrant = lambda name: Entrant(name, "JPN", "Open", "", None, None, printed="羽原俊介")

    athletes.record_results(
        session, event, entrants=[entrant("Shunsuke Hanehara")],
        podiums=_japan("Shunsuke Hanehara", "羽原俊介"), source="agent", now=NOW,
    )
    athletes.record_results(
        session, event, entrants=[entrant("Shunsuke Habara")],
        podiums=_japan("Shunsuke Habara", "羽原俊介"), source="agent", now=NOW,
    )

    rider = session.scalars(select(Sportsman)).one()
    assert rider.name == "Shunsuke Hanehara"
    assert rider.aliases == ["羽原俊介"]
    assert session.scalars(select(Medal)).one().sportsman_id == rider.id


def test_a_printed_name_finds_its_rider_under_another_flag(session):
    known = Sportsman(name="Kazu Hirose", country="JPN", teams=[], aliases=["広瀬一"])
    session.add(known)
    session.flush()
    event = _event(session, code=None, iwwf_ea_podiums=None)

    athletes.record_results(
        session, event, entrants=[], podiums=_japan("Hajime Hirose", "広瀬一", country=None),
        source="agent", now=NOW,
    )

    assert session.scalars(select(Medal)).one().sportsman_id == known.id
    assert _count(session, Sportsman) == 1


def test_no_printed_name_changes_nothing(session):
    event = _event(session, code=None, iwwf_ea_podiums=None)

    athletes.record_results(
        session, event, entrants=[], podiums=_japan("Shunsuke Habara", None),
        source="agent", now=NOW,
    )

    assert session.scalars(select(Sportsman)).one().aliases == []


def test_a_printed_name_is_checked_like_any_other():
    entrants = [Entrant("Shunsuke Habara", "JPN", "", "", None, None, printed="(56)")]
    assert athletes._refused(entrants, []) == [("(56)", "start list")]
    assert not athletes.bad_name("高岩レオン")
    assert not athletes.bad_name("柿﨑伸秀")


# --- namesakes ---------------------------------------------------------------
# --- neutral athletes -------------------------------------------------------
# The 2026 Worlds entered its Russian riders as IWF: the medal keeps the code,
# the rider is matched and stored as if no country was printed.


def _neutral_podium(name="Savichev Matvei"):
    return [
        {
            "division": "Under 18 Men Wake Surf",
            "placings": [{"rank": 1, "name": name, "country": "IWF"}],
        }
    ]


def test_a_neutral_rider_is_stored_with_no_country(session):
    event = _event(session, iwwf_ea_podiums=_neutral_podium())

    athletes.record_results(session, event, entrants=[], now=NOW)

    rider = session.scalars(select(Sportsman)).one()
    assert rider.country is None
    assert session.scalars(select(Medal)).one().country == "IWF"


def test_a_neutral_medal_goes_to_the_riders_own_country_row(session):
    rus = Sportsman(name="Ryzhak Tatiana", country="RUS", teams=[], aliases=[])
    session.add(rus)
    session.flush()
    event = _event(session, iwwf_ea_podiums=_neutral_podium("Ryzhak Tatiana"))

    recorded = athletes.record_results(session, event, entrants=[], now=NOW)

    assert recorded.new_riders == 0 and rus.country == "RUS"
    medal = session.scalars(select(Medal)).one()
    assert medal.sportsman_id == rus.id and medal.country == "IWF"


def test_a_neutral_start_list_does_not_flag_a_rider(session):
    entrants = [Entrant("Blanket Mariia", "IWF", "U18 F Wake Surf", "", 2009, "F")]

    athletes.record_results(session, _event(session), entrants=entrants, now=NOW)

    rider = session.scalars(select(Sportsman).where(Sportsman.name == "Blanket Mariia")).one()
    assert rider.country is None


# The 2026 Worlds entered two Solovev Andrei for IWF, born 1985 and 2014: two
# people. The list and the final both print the bib.

SOLOVEV = [
    Entrant("Solovev Andrei", "IWF", "Ve1 M Wake Surf", "", 1985, "M", bib="109"),
    Entrant("Solovev Andrei", "IWF", "U14 M Wake Surf", "", 2014, "M", bib="113"),
]


def _grom(bib="113"):
    placing = {"rank": 2, "name": "Solovev Andrei", "country": "IWF"}
    if bib:
        placing["bib"] = bib
    return [{"division": "Grom Boys Wake Surf", "placings": [placing]}]


def _solovevs(session):
    return {
        r.birth_year: r
        for r in session.scalars(select(Sportsman).where(Sportsman.name == "Solovev Andrei"))
    }


def test_two_riders_of_one_name_born_apart_are_two_rows(session):
    event = _event(session, iwwf_ea_podiums=_grom())

    recorded = athletes.record_results(session, event, entrants=SOLOVEV, now=NOW)

    riders = _solovevs(session)
    assert set(riders) == {1985, 2014}
    assert recorded.riders == 2 and recorded.new_riders == 2
    medal = session.scalars(select(Medal)).one()
    assert medal.sportsman_id == riders[2014].id
    # IWF is the flag they rode under, not a nationality.
    assert medal.country == "IWF"
    assert {r.country for r in riders.values()} == {None}
    # Each new namesake is reported beside the other.
    assert len(recorded.namesakes) == 2


def test_a_bibbed_medal_finds_its_namesake_on_a_rerun(session):
    event = _event(session, iwwf_ea_podiums=_grom())
    athletes.record_results(session, event, entrants=SOLOVEV, now=NOW)

    again = athletes.record_results(session, event, entrants=SOLOVEV, now=NOW)

    assert again.new_riders == 0 and again.namesakes == ()
    assert session.scalars(select(Medal)).one().sportsman_id == _solovevs(session)[2014].id


def test_a_podium_without_bibs_does_not_guess_between_namesakes(session):
    event = _event(session, iwwf_ea_podiums=_grom(bib=None))

    with pytest.raises(athletes.AmbiguousRiders) as refused:
        with session.begin_nested():
            athletes.record_results(session, event, entrants=SOLOVEV, now=NOW)

    assert refused.value.names == [("Solovev Andrei", "podium Grom Boys Wake Surf")]
    assert _count(session, Sportsman) == 0
    assert event.athletes_recorded_at is None


def test_a_stored_rider_with_no_year_is_not_given_one_of_two_namesakes(session):
    """The prod row #690: stored off a podium, no year. Which Andrei it is
    takes a person; once it has its year, the record goes through."""
    old = Sportsman(name="Solovev Andrei", country=None, teams=[], aliases=[])
    session.add(old)
    session.flush()
    event = _event(session, iwwf_ea_podiums=_grom())

    with pytest.raises(athletes.AmbiguousRiders) as refused:
        with session.begin_nested():
            athletes.record_results(session, event, entrants=SOLOVEV, now=NOW)
    assert refused.value.names[0][1] == "start list"

    old.birth_year = 2014
    session.flush()
    recorded = athletes.record_results(session, event, entrants=SOLOVEV, now=NOW)

    riders = _solovevs(session)
    assert riders[2014].id == old.id and set(riders) == {1985, 2014}
    assert recorded.new_riders == 1
    assert session.scalars(select(Medal)).one().sportsman_id == old.id


def test_a_lone_rider_with_no_year_still_takes_the_list_year(session):
    old = Sportsman(name="Edwards Anthony", country="GBR", teams=[], aliases=[])
    session.add(old)
    session.flush()

    recorded = athletes.record_results(session, _event(session), entrants=ENTRANTS, now=NOW)

    assert old.birth_year == 1995
    assert recorded.namesakes == ()


def test_a_new_year_for_a_known_name_is_a_namesake_and_said(session):
    """Two people, or a mistyped year: a new row either way, and an alert."""
    old = Sportsman(name="Edwards Anthony", country="GBR", birth_year=1975, teams=[], aliases=[])
    session.add(old)
    session.flush()

    recorded = athletes.record_results(session, _event(session), entrants=ENTRANTS, now=NOW)

    rows = session.scalars(select(Sportsman).where(Sportsman.name == "Edwards Anthony")).all()
    assert {r.birth_year for r in rows} == {1975, 1995}
    assert len(recorded.namesakes) == 1 and f"#{old.id} 1975" in recorded.namesakes[0]
    # The podium line, with no year and no bib, goes to the one on this list.
    medal = session.scalars(
        select(Medal).where(Medal.division == "Open Men Wake Surf", Medal.rank == 1)
    ).one()
    assert medal.sportsman_id != old.id


def test_a_podium_only_name_with_two_stored_namesakes_is_refused(session):
    for year in (1985, 2014):
        session.add(Sportsman(name="Solovev Andrei", country=None, birth_year=year, teams=[], aliases=[]))
    session.flush()
    event = _event(session, iwwf_ea_podiums=_grom(bib=None))

    with pytest.raises(athletes.AmbiguousRiders):
        with session.begin_nested():
            athletes.record_results(session, event, entrants=[], now=NOW)
