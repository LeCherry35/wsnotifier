"""thecwsa.org: an event's results page, the season list, and `record-results`.

Fixtures are trimmed captures of 2026-09-26: the European Championship's
results (five divisions: a tie at 5, a place 101, a combined division, a rider
in two divisions), the World Championship before its results, and the 2026
season list.
"""

from __future__ import annotations

import datetime as dt
import urllib.error
from pathlib import Path

import pytest
from sqlalchemy import func, select

from wsnotifier import athletes, cli, cwsa
from wsnotifier.config import Config
from wsnotifier.models import Event, Medal, Report, Sportsman

FIXTURES = Path(__file__).parent / "fixtures"
PROJECT_DIR = Path(__file__).resolve().parents[1]
EUROPEAN = "https://thecwsa.org/events/2026/european-championship"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture
def pages(monkeypatch):
    """`cwsa._read` answering from fixtures; records every URL asked."""
    served = {
        EUROPEAN: _fixture("cwsa-event-results.html"),
        "https://thecwsa.org/events/2026/world-championship": _fixture(
            "cwsa-event-no-results.html"
        ),
        # The next season's list is a 404 until it is published, as on the site.
        "https://thecwsa.org/events/2026": _fixture("cwsa-season-2026.html"),
    }
    asked: list[str] = []

    def read(url, *, timeout):
        asked.append(url)
        if url not in served:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        return served[url]

    monkeypatch.setattr(cwsa, "_read", read)
    return asked


# --- addresses ---------------------------------------------------------------


@pytest.mark.parametrize(
    "url, expected",
    [
        (EUROPEAN, (2026, "european-championship")),
        ("https://www.thecwsa.org/events/2026/world-championship/judge", (2026, "world-championship")),
        ("http://thecwsa.org/events/2025/kalinka?x=1", (2025, "kalinka")),
        ("https://thecwsa.org/events/2026", None),
        ("https://thecwsa.org/register", None),
        ("https://example.org/events/2026/european-championship", None),
        (None, None),
    ],
)
def test_slug_of(url, expected):
    assert cwsa.slug_of(url) == expected


def test_urls():
    assert cwsa.season_url(2026) == "https://thecwsa.org/events/2026"
    assert cwsa.event_url(2026, "surf-play") == "https://thecwsa.org/events/2026/surf-play"
    assert cwsa.canonical_url(EUROPEAN + "/judge") == EUROPEAN


# --- results -----------------------------------------------------------------


def test_every_listed_rider_is_an_entrant(pages):
    found = cwsa.results(EUROPEAN)

    assert found is not None
    assert len(found.entrants) == 24
    by_name = {e.name: e for e in found.entrants}
    # Names as printed; the flag's letters as an IOC code, not ISO.
    assert by_name["Ksenia Slobodskaya"].country == "RUS"
    assert by_name["Adina Vetsch"].country == "SUI"
    assert by_name["Vera Vesniachok"].country == "BLR"
    assert by_name["Petar Jovanovic"].country == "SRB"
    # Gender only from the division's word; no club, no birth year shown.
    assert by_name["Ksenia Slobodskaya"].gender == "F"
    assert by_name["Petar Jovanovic"].gender == "M"
    assert {e.club for e in found.entrants} == {""}
    assert {e.birth_year for e in found.entrants} == {None}
    # A place of 101 is a non-scorer: listed, never on a podium.
    assert "Victoria Deryugina" in by_name
    # One rider in two divisions is two entries.
    assert [e.division for e in found.entrants if e.name == "Ciara Eiselt"] == [
        "Outlaw Female Skim",
        "Outlaw Female Surf",
    ]


def test_podiums_are_the_top_three_of_each_division(pages):
    podiums = {p["division"]: p["placings"] for p in cwsa.results(EUROPEAN).podiums}

    assert list(podiums) == [
        "Masters Female Skim",
        "Outlaw Female Skim",
        "Outlaw Female Surf",
        "Juniors Female",
        "Masters Male Combined",
    ]
    assert podiums["Masters Female Skim"] == [
        {"name": "Ksenia Slobodskaya", "country": "RUS", "rank": 1},
        {"name": "Iuliia Gruich", "country": "RUS", "rank": 2},
        {"name": "Jelena Jevsina", "country": "LTU", "rank": 3},
    ]
    # The heading's division, not the row's: a combined division ranks skim and
    # surf riders together.
    assert [p["name"] for p in podiums["Masters Male Combined"]] == [
        "Sergei Fedorov",
        "Francois Cantin",
        "Nikolas Nikolaou",
    ]


