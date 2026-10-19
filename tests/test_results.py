from __future__ import annotations

import copy
import datetime as dt
import json
import uuid

import pytest
from sqlalchemy import func, select

from wsnotifier import dedupe, render, results
from wsnotifier.models import Event, Location, Medal, Report, Resource, Sportsman
from wsnotifier.validate import ValidationFailed, load_and_validate, validate_payload

from wsnotifier.config import RESULTS_SCHEMA_PATH as SCHEMA

TODAY = dt.date(2026, 9, 26)

PODIUMS = [
    {
        "division": "Open Men Wake Surf",
        "placings": [
            {"rank": 1, "name": "Fatsis Dimitrios", "country": "GRE"},
            {"rank": 2, "name": "Papadopoulos Nikos", "country": "GRE"},
        ],
    },
    {
        "division": "U14 Girls Wake Skim",
        "placings": [{"rank": 1, "name": "Polyzogopoulou Nausika", "country": "GRE"}],
    },
]


def _entrant(name, club=None, club_city=None, **extra):
    row = dict(
        name=name,
        name_printed=None,
        country="GRE",
        club=club,
        club_city=club_city,
        birth_year=None,
        gender=None,
        division="Open Men Wake Surf",
    )
    row.update(extra)
    return row


def _event(session, *, name="Lagonissi Cup", end=dt.date(2026, 9, 13), **overrides) -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    fields = dict(
        name=name,
        level="national",
        start_date=end - dt.timedelta(days=1),
        end_date=end,
        date_confidence="confirmed",
        country="Greece",
        city="Lagonissi",
        venue="Grand Resort Lagonissi",
        categories=[],
        source_url=f"https://example.gr/{uuid.uuid4().hex[:6]}",
        wakesurf_only=True,
        first_seen_report_id=report.id,
    )
    fields.update(overrides)
    event = Event(**fields)
    session.add(event)
    session.flush()
    return event


def _with_printed(podiums):
    """A copy with `name_printed` on every placing, as the schema wants it."""
    podiums = copy.deepcopy(podiums)
    for podium in podiums:
        for placing in podium["placings"]:
            placing.setdefault("name_printed", None)
    return podiums


def _result(event, entrants=(), podiums=PODIUMS, listed=None):
    return {
        "event_id": str(event.id),
        "results_url": "https://waterski.org.gr/lagonissi-2026/",
        "confidence": "article",
        "listed": listed,
        "entrants": list(entrants),
        # A copy: `test_the_schema_rejects` breaks it in place.
        "podiums": _with_printed(podiums),
        "evidence": [{"url": "https://waterski.org.gr/lagonissi-2026/", "note": "News post: winners per division."}],
    }


def _payload(*found, not_found=()):
    return {"results": list(found), "not_found": list(not_found), "report": {"comment": "a run"}}


def _count(session, model) -> int:
    return session.scalar(select(func.count()).select_from(model))


# --- selection ---------------------------------------------------------------


def test_pending_is_the_window_without_recorded_scraped_or_iwwf_events(session):
    due = _event(session, name="due")
    iwwf = _event(session, name="iwwf start list missing", iwwf_ea_code="26GRE013")
    _event(session, name="too fresh", end=TODAY - dt.timedelta(days=1))
    old = _event(session, name="too old", end=TODAY - dt.timedelta(days=31))
    _event(session, name="done", results_source="iwwf")
    _event(session, name="cwsa", source_url="https://thecwsa.org/events/2026/annecy-cup")
    _event(session, name="CWSA Asian Championship")

    names = {e.name for e in results.select_pending(session, TODAY)}
    assert names == {due.name}
    # Named, an IWWF event is still the agent's: that is asking by hand.
    assert results.select_pending(session, TODAY, event_ids=[iwwf.id]) == [iwwf]

    forced = {e.name for e in results.select_pending(session, TODAY, force=True)}
    assert old.name in forced


def test_named_events_skip_the_window_but_force_is_needed_to_redo(session):
    fresh = _event(session, name="fresh", end=TODAY)
    done = _event(session, name="done", results_source="agent")

    ids = [fresh.id, done.id]
    assert [e.name for e in results.select_pending(session, TODAY, event_ids=ids)] == ["fresh"]
    assert len(results.select_pending(session, TODAY, event_ids=ids, force=True)) == 2


