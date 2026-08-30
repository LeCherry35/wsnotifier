"""Rendering tests. No network, no database - the real agent output is enough."""

from __future__ import annotations

import datetime as dt

import pytest

from wsnotifier import render as render_mod
from wsnotifier.render import (
    content_hash,
    format_dates,
    render_day,
    render_digest,
    render_digest_entry,
    render_event,
    render_month,
    render_week,
)
from wsnotifier.telegram import escape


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
        "participants_url": None,
        "judges_url": None,
        "categories": [],
        "source_url": "https://example.org/test-cup",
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


def test_the_announcement_carries_no_stream_line():
    """It lands months out, and stream URLs are found on the day, per day.

    There is no longer a field for one to come from: `event_streams` is written
    by the day-of check, so months ahead there is no row and none could exist.
    """
    text = render_event(_event())
    assert "Live stream" not in text
    assert "📺" not in text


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


# --- digests --------------------------------------------------------------


def test_events_sharing_a_date_share_one_header():
    parts = render_digest(
        [_event(name="Alpha"), _event(name="Beta")], days=30
    )
    assert len(parts) == 1
    assert parts[0].count("21 Aug 2026") == 1
    assert parts[0].index("Alpha") < parts[0].index("Beta")


def test_an_unsettled_date_gets_its_own_header():
    """The caveat is part of the grouping key, not decoration on the entry.

    Filed under the confirmed header, a tentative event would be published as if
    its date were settled - the one mistake this project is built to avoid.
    """
    parts = render_digest(
        [_event(name="Sure"), _event(name="Maybe", date_confidence="tentative")],
        days=30,
    )
    assert "21 Aug 2026 (tentative)" in parts[0]
    assert parts[0].count("\U0001f4c5") == 2


def test_the_soonest_event_comes_first():
    """Reading order, the reverse of the per-event posting order."""
    parts = render_digest(
        [
            _event(name="Later", start_date="2026-09-30"),
            _event(name="Sooner", start_date="2026-08-25"),
        ],
        days=60,
    )
    assert parts[0].index("Sooner") < parts[0].index("Later")


def test_an_entry_links_its_name_to_the_source():
    """One line per event: a list of twenty cannot afford a Source line each."""
    entry = render_digest_entry(_event(name="Test Cup"))
    assert '<a href="https://example.org/test-cup">Test Cup</a>' in entry
    assert "Gdynia, Poland" in entry


def test_an_entry_escapes_markup_in_a_name():
    entry = render_digest_entry(_event(name="Surf & <script>Cup</script>"))
    assert "&amp;" in entry
    assert "&lt;script&gt;" in entry
    assert "<script>" not in entry


def test_an_entry_carries_name_en_only_when_it_differs():
    assert "(Russian Cup)" in render_digest_entry(_event(name="Кубок", name_en="Russian Cup"))
    assert render_digest_entry(_event(name_en="Test Cup")).count("Test Cup") == 1


def test_an_entry_carries_a_registration_link_when_there_is_one():
    """A roundup is read to decide what to enter, so make entering one click."""
    entry = render_digest_entry(_event(registration_url="https://example.org/reg"))
    assert '<a href="https://example.org/reg">Register</a>' in entry


def test_an_entry_without_registration_is_unchanged():
    """Most stored events have no registration URL; they must not grow a stub."""
    entry = render_digest_entry(_event(registration_url=None))
    assert "Register" not in entry
    assert entry == render_digest_entry(_event())


def test_a_registration_deadline_stays_out_of_a_digest_entry():
    """A date per entry turns a scannable list back into a wall of text."""
    entry = render_digest_entry(
        _event(
            registration_url="https://example.org/reg",
            registration_deadline="2026-08-01",
        )
    )
    assert "Register" in entry
    assert "closes" not in entry


def test_notes_never_reach_a_digest():
    assert "research prose" not in render_digest([_event()], days=30)[0]


def test_the_window_and_the_tally_are_in_the_title():
    title = render_digest([_event(), _event(name="Other")], days=30)[0].splitlines()[0]
    assert "next 30 days" in title
    assert "2 events" in title


def test_an_empty_window_renders_no_post_at_all():
    """So the caller says "nothing to post" instead of publishing that fact."""
    assert render_digest([], days=30) == []