def test_ties_share_a_rank():
    row = (
        '<tr><td colSpan="6"><div><div>Open Male Surf</div><div>ABP Details</div></div></td></tr>'
        "<tr><td>1</td><td><div><div>A One</div><div>\U0001F1FA\U0001F1F8 United States</div></div></td><td>x</td></tr>"
        "<tr><td>2</td><td><div><div>B Two</div><div>\U0001F1FA\U0001F1F8 United States</div></div></td><td>x</td></tr>"
        "<tr><td>2</td><td><div><div>C Two</div><div>\U0001F1F3\U0001F1F1 Netherlands</div></div></td><td>x</td></tr>"
        "<tr><td>4</td><td><div><div>D Four</div><div>Kosovo</div></div></td><td>x</td></tr>"
    )
    found = cwsa.parse_results(f"<h2>Results</h2><table><tbody>{row}</tbody></table>")

    assert [(p["name"], p["country"], p["rank"]) for p in found.podiums[0]["placings"]] == [
        ("A One", "USA", 1),
        ("B Two", "USA", 2),
        ("C Two", "NED", 2),
    ]
    # No flag: the name still resolves.
    assert found.entrants[-1].country == "KOS"


def test_no_results_yet_is_none(pages):
    assert cwsa.results("https://thecwsa.org/events/2026/world-championship") is None


def test_an_unreadable_page_is_none(pages):
    assert cwsa.results("https://thecwsa.org/events/2026/nowhere") is None


# --- the season list -----------------------------------------------------------


def test_the_season_list_reads_every_card():
    cards = cwsa.parse_season(_fixture("cwsa-season-2026.html"))

    assert len(cards) == 24
    # The 2026 season starts in October 2025.
    assert cards[0] == cwsa.Card(
        "Take The Wake Challenge",
        dt.date(2025, 10, 18),
        "https://thecwsa.org/events/2026/take-the-wake-challenge",
        end=dt.date(2025, 10, 19),
        tier="Bronze",
        location="Belgrade, Serbia",
        status="Completed",
    )
    by_name = {c.name: c for c in cards}
    assert by_name["X-CUBE CUP 2026"].start == dt.date(2026, 6, 7)
    assert by_name["X-CUBE CUP 2026"].end is None  # one day
    assert by_name["Annecy Cup"].start == dt.date(2026, 9, 5)  # "Sept"


def test_the_season_list_reads_tier_status_and_online_cards():
    by_name = {c.name: c for c in cwsa.parse_season(_fixture("cwsa-season-2026.html"))}

    online = by_name["2026 CWSA WRS Series Event #1 - Drop & 45"]
    assert online.online and online.location == "Online"
    # A range across a month: "Oct 19th - Nov 20th, 2025".
    assert (online.start, online.end) == (dt.date(2025, 10, 19), dt.date(2025, 11, 20))

    postponed = by_name["Premier Wake Surf Championship"]
    assert postponed.postponed and postponed.status == "Postponed - Until 2027"
    assert postponed.tier == "Gold"

    world = by_name["2026 CWSA World Championship"]
    assert (world.tier, world.status) == ("Diamond", "Upcoming")
    assert world.location == "Edo River, Ichikawa, Chiba, Japan"  # the flag removed
    assert not world.online and not world.postponed


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Oct 6th - 10th, 2026", (dt.date(2026, 10, 6), dt.date(2026, 10, 10))),
        ("Jun 29th - Jul 20th, 2026", (dt.date(2026, 6, 29), dt.date(2026, 7, 20))),
        ("Sept 5th - 6th, 2026", (dt.date(2026, 9, 5), dt.date(2026, 9, 6))),
        ("Jul 4th, 2026", (dt.date(2026, 7, 4), None)),
        # The year is printed once, after the end.
        ("Dec 28th - Jan 2nd, 2027", (dt.date(2026, 12, 28), dt.date(2027, 1, 2))),
        ("TBA", (None, None)),
    ],
)
def test_parse_dates(text, expected):
    assert cwsa.parse_dates(text) == expected


