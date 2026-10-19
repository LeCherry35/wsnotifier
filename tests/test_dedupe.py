from __future__ import annotations

import dataclasses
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
            Medal(
                event_id=first.id,
                sportsman_id=keep.id,
                division="Open Men Wake Surf",
                rank=1,
                country="UKR",
            ),
            # The same final twice: one survives.
            Medal(
                event_id=first.id,
                sportsman_id=dup.id,
                division="Open Men Wake Surf",
                rank=1,
                country="UKR",
            ),
            Medal(
                event_id=second.id,
                sportsman_id=dup.id,
                division="Open Men Wake Skim",
                rank=2,
                country="POL",
            ),
        ]
    )
    session.flush()

    dedupe.merge_sportsmen(session, keep, dup)

    assert _count(session, Sportsman) == 1
    assert session.scalars(select(Medal.sportsman_id)).all() == [keep.id, keep.id]
    # A moved medal keeps the flag it was won under.
    assert session.scalars(select(Medal.country).order_by(Medal.id)).all() == ["UKR", "POL"]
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
    """The worker judging every candidate the same (or as `verdicts` says)."""
    return _worker(monkeypatch, verdicts)


def _worker(monkeypatch, verdicts=None, result=None):
    """The agent worker: answers in memory, writes nothing; `cli` writes the file."""
    calls = []

    def run_job(cfg_, kind, input, *, model, timeout, log_path, log=None):
        calls.append((kind, input, model, timeout))
        if result is not None:
            return None, result
        answer = verdicts if verdicts is not None else [
            {"id": c["id"], "same": True} for c in input
        ]
        return {"verdicts": answer}, AgentResult(0, 1.0, False, None, "ok", "")

    monkeypatch.setattr(cli.workers_mod, "run_job", run_job)
    return calls


def _via_worker(cfg):
    return dataclasses.replace(
        cfg,
        worker_no_web_url="http://agent-no-web:8080",
        worker_no_web_token="token",
    )


def test_nothing_to_ask_costs_no_agent(wired, cfg, monkeypatch):
    calls = _agent(monkeypatch, cfg)
    assert cli.cmd_dedupe(cfg, cli.build_parser().parse_args(["dedupe"])) == 0
    assert calls == []
    assert json.loads(cfg.dedupe_candidates_path.read_text(encoding="utf-8")) == []


def test_dry_run_and_review_apply_nothing_and_from_output_does(wired, cfg, monkeypatch):
    _rider(wired, "Hrytsutenko Oleksandr")
    _rider(wired, "Hryttsutenko Oleksandr")
    calls = _worker(monkeypatch)
    cfg = _via_worker(cfg)
    parse = cli.build_parser().parse_args

    assert cli.cmd_dedupe(cfg, parse(["dedupe", "--dry-run"])) == 0
    assert len(calls) == 0
    assert cli.cmd_dedupe(cfg, parse(["dedupe", "--review"])) == 0
    assert len(calls) == 1 and _count(wired, Sportsman) == 2
    # The worker's answer lands in the file `--from-output` reads.
    assert json.loads(cfg.dedupe_output_path.read_text(encoding="utf-8"))["verdicts"]

    assert cli.cmd_dedupe(cfg, parse(["dedupe", "--from-output"])) == 0
    assert len(calls) == 1 and _count(wired, Sportsman) == 1


def test_the_worker_gets_the_candidates_model_and_timeout(wired, cfg, monkeypatch):
    _rider(wired, "Hrytsutenko Oleksandr")
    _rider(wired, "Hryttsutenko Oleksandr")
    calls = _worker(monkeypatch)
    cfg = dataclasses.replace(_via_worker(cfg), dedupe_model="opus")

    assert cli.cmd_dedupe(cfg, cli.build_parser().parse_args(["dedupe", "--review"])) == 0

    [(kind, found, model, timeout)] = calls
    assert kind == "dedupe" and model == "opus" and timeout == cfg.run_timeout_seconds
    assert found == json.loads(cfg.dedupe_candidates_path.read_text(encoding="utf-8"))