def test_a_real_windows_digest_fits_telegrams_limit(payload):
    from wsnotifier.telegram import message_length

    parts = render_digest(payload["new_events"], days=30)
    assert len(parts) == 1, "ten events fit in one message"
    assert message_length(parts[0]) <= 4096


def test_a_window_too_big_for_one_message_splits_and_loses_nothing(payload):
    """Split, never truncate: dropping the back half of the month is the bug."""
    from wsnotifier.telegram import message_length

    events = payload["new_events"]
    parts = render_digest(events, days=30, part_budget=600)

    assert len(parts) > 1
    for index, part in enumerate(parts, start=1):
        assert message_length(part) <= 600
        assert f"({index}/{len(parts)})" in part.splitlines()[0]
    for record in events:
        assert sum(part.count(escape(record["name"])) for part in parts) == 1


def test_only_the_first_part_carries_the_tally(payload):
    parts = render_digest(payload["new_events"], days=30, part_budget=600)
    assert "event" in parts[0].splitlines()[0].split("·")[-1]
    assert "·" not in parts[1].splitlines()[0]


def test_one_date_that_cannot_fit_is_refused_not_silently_dropped():
    crowd = [_event(name=f"Cup number {i}") for i in range(40)]
    with pytest.raises(ValueError, match="do not fit"):
        render_digest(crowd, days=30, part_budget=400)


# --- the weekly roundup ---------------------------------------------------


MONDAY = dt.date(2026, 8, 24)


def test_the_week_is_titled_with_its_own_dates():
    week = render_week([_event(start_date="2026-08-26")], monday=MONDAY)
    title = week[0].splitlines()[0]
    assert "24–30 Aug 2026" in title
    assert "1 event" in title


def test_a_carry_over_says_it_is_already_running():
    """Included - it is what is happening now - but never filed as starting now."""
    text = render_week(
        [
            _event(name="Carry Over", start_date="2026-08-21", end_date="2026-08-25"),
            _event(name="Starts Tuesday", start_date="2026-08-25"),
        ],
        monday=MONDAY,
    )[0]
    assert "(already running)" in text
    assert text.count("already running") == 1
    assert text.index("Carry Over") < text.index("Starts Tuesday")


def test_an_event_starting_on_the_monday_is_not_already_running():
    text = render_week([_event(start_date="2026-08-24")], monday=MONDAY)[0]
    assert "already running" not in text


def test_the_weekly_roundup_splits_like_the_digest(payload):
    from wsnotifier.telegram import message_length

    parts = render_week(payload["new_events"], monday=MONDAY, part_budget=600)
    assert len(parts) > 1
    for part in parts:
        assert message_length(part) <= 600


def test_an_empty_week_renders_no_post():
    assert render_week([], monday=MONDAY) == []


# --- the monthly roundup --------------------------------------------------


FIRST = dt.date(2026, 8, 1)


def test_the_month_is_titled_with_its_name_and_year():
    month = render_month([_event(start_date="2026-08-26")], first=FIRST)
    title = month[0].splitlines()[0]
    assert "This month: August 2026" in title
    assert "1 event" in title


def test_a_carry_over_into_the_month_says_it_is_already_running():
    """The weekly roundup's bargain, a month at a time."""
    text = render_month(
        [
            _event(name="Carry Over", start_date="2026-07-29", end_date="2026-08-02"),
            _event(name="Starts In August", start_date="2026-08-05"),
        ],
        first=FIRST,
    )[0]
    assert "(already running)" in text
    assert text.count("already running") == 1
    assert text.index("Carry Over") < text.index("Starts In August")


def test_an_event_starting_on_the_first_is_not_already_running():
    text = render_month([_event(start_date="2026-08-01")], first=FIRST)[0]
    assert "already running" not in text


def test_the_monthly_roundup_splits_like_the_digest(payload):
    from wsnotifier.telegram import message_length

    parts = render_month(payload["new_events"], first=FIRST, part_budget=600)
    assert len(parts) > 1
    for part in parts:
        assert message_length(part) <= 600


def test_every_month_name_renders():
    """A title is the one place the month is spelled out; an off-by-one here
    would mislabel a roundup rather than fail."""
    for month, name in enumerate(
        (
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        ),
        start=1,
    ):
        first = dt.date(2026, month, 1)
        title = render_month([_event(start_date=first.isoformat())], first=first)[0]
        assert f"This month: {name} 2026" in title.splitlines()[0]


def test_an_empty_month_renders_no_post():
    assert render_month([], first=FIRST) == []