def test_an_event_page_block():
    assert cwsa.parse_event(_fixture("cwsa-event-no-results.html")) == {
        "start": dt.date(2026, 10, 6),
        "end": dt.date(2026, 10, 10),
        "level": "Diamond",
        "location": ["Edo River, Ichikawa", "Chiba, Japan"],
        "towboat": "Nautique G23 2025",
    }
    annecy = cwsa.parse_event(_fixture("cwsa-annecy-cup.html"))
    assert annecy["location"] == ["LAC d Annecy, Doussard", "Auvergne-Rhône-Alpes, France"]
    # The towboat is a link there, and still read.
    assert annecy["towboat"] == "Centurion Fe23 2025"


def test_a_page_without_the_block_is_none():
    assert cwsa.parse_event(_fixture("cwsa-event-results.html")) is None
    assert cwsa.parse_event("<html><body>Maintenance</body></html>") is None


def test_read_page_tells_a_404_from_a_failure(monkeypatch):
    def not_found(url, **kwargs):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(cwsa, "_read", not_found)
    assert cwsa.read_page("https://thecwsa.org/events/2027") is None

    def down(url, **kwargs):
        raise urllib.error.HTTPError(url, 503, "Unavailable", {}, None)

    monkeypatch.setattr(cwsa, "_read", down)
    with pytest.raises(cwsa.CwsaError, match="HTTP 503"):
        cwsa.read_page("https://thecwsa.org/events/2026")

    def timeout(url, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(cwsa, "_read", timeout)
    with pytest.raises(cwsa.CwsaError, match="timed out"):
        cwsa.read_page("https://thecwsa.org/events/2026")


@pytest.mark.parametrize(
    "name, start, expected",
    [
        ("X-Cube Cup", dt.date(2026, 6, 7), "https://thecwsa.org/events/2026/x-cube-cup"),
        # A day's slack, and the name in another case.
        ("Kalinka Lite", dt.date(2026, 6, 24), "https://thecwsa.org/events/2026/kalinka"),
        # No distinctive word on either side: the whole name must match.
        (
            "CWSA European Championship",
            dt.date(2026, 8, 29),
            "https://thecwsa.org/events/2026/european-championship",
        ),
        # Right date, nothing in common.
        ("Moscow Wake Open", dt.date(2026, 6, 7), None),
        # Right name, wrong date.
        ("X-Cube Cup", dt.date(2026, 7, 7), None),
    ],
)
def test_find_event_url(pages, name, start, expected):
    assert cwsa.find_event_url(name, start) == expected


def test_find_event_url_needs_a_readable_list(pages):
    assert cwsa.find_event_url("X-Cube Cup", dt.date(2024, 6, 7)) is None
    assert pages == ["https://thecwsa.org/events/2024", "https://thecwsa.org/events/2025"]


def test_find_event_url_needs_one_match(pages, monkeypatch):
    doubled = _fixture("cwsa-season-2026.html").replace(
        "/events/2026/online-event-3", "/events/2026/x-cube-cup-2"
    ).replace("2026 CWSA WRS Series Event #3 - Drop &amp; 45", "X-Cube Cup Day Two")
    doubled = doubled.replace("May 4th - 25th, 2026", "Jun 7th, 2026")
    monkeypatch.setattr(cwsa, "season", lambda year, **kw: cwsa.parse_season(doubled))

    assert cwsa.find_event_url("X-Cube Cup", dt.date(2026, 6, 7)) is None


# --- recording -----------------------------------------------------------------


def _event(session, **overrides) -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    fields = dict(
        name="CWSA European Championship",
        level="continental",
        start_date=dt.date(2026, 8, 29),
        end_date=dt.date(2026, 8, 30),
        date_confidence="confirmed",
        country="Serbia",
        city="Obrenovac",
        organizer="Competitive Wake Surf Association (CWSA)",
        sanctioning_body="CWSA",
        categories=[],
        source_url=EUROPEAN,
        wakesurf_only=True,
        first_seen_report_id=report.id,
    )
    fields.update(overrides)
    event = Event(**fields)
    session.add(event)
    session.flush()
    return event


def test_ready_for_a_cwsa_page_without_a_code(session):
    assert athletes.ready(_event(session))
    assert not athletes.ready(_event(session, cancelled=True))
    assert not athletes.ready(_event(session, source_url="https://example.org/x", sanctioning_body=None))
    done = _event(session, athletes_recorded_at=dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc))
    assert not athletes.ready(done)
    assert athletes.ready(done, force=True)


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
    monkeypatch.setattr(cli, "_now", lambda: dt.datetime(2026, 9, 26, 7, 40, tzinfo=dt.timezone.utc))
    refreshed: list[str] = []
    monkeypatch.setattr(
        cli.publish_mod,
        "refresh_final",
        lambda session, cfg, event, **kw: refreshed.append(event.name) or "edited",
    )
    return refreshed


