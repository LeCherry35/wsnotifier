"""`review-feed`: reading the channel, comparing it with `telegram_posts`, the
verdict's schema, and what a failed review does - alert, and hand duplicate
events to the event dedupe."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import uuid
import urllib.error
from pathlib import Path

import pytest
from sqlalchemy import select

from wsnotifier import cli, feed
from wsnotifier.agent import AgentResult
from wsnotifier.config import Config
from wsnotifier.models import Event, Report, TelegramPost
from wsnotifier.validate import ValidationFailed, load_and_validate

FIXTURES = Path(__file__).parent / "fixtures"
PROJECT_DIR = Path(__file__).resolve().parents[1]
SCHEMA = PROJECT_DIR / "wsnotifier/agents/feed_review/schema.json"
NOW = dt.datetime(2026, 10, 4, 8, 30, tzinfo=dt.timezone.utc)
CHAT = "@wsnotifier"


def _preview() -> str:
    return (FIXTURES / "tme-preview.sample.html").read_text(encoding="utf-8")


def _rich_preview() -> str:
    """The real channel, messages 139-157 as t.me served them on 2026-10-08: day
    posts with and without link-preview cards and edited marks, both roundups,
    a pin notice, and IWWF start-list links t.me escapes twice (`&amp;amp;`)."""
    return (FIXTURES / "tme-preview-rich.sample.html").read_text(encoding="utf-8")


#: When `_rich_preview` was read, and its rows' window.
RICH_NOW = dt.datetime(2026, 10, 8, 18, 0, tzinfo=dt.timezone.utc)


def _rich_rows() -> list[TelegramPost]:
    """The prod `telegram_posts` rows behind `_rich_preview`, as sent."""
    rows = json.loads((FIXTURES / "telegram-posts.sample.json").read_text(encoding="utf-8"))
    return [
        TelegramPost(
            chat_id=CHAT,
            message_id=r["message_id"],
            status=r["status"],
            kind=r["kind"],
            event_id=uuid.UUID(r["event_id"]) if r["event_id"] else None,
            post_day=dt.date.fromisoformat(r["post_day"]) if r["post_day"] else None,
            part=r["part"],
            sent_at=dt.datetime.fromisoformat(r["sent_at"]),
            body=r["body"],
            content_hash=str(r["message_id"]),
        )
        for r in rows
    ]


def _event(session, name, ems_id) -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    event = Event(
        name=name,
        level="national",
        start_date=dt.date(2026, 10, 3),
        end_date=dt.date(2026, 10, 5),
        date_confidence="confirmed",
        country="Portugal",
        venue="Clube Nautico do Zezere",
        categories=[],
        source_url=f"https://ems.iwwf.sport/Competitions/Details?Id={ems_id}",
        wakesurf_only=False,
        first_seen_report_id=report.id,
    )
    session.add(event)
    session.flush()
    return event


#: What the sample preview shows under each post's linked name.
TAILS = {147: "🇵🇹 Portugal", 148: "🇵🇹 Portugal, Castelo de Bode &amp; more"}


def _body(event, message_id) -> str:
    """The body the sample preview shows for this message, as stored."""
    tail = TAILS.get(message_id, "🇵🇹 Portugal")
    return (
        f'🏄 <a href="{event.source_url}"><b>{event.name}</b></a>\n\n'
        f"▶️ Day 2 of 3\n📅 3–5 Oct 2026\n{tail}"
    )


def _post(
    session,
    event,
    message_id,
    sent_at=NOW - dt.timedelta(hours=8),
    *,
    body=None,
    status="sent",
) -> TelegramPost:
    post = TelegramPost(
        chat_id=CHAT,
        kind="daily",
        status=status,
        event_id=event.id,
        message_id=message_id,
        body=body if body is not None else _body(event, message_id),
        content_hash=str(message_id),
        post_day=sent_at.date(),
        sent_at=sent_at,
    )
    session.add(post)
    session.flush()
    return post


def _two_posts(session, sent_at=NOW - dt.timedelta(hours=8)) -> tuple[Event, Event]:
    """The two day-2 posts the sample preview shows, stored as they read."""
    a = _event(session, "Campeonato Nacional de Wakeboard e Wakesurf 2026", "9fa8da4e-cf0b-4746-9f8a-dc2123e62955")
    b = _event(session, "Campeonato Nacional de wakeboard e Wakesurf 2026", "4875427d-83cd-41d0-88c7-689ee7879b68")
    _post(session, a, 147, sent_at)
    _post(session, b, 148, sent_at)
    return a, b


# --- reading the channel -----------------------------------------------------
def test_the_preview_parses_to_ids_times_and_text():
    posts = feed.parse_preview(_preview())

    assert [p.message_id for p in posts] == [147, 148]
    assert posts[0].date == dt.datetime(2026, 10, 4, 0, 0, 28, tzinfo=dt.timezone.utc)
    assert posts[0].text.startswith("🏄 Campeonato Nacional de Wakeboard e Wakesurf 2026 (https://ems")
    assert "Day 2 of 3\n📅 3–5 Oct 2026" in posts[0].text
    assert posts[1].text.endswith("Castelo de Bode & more")


def test_the_preview_walks_back_until_it_passes_since(monkeypatch):
    pages = []

    def read(url, **kwargs):
        pages.append(url)
        return _preview()

    monkeypatch.setattr(feed, "_read", read)
    since = dt.datetime(2026, 10, 3, tzinfo=dt.timezone.utc)

    posts = feed.read_preview("wsnotifier", since)

    assert [p.message_id for p in posts] == [147, 148]
    assert pages[0] == "https://t.me/s/wsnotifier"
    assert pages[1] == "https://t.me/s/wsnotifier?before=147"


def test_the_preview_reads_notices_cards_and_edits():
    posts = {p.message_id: p for p in feed.parse_preview(_rich_preview())}

    assert list(posts) == [139, 145, 146, 149, 150, 151, 152, 153, 154, 157]
    notice = posts[153]
    assert (notice.service, notice.link_preview) == (True, None)
    assert "pinned «🏄 Coming up: next 30 days · 5 events" in notice.text
    assert [m for m, p in posts.items() if p.service] == [153]

    # Day posts are edited as the event moves on; roundups are not.
    assert (posts[151].edited, posts[152].edited, posts[157].edited) == (True, False, False)
    assert posts[157].link_preview == {
        "url": "https://thecwsa.org/events/2026/world-championship",
        "site": "CWSA",
        "title": "2026 CWSA World Championship",
        "description": "Official home of the Competitive Wake Surf Association — events, rankings, and news.",
    }
    assert posts[139].link_preview["site"] == "World Series of Wake Surfing"
    assert "description" not in posts[139].link_preview
    assert posts[146].link_preview is None
    assert posts[157].text.startswith(
        "🏄 2026 CWSA World Championship (https://thecwsa.org/events/2026/world-championship)\n\n"
        "▶️ Day 3 of 5\n📅 6–10 Oct 2026"
    )
    start_list = "https://www.iwwfed-ea.net/competition.php?cc=S-26ESP009&page=all_skiers_list"
    assert f"Start list ({start_list})" in posts[146].text
    assert ("Start list", start_list) in posts[146].links
    assert posts[146].links[0] == (
        "CAMPEONATO DE ESPAÑA 2026 DE WAKESURF (2026 Spanish Wakesurf Championship)",
        "https://ems.iwwf.sport/Competitions/Details?Id=f74a54f8-819e-43f8-84d4-5a6bb387752f",
    )


def test_build_joins_posts_to_their_events(session, monkeypatch):
    a, b = _two_posts(session)
    monkeypatch.setattr(feed, "_read", lambda url, **kw: _preview())

    built = feed.build(session, CHAT, now=NOW)

    assert built.source == "t.me"
    assert [p["event"]["id"] for p in built.posts] == [str(a.id), str(b.id)]
    assert built.posts[0]["kind"] == "daily"
    assert built.posts[0]["service"] is False and "link_preview" not in built.posts[0]
    # Stored as they read: the channel and the database agree.
    assert (built.preview_reached, built.checks) == (147, [])


def test_the_reviewer_gets_the_newest_posts_up_to_the_limit(session, monkeypatch):
    _two_posts(session)
    monkeypatch.setattr(feed, "_read", lambda url, **kw: _preview())

    built = feed.build(session, CHAT, now=NOW, limit=1)

    assert [p["message_id"] for p in built.posts] == [148]
    assert feed.payload(built, today=NOW.date())["posts_left_out"] == 1
    # The cap bounds what the reviewer reads, never what is compared.
    assert built.checks == []
    assert feed.build(session, CHAT, now=NOW).left_out == 0


def test_a_channel_that_takes_the_alerts_sets_rowless_messages_aside(session, monkeypatch):
    a = _event(session, "Campeonato Nacional de Wakeboard e Wakesurf 2026", "9fa8da4e-cf0b-4746-9f8a-dc2123e62955")
    _post(session, a, 147)  # 148 has no row: on this channel, an alert
    monkeypatch.setattr(feed, "_read", lambda url, **kw: _preview())

    built = feed.build(session, CHAT, now=NOW, alerts_here=True)

    assert [p["message_id"] for p in built.posts] == [147]
    assert built.checks == []
    # Elsewhere the same message is a post nobody recorded.
    assert [c["check"] for c in feed.build(session, CHAT, now=NOW).checks] == ["not_in_database"]


def test_an_unreadable_preview_falls_back_to_the_database(session, monkeypatch):
    _two_posts(session)

    def down(url, **kwargs):
        raise urllib.error.URLError("blocked")

    monkeypatch.setattr(feed, "_read", down)
    built = feed.build(session, CHAT, now=NOW)

    assert built.source == "database"
    assert "blocked" in built.fallback_reason
    assert [p["message_id"] for p in built.posts] == [147, 148]
    assert "(https://ems.iwwf.sport/" in built.posts[0]["text"]
    # Nothing was compared, and the file says so rather than claiming a match.
    assert built.checks is None and "service" not in built.posts[0]


def test_a_preview_with_no_posts_is_not_read_as_an_empty_channel(session, monkeypatch):
    _two_posts(session)
    monkeypatch.setattr(feed, "_read", lambda url, **kw: "<html><body></body></html>")

    built = feed.build(session, CHAT, now=NOW)

    assert (built.source, built.fallback_reason, built.checks) == (
        "database", "preview showed no posts", None
    )


def test_a_private_channel_reads_the_database_without_asking_t_me(session):
    built = feed.build(session, "-1001234", now=NOW)
    assert built.source == "database"
    assert built.posts == []


# --- the channel against the database ------------------------------------------
def _row(message_id, *, event_id=None, status="sent", body="x", sent_at=NOW - dt.timedelta(hours=8),
         kind="daily", post_day=dt.date(2026, 10, 4)) -> TelegramPost:
    return TelegramPost(
        chat_id=CHAT, kind=kind, status=status, event_id=event_id, message_id=message_id,
        body=body, content_hash=str(message_id), post_day=post_day, part=1, sent_at=sent_at,
    )


def _checks(rows, preview=None, since=NOW - dt.timedelta(days=3)):
    preview = feed.parse_preview(_preview()) if preview is None else preview
    return {c["check"]: c for c in feed.checks(preview, rows, now=NOW, since=since)}


def _matching(message_id, event_id=None, **kw) -> TelegramPost:
    """A row whose body reads as the sample preview shows `message_id`."""
    event = Event(
        name=("Campeonato Nacional de Wakeboard e Wakesurf 2026" if message_id == 147
              else "Campeonato Nacional de wakeboard e Wakesurf 2026"),
        source_url="https://ems.iwwf.sport/Competitions/Details?Id="
        + ("9fa8da4e-cf0b-4746-9f8a-dc2123e62955" if message_id == 147
           else "4875427d-83cd-41d0-88c7-689ee7879b68"),
    )
    return _row(message_id, event_id=event_id, body=_body(event, message_id), **kw)


def test_a_channel_matching_its_rows_has_no_checks():
    assert _checks([_matching(147), _matching(148)]) == {}


def test_a_sent_post_gone_from_the_channel_is_missing():
    found = _checks([_matching(147), _matching(148), _row(150, body="<b>Gone</b>")])

    assert list(found) == ["missing_from_channel"]
    check = found["missing_from_channel"]
    assert (check["cause"], check["message_ids"]) == ("drift", [150])
    assert "«Gone»" in check["note"]


def test_a_post_sent_after_the_preview_was_read_is_not_missing():
    late = _row(150, sent_at=NOW + dt.timedelta(minutes=1))
    assert _checks([_matching(147), _matching(148), late]) == {}


def test_a_post_with_no_row_was_added_outside_the_pipeline():
    found = _checks([_matching(147)])
    assert list(found) == ["not_in_database"]
    assert found["not_in_database"]["message_ids"] == [148]


def test_a_retired_row_whose_message_is_up_is_still_visible():
    event_id = uuid.uuid4()
    found = _checks([_matching(147), _matching(148, event_id=event_id, status="superseded")])
    assert list(found) == ["still_visible"]
    assert found["still_visible"]["event_ids"] == [str(event_id)]


def test_a_replaced_post_left_up_for_its_comments_is_not_drift():
    kept = _matching(148, event_id=uuid.uuid4(), status="superseded")
    kept.kept_at = NOW - dt.timedelta(hours=1)
    assert _checks([_matching(147), kept]) == {}


def test_a_post_edited_outside_the_pipeline_reads_differently():
    edited = _matching(148)
    edited.body = edited.body.replace("Castelo de Bode", "Lisbon")

    found = _checks([_matching(147), edited])

    assert list(found) == ["text_differs"]
    assert "Castelo de Bode" in found["text_differs"]["note"]
    assert "Lisbon" in found["text_differs"]["note"]


def test_one_event_posted_twice_on_one_day_is_a_duplicate():
    event_id = uuid.uuid4()
    found = _checks([_matching(147, event_id=event_id), _matching(148, event_id=event_id)])

    assert list(found) == ["same_event_twice"]
    check = found["same_event_twice"]
    assert (check["cause"], check["message_ids"], check["event_ids"]) == (
        "duplicate", [147, 148], [str(event_id)]
    )


def test_the_real_channel_matches_its_rows():
    """The real channel against the rows it was sent from: no drift, so the
    text comparison holds on Telegram's real markup. The pin notice (153) has
    no row and needs none; the retired day posts are gone, as they should be.
    The start-list links t.me shows as `&amp;amp;` are not a finding: the Bot
    API returns them with a plain `&`, and that is what a reader opens."""
    preview = feed.parse_preview(_rich_preview())
    week = RICH_NOW - dt.timedelta(days=7)

    assert feed.checks(preview, _rich_rows(), now=RICH_NOW, since=week) == []


def test_the_real_channel_shows_drift_when_a_post_goes_or_comes_back():
    preview = feed.parse_preview(_rich_preview())
    rows = _rich_rows()
    week = RICH_NOW - dt.timedelta(days=7)
    # 157 deleted by hand; 156 (its retired day 2) put back up.
    without_157 = [p for p in preview if p.message_id != 157]
    day_2 = Event(
        name="2026 CWSA World Championship",
        source_url="https://thecwsa.org/events/2026/world-championship",
    )
    back = feed.FeedPost(156, RICH_NOW - dt.timedelta(days=1), _body(day_2, 156))

    found = feed.checks(without_157 + [back], rows, now=RICH_NOW, since=RICH_NOW)

    assert [(c["check"], c["message_ids"]) for c in found] == [
        ("missing_from_channel", [157]),
        ("still_visible", [156]),
    ]


# --- dead links ------------------------------------------------------------------
GOOD = "https://www.iwwfed-ea.net/competition.php?cc=S-26GRE016&page=all_skiers_list"
GONE = "https://www.iwwfed-ea.net/competition.php?cc=S-26ESP009&page=all_skiers_list"


def _linked(message_id, *links, date=RICH_NOW) -> feed.FeedPost:
    return feed.FeedPost(message_id, date, "text", links=list(links))


def _answers(codes: dict[str, list]):
    """A `link_status` answering each URL from its list in turn; records each ask."""
    asked: list[str] = []

    def status(url):
        asked.append(url)
        return codes[url].pop(0)

    return status, asked


def test_a_link_whose_target_is_gone_is_a_dead_link():
    status, _ = _answers({GOOD: [200], GONE: [404]})
    row = TelegramPost(message_id=146, event_id=uuid.uuid4())

    found = feed.dead_links(
        [_linked(146, ("Start list", GONE), ("Judges", GOOD))], {146: row},
        since=RICH_NOW, status=status,
    )

    assert found == [{
        "check": "dead_link", "cause": "other", "message_ids": [146],
        "event_ids": [str(row.event_id)], "note": f"«Start list» ({GONE}) answers 404",
    }]


def test_a_link_shared_by_posts_is_asked_once_and_reported_on_each():
    status, asked = _answers({GONE: [410]})

    found = feed.dead_links(
        [_linked(146, ("Start list", GONE)), _linked(149, ("Start list", GONE))], {},
        since=RICH_NOW, status=status,
    )

    assert asked == [GONE]
    assert [c["message_ids"] for c in found] == [[146], [149]]


@pytest.mark.parametrize("answers", [[503, 503], [None, None], [403], [429, 429], [None, 200]])
def test_an_unanswered_or_walled_link_is_not_dead(answers):
    status, _ = _answers({GONE: list(answers)})
    found = feed.dead_links(
        [_linked(146, ("Start list", GONE))], {}, since=RICH_NOW, status=status
    )
    assert found == []


def test_a_server_error_is_asked_again():
    status, asked = _answers({GONE: [502, 404]})
    found = feed.dead_links(
        [_linked(146, ("Start list", GONE))], {}, since=RICH_NOW, status=status
    )
    assert asked == [GONE, GONE]
    assert [c["check"] for c in found] == ["dead_link"]


def test_old_posts_notices_and_telegram_links_are_not_asked():
    status, asked = _answers({})
    old = _linked(140, ("Start list", GONE), date=RICH_NOW - dt.timedelta(days=1))
    notice = dataclasses.replace(_linked(141, ("x", GONE)), service=True)
    own = _linked(142, ("post", "https://t.me/wsnotifier/140"), ("mail", "mailto:a@b.c"))

    assert feed.dead_links([old, notice, own], {}, since=RICH_NOW, status=status) == []
    assert asked == []


def test_link_status_asks_oembed_about_a_youtube_video(monkeypatch):
    opened: list[str] = []

    def urlopen(request, timeout):
        opened.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(feed.urllib.request, "urlopen", urlopen)

    assert feed.link_status("https://www.youtube.com/watch?v=Yr-Venqdg40") == 404
    assert feed.link_status("https://www.youtube.com/@wakesurf") == 404
    assert opened == [
        "https://www.youtube.com/oembed?format=json&url="
        "https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3DYr-Venqdg40",
        "https://www.youtube.com/@wakesurf",
    ]


def test_link_status_is_none_when_nothing_answers(monkeypatch):
    def urlopen(request, timeout):
        raise urllib.error.URLError("unreachable")

    monkeypatch.setattr(feed.urllib.request, "urlopen", urlopen)
    assert feed.link_status(GOOD) is None


def test_build_checks_links_only_when_asked(session, monkeypatch):
    _two_posts(session)
    monkeypatch.setattr(feed, "_read", lambda url, **kw: _preview())

    assert feed.build(session, CHAT, now=NOW).checks == []
    built = feed.build(session, CHAT, now=NOW, link_status=lambda url: 404)
    assert {c["check"] for c in built.checks} == {"dead_link"}


def _verdict_ok(**overrides) -> dict:
    return {"review_passed": True, "cause": None, "issues": [], "comment": "clean"} | overrides


DRIFT = {"check": "missing_from_channel", "cause": "drift", "message_ids": [150],
         "event_ids": [], "note": "gone"}
TWICE = {"check": "same_event_twice", "cause": "duplicate", "message_ids": [147, 148],
         "event_ids": ["e1"], "note": "twice"}


def test_enforce_adds_every_check_the_reviewer_left_out():
    verdict, added = feed.enforce(_verdict_ok(), [DRIFT, TWICE])

    assert added == [DRIFT, TWICE]
    assert (verdict["review_passed"], verdict["cause"]) == (False, "duplicate")
    assert verdict["issues"] == [
        {"cause": "drift", "message_ids": [150], "note": "missing_from_channel: gone"},
        {"cause": "duplicate", "message_ids": [147, 148], "event_ids": ["e1"],
         "note": "same_event_twice: twice"},
    ]
    assert verdict["comment"] == "clean 2 check(s) the reviewer left out were added."


def test_enforce_keeps_a_verdict_that_reported_its_checks():
    reported = _verdict_ok(
        review_passed=False, cause="drift",
        issues=[{"cause": "drift", "message_ids": [149, 150], "note": "deleted by hand"}],
    )
    assert feed.enforce(reported, [DRIFT]) == (reported, [])
    assert feed.enforce(_verdict_ok(), None) == (_verdict_ok(), [])


# --- the verdict -------------------------------------------------------------
def _verdict(tmp_path, payload) -> dict:
    path = tmp_path / "review-output.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return load_and_validate(path, SCHEMA)


def test_a_failed_review_must_name_its_cause(tmp_path):
    ok = {"review_passed": True, "cause": None, "issues": [], "comment": "fine"}
    assert _verdict(tmp_path, ok)["review_passed"] is True

    with pytest.raises(ValidationFailed):
        _verdict(tmp_path, {**ok, "review_passed": False})
    with pytest.raises(ValidationFailed):
        _verdict(tmp_path, {**ok, "cause": "duplicate"})
    with pytest.raises(ValidationFailed):
        _verdict(tmp_path, {**ok, "review_passed": False, "cause": "typo", "issues": [
            {"cause": "other", "message_ids": [1], "note": "x"}
        ]})
    drift = {"cause": "drift", "message_ids": [1], "note": "deleted"}
    assert _verdict(tmp_path, {**ok, "review_passed": False, "cause": "drift", "issues": [drift]})
    # A duplicate must name its events: that is what the event dedupe is handed.
    with pytest.raises(ValidationFailed):
        _verdict(tmp_path, {**ok, "review_passed": False, "cause": "duplicate", "issues": [
            {"cause": "duplicate", "message_ids": [1, 2], "note": "twice"}
        ]})


# --- the command -------------------------------------------------------------
@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="claude",
        project_dir=PROJECT_DIR,
        work_dir=tmp_path,
        telegram_bot_token="t",
        telegram_chat_id=CHAT,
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
    monkeypatch.setattr(cli, "_now", lambda: NOW)
    monkeypatch.setattr(feed, "_read", lambda url, **kw: _preview())
    return session


@pytest.fixture
def reviewer(cfg):
    """A config that reaches agent-no-web, where the `feed_review` job runs."""
    return dataclasses.replace(
        cfg,
        worker_no_web_url="http://agent-no-web:8080",
        worker_no_web_token="token",
    )


def _review_agent(monkeypatch, verdict, dedupe_same=None):
    """The reviewer's answer. Returns what it was handed, one entry per call.

    `dedupe_same` answers the event dedupe a duplicate is handed to, on the
    same worker: every candidate judged the same, or not.
    """
    calls = []

    def run_job(cfg_, kind, input, *, model, timeout, log_path, log=None):
        if kind == "dedupe":
            assert dedupe_same is not None, "the review handed over a dedupe"
            verdicts = [{"id": c["id"], "same": dedupe_same} for c in input]
            return {"verdicts": verdicts}, AgentResult(0, 1.0, False, None, "ok", "")
        assert (kind, model) == ("feed_review", cfg_.review_model)
        calls.append(input)
        return verdict, AgentResult(0, 1.0, False, None, "ok", "")

    monkeypatch.setattr(cli.workers_mod, "run_job", run_job)
    return calls


def _args(*extra):
    return cli.build_parser().parse_args(["review-feed", *extra])


def test_a_quiet_day_costs_no_agent(wired, cfg, monkeypatch):
    # Posted 30 hours ago, and the channel still reads as stored.
    _two_posts(wired, sent_at=NOW - dt.timedelta(hours=30))
    calls = _review_agent(monkeypatch, {})

    assert cli.cmd_review_feed(cfg, _args()) == 0

    assert calls == []
    assert json.loads(cfg.feed_path.read_text(encoding="utf-8"))["checks"] == []
    assert not wired.scalars(select(Report).where(Report.kind == "review")).all()


def test_a_post_edited_on_a_quiet_day_is_still_reviewed(wired, reviewer, monkeypatch):
    # Sent 30 hours ago, then edited into its final form (results, link) last night.
    cfg = reviewer
    a, _ = _two_posts(wired, sent_at=NOW - dt.timedelta(hours=30))
    edited = wired.scalars(select(TelegramPost).where(TelegramPost.event_id == a.id)).one()
    edited.edited_at = NOW - dt.timedelta(hours=6)
    wired.flush()
    calls = _review_agent(
        monkeypatch, {"review_passed": True, "cause": None, "issues": [], "comment": "clean"}
    )

    assert cli.cmd_review_feed(cfg, _args()) == 0

    assert len(calls) == 1 and len(calls[0]["posts"]) == 2
    assert wired.scalars(select(Report).where(Report.kind == "review")).one().status == "ok"


def test_a_quiet_day_with_a_deleted_post_is_still_reviewed(wired, reviewer, monkeypatch):
    cfg = reviewer
    _two_posts(wired, sent_at=NOW - dt.timedelta(hours=30))
    greek = _event(wired, "Greek National Wakesurf Championship 2026", "a2c6d7a6-7126-46bf-95f9-40380f105bf1")
    _post(wired, greek, 150, NOW - dt.timedelta(hours=30))  # deleted from the channel by hand
    calls = _review_agent(
        monkeypatch, {"review_passed": True, "cause": None, "issues": [], "comment": "clean"}
    )
    alerted = []
    monkeypatch.setattr(
        cli.alerts_mod, "notify_review", lambda cfg_, payload, **kw: alerted.append(payload)
    )

    assert cli.cmd_review_feed(cfg, _args()) == 0

    # The reviewer was shown the check, passed anyway, and the check still counts.
    assert [c["check"] for c in calls[0]["checks"]] == ["missing_from_channel"]
    report = wired.scalars(select(Report).where(Report.kind == "review")).one()
    assert (report.review_passed, report.review_cause) == (False, "drift")
    assert report.review_issues[0]["message_ids"] == [150]
    assert report.review_issues[0]["note"].startswith("missing_from_channel: ")
    assert alerted[0]["cause"] == "drift"


def test_a_passed_review_is_a_report_row(wired, reviewer, monkeypatch):
    cfg = reviewer
    _two_posts(wired)
    calls = _review_agent(
        monkeypatch, {"review_passed": True, "cause": None, "issues": [], "comment": "clean"}
    )

    assert cli.cmd_review_feed(cfg, _args()) == 0

    assert len(calls[0]["posts"]) == 2 and calls[0]["source"] == "t.me"
    assert calls[0]["checks"] == [] and calls[0]["preview_reached"] == 147
    report = wired.scalars(select(Report).where(Report.kind == "review")).one()
    assert (report.status, report.review_passed, report.review_cause) == ("ok", True, None)
    assert report.comment == "clean" and report.known_exported == 2


def test_a_duplicate_alerts_and_goes_to_the_event_dedupe(wired, reviewer, monkeypatch):
    cfg = reviewer
    a, b = _two_posts(wired)
    _review_agent(
        monkeypatch,
        {
            "review_passed": False,
            "cause": "duplicate",
            "issues": [
                {
                    "cause": "duplicate",
                    "message_ids": [147, 148],
                    "event_ids": [str(a.id), str(b.id)],
                    "note": "one championship posted twice",
                }
            ],
            "comment": "two day-2 posts",
        },
    )
    alerted, deduped = [], []
    monkeypatch.setattr(
        cli.alerts_mod, "notify_review", lambda cfg_, payload, **kw: alerted.append(payload["cause"])
    )
    monkeypatch.setattr(
        cli, "_dedupe", lambda cfg_, session, factory, **kw: deduped.append(kw) or 0
    )

    assert cli.cmd_review_feed(cfg, _args()) == 0

    report = wired.scalars(select(Report).where(Report.kind == "review")).one()
    assert (report.review_passed, report.review_cause) == (False, "duplicate")
    assert report.review_issues[0]["message_ids"] == [147, 148]
    assert alerted == ["duplicate"]
    assert deduped == [
        {"kinds": (), "flagged": [(str(a.id), str(b.id))], "trigger": "review-feed"}
    ]


def test_a_handed_over_dedupe_keeps_its_own_row(wired, cfg, monkeypatch):
    a, b = _two_posts(wired)
    _review_agent(
        monkeypatch,
        {
            "review_passed": False,
            "cause": "duplicate",
            "issues": [{"cause": "duplicate", "message_ids": [147, 148],
                        "event_ids": [str(a.id), str(b.id)], "note": "twice"}],
            "comment": "two day-2 posts",
        },
        dedupe_same=False,
    )
    monkeypatch.setattr(cli.alerts_mod, "notify_review", lambda *a, **kw: False)
    monkeypatch.setattr(cli.alerts_mod, "notify_dedupe", lambda *a, **kw: False)

    assert cli.cmd_review_feed(cfg, _args()) == 0

    review = wired.scalars(select(Report).where(Report.kind == "review")).one()
    dedupe = wired.scalars(select(Report).where(Report.kind == "dedupe")).one()
    assert review.status == dedupe.status == "ok" and review.id != dedupe.id
    assert dedupe.comment.startswith("review-feed apply: 1 candidate(s)")


def test_no_dedupe_leaves_the_events_alone(wired, cfg, monkeypatch):
    a, b = _two_posts(wired)
    _review_agent(
        monkeypatch,
        {
            "review_passed": False,
            "cause": "duplicate",
            "issues": [{"cause": "duplicate", "message_ids": [147, 148],
                        "event_ids": [str(a.id), str(b.id)], "note": "twice"}],
            "comment": "",
        },
    )
    deduped = []
    monkeypatch.setattr(cli, "_dedupe", lambda *a, **kw: deduped.append(kw) or 0)

    assert cli.cmd_review_feed(cfg, _args("--no-dedupe")) == 0
    assert deduped == []


def test_bad_output_fails_the_run(wired, reviewer, monkeypatch):
    cfg = reviewer
    _two_posts(wired)
    _review_agent(monkeypatch, {"review_passed": False})

    assert cli.cmd_review_feed(cfg, _args()) == 1
    report = wired.scalars(select(Report).where(Report.kind == "review")).one()
    assert (report.status, report.failure_kind) == ("failed_validation", "invalid_output")


def test_dry_run_writes_the_feed_only(wired, cfg, monkeypatch):
    _two_posts(wired)
    calls = _review_agent(monkeypatch, {})

    assert cli.cmd_review_feed(cfg, _args("--dry-run")) == 0
    assert calls == []
    assert len(json.loads(cfg.feed_path.read_text(encoding="utf-8"))["posts"]) == 2


def test_a_failed_worker_job_fails_the_run(wired, cfg, monkeypatch):
    _two_posts(wired)
    cfg = dataclasses.replace(
        cfg, worker_no_web_url="http://x:8080", worker_no_web_token="t"
    )
    cfg.review_output_path.write_text('{"stale": true}', encoding="utf-8")
    failed = AgentResult(1, 1.0, False, None, None, "", failure_kind="worker_busy")
    monkeypatch.setattr(cli.workers_mod, "run_job", lambda *a, **kw: (None, failed))

    assert cli.cmd_review_feed(cfg, _args()) == 1

    report = wired.scalars(select(Report).where(Report.kind == "review")).one()
    assert (report.status, report.failure_kind) == ("failed_agent", "worker_busy")
    # Yesterday's verdict is never read as today's.
    assert not cfg.review_output_path.exists()


def test_a_podium_line_without_a_name_is_a_check():
    """The 2026 Worlds post: bibs where the names should be."""
    text = (
        "🏆 Podiums\nOpen Men Wake Skim\n🥇 (170) 🇺🇸\n🥈 Stewart Tyler 🇺🇸\n🥉 (70) 🇫🇷\n"
        "🥇 Full results (https://example.org)"
    )
    row = TelegramPost(message_id=172, event_id=uuid.uuid4())
    post = feed.FeedPost(172, RICH_NOW, text)

    found = feed.nameless_podiums([post], {172: row}, since=RICH_NOW)

    assert found == [{
        "check": "nameless_podium", "cause": "other", "message_ids": [172],
        "event_ids": [str(row.event_id)],
        "note": "2 podium line(s) with no rider name: «🥇 (170) 🇺🇸», «🥉 (70) 🇫🇷»",
    }]


def test_named_podiums_and_old_posts_are_not_checks():
    named = feed.FeedPost(172, RICH_NOW, "🥇 Lambert Jett 🇺🇸\n🥈 Ли Вэй 🇨🇳")
    old = feed.FeedPost(150, RICH_NOW - dt.timedelta(days=1), "🥇 (170) 🇺🇸")
    assert feed.nameless_podiums([named, old], {}, since=RICH_NOW) == []
