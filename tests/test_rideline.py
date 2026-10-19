"""Rideline (WWA's scoring app): the catalogue match, the results, `record-results`.

Rows are trimmed from the 2026 World Wake Surfing Championship as Firestore
returned them on 2026-10-19. Nothing here touches the network.
"""

from __future__ import annotations

import datetime as dt
import json
import urllib.error

import pytest
from sqlalchemy import func, select

from wsnotifier import cli, cwsa, rideline
from wsnotifier.models import Medal, Sportsman
from tests.test_cwsa import _event, cfg, wired  # noqa: F401 - fixtures

WORLDS = "U73pDIOknxkRW8iHZsr4"
WORLDS_NAME = "2026 World Wake Surfing Championship Presented by GM Marine"


def _row(name, division, rank, country="United States", final=True):
    return {
        "athleteName": name,
        "divisionName": division,
        "rank": rank,
        "country": country,
        "isFinal": final,
    }


ROWS = [
    _row("Keenan Flegel", "Pro Men Surf", 1),
    _row("Tyler Stewart", "Pro Men Surf", 2),
    _row("Sammy Goncalves", "Pro Men Surf", 3),
    _row("Chad Carlson ", "Pro Men Surf", 4),
    _row("Brynlee Hall", "Pro Women Surf", 1),
    _row("Kenzie Hickey", "Pro Women Surf", 2),
    _row("Sunhwa Kim", "Pro Women Surf", 3, "korea"),
    _row("DONGJUN LEE", "Open Men Surf", 2, "Korea, Republic of South Korea"),
    _row("Dillon Sauvageau", "Open Men Surf", 1),
    _row("Koto Ueno", "Open Women Surf", 3, "Japan"),
    _row("Kendall (keke) Brabender", "Open Women Surf", 2),
    _row("Kaylynne Green", "Girls Surf 13U", 1, "Unknown"),
    _row("Joe Cawley", "Amateur Foil", 1),
    _row("JB O'Neill", "Pro Men Foil - Straps", 1, ""),
]


def _card(id_, name, start, type_="Wakesurf"):
    return rideline.Card(id_, name, start, type_)


CATALOGUE = [
    _card(WORLDS, "Centurion World Wake Surfing Championships presented by GM Marine", dt.date(2026, 10, 1)),
    _card("ZGB3", "Nautique Masters Wakesurf Championships presented by GM Marine", dt.date(2026, 9, 9)),
    _card("1z9F", "Nautique WWA Wakeboard World Championships presented by GM Marine", dt.date(2026, 9, 9), "Wakeboard"),
    _card("TdbI", "2026 Nautique WWA Wake Park World Championships presented by GM Marine", dt.date(2026, 10, 8), "Wakeboard"),
    _card("OA3q", "Centurion Wake Surf Chubu Open 2026", dt.date(2026, 8, 22)),
]


# --- values, dates, countries ----------------------------------------------


def test_firestore_values_unwrap():
    assert rideline.value({"integerValue": "3"}) == 3
    assert rideline.value({"booleanValue": True}) is True
    assert rideline.value({"stringValue": "x"}) == "x"
    assert rideline.value({"nullValue": None}) is None
    assert rideline.value(None) is None


def test_start_is_the_local_date():
    # Local midnight, stored as UTC: the evening before in UTC.
    assert rideline.local_date("2024-09-23T23:00:00Z", "Europe/Madrid") == dt.date(2024, 9, 24)
    assert rideline.local_date("2026-10-01T04:00:00Z", "America/New_York") == dt.date(2026, 10, 1)
    assert rideline.local_date("2026-10-01T04:00:00Z", "Not/AZone") == dt.date(2026, 10, 1)
    assert rideline.local_date(None, "UTC") is None


@pytest.mark.parametrize(
    "text, code",
    [
        ("United States", "USA"),
        ("United States", "USA"),
        ("korea", "KOR"),
        ("Korea, Republic of South Korea", "KOR"),
        ("Japan", "JPN"),
        ("Unknown", None),
        ("", None),
        (None, None),
    ],
)
def test_country_codes(text, code):
    assert rideline.country_code(text) == code


# --- matching ----------------------------------------------------------------


def test_the_worlds_match_despite_the_sponsor_and_the_year():
    assert rideline.match(WORLDS_NAME, dt.date(2026, 10, 1), CATALOGUE) == WORLDS


def test_same_day_wakeboard_events_never_match():
    found = rideline.match(
        "Nautique Masters Wakesurf Championships presented by GM Marine", dt.date(2026, 9, 9), CATALOGUE
    )
    assert found == "ZGB3"