# --- the day-of post ------------------------------------------------------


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


def _running(**overrides) -> dict:
    return _event(start_date="2026-08-21", end_date="2026-08-23", **overrides)


def _stream(**overrides) -> dict:
    """One day's stored `event_streams` row, as render sees it.

    A dict rather than the model: `render` reads everything through `_field`, so
    it never learns whether it was handed a row or a mapping, and these tests
    have no database.
    """
    record = {
        "day_number": 2,
        "stream_day": "2026-08-22",
        "url": "https://stored.example/stream",
        "starts_at": None,
    }
    record.update(overrides)
    return record


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (dt.date(2026, 8, 21), "Day 1 of 3"),
        (dt.date(2026, 8, 22), "Day 2 of 3"),
        (dt.date(2026, 8, 23), "Day 3 of 3 — final day"),
    ],
)
def test_each_day_of_a_run_says_which_one_it_is(today, expected):
    assert expected in render_day(_running(), today=today)


def test_a_one_day_event_is_not_day_one_of_one():
    """A counter that lost its second half reads worse than no counter."""
    text = render_day(_event(start_date="2026-08-21"), today=dt.date(2026, 8, 21))
    assert "▶️ Today" in text
    assert "Day 1" not in text


def test_the_day_post_carries_the_events_whole_description():
    """A reader meeting the event on its final day still gets the full picture."""
    text = render_day(_running(categories=["Open"]), today=dt.date(2026, 8, 22))
    assert "Gdynia, Poland" in text
    assert "Open" in text
    assert '<a href="https://example.org/test-cup">Source</a>' in text


def test_the_day_post_drops_registration():
    """Entries closed. A live entry form on the morning of is worse than nothing."""
    text = render_day(
        _running(
            registration_url="https://example.org/reg",
            registration_deadline="2026-08-01",
        ),
        today=dt.date(2026, 8, 22),
    )
    assert "example.org/reg" not in text
    assert "Registration" not in text
    assert "closes" not in text


def test_the_day_post_carries_the_start_list_and_the_panel():
    """What registration's line is for now: who is riding, and who is judging."""
    text = render_day(
        _running(
            participants_url="https://example.org/start-list",
            judges_url="https://example.org/judges.pdf",
        ),
        today=dt.date(2026, 8, 22),
    )
    assert '<a href="https://example.org/start-list">Start list</a>' in text
    assert '<a href="https://example.org/judges.pdf">Judges</a>' in text


def test_an_unpublished_start_list_is_an_absent_line_not_a_placeholder():
    """Null on both is the normal state, and would otherwise be most of the post."""
    text = render_day(
        _running(participants_url=None, judges_url=None), today=dt.date(2026, 8, 22)
    )
    assert "Start list" not in text
    assert "Judges" not in text


def test_the_rosters_stay_out_of_the_announcement():
    """Months out neither exists; the announcement's action is to enter."""
    text = render_event(
        _event(
            registration_url="https://example.org/reg",
            participants_url="https://example.org/start-list",
            judges_url="https://example.org/judges.pdf",
        )
    )
    assert "Registration" in text
    assert "Start list" not in text
    assert "Judges" not in text


def test_a_stream_the_check_found_today_is_in_the_day_post():
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(links=[_link(starts_at="2026-08-22T17:00:00+00:00")]),
    )
    assert "Watch live" in text
    assert "starts 17:00 UTC" in text


def test_the_checks_answer_replaces_the_stored_row_rather_than_joining_it():
    """Both describe today. This check looked more recently."""
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(links=[_link()]),
        stream=_stream(url="https://earlier.example/this-morning"),
    )
    assert "earlier.example" not in text
    assert "watch?v=abc" in text


def test_a_confirmed_check_does_not_claim_the_stream_has_started():
    """`confirmed` covers a waiting room too - see STATUS_HEADLINES."""
    text = render_day(_running(), today=dt.date(2026, 8, 22), check=_check(links=[_link()]))
    assert "Watch live" in text
    assert "Streaming now" not in text


def test_one_broadcast_found_twice_is_one_line_and_keeps_the_permanent_url():
    """The agent reports the video id and the channel alias, labelled alike.

    Printing both puts the same line in the post twice pointing at one stream,
    and the alias is the half that stops meaning this event tomorrow.
    """
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(
            links=[
                _link(url="https://www.youtube.com/@wakesurf/live", label="Day 1"),
                _link(url="https://www.youtube.com/watch?v=abc", label="Day 1"),
            ]
        ),
    )
    assert "watch?v=abc" in text
    assert "@wakesurf/live" not in text
    assert text.count("Day 1</a>") == 1