def test_the_export_carries_the_platform_notes(session):
    resource = Resource(
        name="ΕΟΘΣ",
        source_url="https://waterski.org.gr/agones/",
        organization_type="federation",
        resource_type="news",
        scope="GR",
        wakesurf_coverage="mixed",
        fetch_method="web",
        access="open",
        trust="high",
        results_url_notes="News post after each event lists winners per division.",
    )
    session.add(resource)
    session.flush()
    event = _event(session, resource_id=resource.id)

    entry = results.export_entry(session, event)

    assert entry["id"] == str(event.id)
    assert entry["platform"]["results_url_notes"].startswith("News post")


# --- ingest ------------------------------------------------------------------


def test_ingest_records_riders_medals_and_podiums(session):
    event = _event(session)
    entrants = [_entrant("Fatsis Dimitrios", club="Varkiza WSC", club_city="Varkiza")]

    done = results.ingest(session, _payload(_result(event, entrants)))

    assert [e.id for e in done.recorded] == [event.id]
    assert event.results_source == "agent"
    assert event.podiums == _with_printed(PODIUMS)
    assert event.results_url.startswith("https://waterski.org.gr/")
    assert event.athletes_recorded_at is not None
    assert _count(session, Sportsman) == 3
    assert _count(session, Medal) == 3
    # The club's city was printed, so it became a place and the rider's club.
    club = session.scalars(select(Location).where(Location.name == "Varkiza WSC")).one()
    rider = session.scalars(select(Sportsman).where(Sportsman.name == "Fatsis Dimitrios")).one()
    assert rider.club_id == club.id
    assert done.clubs == 1


def test_a_club_without_a_city_stays_a_team(session):
    event = _event(session)
    results.ingest(session, _payload(_result(event, [_entrant("Fatsis Dimitrios", club="Varkiza WSC")])))

    rider = session.scalars(select(Sportsman).where(Sportsman.name == "Fatsis Dimitrios")).one()
    assert rider.teams == ["Varkiza WSC"]
    assert rider.club_id is None
    assert _count(session, Location) == 1  # the event's own venue only


def test_podiums_alone_are_enough(session):
    event = _event(session)

    done = results.ingest(session, _payload(_result(event)))

    assert done.medals == 3
    assert _count(session, Sportsman) == 3


def test_an_id_that_was_not_exported_is_not_written(session):
    event = _event(session)

    done = results.ingest(session, _payload(_result(event)), allowed={"something else"})

    assert done.unknown == [str(event.id)]
    assert _count(session, Medal) == 0


def test_a_bad_name_refuses_its_event_and_not_the_others(session):
    good = _event(session, name="Lagonissi Cup")
    bad = _event(session, name="Varkiza Open")
    entrants = [_entrant("Fatsis Dimitrios", club="Varkiza WSC", club_city="Varkiza"), _entrant("(12)")]

    done = results.ingest(session, _payload(_result(good), _result(bad, entrants)))

    assert [e.id for e in done.recorded] == [good.id]
    assert [r.event_name for r in done.refused] == ["Varkiza Open"]
    assert done.failed and "Varkiza Open" in done.failed[0]
    assert bad.athletes_recorded_at is None and bad.results_url is None
    # The club the bad event would have created went with the rest of it.
    assert not session.scalars(select(Location).where(Location.name == "Varkiza WSC")).all()
    assert _count(session, Sportsman) == 3


def test_a_reordered_name_is_the_same_rider(session):
    iwwf = _event(session, name="Greek Nationals")
    results.ingest(session, _payload(_result(iwwf)))
    before = _count(session, Sportsman)
    later = _event(session, name="Lagonissi Cup", end=dt.date(2026, 9, 20))
    reordered = [{"division": "Open Men Wake Surf", "placings": [{"rank": 1, "name": "Dimitrios Fatsis", "country": "GRE"}]}]

    results.ingest(session, _payload(_result(later, podiums=reordered)))

    assert _count(session, Sportsman) == before
    rider = session.scalars(select(Sportsman).where(Sportsman.name == "Fatsis Dimitrios")).one()
    assert rider.last_seen_event_id == later.id
    assert not [c for c in dedupe.candidates(session) if c["kind"] == "rider"]


# --- the post ------------------------------------------------------------------