def test_a_worker_failure_applies_nothing_and_leaves_no_stale_answer(
    wired, cfg, monkeypatch
):
    _rider(wired, "Hrytsutenko Oleksandr")
    _rider(wired, "Hryttsutenko Oleksandr")
    lost = AgentResult(-1, 1.0, False, None, None, "gone", failure_kind="job_lost")
    _worker(monkeypatch, result=lost)
    failures = []
    monkeypatch.setattr(
        cli, "_agent_failed", lambda cfg_, pipeline, failure, **kw: failures.append(failure)
    )
    cfg = _via_worker(cfg)
    # Last week's answer, which must not be read as this run's.
    cfg.dedupe_output_path.write_text(
        json.dumps({"verdicts": [{"id": "c1", "same": True}]}), encoding="utf-8"
    )

    assert cli.cmd_dedupe(cfg, cli.build_parser().parse_args(["dedupe"])) == cli.EXIT_FAILED

    assert [failure.kind for failure in failures] == ["job_lost"]
    assert not cfg.dedupe_output_path.exists()
    assert _count(wired, Sportsman) == 2


# --- the dedupe report row -----------------------------------------------------
def _reports(session) -> list[Report]:
    return session.scalars(select(Report).where(Report.kind == "dedupe")).all()


def _pair(session):
    _rider(session, "Hrytsutenko Oleksandr")
    _rider(session, "Hryttsutenko Oleksandr")


def test_a_run_keeps_one_ok_row(wired, cfg, monkeypatch):
    _pair(wired)
    _agent(monkeypatch, cfg)

    assert cli.cmd_dedupe(cfg, cli.build_parser().parse_args(["dedupe"])) == 0

    [report] = _reports(wired)
    assert (report.status, report.failure_kind, report.known_exported) == ("ok", None, 1)
    assert report.agent_exit_code == 0 and report.agent_duration_seconds == 1
    assert report.finished_at is not None
    assert report.comment.startswith("dedupe apply: 1 candidate(s), 1 verdict(s) (1 same")
    assert "merged 0 event(s), 1 rider(s)" in report.comment
    assert _count(wired, Sportsman) == 1


def test_a_worker_review_keeps_one_ok_row_and_applies_nothing(wired, cfg, monkeypatch):
    _pair(wired)
    _worker(monkeypatch)

    args = cli.build_parser().parse_args(["dedupe", "--review"])
    assert cli.cmd_dedupe(_via_worker(cfg), args) == 0

    [report] = _reports(wired)
    assert report.status == "ok" and report.comment.startswith("dedupe review:")
    assert "merged" not in report.comment
    assert _count(wired, Sportsman) == 2


@pytest.mark.parametrize(
    "result, kind",
    [
        (AgentResult(-1, 2.0, False, None, None, "gone", failure_kind="job_lost"), "job_lost"),
        (AgentResult(-1, 60.0, True, None, None, ""), "timeout"),
    ],
    ids=["lost", "timeout"],
)
def test_an_agent_failure_closes_the_row_failed(wired, cfg, monkeypatch, result, kind):
    _pair(wired)
    monkeypatch.setattr(cli.alerts_mod, "notify_failure", lambda *a, **kw: False)
    _worker(monkeypatch, result=result)
    cfg = _via_worker(cfg)

    assert cli.cmd_dedupe(cfg, cli.build_parser().parse_args(["dedupe"])) == cli.EXIT_FAILED

    [report] = _reports(wired)
    assert (report.status, report.failure_kind) == ("failed_agent", kind)
    assert report.error and report.agent_exit_code == -1
    assert _count(wired, Sportsman) == 2


def test_invalid_output_closes_the_row_failed_validation(wired, cfg, monkeypatch):
    _pair(wired)
    _agent(monkeypatch, cfg, verdicts="not a list")
    monkeypatch.setattr(cli.alerts_mod, "notify_failure", lambda *a, **kw: False)

    assert cli.cmd_dedupe(cfg, cli.build_parser().parse_args(["dedupe"])) == cli.EXIT_FAILED

    [report] = _reports(wired)
    assert (report.status, report.failure_kind) == ("failed_validation", "invalid_output")


def test_no_candidates_dry_run_and_from_output_keep_no_row(wired, cfg, monkeypatch):
    _agent(monkeypatch, cfg)
    parse = cli.build_parser().parse_args
    assert cli.cmd_dedupe(cfg, parse(["dedupe"])) == 0  # nothing to ask
    _pair(wired)
    assert cli.cmd_dedupe(cfg, parse(["dedupe", "--dry-run"])) == 0
    assert _reports(wired) == []

    assert cli.cmd_dedupe(cfg, parse(["dedupe", "--review"])) == 0
    assert cli.cmd_dedupe(cfg, parse(["dedupe", "--from-output"])) == 0
    assert len(_reports(wired)) == 1  # the --review run's only
    assert _count(wired, Sportsman) == 1


def test_the_report_kind_is_accepted_by_the_model_built_database(session):
    session.add(Report(status="ok", kind="dedupe"))
    session.flush()