def test_a_channel_alias_is_still_printed_when_it_is_the_only_stream_found():
    """The common case: YouTube gives no stable id for a /live probe."""
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(links=[_link(url="https://www.youtube.com/@wakesurf/live")]),
    )
    assert "@wakesurf/live" in text


def test_a_live_video_url_is_permanent_despite_the_word_in_its_path():
    """`/live/<id>` names one broadcast; `/@handle/live` names whatever is on."""
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(
            links=[
                _link(url="https://www.youtube.com/@wakesurf/live"),
                _link(url="https://www.youtube.com/live/abc"),
            ]
        ),
    )
    assert "youtube.com/live/abc" in text
    assert "@wakesurf/live" not in text


def test_one_url_reported_under_two_kinds_is_one_place_to_watch():
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(
            links=[
                _link(url="https://youtube.com/watch?v=abc", label="Finals"),
                _link(url="https://youtube.com/watch?v=abc", kind="channel", label="Channel"),
            ]
        ),
    )
    assert text.count("watch?v=abc") == 1


@pytest.mark.parametrize("status", ["none_found", "unreachable"])
def test_a_check_with_nothing_to_say_falls_back_to_the_stored_row(status):
    """Unlike the retired stream notice, this post is worth sending regardless."""
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(stream_status=status),
        stream=_stream(url="https://stored.example/stream"),
    )
    assert "stored.example" in text
    assert "Watch live" not in text


def test_the_stored_row_carries_its_start_time_too():
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(stream_status="none_found"),
        stream=_stream(
            url="https://stored.example/stream", starts_at="2026-08-22T17:00:00+00:00"
        ),
    )
    assert "starts 17:00 UTC" in text


def test_a_stored_row_with_only_a_time_still_says_so():
    """A `scheduled` check knows the hour before it knows the link."""
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(stream_status="none_found"),
        stream=_stream(url=None, starts_at="2026-08-22T17:00:00+00:00"),
    )
    assert "Stream starts 17:00 UTC" in text


def test_no_stored_row_means_no_stream_line():
    text = render_day(
        _running(), today=dt.date(2026, 8, 22), check=_check(stream_status="none_found")
    )
    assert "Live stream" not in text
    assert "Stream starts" not in text


# --- the broadcast lifecycle ----------------------------------------------

DAY = dt.date(2026, 8, 22)
START = dt.datetime(2026, 8, 22, 17, 0, tzinfo=dt.timezone.utc)


def _at(hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 8, 22, hour, minute, tzinfo=dt.timezone.utc)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_at(9), render_mod.PHASE_SCHEDULED),
        # The threshold itself counts as soon.
        (_at(16), render_mod.PHASE_STARTING_SOON),
        (_at(16, 30), render_mod.PHASE_STARTING_SOON),
        # Past its start and never seen live: still "soon", never back to
        # scheduled. A broadcast running late and one nobody has probed yet look
        # the same from here.
        (_at(18), render_mod.PHASE_STARTING_SOON),
    ],
)
def test_the_phase_follows_the_clock_until_the_probe_speaks(now, expected):
    stream = _stream(starts_at=START.isoformat())
    assert render_mod.phase_of(stream, now=now) == expected


def test_a_row_the_probe_has_not_touched_is_scheduled():
    assert render_mod.phase_of(_stream(), now=_at(9)) == render_mod.PHASE_SCHEDULED
    assert render_mod.phase_of(None, now=_at(9)) == render_mod.PHASE_SCHEDULED


def test_the_probe_beats_the_clock_in_both_directions():
    """The row's own history wins. This is what keeps the lifecycle monotonic.

    Seen live is live even hours before the published start (a broadcast that
    went up early), and ended is ended whatever the start time says.
    """
    live = _stream(starts_at=START.isoformat(), live_at=_at(17, 4).isoformat())
    assert render_mod.phase_of(live, now=_at(9)) == render_mod.PHASE_LIVE

    over = _stream(
        starts_at=START.isoformat(),
        live_at=_at(17, 4).isoformat(),
        ended_at=_at(19, 31).isoformat(),
    )
    assert render_mod.phase_of(over, now=_at(17, 30)) == render_mod.PHASE_FINISHED