def test_the_final_post_prefers_the_generic_podiums_and_links_the_results():
    event = {
        "podiums": PODIUMS,
        "iwwf_ea_podiums": [{"division": "Open Women Wake Surf", "placings": []}],
        "results_url": "https://waterski.org.gr/lagonissi-2026/",
    }

    lines = render._podium_lines(event)

    assert "Open Men Wake Surf" in lines
    assert any("Fatsis Dimitrios" in line for line in lines)


# --- the contract --------------------------------------------------------------


def _validate(tmp_path, payload):
    path = tmp_path / "results-output.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return load_and_validate(path, SCHEMA)


def test_a_full_payload_validates(tmp_path):
    event_id = str(uuid.uuid4())
    result = _result(type("E", (), {"id": event_id}), [_entrant("Fatsis Dimitrios")])
    payload = _payload(result, not_found=[{"event_id": str(uuid.uuid4()), "note": "No post yet."}])

    assert _validate(tmp_path, payload)["results"][0]["event_id"] == event_id


@pytest.mark.parametrize(
    "breakage",
    [
        lambda p: p.pop("not_found"),
        lambda p: p["results"][0]["podiums"][0]["placings"][0].update(country="gre"),
        lambda p: p["results"][0]["podiums"][0]["placings"][0].update(rank=4),
        lambda p: p["results"][0]["evidence"][0].update(note="x" * 301),
        lambda p: p["results"][0].update(podiums=[]),
    ],
)
def test_the_schema_rejects(tmp_path, breakage):
    payload = _payload(_result(type("E", (), {"id": str(uuid.uuid4())})))
    breakage(payload)

    with pytest.raises(ValidationFailed):
        _validate(tmp_path, payload)


def test_riders_with_no_country_are_recorded(session):
    event = _event(session, name="WWA Japan Round 4", country="Japan")
    podiums = [
        {
            "division": "Open Women's Wakesurf SKIM",
            "placings": [
                {"rank": 1, "name": "Yuka Kagawa", "country": "JPN"},
                {"rank": 2, "name": "Yana Lapikova", "country": None},
            ],
        }
    ]
    entrants = [
        _entrant("Yuka Kagawa", country="JPN"),
        _entrant("Yana Lapikova", country=None),
        _entrant("Misao Yamazaki", country=None),
    ]
    payload = _payload(_result(event, entrants, podiums=podiums, listed=3))
    validate_payload(payload, SCHEMA)

    done = results.ingest(session, payload)

    assert [e.id for e in done.recorded] == [event.id]
    assert done.mismatched == []
    assert session.scalars(select(Medal).where(Medal.rank == 2)).one().country is None


def test_participants_short_of_the_podium_or_the_page_are_flagged(session):
    no_field = _event(session, name="Podium only")
    short = _event(session, name="Copied the podium")
    entrants = [
        _entrant("Fatsis Dimitrios"),
        _entrant("Papadopoulos Nikos"),
        _entrant("Polyzogopoulou Nausika"),
    ]

    done = results.ingest(
        session, _payload(_result(no_field, listed=None), _result(short, entrants, listed=31))
    )

    assert len(done.recorded) == 2
    assert dict(done.mismatched) == {
        "Podium only": [
            "3 podium rider(s) not among 0 participant(s): "
            "Fatsis Dimitrios, Papadopoulos Nikos, Polyzogopoulou Nausika"
        ],
        "Copied the podium": ["results page lists 31 rider(s), 3 given"],
    }


def test_a_lane_with_printed_names_validates_and_keeps_them(session):
    event = _event(session, name="WWA Japan Round 4", country="Japan")
    podiums = [
        {
            "division": "Open Men's Wakesurf SURF",
            "placings": [
                {"rank": 1, "name": "Shunsuke Habara", "name_printed": "羽原俊介", "country": "JPN"}
            ],
        }
    ]
    entrants = [_entrant("Shunsuke Habara", country="JPN", name_printed="羽原俊介")]
    payload = _payload(_result(event, entrants, podiums=podiums, listed=1))
    validate_payload(payload, SCHEMA)

    results.ingest(session, payload)

    rider = session.scalars(select(Sportsman).where(Sportsman.name == "Shunsuke Habara")).one()
    assert rider.aliases == ["羽原俊介"]