def test_a_remembered_no_is_not_a_change(session):
    _pair(session)
    found = dedupe.candidates(session)
    verdicts = [{"id": found[0]["id"], "same": False}]
    assert dedupe.apply(session, found, verdicts).changed

    again = dedupe.apply(session, found, verdicts)
    assert again.distinct == 0 and not again.changed
    assert _count(session, NotDuplicate) == 1


def test_alias_command_links_clubs(wired, cfg):
    event = _event(wired)
    rider = _rider(wired, "Morozov Ivan", teams=["BreakWater"])
    args = cli.build_parser().parse_args(
        ["alias", "location", str(event.location_id), "BreakWater"]
    )

    assert cli.cmd_alias(cfg, args) == 0
    assert rider.club_id == event.location_id


# --- events ------------------------------------------------------------------
from wsnotifier.models import EventStream, StreamWatch, TelegramPost  # noqa: E402

TODAY = dt.datetime.now(dt.timezone.utc).date()
EMS = "https://ems.iwwf.sport/Competitions/Details?Id={}"
OLD_ID = "4875427d-83cd-41d0-88c7-689ee7879b68"
NEW_ID = "9fa8da4e-cf0b-4746-9f8a-dc2123e62955"


def _portugal(session, ems_id, **overrides) -> Event:
    """The 2026-10-03 incident: one championship, two EMS ids, two rows."""
    fields = dict(
        name="Campeonato Nacional de Wakeboard e Wakesurf 2026",
        country="Portugal",
        city=None,
        venue="Clube Nautico do Zezere",
        start_date=TODAY - dt.timedelta(days=1),
        end_date=TODAY + dt.timedelta(days=1),
        source_url=EMS.format(ems_id),
        wakesurf_only=False,
    )
    fields.update(overrides)
    return _event(session, **fields)


def _post(session, event, message_id, *, kind="daily", post_day=TODAY, status="sent", stream=None):
    post = TelegramPost(
        chat_id="@wsnotifier",
        kind=kind,
        status=status,
        event_id=event.id,
        stream_id=stream.id if stream else None,
        message_id=message_id,
        body=f"post {message_id}",
        content_hash=str(message_id),
        post_day=post_day,
    )
    session.add(post)
    session.flush()
    return post


def _stream(session, event, url, day=1) -> EventStream:
    stream = EventStream(
        event_id=event.id,
        day_number=day,
        stream_day=event.start_date + dt.timedelta(days=day - 1),
        url=url,
    )
    session.add(stream)
    session.flush()
    return stream


def test_flags_pick_what_is_asked(session):
    _rider(session, "Hrytsutenko Oleksandr")
    _rider(session, "Hryttsutenko Oleksandr")
    _portugal(session, OLD_ID, city="Castelo de Bode")
    _portugal(session, NEW_ID, iwwf_ea_code="26POR004")

    assert {c["kind"] for c in dedupe.candidates(session, ("riders",))} == {"rider"}
    events = dedupe.candidates(session, ("events",))
    assert [c["kind"] for c in events] == ["event"]
    assert {events[0]["a"]["ems_id"], events[0]["b"]["ems_id"]} == {OLD_ID, NEW_ID}
    assert {c["kind"] for c in dedupe.candidates(session)} >= {"rider", "event"}


def test_flagged_event_pairs_are_asked_even_when_the_matcher_misses_them(session):
    a = _event(session, name="Wakesurf Fest", start_date=TODAY)
    b = _event(session, name="Something Else", city="Elsewhere", venue="Pond", start_date=TODAY)

    assert dedupe.candidates(session, ("events",)) == []
    found = dedupe.candidates(session, (), flagged_events=[(str(a.id), str(b.id))])
    assert [c["kind"] for c in found] == ["event"]