def test_a_naive_stored_time_is_refused_not_guessed():
    stream = _stream(starts_at="2026-08-22T17:00:00")
    assert render_mod.phase_of(stream, now=_at(16, 30)) == render_mod.PHASE_SCHEDULED


@pytest.mark.parametrize(
    ("overrides", "now", "needle"),
    [
        ({}, _at(9), "Watch live"),
        ({}, _at(16, 30), "Starts in an hour"),
        ({"live_at": _at(17, 4).isoformat()}, _at(17, 10), "LIVE NOW"),
        (
            {"live_at": _at(17, 4).isoformat(), "ended_at": _at(19, 31).isoformat()},
            _at(20),
            "Finished",
        ),
    ],
)
def test_each_phase_has_its_own_headline(overrides, now, needle):
    text = render_day(
        _running(),
        today=DAY,
        check=_check(links=[_link()]),
        stream=_stream(starts_at=START.isoformat(), **overrides),
        now=now,
    )
    assert needle in text


def test_a_running_broadcast_stops_advertising_its_start_time():
    """"starts 17:00" beside "LIVE NOW" reads as a contradiction."""
    text = render_day(
        _running(),
        today=DAY,
        check=_check(links=[_link(starts_at=START.isoformat())]),
        stream=_stream(starts_at=START.isoformat(), live_at=_at(17, 4).isoformat()),
        now=_at(17, 10),
    )
    assert "LIVE NOW" in text
    assert "starts 17:00" not in text


def test_a_finished_broadcast_offers_the_replay():
    """A YouTube live URL becomes its own recording at the same address."""
    text = render_day(
        _running(),
        today=DAY,
        check=_check(links=[_link()]),
        stream=_stream(ended_at=_at(19, 31).isoformat()),
        now=_at(20),
    )
    assert "Watch the replay" in text
    assert "youtube.com/watch?v=abc" in text


def test_a_stored_row_alone_still_earns_its_headline():
    """An event the check never resolved still gets LIVE NOW off the row."""
    text = render_day(
        _running(),
        today=DAY,
        check=_check(stream_status="none_found"),
        stream=_stream(live_at=_at(17, 4).isoformat()),
        now=_at(17, 10),
    )
    assert "LIVE NOW" in text
    assert "stored.example" in text


@pytest.mark.parametrize(
    ("stream", "now"),
    [
        (_stream(starts_at=START.isoformat()), _at(9)),
        (_stream(starts_at=START.isoformat()), _at(16, 30)),
        (_stream(starts_at=START.isoformat(), live_at=_at(17, 4).isoformat()), _at(17, 10)),
    ],
)
def test_the_post_is_identical_everywhere_inside_one_phase(stream, now):
    """The no-countdown guarantee, and it is load-bearing.

    `publish.update_day` re-sends a post whose `content_hash` has moved and the
    ticker renders every event every quarter of an hour. Copy that counted down
    to the start would change the hash on every tick and rewrite the post
    forever. Rendering the same phase an hour apart must produce the same bytes.
    """
    first = render_day(
        _running(), today=DAY, check=_check(links=[_link()]), stream=stream, now=now
    )
    later = render_day(
        _running(),
        today=DAY,
        check=_check(links=[_link()]),
        stream=stream,
        now=now + dt.timedelta(minutes=14),
    )
    assert content_hash(first) == content_hash(later)


def test_the_phases_move_the_hash():
    """The other half: a phase change must be visible to the refresher."""
    def render(stream, now):
        return content_hash(
            render_day(
                _running(), today=DAY, check=_check(links=[_link()]), stream=stream, now=now
            )
        )

    scheduled = render(_stream(starts_at=START.isoformat()), _at(9))
    soon = render(_stream(starts_at=START.isoformat()), _at(16, 30))
    live = render(
        _stream(starts_at=START.isoformat(), live_at=_at(17, 4).isoformat()), _at(17, 10)
    )
    over = render(
        _stream(
            starts_at=START.isoformat(),
            live_at=_at(17, 4).isoformat(),
            ended_at=_at(19, 31).isoformat(),
        ),
        _at(20),
    )
    assert len({scheduled, soon, live, over}) == 4


def test_the_agents_note_never_reaches_the_channel():
    note = "The organiser's page 403s and the Rideline app returns only a title."
    text = render_day(_running(), today=dt.date(2026, 8, 22), check=_check(note=note))
    assert "Rideline" not in text
    assert "403" not in text


