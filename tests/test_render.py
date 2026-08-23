"""Rendering tests. No network, no database - the real agent output is enough."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from wsnotifier.render import (
    POSTABLE_STATUSES,
    content_hash,
    format_dates,
    render_event,
    render_livestream,
)


def _event(**overrides) -> dict:
    record = {
        "name": "Test Cup",
        "name_en": None,
        "level": "national",
        "start_date": "2026-08-21",
        "end_date": None,
        "date_confidence": "confirmed",
        "country": "Poland",
        "city": "Gdynia",
        "venue": None,
        "organizer": "Some Club",
        "sanctioning_body": None,
        "registration_deadline": None,
        "registration_url": None,
        "categories": [],
        "source_url": "https://example.org/test-cup",
        "livestream_url": None,
        "notes": "Long internal research prose that must never be published.",
        "wakesurf_only": True,
    }
    record.update(overrides)
    return record


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        ("2026-08-23", None, "23 Aug 2026"),
        ("2026-08-23", "2026-08-23", "23 Aug 2026"),
        ("2026-08-21", "2026-08-22", "21–22 Aug 2026"),
        ("2026-08-28", "2026-09-02", "28 Aug – 2 Sep 2026"),
        ("2026-12-30", "2027-01-02", "30 Dec 2026 – 2 Jan 2027"),
        (dt.date(2026, 8, 21), dt.date(2026, 8, 22), "21–22 Aug 2026"),
    ],
)
def test_date_ranges(start, end, expected):
    assert format_dates(start, end) == expected


def test_an_end_before_the_start_falls_back_to_the_start():
    """Better one right date than a range printed backwards."""
    assert format_dates("2026-08-21", "2026-08-19") == "21 Aug 2026"


def test_an_unparseable_date_renders_as_nothing():
    assert format_dates("not a date") == ""


def test_notes_never_reach_the_post():
    """Research prose for the operator, routinely 900+ characters. Not channel copy."""
    assert "research prose" not in render_event(_event())


def test_the_post_carries_name_dates_place_and_source():
    text = render_event(_event())
    assert "<b>Test Cup</b>" in text
    assert "21 Aug 2026" in text
    assert "Gdynia, Poland" in text
    assert '<a href="https://example.org/test-cup">Source</a>' in text


def test_the_venue_is_named_before_the_city():
    text = render_event(_event(venue="Lake Sancha", city="Chengdu", country="China"))
    assert "Lake Sancha, Chengdu, China" in text


@pytest.mark.parametrize(
    ("confidence", "expected"),
    [
        ("confirmed", "21 Aug 2026\n"),
        ("announced", "21 Aug 2026 (announced)"),
        ("tentative", "21 Aug 2026 (tentative)"),
    ],
)
def test_an_unsettled_date_says_so(confidence, expected):
    """Publishing a tentative date as settled is the mistake to avoid."""
    assert expected in render_event(_event(date_confidence=confidence)) + "\n"


def test_the_sanctioning_body_outranks_the_organizer():
    text = render_event(_event(organizer="Some Club", sanctioning_body="IWWF"))
    assert "IWWF" in text
    assert "Some Club" not in text


def test_a_multi_discipline_event_is_flagged():
    assert "Multi-discipline" in render_event(_event(wakesurf_only=False))
    assert "Multi-discipline" not in render_event(_event(wakesurf_only=True))


def test_divisions_render_only_when_there_are_some():
    assert "Open, Junior" in render_event(_event(categories=["Open", "Junior"]))
    assert render_event(_event(categories=[])).count("\n\n") == 2


def test_registration_and_its_deadline():
    text = render_event(
        _event(
            registration_url="https://example.org/reg",
            registration_deadline="2026-08-01",
        )
    )
    assert '<a href="https://example.org/reg">Registration</a>' in text
    assert "closes 1 Aug 2026" in text


def test_a_livestream_url_becomes_a_link():
    text = render_event(_event(livestream_url="https://youtube.com/watch?v=x"))
    assert '<a href="https://youtube.com/watch?v=x">Live stream</a>' in text


def test_name_en_appears_only_when_it_differs():
    assert "(Russian Cup)" in render_event(_event(name="Кубок", name_en="Russian Cup"))
    assert render_event(_event(name="Test Cup", name_en="Test Cup")).count("Test Cup") == 1


def test_markup_in_a_name_is_escaped_not_executed():
    text = render_event(_event(name="Surf & <script>Cup</script>"))
    assert "&amp;" in text
    assert "&lt;script&gt;" in text
    assert "<script>" not in text


def test_an_event_with_no_name_is_refused():
    with pytest.raises(ValueError):
        render_event(_event(name="  "))


def test_every_real_event_renders_within_telegrams_limit(payload):
    """The ten records from the real 2026-08-20 run, emoji and all."""
    from wsnotifier.telegram import message_length

    for record in payload["new_events"]:
        text = render_event(record)
        assert text.startswith("\U0001f3c4 <b>")
        assert message_length(text) <= 4096
        assert record["source_url"] in text
        if record["notes"]:
            assert record["notes"][:40] not in text


def test_the_emoji_in_a_real_name_survives(payload):
    names = [record["name"] for record in payload["new_events"]]
    heart = next(name for name in names if "❤" in name)
    assert heart in render_event(_event(name=heart))


def test_content_hash_is_stable_and_sensitive():
    assert content_hash("abc") == content_hash("abc")
    assert content_hash("abc") != content_hash("abd")
    assert len(content_hash("abc")) == 64


# --- livestream posts -----------------------------------------------------


def _check(**overrides) -> dict:
    record = {
        "id": "11111111-1111-1111-1111-111111111111",
        "name": "Test Cup",
        "stream_status": "confirmed",
        "stored_url_status": "absent",
        "links": [],
        "pages_checked": ["https://example.org/test-cup"],
        "note": None,
    }
    record.update(overrides)
    return record


def _link(**overrides) -> dict:
    record = {
        "url": "https://youtube.com/watch?v=abc",
        "kind": "event_stream",
        "platform": "youtube",
        "label": "Finals",
        "starts_at": None,
        "evidence": "the page carries the player",
    }
    record.update(overrides)
    return record


@pytest.mark.parametrize(
    ("status", "headline"),
    [
        ("confirmed", "Streaming now"),
        ("scheduled", "Scheduled to be streamed"),
        ("likely", "May be streamed"),
    ],
)
def test_each_postable_status_gets_its_own_headline(status, headline):
    text = render_livestream(_event(), _check(stream_status=status))
    assert headline in text


@pytest.mark.parametrize("status", ["none_found", "unreachable"])
def test_a_status_with_nothing_to_say_is_not_a_post(status):
    with pytest.raises(ValueError):
        render_livestream(_event(), _check(stream_status=status))


def test_the_agents_note_never_reaches_the_channel():
    note = "The organiser's page 403s and the Rideline app returns only a title."
    text = render_livestream(_event(), _check(note=note))
    assert "Rideline" not in text
    assert "403" not in text


def test_streams_come_before_channels_and_announcements():
    check = _check(
        links=[
            _link(kind="announcement", url="https://example.org/news", label="News"),
            _link(kind="channel", url="https://youtube.com/@org", label="Channel"),
            _link(kind="event_stream", url="https://youtube.com/watch?v=x", label="Watch"),
        ]
    )
    text = render_livestream(_event(), check)
    assert text.index("watch?v=x") < text.index("@org") < text.index("/news")


def test_at_most_three_links_are_published():
    check = _check(links=[_link(url=f"https://example.org/{i}") for i in range(6)])
    assert render_livestream(_event(), check).count("▶️") == 3


def test_an_iso_start_time_is_rendered_for_a_reader():
    check = _check(links=[_link(starts_at="2026-08-22T17:00:00+00:00")])
    text = render_livestream(_event(), check)
    assert "starts 17:00 UTC" in text
    assert "2026-08-22T17:00:00" not in text


def test_an_unparseable_start_time_survives_verbatim():
    check = _check(links=[_link(starts_at="after the finals")])
    assert "starts after the finals" in render_livestream(_event(), check)


def test_the_name_is_not_translated_and_the_english_rendering_rides_along():
    text = render_livestream(
        _event(name="Кубок України", name_en="Ukrainian Cup"), _check()
    )
    assert "Кубок України" in text
    assert "(Ukrainian Cup)" in text


def test_a_url_with_a_query_string_is_escaped_for_html_mode():
    check = _check(links=[_link(url="https://youtube.com/watch?v=x&t=90")])
    text = render_livestream(_event(), check)
    # Unescaped, the bare & is what makes Telegram reject the whole message.
    assert "&amp;t=90" in text
    assert "?v=x&t=90" not in text


def test_a_real_days_posts_all_fit_in_one_telegram_message(live_payload, todays_events_path):
    from wsnotifier.telegram import message_length

    events = {e["id"]: e for e in json.loads(todays_events_path.read_text(encoding="utf-8"))}
    posted = 0
    for check in live_payload["checked"]:
        if check["stream_status"] not in POSTABLE_STATUSES:
            continue
        posted += 1
        assert message_length(render_livestream(events[check["id"]], check)) <= 4096
    assert posted, "the sample day has at least one streamed event"