def test_merging_events_keeps_one_post_per_day_and_remembers_the_url(session):
    old = _portugal(session, OLD_ID, city="Castelo de Bode")
    new = _portugal(session, NEW_ID, iwwf_ea_code="26POR004")
    # Both found the same broadcast; the old one also a second day.
    shared_old = _stream(session, old, "https://youtu.be/day1")
    _stream(session, new, "https://youtu.be/day1")
    _stream(session, old, "https://youtu.be/day2", day=2)
    _post(session, old, 99)
    _post(session, old, 93, status="superseded", post_day=TODAY - dt.timedelta(days=1))
    _post(session, new, 98)
    _post(session, old, 50, kind="timecodes", post_day=None, stream=shared_old)
    session.add_all(
        [
            StreamWatch(event_id=e.id, watch_day=TODAY, state="resolved",
                        next_attempt_at=NOW, deadline_at=NOW)
            for e in (old, new)
        ]
    )
    session.flush()

    keep, dup = dedupe.keep_event(session, old, new)
    assert keep is new  # the one with a code
    retired = dedupe.merge_events(session, keep, dup)

    assert retired == [("@wsnotifier", 99)]
    assert session.get(Event, old.id) is None
    assert keep.city == "Castelo de Bode"
    assert keep.merged_source_urls == [EMS.format(OLD_ID)]
    posts = {p.message_id: p for p in session.scalars(select(TelegramPost))}
    assert all(p.event_id == keep.id for p in posts.values())
    assert posts[99].status == "superseded" and posts[98].status == "sent"
    urls = session.scalars(
        select(EventStream.url).where(EventStream.event_id == keep.id).order_by(EventStream.url)
    ).all()
    assert urls == ["https://youtu.be/day1", "https://youtu.be/day2"]
    assert posts[50].stream_id is not None and posts[50].status == "sent"
    assert _count(session, StreamWatch) == 1


def test_apply_merges_an_event_pair_and_reports_the_post_to_delete(session):
    _portugal(session, OLD_ID)
    new = _portugal(session, NEW_ID, iwwf_ea_code="26POR004")
    old = session.scalars(select(Event).where(Event.id != new.id)).one()
    _post(session, old, 99)
    _post(session, new, 98)
    found = dedupe.candidates(session, ("events",))

    result = dedupe.apply(session, found, [{"id": found[0]["id"], "same": True}])

    assert result.events_merged == 1 and result.changed
    assert result.retired == [("@wsnotifier", 99)]
    assert "1 post(s) deleted" in result.lines[0]
    assert dedupe.candidates(session, ("events",)) == []


def test_a_no_on_events_is_remembered(session):
    _portugal(session, OLD_ID)
    _portugal(session, NEW_ID)
    found = dedupe.candidates(session, ("events",))
    dedupe.apply(session, found, [{"id": found[0]["id"], "same": False}])

    assert session.scalars(select(NotDuplicate.kind)).all() == ["event"]
    assert dedupe.candidates(session, ("events",)) == []


def test_dedupe_events_flag_and_merge_command(wired, cfg, monkeypatch):
    _rider(wired, "Hrytsutenko Oleksandr")
    _rider(wired, "Hryttsutenko Oleksandr")
    old = _portugal(wired, OLD_ID)
    new = _portugal(wired, NEW_ID, iwwf_ea_code="26POR004")
    _post(wired, old, 99)
    _post(wired, new, 98)
    calls = _agent(monkeypatch, cfg)
    deleted = []
    monkeypatch.setattr(
        cli.telegram_mod, "delete_message", lambda token, chat, msg: deleted.append(msg)
    )
    cfg = dataclasses.replace(cfg, telegram_bot_token="t")
    parse = cli.build_parser().parse_args

    assert cli.cmd_dedupe(cfg, parse(["dedupe", "--events", "--dry-run"])) == 0
    written = json.loads(cfg.dedupe_candidates_path.read_text(encoding="utf-8"))
    assert [c["kind"] for c in written] == ["event"]

    assert cli.cmd_merge(cfg, parse(["merge", "events", str(new.id), str(old.id)])) == 0
    assert calls == []
    assert wired.get(Event, old.id) is None
    assert deleted == [99]
    assert _count(wired, Sportsman) == 2  # --events left riders alone


# --- riders with no country --------------------------------------------------


def test_a_rider_with_no_country_is_paired_and_its_teams_left_alone(session):
    _event(session)
    _rider(session, "Lapikova Yana", country="RUS", teams=["BreakWater"])
    _rider(session, "Lapikova Yana", country=None, teams=["BreakWater"])

    found = dedupe.candidates(session)

    riders = [c for c in found if c["kind"] == "rider"]
    assert len(riders) == 1
    # A no-country team has no country to place it in, and must not break the sort.
    assert all(c["country"] for c in found if c["kind"] == "team")


def test_a_merge_gives_the_keeper_the_duplicates_flag(session):
    keep = _rider(session, "Yana Lapikova", country=None)
    dup = _rider(session, "Lapikova Yana", country="RUS")

    dedupe.merge_sportsmen(session, keep, dup)

    assert keep.country == "RUS"
    assert "Lapikova Yana" in keep.aliases


def test_riders_born_in_different_years_are_not_merged(session):
    keep = _rider(session, "Solovev Andrei", birth_year=2014)
    dup = _rider(session, "Solovev Andrei Sr", birth_year=1985)
    with pytest.raises(ValueError, match="namesakes"):
        dedupe.merge_sportsmen(session, keep, dup)