def test_a_day_of_slack_and_no_further():
    assert rideline.match("Centurion Wake Surf Chubu Open", dt.date(2026, 8, 23), CATALOGUE) == "OA3q"
    assert rideline.match("Centurion Wake Surf Chubu Open", dt.date(2026, 8, 25), CATALOGUE) is None


def test_no_match_for_an_event_rideline_does_not_have():
    assert rideline.match("WWA Japan Round 4", dt.date(2026, 10, 3), CATALOGUE) is None


def test_a_tie_is_no_match():
    twins = [_card("a", "Lake Open Wakesurf", dt.date(2026, 7, 1)), _card("b", "Lake Open Wakesurf", dt.date(2026, 7, 1))]
    assert rideline.match("Lake Open Wakesurf", dt.date(2026, 7, 1), twins) is None


# --- results -----------------------------------------------------------------


def test_results_give_every_rider_and_top_three_without_foil():
    found = rideline.parse_results(ROWS)

    assert len(found.entrants) == 12
    assert not any("Foil" in e.division for e in found.entrants)
    pro_men = next(p for p in found.podiums if p["division"] == "Pro Men Surf")
    assert [p["name"] for p in pro_men["placings"]] == ["Keenan Flegel", "Tyler Stewart", "Sammy Goncalves"]
    open_men = next(p for p in found.podiums if p["division"] == "Open Men Surf")
    # All capitals as registered; mixed case is the rider's own.
    assert open_men["placings"][1] == {"name": "Dongjun Lee", "country": "KOR", "rank": 2}
    chad = next(e for e in found.entrants if e.name == "Chad Carlson")
    assert (chad.country, chad.gender) == ("USA", "M")
    girl = next(e for e in found.entrants if e.name == "Kaylynne Green")
    assert (girl.country, girl.gender) == (None, "F")
    # A nickname in brackets is dropped: the name filter would refuse it.
    assert "Kendall Brabender" in {e.name for e in found.entrants}
    # Pro first, then Open, then the rest, as the post lists them.
    assert [p["division"] for p in found.podiums] == [
        "Pro Men Surf", "Pro Women Surf", "Open Men Surf", "Open Women Surf", "Girls Surf 13U"
    ]


def test_results_not_final_yet_read_as_none():
    assert rideline.parse_results([*ROWS[:3], _row("Late", "Pro Men Surf", 4, final=False)]) is None
    assert rideline.parse_results([]) is None


# --- links -------------------------------------------------------------------


def test_the_link_round_trips():
    url = rideline.page_url(WORLDS)
    assert url.startswith("https://app.thewwa.com/eventDetails?eventRef=")
    assert rideline.id_of(url) == WORLDS
    assert rideline.id_of("https://centurionboats.com/news/x") is None
    assert rideline.id_of(None) is None


# --- the client --------------------------------------------------------------


class _Http:
    """`Client._post` stand-in: answers by URL, records what was asked."""

    def __init__(self, *, sign_in=None, refuse=False):
        self.calls: list[str] = []
        self.sign_in = sign_in or {"idToken": "tok", "expiresIn": "3600"}
        self.refuse = refuse

    def __call__(self, url, body, token=None):
        self.calls.append(url)
        if url == rideline.SIGN_IN_URL:
            if self.refuse:
                raise urllib.error.HTTPError(
                    url, 400, "Bad Request", {}, _Body({"error": {"message": "INVALID_LOGIN_CREDENTIALS"}})
                )
            return self.sign_in
        assert token == "tok"
        where = body["structuredQuery"]["from"][0]["collectionId"]
        if where == "events":
            return [{"document": {"name": f"x/events/{WORLDS}", "fields": {
                "name": {"stringValue": "Centurion World Wake Surfing Championships presented by GM Marine"},
                "dateStart": {"timestampValue": "2026-10-01T04:00:00Z"},
                "timezoneId": {"stringValue": "America/New_York"},
                "type": {"stringValue": "Wakesurf"},
            }}}, {"readTime": "2026-10-19T00:00:00Z"}]
        return [{"document": {"name": "x/results/1", "fields": {
            k: ({"integerValue": str(v)} if isinstance(v, int) and not isinstance(v, bool)
                else {"booleanValue": v} if isinstance(v, bool) else {"stringValue": v})
            for k, v in row.items()
        }}} for row in ROWS]


class _Body:
    def __init__(self, data):
        self.data = json.dumps(data).encode()

    def read(self):
        return self.data

    def close(self):
        pass


def test_one_sign_in_and_one_catalogue_read_per_year():
    client = rideline.Client("me@example.org", "secret")
    http = _Http()
    client._post = http

    assert client.find_event(WORLDS_NAME, dt.date(2026, 10, 1)) == WORLDS
    assert client.find_event(WORLDS_NAME, dt.date(2026, 10, 1)) == WORLDS
    assert len(client.results(WORLDS).entrants) == 12
    assert http.calls.count(rideline.SIGN_IN_URL) == 1
    # 2026 and 2027 once each, then the results.
    assert http.calls.count(rideline.QUERY_URL) == 3
    assert client.signed_in