def _run(cfg, *argv):
    return cli.cmd_record_results(cfg, cli.build_parser().parse_args(["record-results", *argv]))


def _count(session, model) -> int:
    return session.scalar(select(func.count()).select_from(model))


def test_record_results_writes_riders_medals_and_edits_the_post(session, wired, cfg, pages):
    event = _event(session)

    assert _run(cfg, "--all") == cli.EXIT_OK

    assert event.results_source == "cwsa"
    assert event.results_url == EUROPEAN
    assert event.athletes_recorded_at is not None
    assert event.podiums[0]["division"] == "Masters Female Skim"
    # 24 entries, 23 riders: one rode two divisions.
    assert _count(session, Sportsman) == 23
    assert _count(session, Medal) == 15
    rider = session.scalars(select(Sportsman).where(Sportsman.name == "Adina Vetsch")).one()
    assert (rider.country, rider.gender, rider.birth_year, rider.club_id, rider.teams) == (
        "SUI", "F", None, None, []
    )
    assert wired == ["CWSA European Championship"]

    # Recorded: the next daily pass asks nothing.
    pages.clear()
    assert _run(cfg, "--all") == cli.EXIT_OK
    assert pages == []


def test_results_not_posted_write_nothing(session, wired, cfg, pages):
    event = _event(
        session,
        name="2026 CWSA World Championship",
        source_url="https://thecwsa.org/events/2026/world-championship",
        start_date=dt.date(2026, 9, 20),
        end_date=dt.date(2026, 9, 24),
    )

    assert _run(cfg, "--all") == cli.EXIT_OK

    assert event.athletes_recorded_at is None
    assert event.results_source is None
    assert _count(session, Sportsman) == 0
    assert wired == []


def test_an_event_found_on_the_season_list(session, wired, cfg, pages):
    """No thecwsa.org URL stored, but sanctioned by CWSA: the season list finds it."""
    event = _event(session, source_url="https://example.org/serbia-euro")

    assert _run(cfg, "--all") == cli.EXIT_OK

    assert event.results_url == EUROPEAN
    assert "https://thecwsa.org/events/2026" in pages


@pytest.mark.parametrize(
    "overrides",
    [
        # Ended more than 30 days ago.
        dict(start_date=dt.date(2026, 8, 1), end_date=dt.date(2026, 8, 2)),
        # Still running.
        dict(start_date=dt.date(2026, 9, 25), end_date=dt.date(2026, 9, 27)),
        # Not CWSA at all.
        dict(source_url="https://example.org/x", sanctioning_body=None, organizer=None, name="Moscow Open"),
        dict(cancelled=True),
    ],
)
def test_all_skips_what_is_not_pending(session, wired, cfg, pages, overrides):
    _event(session, **overrides)

    assert _run(cfg, "--all") == cli.EXIT_OK
    assert pages == []


def test_a_named_old_event_is_recorded_and_dry_run_writes_nothing(session, wired, cfg, pages):
    event = _event(session, start_date=dt.date(2026, 3, 1), end_date=dt.date(2026, 3, 2))

    assert _run(cfg, "--dry-run", str(event.id)) == cli.EXIT_OK
    assert pages == [] and event.athletes_recorded_at is None

    assert _run(cfg, str(event.id)) == cli.EXIT_OK
    assert event.results_source == "cwsa"