def test_notes_never_reach_the_day_post():
    assert "research prose" not in render_day(_running(), today=dt.date(2026, 8, 22))


def test_a_day_outside_the_run_prints_the_span_not_day_zero():
    assert "3 days" in render_day(_running(), today=dt.date(2026, 8, 30))


def test_every_day_of_a_real_event_fits_telegrams_limit(payload):
    from wsnotifier.telegram import message_length

    for record in payload["new_events"]:
        start = dt.date.fromisoformat(record["start_date"])
        assert message_length(render_day(record, today=start)) <= 4096


# --- a day broadcast in several parts -------------------------------------
#
# The CWSA North American final of 2026-08-29 went out as four consecutive
# broadcasts as the feed dropped and restarted. The check reports all four; the
# one that gets published and stored is chosen here, and it is the first.


def _parts() -> list[dict]:
    """The four parts, deliberately out of order: input order must not decide."""
    return [
        _link(url="https://www.youtube.com/watch?v=ELolgpfpTAw",
              label="Part 4", starts_at="2026-08-29T20:00:51+00:00"),
        _link(url="https://www.youtube.com/watch?v=ON-rIqwuMYo",
              label="Part 2", starts_at="2026-08-29T15:43:47+00:00"),
        _link(url="https://www.youtube.com/watch?v=gfUSrPRWGug",
              label="Part 1", starts_at="2026-08-29T14:43:17+00:00"),
        _link(url="https://www.youtube.com/watch?v=vIOAf5-dbwQ",
              label="Part 3", starts_at="2026-08-29T16:23:33+00:00"),
    ]


def test_the_first_part_of_a_day_is_the_one_chosen():
    link = render_mod.best_stream_link(_check(links=_parts()))
    assert link["url"] == "https://www.youtube.com/watch?v=gfUSrPRWGug"


def test_a_permanent_url_still_beats_an_alias_that_started_earlier():
    """The alias points at another competition tomorrow. Time does not redeem it."""
    links = [
        _link(url="https://www.youtube.com/@wakesurf/live",
              starts_at="2026-08-29T09:00:00+00:00"),
        _link(url="https://www.youtube.com/watch?v=gfUSrPRWGug",
              starts_at="2026-08-29T14:43:17+00:00"),
    ]
    assert render_mod.best_stream_link(_check(links=links))["url"].endswith("gfUSrPRWGug")


def test_a_link_with_no_start_time_is_not_treated_as_the_earliest():
    links = [
        _link(url="https://www.youtube.com/watch?v=untimed", starts_at=None),
        _link(url="https://www.youtube.com/watch?v=gfUSrPRWGug",
              starts_at="2026-08-29T14:43:17+00:00"),
    ]
    assert render_mod.best_stream_link(_check(links=links))["url"].endswith("gfUSrPRWGug")


def test_a_naive_start_time_is_ignored_rather_than_read_as_utc():
    links = [
        _link(url="https://www.youtube.com/watch?v=naive", starts_at="2026-08-29T09:00:00"),
        _link(url="https://www.youtube.com/watch?v=gfUSrPRWGug",
              starts_at="2026-08-29T14:43:17+00:00"),
    ]
    assert render_mod.best_stream_link(_check(links=links))["url"].endswith("gfUSrPRWGug")


def test_the_post_prints_one_line_for_a_four_part_day():
    text = render_day(_running(), today=dt.date(2026, 8, 22), check=_check(links=_parts()))
    assert text.count("Part ") == 1
    assert "gfUSrPRWGug" in text


def test_every_part_is_available_to_the_lifecycle_first_part_first():
    """`best_stream_link` answers "which one"; the lifecycle needs all of them."""
    urls = render_mod.stream_urls_of_kind(_check(links=_parts()), "event_stream")
    assert [u.rsplit("=", 1)[-1] for u in urls] == [
        "gfUSrPRWGug", "ON-rIqwuMYo", "vIOAf5-dbwQ", "ELolgpfpTAw",
    ]


def test_stream_urls_of_kind_ignores_the_other_kinds():
    links = _parts() + [_link(url="https://thecwsa.org/news", kind="announcement")]
    assert "https://thecwsa.org/news" not in render_mod.stream_urls_of_kind(
        _check(links=links), "event_stream"
    )