def test_without_credentials_nothing_is_asked():
    client = rideline.Client(None, None)
    http = _Http()
    client._post = http

    assert client.find_event(WORLDS_NAME, dt.date(2026, 10, 1)) is None
    assert client.results(WORLDS) is None
    assert http.calls == []


def test_a_refused_login_is_kept_and_not_retried():
    client = rideline.Client("me@example.org", "wrong")
    http = _Http(refuse=True)
    client._post = http

    assert client.results(WORLDS) is None
    assert client.results(WORLDS) is None
    assert client.login_error == "INVALID_LOGIN_CREDENTIALS"
    assert http.calls == [rideline.SIGN_IN_URL]


# --- record-results ----------------------------------------------------------


class _Fake:
    configured = True
    login_error = None
    signed_in = True

    def __init__(self, rows=ROWS):
        self.rows = rows
        self.asked: list[str] = []

    def find_event(self, name, start_date):
        return rideline.match(name, start_date, CATALOGUE)

    def results(self, event_id):
        self.asked.append(event_id)
        return rideline.parse_results(self.rows)


@pytest.fixture
def fake(monkeypatch):
    found = _Fake()
    monkeypatch.setattr(rideline, "client", lambda cfg: found)
    monkeypatch.setattr(cwsa, "page_for", lambda event, **kw: None)
    return found


def _worlds(session, **overrides):
    fields = dict(
        name=WORLDS_NAME,
        level="pro_tour",
        start_date=dt.date(2026, 10, 1),
        end_date=dt.date(2026, 10, 3),
        country="United States",
        city="Winter Haven",
        organizer="Centurion Boats",
        sanctioning_body="WWA",
        source_url="https://wakesurfchampionships.com/wsws_event/2026-world-wake-surfing-championship/",
    )
    fields.update(overrides)
    return _event(session, **fields)


def _run(cfg, *argv):  # noqa: F811
    return cli.cmd_record_results(cfg, cli.build_parser().parse_args(["record-results", *argv]))


def _count(session, model) -> int:
    return session.scalar(select(func.count()).select_from(model))


@pytest.fixture
def october(monkeypatch):
    monkeypatch.setattr(cli, "_now", lambda: dt.datetime(2026, 10, 19, 4, 40, tzinfo=dt.timezone.utc))


def test_all_replaces_an_agent_podium_with_rideline(session, wired, cfg, fake, october):
    event = _worlds(
        session,
        results_source="agent",
        results_url="https://centurionboats.com/news/finals-recap/",
        athletes_recorded_at=dt.datetime(2026, 10, 12, tzinfo=dt.timezone.utc),
        podiums=[{"division": "Pro Male Surf", "placings": [{"name": "Keenan Flegel", "rank": 1, "country": "USA"}]}],
    )

    assert _run(cfg, "--all") == cli.EXIT_OK

    assert event.results_source == "rideline"
    assert rideline.id_of(event.results_url) == WORLDS
    assert {p["division"] for p in event.podiums} >= {"Pro Men Surf", "Pro Women Surf"}
    assert _count(session, Sportsman) == 12
    assert _count(session, Medal) == 11
    assert wired == [WORLDS_NAME]

    # Recorded from Rideline: the next daily pass leaves it alone.
    fake.asked.clear()
    assert _run(cfg, "--all") == cli.EXIT_OK
    assert fake.asked == []


def test_an_event_rideline_does_not_have_is_left_to_the_agent(session, wired, cfg, fake, october):
    event = _event(
        session,
        name="WWA Japan Round 4",
        start_date=dt.date(2026, 10, 3),
        end_date=dt.date(2026, 10, 4),
        organizer="WWA Japan",
        sanctioning_body="JWSA",
        source_url="https://japan-wakesurfing.com/",
        results_source="agent",
    )

    assert _run(cfg, "--all") == cli.EXIT_OK
    assert event.results_source == "agent"
    assert fake.asked == []


def test_scores_not_final_record_nothing(session, wired, cfg, fake, october):
    fake.rows = [*ROWS, _row("Late", "Pro Men Surf", 5, final=False)]
    event = _worlds(session)

    assert _run(cfg, "--all") == cli.EXIT_OK
    assert event.results_source is None
    assert fake.asked == [WORLDS]


def test_named_event_is_read_from_rideline(session, wired, cfg, fake, october):
    event = _worlds(session)

    assert _run(cfg, str(event.id)) == cli.EXIT_OK
    assert event.results_source == "rideline"
