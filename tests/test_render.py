"""Rendering tests. No network, no database - the real agent output is enough."""

from __future__ import annotations

import datetime as dt

import pytest

from wsnotifier import render as render_mod
from wsnotifier.models import LEVELS
from wsnotifier.render import (
    content_hash,
    format_dates,
    render_day,
    render_digest,
    render_digest_entry,
    render_event,
    render_week,
    render_week_entry,
)
from wsnotifier.telegram import MAX_MESSAGE_CHARS, escape, message_length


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


#: Before every fixture event, so these cases render no carry-over marks and
#: stay about what they are about. The mark has its own section below.
TODAY = dt.date(2026, 1, 1)

#: Every entry opens with it, and nothing else in a roundup does - which is what
#: makes counting them the test for "one line per event".
BULLET = " • "


def _lines(part: str) -> list[str]:
    """The entry lines of a rendered roundup, title and blank line dropped."""
    return [line for line in part.splitlines() if line.startswith(BULLET)]


def _entries(part: str) -> int:
    return len(_lines(part))


def test_every_event_gets_its_own_dated_line():
    """Flat, not grouped: two events on one date are two self-contained lines."""
    parts = render_digest(
        [_event(name="Alpha"), _event(name="Beta")], days=30, today=TODAY
    )
    assert len(parts) == 1
    assert parts[0].count("21 Aug 2026") == 2
    assert parts[0].index("Alpha") < parts[0].index("Beta")
    assert _entries(parts[0]) == 2


def test_no_date_header_survives_the_flattening():
    """The bold date header line is gone from both roundups, not merely restyled."""
    events = [_event(name="Alpha"), _event(name="Beta", start_date="2026-08-25")]
    for part in (
        render_digest(events, days=30, today=TODAY)[0],
        render_week(events, monday=dt.date(2026, 8, 17))[0],
    ):
        assert "📅" not in part
        assert _entries(part) == 2


def test_an_unsettled_date_carries_its_caveat_on_its_own_line():
    """The caveat travels with the date, and only on the event it is about.

    Printed beside a confirmed one, a tentative date would be published as if it
    were settled - the one mistake this project is built to avoid.
    """
    parts = render_digest(
        [_event(name="Sure"), _event(name="Maybe", date_confidence="tentative")],
        days=30, today=TODAY,
    )
    assert "21 Aug 2026 (tentative)" in parts[0]
    assert parts[0].count("(tentative)") == 1
    sure, maybe = _lines(parts[0])
    assert "tentative" not in sure
    assert "tentative" in maybe


def test_the_soonest_event_comes_first():
    """Reading order, the reverse of the per-event posting order."""
    parts = render_digest(
        [
            _event(name="Later", start_date="2026-09-30"),
            _event(name="Sooner", start_date="2026-08-25"),
        ],
        days=60, today=TODAY,
    )
    assert parts[0].index("Sooner") < parts[0].index("Later")


def test_an_entry_links_its_name_to_the_source():
    """The name is the link: a list of twenty cannot afford a Source line each."""
    entry = render_digest_entry(_event(name="Test Cup"))
    assert '<a href="https://example.org/test-cup">Test Cup</a>' in entry
    assert "Poland, Gdynia" in entry


def test_a_monthly_entry_is_a_block_of_lines_each_answering_one_question():
    lines = render_digest_entry(
        _event(venue="Wakepark Halle", registration_url="https://example.org/reg")
    ).splitlines()

    assert len(lines) == 4
    assert lines[0].startswith(BULLET)
    assert "21 Aug 2026" in lines[0] and "Some Club" in lines[0]
    assert lines[1] == f"{render_mod.ENTRY_INDENT}Poland, Gdynia"
    assert lines[2] == f"{render_mod.ENTRY_INDENT}Wakepark Halle"
    assert lines[3].startswith(render_mod.ENTRY_INDENT)
    assert '<a href="https://example.org/reg">Register</a>' in lines[3]


def test_a_monthly_entry_drops_the_lines_it_has_nothing_for():
    lines = render_digest_entry(_event()).splitlines()
    assert len(lines) == 2
    assert lines[1] == f"{render_mod.ENTRY_INDENT}Poland, Gdynia"


def test_a_monthly_entry_names_the_organizer_before_the_rank():
    """The recognisable half first: a rider knows the series before the tier."""
    head = render_digest_entry(_event(level="pro_tour")).splitlines()[0]
    assert head.index("Some Club") < head.index("Pro Tour")


def test_every_level_has_a_label():
    """A level without one renders as its raw slug - `international` in the channel."""
    assert set(render_mod.LEVEL_LABELS) == set(LEVELS)


def test_the_sanctioning_body_outranks_the_organizer_in_an_entry():
    head = render_digest_entry(
        _event(organizer="Some Club", sanctioning_body="IWWF")
    ).splitlines()[0]
    assert "IWWF" in head
    assert "Some Club" not in head


def test_an_entry_escapes_markup_in_a_name():
    entry = render_digest_entry(_event(name="Surf & <script>Cup</script>"))
    assert "&amp;" in entry
    assert "&lt;script&gt;" in entry
    assert "<script>" not in entry


def test_an_entry_carries_name_en_only_when_it_differs():
    assert "(Russian Cup)" in render_digest_entry(_event(name="Кубок", name_en="Russian Cup"))
    assert render_digest_entry(_event(name_en="Test Cup")).count("Test Cup") == 1


def test_an_entry_carries_a_registration_link_when_there_is_one():
    """The month-ahead roundup is read to decide what to enter, so one click."""
    entry = render_digest_entry(_event(registration_url="https://example.org/reg"))
    assert '<a href="https://example.org/reg">Register</a>' in entry


def test_a_weekly_entry_is_the_date_and_the_linked_name_and_nothing_else():
    entry = render_week_entry(
        _event(venue="Wakepark Halle", registration_url="https://example.org/reg")
    )
    assert "\n" not in entry
    assert '<a href="https://example.org/test-cup">Test Cup</a>' in entry
    assert "21 Aug 2026" in entry
    for absent in ("Register", "Wakepark Halle", "Poland", "Some Club"):
        assert absent not in entry


POLAND = "\U0001f1f5\U0001f1f1"
GLOBE = "\U0001f30d"
LINKED_NAME = '<a href="https://example.org/test-cup">Test Cup</a>'


@pytest.mark.parametrize("entry", [render_week_entry, render_digest_entry])
def test_both_roundups_flag_the_name(entry):
    assert f"— {POLAND} {LINKED_NAME}" in entry(_event())


@pytest.mark.parametrize("level", ["international", "world"])
def test_an_international_or_world_weekly_entry_puts_the_globe_after_the_flag(level):
    assert f"— {POLAND}{GLOBE} {LINKED_NAME}" in render_week_entry(_event(level=level))


def test_the_monthly_globe_is_on_the_rank_only():
    entry = render_digest_entry(_event(level="world"))
    assert f"— {POLAND} {LINKED_NAME} — {GLOBE} " in entry
    assert entry.count(GLOBE) == 1


@pytest.mark.parametrize("level", ["local", "national", "continental", "pro_tour"])
def test_other_levels_have_no_globe_in_the_weekly(level):
    assert GLOBE not in render_week_entry(_event(level=level))


def test_a_global_event_in_an_unknown_country_still_has_its_globe():
    entry = render_week_entry(_event(country="Atlantis", level="world"))
    assert f"— {GLOBE} {LINKED_NAME}" in entry


def test_the_monthly_rank_carries_a_cup_or_a_globe():
    national = render_digest_entry(_event())
    assert f"{LINKED_NAME} — \U0001f3c6 Some Club · National" in national
    world = render_digest_entry(_event(level="world"))
    assert f"{LINKED_NAME} — {GLOBE} Some Club · World Championship" in world


def test_the_monthly_head_has_no_icon_when_there_is_no_rank():
    entry = render_digest_entry(_event(level=None, organizer=None))
    assert entry.splitlines()[0].endswith(LINKED_NAME)


def test_a_weekly_entry_for_an_unknown_country_has_no_flag():
    entry = render_week_entry(_event(country="Atlantis"))
    assert '— <a href="https://example.org/test-cup">Test Cup</a>' in entry


def test_the_weekly_roundup_drops_registration_and_the_month_ahead_keeps_it():
    """The one difference between the two lists, end to end."""
    events = [_event(registration_url="https://example.org/reg")]
    assert "Register" not in render_week(events, monday=MONDAY)[0]
    assert "Register" in render_digest(events, days=30, today=TODAY)[0]


def test_an_entry_without_registration_grows_no_stub():
    entry = render_digest_entry(_event(registration_url=None))
    assert "Register" not in entry
    assert entry == render_digest_entry(_event())


def test_an_entry_can_be_marked_already_running():
    """The mark rides the date, on the one event it is about."""
    entry = render_digest_entry(_event(), mark=render_mod.ALREADY_RUNNING)
    assert "21 Aug 2026</b> (already running)" in entry
    assert "already running" not in render_digest_entry(_event())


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
    assert "research prose" not in render_digest([_event()], days=30, today=TODAY)[0]


def test_the_window_and_the_tally_are_in_the_title():
    title = render_digest([_event(), _event(name="Other")], days=30, today=TODAY)[0].splitlines()[0]
    assert "next 30 days" in title
    assert "2 events" in title


def test_an_empty_window_renders_no_post_at_all():
    """So the caller says "nothing to post" instead of publishing that fact."""
    assert render_digest([], days=30, today=TODAY) == []


def test_a_real_windows_digest_fits_telegrams_limit(payload):
    from wsnotifier.telegram import message_length

    parts = render_digest(payload["new_events"], days=30, today=TODAY)
    assert len(parts) == 1, "ten events fit in one message"
    assert message_length(parts[0]) <= 4096


def test_a_window_too_big_for_one_message_splits_and_loses_nothing(payload):
    """Split, never truncate: dropping the back half of the month is the bug."""
    from wsnotifier.telegram import message_length

    events = payload["new_events"]
    parts = render_digest(events, days=30, today=TODAY, part_budget=600)

    assert len(parts) > 1
    for index, part in enumerate(parts, start=1):
        assert message_length(part) <= 600
        assert f"({index}/{len(parts)})" in part.splitlines()[0]
    for record in events:
        assert sum(part.count(escape(record["name"])) for part in parts) == 1


def test_only_the_first_part_carries_the_tally(payload):
    parts = render_digest(payload["new_events"], days=30, today=TODAY, part_budget=600)
    assert "event" in parts[0].splitlines()[0].split("·")[-1]
    assert "·" not in parts[1].splitlines()[0]


def test_one_entry_that_cannot_fit_is_refused_not_silently_dropped():
    """Unreachable with real data, but it must raise rather than drop the event."""
    giant = [_event(name="Cup " + "x" * 500)]
    with pytest.raises(ValueError, match="does not fit"):
        render_digest(giant, days=30, today=TODAY, part_budget=400)


def test_a_crowd_on_one_date_splits_instead_of_being_refused():
    """What the flat list bought: forty events on one day are forty movable lines,
    where a single date group of them could not be packed at all."""
    crowd = [_event(name=f"Cup number {i}") for i in range(40)]
    parts = render_digest(crowd, days=30, today=TODAY, part_budget=800)
    assert len(parts) > 1
    assert sum(_entries(part) for part in parts) == 40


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


# --- carry-overs in the rolling roundup ------------------------------------


def test_a_carry_over_into_the_window_says_it_is_already_running():
    """The weekly roundup's bargain, thirty days at a time. An event in its
    second day is on now to a reader, but filing it under a window it started
    before, without a word, misreports when it began."""
    text = render_digest(
        [
            _event(name="Carry Over", start_date="2026-08-28", end_date="2026-09-02"),
            _event(name="Starts Later", start_date="2026-09-05"),
        ],
        days=30,
        today=dt.date(2026, 8, 31),
    )[0]
    assert "(already running)" in text
    assert text.count("already running") == 1
    assert text.index("Carry Over") < text.index("Starts Later")


def test_an_event_starting_on_the_first_day_is_not_already_running():
    text = render_digest(
        [_event(start_date="2026-08-31")], days=30, today=dt.date(2026, 8, 31)
    )[0]
    assert "already running" not in text


def test_the_mark_is_measured_against_the_callers_window():
    """`today` is a parameter, not a clock read, so rehearsing next Monday's post
    marks carry-overs against next Monday rather than against now."""
    event = [
        _event(
            name="Runs Into September",
            start_date="2026-09-02",
            end_date="2026-09-09",
        )
    ]
    this_monday = render_digest(event, days=30, today=dt.date(2026, 8, 31))[0]
    next_monday = render_digest(event, days=30, today=dt.date(2026, 9, 7))[0]

    assert "already running" not in this_monday
    assert "(already running)" in next_monday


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
        "day_number": None,
        "starts_at": None,
        "evidence": "the page carries the player",
    }
    record.update(overrides)
    return record


def _running(**overrides) -> dict:
    return _event(start_date="2026-08-21", end_date="2026-08-23", **overrides)


def _noon(day: dt.date) -> dt.datetime:
    """Midday on `day`, for tests that assert on the post of a *running* event.

    `render_day` hands over to `render_final` once the calendar has passed an
    event's last day (`render.run_is_over`), so a test rendering the final day of
    a fixture whose dates are in the past gets the final version unless it says
    when it is being read. Every fixture here is dated in August 2026 and this
    suite will be run for years, so the ones that mean "while the run is on" say
    so. Noon is arbitrary and outside every fixture's `starting_soon` window.
    """
    return dt.datetime.combine(day, dt.time(12), tzinfo=dt.timezone.utc)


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
    assert expected in render_day(_running(), today=today, now=_noon(today))


def test_a_one_day_event_is_not_day_one_of_one():
    """A counter that lost its second half reads worse than no counter."""
    text = render_day(
        _event(start_date="2026-08-21"),
        today=dt.date(2026, 8, 21),
        now=_noon(dt.date(2026, 8, 21)),
    )
    assert "▶️ Today" in text
    assert "Day 1" not in text


def test_the_day_post_splits_the_place_and_drops_the_divisions():
    text = render_day(
        _running(categories=["Open"], venue="Wakepark Halle"),
        today=dt.date(2026, 8, 22),
    )
    assert "\U0001f1f5\U0001f1f1 Poland, Gdynia" in text
    assert "\U0001f3df Wakepark Halle" in text
    assert "Open" not in text


def test_a_world_day_post_swaps_the_cup_for_a_globe_and_keeps_the_flag():
    text = render_day(_running(level="world"), today=dt.date(2026, 8, 22))
    assert "\U0001f30d World Championship · Some Club" in text
    assert "\U0001f1f5\U0001f1f1 Poland, Gdynia" in text
    assert "\U0001f3c6" not in text


def test_a_national_day_post_keeps_the_cup():
    text = render_day(_running(), today=dt.date(2026, 8, 22))
    assert "\U0001f3c6 National · Some Club" in text


def test_the_day_post_keeps_the_pin_for_a_country_with_no_flag():
    text = render_day(_running(country="Atlantis"), today=dt.date(2026, 8, 22))
    assert "\U0001f4cd Atlantis, Gdynia" in text


def test_the_day_posts_heading_is_the_link_to_the_source_page():
    """The roundups' bargain, on the post that needs the line back most.

    The archive of days already run is what the foot of this message is for, so
    the source page moves up into the name - which is the most obvious thing in
    the post to tap anyway, and the same URL `publish._preview_url` already asks
    Telegram to preview.
    """
    text = render_day(_running(), today=dt.date(2026, 8, 22))
    assert (
        text.startswith(
            '\U0001f3c4 <a href="https://example.org/test-cup"><b>Test Cup</b></a>'
        )
    )
    assert ">Source</a>" not in text


def test_the_announcement_keeps_its_source_line():
    """The two posts are read at different moments and shaped differently.

    An announcement lands months out with a registration link under it and no
    archive competing for the foot of the message, so the line the day-of post
    is buying back is one this one has to spare.
    """
    text = render_event(_event())
    assert text.startswith("\U0001f3c4 <b>Test Cup</b>")
    assert '<a href="https://example.org/test-cup">Source</a>' in text


def test_an_event_with_no_source_page_still_has_a_heading():
    """The fallback a roundup entry already makes: bold, and not a link."""
    text = render_day(_running(source_url=None), today=dt.date(2026, 8, 22))
    assert text.startswith("\U0001f3c4 <b>Test Cup</b>")
    assert "<a href" not in text.splitlines()[0]


def test_a_translated_name_is_inside_the_heading_link():
    """One tap target, and the emphasis is where it was: the name, not the gloss."""
    text = render_day(
        _running(name="Кубок України", name_en="Ukrainian Cup"),
        today=dt.date(2026, 8, 22),
    )
    assert (
        '<a href="https://example.org/test-cup"><b>Кубок України</b> '
        "(Ukrainian Cup)</a>" in text
    )


# --- the boat -------------------------------------------------------------
#
# `events.towboats` got a column of its own and nothing printed it. The boat
# decides the shape of the wave, which is among the first things a rider asks
# about a stop - and on the morning of the event it is settled, which is why
# this is the post that carries it and the announcement is not.


def test_the_day_post_names_the_boat():
    text = render_day(
        _running(towboats=["Nautique G23"]), today=dt.date(2026, 8, 22)
    )
    assert "\U0001f6a4 Nautique G23" in text


def test_a_stop_running_two_boats_names_both():
    """An array because a stop can genuinely run more than one across divisions."""
    text = render_day(
        _running(towboats=["Nautique G23", "Centurion Fe23"]),
        today=dt.date(2026, 8, 22),
    )
    assert "\U0001f6a4 Nautique G23, Centurion Fe23" in text


def test_no_boat_is_no_line_rather_than_a_placeholder():
    """`[]` is the ordinary answer - most sources never name one, and TBA is not one."""
    text = render_day(_running(towboats=[]), today=dt.date(2026, 8, 22))
    assert "\U0001f6a4" not in text


def test_the_announcement_does_not_name_the_boat():
    """Months out it is routinely still To Be Advised, which is not a boat."""
    assert "\U0001f6a4" not in render_event(_event(towboats=["Nautique G23"]))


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


STARTLIST_26UKR003 = (
    "https://www.iwwfed-ea.net/competition.php?cc=S-26UKR003&amp;page=all_skiers_list"
)
JUDGES_26UKR003 = (
    "https://www.iwwfed-ea.net/competition.php?cc=S-26UKR003&amp;page=panel"
)
RESULTS_26UKR003 = "https://www.iwwfed-ea.net/wakesurf/26/26UKR003/26UKR003.pdf"


def test_an_iwwf_code_supplies_the_start_list_and_the_panel_on_its_own():
    """The point of storing the code: both links are functions of it.

    `participants_url` and `judges_url` are null on almost every row - a research
    pass runs months before an entry list exists - so before this the two lines
    were built and almost never printed.
    """
    text = render_day(_running(iwwf_ea_code="26UKR003"), today=dt.date(2026, 8, 22))
    assert f'<a href="{STARTLIST_26UKR003}">Start list</a>' in text
    assert f'<a href="{JUDGES_26UKR003}">Judges</a>' in text


def test_the_entry_counts_ride_on_the_start_list_line():
    text = render_day(
        _running(iwwf_ea_code="26TPE006", iwwf_ea_riders=48, iwwf_ea_countries=6),
        today=dt.date(2026, 8, 22),
    )
    assert "Start list</a> — 48 riders, 6 countries" in text


def test_a_single_country_and_a_single_rider_are_said_in_the_singular():
    """A national championship is the commonest event in the catalogue."""
    text = render_day(
        _running(iwwf_ea_code="26UKR003", iwwf_ea_riders=1, iwwf_ea_countries=1),
        today=dt.date(2026, 8, 22),
    )
    assert "Start list</a> — 1 rider, 1 country" in text


def test_counts_that_were_never_read_leave_the_bare_link():
    """`iwwfea.roster` answers None rather than guessing, and this is that answer.

    A page whose markup moved must degrade to the link the reader can open, not
    to a claim about how many entered.
    """
    text = render_day(
        _running(iwwf_ea_code="26UKR003", iwwf_ea_riders=None, iwwf_ea_countries=None),
        today=dt.date(2026, 8, 22),
    )
    assert f'<a href="{STARTLIST_26UKR003}">Start list</a>' in text
    assert "riders" not in text


def test_half_a_count_is_no_count():
    """The two columns are written together, so one without the other is a bug.

    Printing "48 riders" and silently dropping the countries would publish that
    bug as a fact about the competition.
    """
    text = render_day(
        _running(iwwf_ea_code="26UKR003", iwwf_ea_riders=48, iwwf_ea_countries=None),
        today=dt.date(2026, 8, 22),
    )
    assert "48" not in text


def test_an_events_own_panel_outranks_the_platforms():
    """A URL a research pass loaded for this event is a stronger claim."""
    text = render_day(
        _running(iwwf_ea_code="26UKR003", judges_url="https://example.org/judges.pdf"),
        today=dt.date(2026, 8, 22),
    )
    assert '<a href="https://example.org/judges.pdf">Judges</a>' in text
    assert "page=panel" not in text


def test_an_event_with_no_code_renders_exactly_as_it_did():
    """The coverage limit, pinned. Most events are scored on other software."""
    text = render_day(
        _running(participants_url="https://example.org/start-list"),
        today=dt.date(2026, 8, 22),
    )
    assert '<a href="https://example.org/start-list">Start list</a>' in text
    assert "iwwfed-ea.net" not in text


def test_no_results_line_until_the_file_exists():
    """Null is the ordinary state for the whole of a run and most of a season."""
    text = render_day(_running(iwwf_ea_code="26UKR003"), today=dt.date(2026, 8, 22))
    assert "Full results" not in text


def test_the_results_link_survives_into_the_finished_post():
    """The reason it lives in `_roster_lines` rather than the stream section.

    `render_final` includes the same block, so a link stamped on the last
    afternoon is still there in the post's permanent form - which is the version
    somebody opening this from a search in December will read.
    """
    finished = render_day(
        _running(
            iwwf_ea_code="26UKR003",
            iwwf_ea_results_at=dt.datetime(2026, 8, 23, 18, 0, tzinfo=dt.timezone.utc),
        ),
        today=dt.date(2026, 8, 23),
        streams=[],
        now=dt.datetime(2026, 8, 24, 7, 0, tzinfo=dt.timezone.utc),
    )
    assert "🏁 Finished" in finished
    assert f'<a href="{RESULTS_26UKR003}">Full results</a>' in finished


def test_the_results_link_is_refused_without_a_code():
    """The address is a function of the code; a stamp alone addresses nothing."""
    text = render_day(
        _running(
            iwwf_ea_results_at=dt.datetime(2026, 8, 23, 18, 0, tzinfo=dt.timezone.utc)
        ),
        today=dt.date(2026, 8, 22),
    )
    assert "Full results" not in text


def test_none_of_it_reaches_the_announcement():
    """Months out there is no start list and certainly no result."""
    text = render_event(
        _event(
            iwwf_ea_code="26UKR003",
            iwwf_ea_riders=48,
            iwwf_ea_countries=6,
            iwwf_ea_results_at=dt.datetime(2026, 8, 23, tzinfo=dt.timezone.utc),
        )
    )
    assert "Start list" not in text
    assert "Full results" not in text


TIMETABLE_26UKR003 = (
    "https://www.iwwfed-ea.net/competition.php?cc=S-26UKR003&amp;page=TimeTable"
)


def test_the_first_day_has_no_results_line_yet():
    text = render_day(_running(iwwf_ea_code="26UKR003"), today=dt.date(2026, 8, 21))
    assert "results</a>" not in text


def test_the_second_day_links_to_the_first_days_results():
    """No per-day page exists; the timetable is where yesterday's heats are."""
    text = render_day(
        _running(iwwf_ea_code="26UKR003"),
        today=dt.date(2026, 8, 22),
        now=_noon(dt.date(2026, 8, 22)),
    )
    assert f'<a href="{TIMETABLE_26UKR003}">Day 1 results</a>' in text


def test_the_final_day_links_to_the_day_before_it():
    text = render_day(
        _running(iwwf_ea_code="26UKR003"),
        today=dt.date(2026, 8, 23),
        now=_noon(dt.date(2026, 8, 23)),
    )
    assert ">Day 2 results</a>" in text


def test_no_results_day_line_without_a_code():
    text = render_day(_running(), today=dt.date(2026, 8, 22))
    assert "results</a>" not in text


def _podiums(count: int = 1) -> list[dict]:
    return [
        {
            "division": f"Open Men Wake Surf {n}" if count > 1 else "Open Men Wake Surf",
            "placings": [
                {"rank": 1, "name": "Edwards Anthony", "country": "GBR"},
                {"rank": 2, "name": "Perren Mathieu", "country": "SUI"},
                {"rank": 3, "name": "Erba Matia", "country": "SUI"},
            ],
        }
        for n in range(count)
    ]


def _finished(**overrides) -> str:
    return render_day(
        _running(iwwf_ea_code="26UKR003", **overrides),
        today=dt.date(2026, 8, 23),
        streams=[],
        now=dt.datetime(2026, 8, 24, 7, 0, tzinfo=dt.timezone.utc),
    )


def test_the_finished_post_carries_every_podium():
    text = _finished(iwwf_ea_podiums=_podiums())
    assert "🏁 Finished" in text
    assert "🏆 <b>Podiums</b>" in text
    assert (
        "🏆 <b>Podiums</b>\n"
        "Open Men Wake Surf\n"
        "🥇 Edwards Anthony 🇬🇧\n"
        "🥈 Perren Mathieu 🇨🇭\n"
        "🥉 Erba Matia 🇨🇭"
    ) in text
    # The running day's link has no today to point back from.
    assert "Day 2 results" not in text


def test_no_podiums_no_section():
    assert "Podiums" not in _finished()


def test_podiums_are_not_in_the_running_post():
    text = render_day(
        _running(iwwf_ea_code="26UKR003", iwwf_ea_podiums=_podiums()),
        today=dt.date(2026, 8, 22),
        now=_noon(dt.date(2026, 8, 22)),
    )
    assert "Podiums" not in text


def test_a_tie_shares_its_medal_and_an_unknown_country_just_loses_its_flag():
    podiums = [
        {
            "division": "Open Women Wake Skim",
            "placings": [
                {"rank": 1, "name": "A & B", "country": "ITA"},
                {"rank": 2, "name": "C", "country": "XYZ"},
                {"rank": 2, "name": "D", "country": "GER"},
            ],
        }
    ]
    text = _finished(iwwf_ea_podiums=podiums)
    assert "Open Women Wake Skim\n🥇 A &amp; B 🇮🇹\n🥈 C\n🥈 D 🇩🇪" in text


def test_finals_are_separated_by_a_blank_line():
    text = _finished(iwwf_ea_podiums=_podiums(2))
    assert "🥉 Erba Matia 🇨🇭\n\nOpen Men Wake Surf 1\n🥇" in text


def test_only_open_and_pro_finals_reach_the_post():
    """A national runs a final per age group; the channel prints the headline ones."""
    placings = [{"rank": 1, "name": "Winner", "country": "UKR"}]
    divisions = [
        "Under 9 Girls Wake Skim",
        "Amateur Men Wake Skim",
        "Open Men Wake Surf",
        "Masters Women Wake Skim",
        "Pro Women Wake Surf",
        "Grom Boys Wake Skim",
    ]
    text = _finished(
        iwwf_ea_podiums=[{"division": d, "placings": placings} for d in divisions]
    )
    shown = [d for d in divisions if f"{d}\n🥇" in text]
    assert shown == ["Open Men Wake Surf", "Pro Women Wake Surf"]


def test_no_open_or_pro_final_no_section():
    podiums = [
        {"division": "Under 9 Girls Wake Skim",
         "placings": [{"rank": 1, "name": "Winner", "country": "UKR"}]}
    ]
    assert "Podiums" not in _finished(iwwf_ea_podiums=podiums)


def test_a_full_set_of_finals_fits_telegrams_limit():
    """26ITA019 runs fourteen finals; a post with all of them still fits."""
    from wsnotifier.telegram import message_length

    assert message_length(_finished(iwwf_ea_podiums=_podiums(16))) <= 4096


def test_a_stream_the_check_found_today_is_in_the_day_post():
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(links=[_link(starts_at="2026-08-22T17:00:00+00:00")]),
    )
    assert "watch?v=abc" in text


def test_a_scheduled_broadcast_is_a_bare_link_with_no_promise_over_it():
    """No headline and no start time until the probe has watched something happen.

    Both used to be here and both were claims the post could not keep: a start
    time off a schedule somebody published, and a countdown that went on saying
    "Starts in an hour" for as long as the broadcast was late.
    """
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(links=[_link(starts_at="2026-08-22T17:00:00+00:00")]),
        now=_at(9),
    )
    assert "watch?v=abc" in text
    assert "17:00" not in text
    assert "Starts in an hour" not in text
    assert "Watch live" not in text


def test_the_checks_answer_replaces_the_stored_row_rather_than_joining_it():
    """Both describe today. This check looked more recently."""
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(links=[_link()]),
        streams=[_stream(url="https://earlier.example/this-morning")],
    )
    assert "earlier.example" not in text
    assert "watch?v=abc" in text


def test_a_confirmed_check_does_not_claim_the_stream_has_started():
    """`confirmed` covers a waiting room too: the agent saw a player, not a race.

    Only `live-state` can tell those apart, so the post shows the link and says
    nothing about it until the probe does (`render.LIFECYCLE_HEADLINES`).
    """
    text = render_day(_running(), today=dt.date(2026, 8, 22), check=_check(links=[_link()]))
    assert "watch?v=abc" in text
    assert "Streaming now" not in text
    assert "LIVE NOW" not in text


def test_one_broadcast_found_twice_is_one_line_and_keeps_the_permanent_url():
    """The agent reports the video id and the channel alias, labelled alike.

    Printing both puts the same line in the post twice pointing at one stream,
    and the alias is the half that stops meaning this event tomorrow. The labels
    say `Day 2` because that is the day being rendered: an alias is dropped for
    being redundant, not for being off-day, and the two rules must not be
    confused by a fixture that trips both.
    """
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(
            links=[
                _link(url="https://www.youtube.com/@wakesurf/live", label="Day 2"),
                _link(url="https://www.youtube.com/watch?v=abc", label="Day 2"),
            ]
        ),
    )
    assert "watch?v=abc" in text
    assert "@wakesurf/live" not in text
    assert text.count("Day 2</a>") == 1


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


def test_one_url_reported_twice_is_one_place_to_watch():
    """An agent that finds the same broadcast two ways reports it twice."""
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(
            links=[
                _link(url="https://youtube.com/watch?v=abc", label="Finals"),
                _link(url="https://youtube.com/watch?v=abc", label="Finals day"),
            ]
        ),
    )
    assert text.count("watch?v=abc") == 1
    assert "part 1 of 2" not in text


@pytest.mark.parametrize("status", ["none_found", "unreachable"])
def test_a_check_with_nothing_to_say_falls_back_to_the_stored_row(status):
    """Unlike the retired stream notice, this post is worth sending regardless."""
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(stream_status=status),
        streams=[_stream(url="https://stored.example/stream")],
    )
    assert "stored.example" in text
    assert "Watch live" not in text


def test_the_stored_rows_start_time_stays_out_of_the_post_too():
    """The row's start time is as unreliable as the link's, and as unnecessary."""
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(stream_status="none_found"),
        streams=[
            _stream(
                url="https://stored.example/stream",
                starts_at="2026-08-22T17:00:00+00:00",
            )
        ],
    )
    assert "stored.example" in text
    assert "17:00" not in text


def test_a_stored_row_with_only_a_time_says_nothing():
    """A `scheduled` check knows the hour before it knows the link.

    The hour on its own used to be printed as "Stream starts 17:00 UTC". A post
    makes no claims about timing any more, so a row with no link behind it has
    nothing left to contribute and the section stays empty.
    """
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(stream_status="none_found"),
        streams=[_stream(url=None, starts_at="2026-08-22T17:00:00+00:00")],
    )
    assert "17:00" not in text
    assert "Stream starts" not in text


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
        ({"live_at": _at(17, 4).isoformat()}, _at(17, 10), "LIVE NOW"),
        (
            {"live_at": _at(17, 4).isoformat(), "ended_at": _at(19, 31).isoformat()},
            _at(20),
            "Finished",
        ),
    ],
)
def test_the_two_observed_phases_have_a_headline(overrides, now, needle):
    text = render_day(
        _running(),
        today=DAY,
        check=_check(links=[_link()]),
        streams=[_stream(starts_at=START.isoformat(), **overrides)],
        now=now,
    )
    assert needle in text


@pytest.mark.parametrize("now", [_at(9), _at(16, 30), _at(18), _at(23)])
def test_the_phases_nobody_watched_happen_get_no_headline(now):
    """`scheduled` and `starting_soon` are expectations, not observations.

    `phase_of` holds `starting_soon` once the published start is past, because a
    late broadcast and an unprobed one are the same thing from here - so any
    copy hung on it goes on being printed for as long as the broadcast is late.
    "Starts in an hour" sat over a post for four hours that way. The link says
    everything the post can stand behind.
    """
    text = render_day(
        _running(),
        today=DAY,
        check=_check(links=[_link()]),
        streams=[_stream(starts_at=START.isoformat())],
        now=now,
    )
    assert "watch?v=abc" in text
    for headline in render_mod.LIFECYCLE_HEADLINES.values():
        assert headline not in text


def test_no_phase_advertises_a_start_time():
    """Not under LIVE NOW, and not before it either."""
    for now, overrides in (
        (_at(9), {}),
        (_at(16, 30), {}),
        (_at(17, 10), {"live_at": _at(17, 4).isoformat()}),
    ):
        text = render_day(
            _running(),
            today=DAY,
            check=_check(links=[_link(starts_at=START.isoformat())]),
            streams=[_stream(starts_at=START.isoformat(), **overrides)],
            now=now,
        )
        assert "17:00" not in text
        assert "starts" not in text


def test_a_finished_broadcast_offers_the_replay():
    """A YouTube live URL becomes its own recording at the same address."""
    text = render_day(
        _running(),
        today=DAY,
        check=_check(links=[_link()]),
        streams=[_stream(ended_at=_at(19, 31).isoformat())],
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
        streams=[_stream(live_at=_at(17, 4).isoformat())],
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
        _running(), today=DAY, check=_check(links=[_link()]), streams=[stream], now=now
    )
    later = render_day(
        _running(),
        today=DAY,
        check=_check(links=[_link()]),
        streams=[stream],
        now=now + dt.timedelta(minutes=14),
    )
    assert content_hash(first) == content_hash(later)


def test_the_phases_the_probe_watched_move_the_hash():
    """The other half: a phase the probe observed must reach the refresher.

    Three bodies, not four. `scheduled` and `starting_soon` render identically -
    neither has a headline and neither prints a start time - so the crossing
    between them changes nothing a reader would see. `publish.update_day` writes
    the moved phase back to the row regardless, which is what stops the
    transition being re-detected on every tick forever.
    """
    def render(stream, now):
        return content_hash(
            render_day(
                _running(), today=DAY, check=_check(links=[_link()]), streams=[stream], now=now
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
    assert scheduled == soon
    assert len({scheduled, live, over}) == 3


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
# broadcasts as the feed dropped and restarted. The check reports all four, all
# four are stored, and all four are in the post - a viewer who joined after the
# feed cut out needs the part that came next, and only the first was ever
# reachable before.

#: The event those four parts actually belong to: 28-29 August, final day the
#: 29th. `_running()` is a different fixture on different dates, and dating the
#: parts inside a run they do not belong to is what the day filter exists to
#: catch.
def _final() -> dict:
    return _event(start_date="2026-08-28", end_date="2026-08-29")


FINAL_DAY = dt.date(2026, 8, 29)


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


def test_the_post_prints_every_part_of_todays_broadcast():
    """All four, in the order they went out.

    The post used to carry the first part alone, so a viewer who joined at 16:00
    - after the feed had cut out twice - was sent to a recording that ended at
    15:37 with six hours of final still to come.
    """
    text = render_day(
        _final(), today=FINAL_DAY, check=_check(links=_parts()), now=_noon(FINAL_DAY)
    )
    assert text.count("Part ") == 4
    assert text.index("Part 1") < text.index("Part 2") < text.index("Part 3")
    assert "gfUSrPRWGug" in text and "ELolgpfpTAw" in text


# --- which day a broadcast belongs to -------------------------------------
#
# The CWSA European Championship of 2026-08-30. Day 2's post carried day 1's
# video and called it live: the check reported both days' broadcasts, and
# `stream_link_order` prefers the earliest start, which across days is
# yesterday. Nothing was wrong with the ordering - it had simply never been
# asked which day it was ranking.

EURO_DAY_1 = "https://www.youtube.com/watch?v=R47XgXu6dK8"
EURO_DAY_2 = "https://www.youtube.com/watch?v=wne7D18ZqBg"


def _euro(**overrides) -> dict:
    return _event(
        name="CWSA European Championship",
        start_date="2026-08-29",
        end_date="2026-08-30",
        timezone="Europe/Belgrade",
        **overrides,
    )


def _both_days() -> list[dict]:
    """What the check handed back on the morning of day 2."""
    return [
        _link(
            url=EURO_DAY_2,
            label="2026 CWSA European Championship - Day 2",
            starts_at="2026-08-30T08:00:32+00:00",
        ),
        _link(
            url=EURO_DAY_1,
            label="2026 CWSA European Championship - Day 1",
            starts_at="2026-08-29T08:06:02+00:00",
        ),
    ]


def test_yesterdays_broadcast_is_filed_under_yesterday():
    """The reported bug, whole: day 2's post linked day 1 and said Watch live."""
    text = render_day(
        _euro(),
        today=dt.date(2026, 8, 30),
        check=_check(links=_both_days()),
        now=_noon(dt.date(2026, 8, 30)),
    )
    headline, _, archive = text.partition(render_mod.EARLIER_DAYS)

    assert EURO_DAY_2 in headline
    assert EURO_DAY_1 not in headline
    assert EURO_DAY_1 in archive
    assert "Day 1 — " in archive


def test_a_broadcast_titled_for_another_day_is_dated_by_its_title():
    """`starts_at` is null on most links the skill emits, so the title is the net."""
    text = render_day(
        _euro(),
        today=dt.date(2026, 8, 30),
        check=_check(
            links=[
                _link(url=EURO_DAY_1, label="… - Day 1", starts_at=None),
                _link(url=EURO_DAY_2, label="… - Day 2", starts_at=None),
            ]
        ),
        now=_noon(dt.date(2026, 8, 30)),
    )
    headline, _, archive = text.partition(render_mod.EARLIER_DAYS)
    assert EURO_DAY_2 in headline and EURO_DAY_1 not in headline
    assert EURO_DAY_1 in archive


def test_the_timestamp_beats_the_title_when_they_disagree():
    """SKILL.md's own tiebreak: the title is a day count, the timestamp a calendar."""
    text = render_day(
        _euro(),
        today=dt.date(2026, 8, 30),
        check=_check(
            links=[
                _link(
                    url=EURO_DAY_2,
                    label="… - Day 1",
                    starts_at="2026-08-30T08:00:00+00:00",
                )
            ]
        ),
    )
    assert render_mod.EARLIER_DAYS not in text
    assert EURO_DAY_2 in text


def _euro_day(link) -> dt.date | None:
    return render_mod.link_day(link, event=_euro(), zone=render_mod.zone_of(_euro()))


def test_a_links_own_day_number_dates_it_when_nothing_else_can():
    """The field the skill fills for a broadcast it knows the day of."""
    assert _euro_day(_link(label="Pro final", day_number=2)) == dt.date(2026, 8, 30)


def test_the_timestamp_beats_the_links_own_day_number():
    """Same tiebreak as the title: a timestamp is a calendar, a claim is not."""
    dated = _link(day_number=1, starts_at="2026-08-30T08:00:00+00:00")
    assert _euro_day(dated) == dt.date(2026, 8, 30)


def test_the_links_own_day_number_beats_a_contradicting_title():
    """A statement outranks a regex over the organiser's prose."""
    assert _euro_day(_link(label="… - Day 1", day_number=2)) == dt.date(2026, 8, 30)


@pytest.mark.parametrize("number", [0, 3, -1])
def test_a_day_number_outside_the_run_is_ignored(number):
    """It could only name a date `streams.record_check` would drop on the floor.

    Falling through to the title, and then to today, files the link somewhere a
    reader can at least see it.
    """
    assert _euro_day(_link(label="… - Day 1", day_number=number)) == dt.date(2026, 8, 29)
    assert _euro_day(_link(label="Finals", day_number=number)) is None


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("2026 CWSA European Championship - Day 1", 1),
        ("DAY 03", 3),
        ("Finals", None),
        ("Final Day", None),
        ("Mid-day session", None),
    ],
)
def test_only_an_explicit_day_number_is_read_out_of_a_title(label, expected):
    """A final day is a final day; only `Day N` is a day number.

    This is the one place the pipeline reads agent prose for meaning, so it reads
    as little as it can get away with.
    """
    assert render_mod.labelled_day(_link(label=label)) == expected


def test_a_venue_evening_start_belongs_to_the_day_at_the_venue():
    """19:00 in America/Chicago is midnight UTC. Dated in UTC this is tomorrow's."""
    text = render_day(
        _event(start_date="2026-08-28", end_date="2026-08-29", timezone="America/Chicago"),
        today=dt.date(2026, 8, 29),
        check=_check(
            links=[_link(url="https://x.example/final", starts_at="2026-08-30T01:00:00+00:00")]
        ),
    )
    assert render_mod.EARLIER_DAYS not in text
    assert "x.example/final" in text


def test_a_venue_morning_start_is_not_yesterdays_broadcast():
    """08:00 in Asia/Tokyo is the previous evening UTC."""
    heat = _link(url="https://x.example/heat", starts_at="2026-08-29T23:00:00+00:00")
    event = _event(start_date="2026-08-29", end_date="2026-08-30", timezone="Asia/Tokyo")

    today = render_day(event, today=dt.date(2026, 8, 30), check=_check(links=[heat]))
    assert render_mod.EARLIER_DAYS not in today
    assert "x.example/heat" in today

    yesterday = render_day(event, today=dt.date(2026, 8, 29), check=_check(links=[heat]))
    assert "x.example/heat" not in yesterday


def test_an_event_with_no_timezone_dates_its_links_in_utc():
    """Most stored rows predate the column, so this is the common path."""
    assert render_mod.zone_of(_event()) is dt.timezone.utc
    assert render_mod.zone_of(_event(timezone="Nowhere/Atlantis")) is dt.timezone.utc


def test_a_link_that_cannot_be_dated_is_todays():
    """A `/@handle/live` alias has no time and no day, and it is the common find."""
    text = render_day(
        _euro(),
        today=dt.date(2026, 8, 30),
        check=_check(links=[_link(url="https://www.youtube.com/@wakesurf/live")]),
        now=_noon(dt.date(2026, 8, 30)),
    )
    assert "@wakesurf/live" in text
    assert render_mod.EARLIER_DAYS not in text


def test_a_confirmed_check_with_no_stream_for_today_shows_nothing_for_today():
    """All it has left for today is a channel, and a channel is not a stream.

    Day 1's broadcast is dated to day 1 and goes to the archive; the channel is
    not dated to anything and is not printed at all. What is left for day 2 is
    no section - which is the honest shape, because nobody has found day 2's
    stream.
    """
    text = render_day(
        _euro(),
        today=dt.date(2026, 8, 30),
        check=_check(
            links=[
                _link(url=EURO_DAY_1, label="… - Day 1", starts_at="2026-08-29T08:06:02+00:00"),
                _link(url="https://www.youtube.com/@wakesurf", kind="channel", label="CWSA"),
            ]
        ),
        now=_noon(dt.date(2026, 8, 30)),
    )
    assert "@wakesurf" not in text
    assert "May be streamed" not in text
    assert "Watch live" not in text
    # Day 1's own broadcast is still reachable, one section down.
    assert EURO_DAY_1 in text.split(render_mod.EARLIER_DAYS)[1]


def test_a_likely_check_prints_nothing_at_all():
    """It has no stream link by definition, and a channel does not stand in.

    `likely` means nothing was found about *this* event - only that the
    organizer streams comparable ones. The post used to say "May be streamed"
    over the organizer's channel, which asks a reader to go and look for
    themselves. A post carries somewhere to watch this competition today or it
    carries nothing.
    """
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(
            stream_status="likely",
            links=[
                _link(url="https://www.youtube.com/@wakesurf", kind="channel", label="CWSA")
            ],
        ),
    )
    assert "@wakesurf" not in text
    assert "May be streamed" not in text
    assert "▶️" in text  # the day counter survives; nothing else was added
    assert text.rstrip().endswith("National · Some Club")


def test_a_channel_never_joins_the_stream_it_sits_beside():
    """The reported bug: two working video links with two channels stapled under.

    `_stream_links` appended every `channel` and `announcement` link the check
    reported, on the theory that they were worth having when the stream was thin
    - but it never tested for thin. The Chinese Taipei day-3 post carried
    @vlsports and @sisihahawakeschool beneath two links that needed no help.
    """
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(
            links=[
                _link(url="https://youtube.com/watch?v=abc", label="Afternoon"),
                _link(url="https://youtube.com/watch?v=def", label="Morning"),
                _link(url="https://www.youtube.com/@vlsports", kind="channel", label="緯來體育台"),
                _link(
                    url="https://www.youtube.com/@sisihaha",
                    kind="announcement",
                    label="Sisi Haha",
                ),
            ]
        ),
    )
    assert "watch?v=abc" in text
    assert "watch?v=def" in text
    assert "@vlsports" not in text
    assert "@sisihaha" not in text
    # Neither link states an hour, so nothing here knows which came first. The
    # post that went out numbered them anyway and got it backwards.
    assert "part" not in text


def test_a_later_day_stays_out_of_todays_post():
    """Day 2's broadcast is scheduled while day 1 is on air. It is tomorrow's."""
    text = render_day(
        _euro(), today=dt.date(2026, 8, 29), check=_check(links=_both_days())
    )
    assert EURO_DAY_1 in text
    assert EURO_DAY_2 not in text


# --- the archive of days already run --------------------------------------


def _row(day: str, url: str, **overrides) -> dict:
    record = {
        "day_number": 1,
        "stream_day": day,
        "url": url,
        "starts_at": None,
        "live_at": None,
        "ended_at": None,
    }
    record.update(overrides)
    return record


def test_the_days_already_run_stay_in_the_post_as_replays():
    """Stored rows are the only place they survive: the check file is overwritten."""
    text = render_day(
        _euro(),
        today=dt.date(2026, 8, 30),
        check=_check(links=[_both_days()[0]]),
        streams=[_row("2026-08-29", EURO_DAY_1)],
    )
    assert render_mod.EARLIER_DAYS in text
    assert "Day 1 — " in text and EURO_DAY_1 in text


def test_a_past_day_in_several_parts_is_one_line_with_every_part_on_it():
    """One line, because this is the archive - and every part still reachable."""
    text = render_day(
        _event(start_date="2026-08-28", end_date="2026-08-29"),
        today=dt.date(2026, 8, 29),
        streams=[
            _row("2026-08-28", "https://x.example/p1", starts_at="2026-08-28T14:43:00+00:00"),
            _row("2026-08-28", "https://x.example/p2", starts_at="2026-08-28T15:43:00+00:00"),
        ],
    )
    archive = text.split(render_mod.EARLIER_DAYS)[1]
    assert archive.count("▶️") == 1
    assert "part 1" in archive and "part 2" in archive
    assert archive.index("p1") < archive.index("p2")


def test_a_long_run_gives_up_its_parts_before_it_overruns():
    """First concession: every past day drops to its opening broadcast."""
    from wsnotifier.telegram import message_length

    event = _event(start_date="2026-08-01", end_date="2026-08-31", name="Long Run")
    streams = [
        _row(f"2026-08-{day:02d}", f"https://x.example/{day}-{part}")
        for day in range(1, 31)
        for part in range(6)
    ]
    text = render_day(event, today=dt.date(2026, 8, 31), streams=streams)

    assert message_length(text) <= 4096
    assert "part 2" not in text
    assert text.count("replay") == 30


def test_the_oldest_days_give_way_before_the_post_overruns():
    """Last concession, and nothing is dropped silently: the count says how many."""
    from wsnotifier.telegram import message_length

    event = _event(start_date="2026-08-01", end_date="2026-08-31", name="Long Run")
    streams = [
        _row(f"2026-08-{day:02d}", "https://x.example/" + f"{day}" * 60)
        for day in range(1, 31)
    ]
    text = render_day(event, today=dt.date(2026, 8, 31), streams=streams)

    assert message_length(text) <= 4096
    assert "earlier day" in text
    # The heading survives every concession the ladder makes, and with it the
    # link to the source page - which is the whole of what the foot of the post
    # used to carry.
    assert '<a href="https://example.org/test-cup"><b>Long Run</b></a>' in text


# --- the phase of a day in several parts ----------------------------------


def test_a_day_is_live_while_any_of_its_parts_is():
    """The regression: part 1 ended at 15:37 with three hours of final to come."""
    rows = [
        _row("2026-08-29", "https://x/1", live_at="2026-08-29T14:43:00+00:00",
             ended_at="2026-08-29T15:37:00+00:00"),
        _row("2026-08-29", "https://x/2", live_at="2026-08-29T16:23:00+00:00"),
    ]
    assert render_mod.phase_of_day(rows) == render_mod.PHASE_LIVE


def test_a_day_ends_only_when_every_part_has():
    rows = [
        _row("2026-08-29", "https://x/1", live_at="2026-08-29T14:43:00+00:00",
             ended_at="2026-08-29T15:37:00+00:00"),
        _row("2026-08-29", "https://x/2", live_at="2026-08-29T20:00:00+00:00",
             ended_at="2026-08-29T22:51:00+00:00"),
    ]
    assert render_mod.phase_of_day(rows) == render_mod.PHASE_FINISHED


def test_a_part_nobody_has_probed_does_not_end_the_day():
    rows = [
        _row("2026-08-29", "https://x/1", ended_at="2026-08-29T15:37:00+00:00"),
        _row("2026-08-29", "https://x/2"),
    ]
    assert render_mod.phase_of_day(rows) != render_mod.PHASE_FINISHED


def test_a_day_with_no_rows_is_scheduled():
    assert render_mod.phase_of_day([]) == render_mod.PHASE_SCHEDULED
    assert render_mod.phase_of_day([None]) == render_mod.PHASE_SCHEDULED


# --- several broadcasts on one day, while the day is running --------------
#
# Four links carrying the same video title - which is what a restarted feed
# produces, because YouTube titles every part alike - told a reader nothing about
# which one to open. Each part is labelled from its own stored row now.

PART_DAY = dt.date(2026, 8, 29)


def _part_event() -> dict:
    return _event(start_date="2026-08-28", end_date="2026-08-29")


def _part_link(video_id: str, starts: str) -> dict:
    return _link(
        url=f"https://www.youtube.com/watch?v={video_id}",
        label="LIVE: 2026 CWSA North American Championship",
        starts_at=f"2026-08-29T{starts}:00+00:00",
    )


def _part_row(video_id: str, starts: str, ended: str | None = None) -> dict:
    return {
        "day_number": 2,
        "stream_day": "2026-08-29",
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "starts_at": f"2026-08-29T{starts}:00+00:00",
        "live_at": f"2026-08-29T{starts}:00+00:00",
        "ended_at": f"2026-08-29T{ended}:00+00:00" if ended else None,
    }


FOUR_PARTS = [
    _part_link("gfUSrPRWGug", "14:43"),
    _part_link("ON-rIqwuMYo", "15:43"),
    _part_link("vIOAf5-dbwQ", "16:23"),
    _part_link("ELolgpfpTAw", "20:00"),
]


def test_the_parts_of_a_running_day_are_numbered():
    """Otherwise they are four identical lines and a guess about which to open."""
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(links=FOUR_PARTS),
        streams=[_part_row("vIOAf5-dbwQ", "16:23")],
        now=dt.datetime(2026, 8, 29, 17, 0, tzinfo=dt.timezone.utc),
    )
    for number in (1, 2, 3, 4):
        assert f"part {number} of 4" in text


def test_a_single_broadcast_is_not_numbered():
    """"part 1 of 1" reads like a counter that lost its second half."""
    text = render_day(
        _part_event(), today=PART_DAY, check=_check(links=[FOUR_PARTS[0]])
    )
    assert "part 1" not in text


def test_each_part_is_labelled_from_its_own_row_not_the_days():
    """Part 1 ended at 15:37; part 3 is on air. The day is live, they are not alike."""
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(links=FOUR_PARTS),
        streams=[
            _part_row("gfUSrPRWGug", "14:43", "15:37"),
            _part_row("ON-rIqwuMYo", "15:43", "16:02"),
            _part_row("vIOAf5-dbwQ", "16:23"),
        ],
        now=dt.datetime(2026, 8, 29, 17, 0, tzinfo=dt.timezone.utc),
    )
    lines = {
        line.split("part ")[1][0]: line
        for line in text.splitlines()
        if " — part " in line
    }
    assert render_mod.FINISHED_LINK_LABEL in lines["1"]
    assert render_mod.FINISHED_LINK_LABEL in lines["2"]
    assert render_mod.FINISHED_LINK_LABEL not in lines["3"]
    assert "LIVE NOW" in text


def test_a_part_that_has_not_started_is_not_offered_as_a_replay():
    """Part 4 is due at 20:00. Inheriting the day's phase would have buried that.

    Nothing on the line says when it starts any more, so what is left to get
    wrong is the label: a part that has not begun must not be called a replay
    because its neighbours are over.
    """
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(links=FOUR_PARTS),
        streams=[_part_row("vIOAf5-dbwQ", "16:23")],
        now=dt.datetime(2026, 8, 29, 17, 0, tzinfo=dt.timezone.utc),
    )
    fourth = next(line for line in text.splitlines() if "part 4 of 4" in line)
    assert render_mod.FINISHED_LINK_LABEL not in fourth
    assert "20:00" not in text


def test_a_day_that_is_over_offers_every_part_as_a_replay():
    """Mid-run on purpose: the last day of a run is the final post's business.

    A three-day fixture, so 29 August is day 2 with a day still to come. On the
    *last* day these same four ended parts make `run_is_over` true and the post
    becomes `render_final` - which is right, and is
    `test_the_final_day_in_parts_is_one_line_of_the_archive` below.
    """
    text = render_day(
        _event(start_date="2026-08-28", end_date="2026-08-30"),
        today=PART_DAY,
        check=_check(links=FOUR_PARTS),
        streams=[
            _part_row("gfUSrPRWGug", "14:43", "15:37"),
            _part_row("ON-rIqwuMYo", "15:43", "16:02"),
            _part_row("vIOAf5-dbwQ", "16:23", "19:59"),
            _part_row("ELolgpfpTAw", "20:00", "22:51"),
        ],
        now=dt.datetime(2026, 8, 29, 23, 30, tzinfo=dt.timezone.utc),
    )
    assert "Finished" in text
    assert text.count(render_mod.FINISHED_LINK_LABEL) == 4
    assert "starts" not in text


# --- a day carried in two places at once ----------------------------------
#
# The other case the check is told to report, and the one the part numbering
# got wrong: "A day on YouTube and mirrored on Facebook is two links; a feed
# that dropped and restarted is four" (collector-brief.md). Nothing stored says
# which, so it is read off the clock - parts follow one another, mirrors run
# together - and a start nobody knows proves nothing and stays a part.


def _mirror(host: str, video: str, starts: str | None, platform: str) -> dict:
    return _link(
        url=f"https://{host}/{video}",
        platform=platform,
        label="Finals",
        starts_at=f"2026-08-29T{starts}:00+00:00" if starts else None,
    )


def test_a_day_mirrored_on_another_platform_is_not_a_day_in_two_parts():
    """Two starts a minute apart are one start. `part 2 of 2` would be a lie."""
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _mirror("www.youtube.com", "watch?v=main", "14:43", "youtube"),
                _mirror("www.facebook.com", "org/videos/1", "14:44", "facebook"),
            ]
        ),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    assert "part 1 of 2" not in text
    assert "part" not in text
    assert '(also on <a href="https://www.facebook.com/org/videos/1">Facebook</a>)' in text


def test_a_mirror_hangs_off_the_first_line_and_not_a_line_of_its_own():
    """It is another way into the same day, not another thing to watch."""
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _mirror("www.youtube.com", "watch?v=main", "14:43", "youtube"),
                _mirror("www.twitch.tv", "org", "14:43", "twitch"),
            ]
        ),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    # The day counter opens with the same arrow, so the stream lines are the
    # ones carrying a link.
    streams = [
        line
        for line in text.splitlines()
        if line.startswith("▶️ ") and "<a href" in line
    ]
    assert len(streams) == 1
    assert streams[0].endswith('(also on <a href="https://www.twitch.tv/org">Twitch</a>)')


def test_parts_an_hour_apart_are_still_parts():
    """The CWSA restarts, which is the case the numbering was built for.

    Forty minutes at the closest, and none of them overlaps its neighbour, so
    the whole day is one feed and the four lines keep their numbers.
    """
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(links=FOUR_PARTS),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    for number in (1, 2, 3, 4):
        assert f"part {number} of 4" in text
    assert "also on" not in text


def test_a_day_whose_broadcasts_carry_no_time_keeps_its_links_but_not_its_numbers():
    """The undecidable case, and the one most mornings actually land in.

    A `/@handle/live` alias has no time on it and the probe has stamped nothing
    at 07:02. An unknown start proves nothing in either direction, and the two
    directions are answered differently. Guessing "mirror" would print one link
    and fold the rest of the day's coverage into a parenthesis, so both links
    stay. But guessing an order would say which of them to watch first, and
    there is nothing here that knows, so neither is numbered.
    """
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _mirror("www.youtube.com", "watch?v=one", None, "youtube"),
                _mirror("www.facebook.com", "org/videos/1", None, "facebook"),
            ]
        ),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    assert "watch?v=one" in text
    assert "org/videos/1" in text
    assert "part" not in text
    assert "also on" not in text


def test_half_a_days_times_is_not_enough_to_number_it():
    """The reported bug, in the shape production actually produced it.

    Chinese Taipei day 3 went out as two YouTube videos, the morning session and
    the afternoon one, and the check had given only the afternoon an hour.
    `stream_link_order` sends an unknown start to the back, so "earliest first"
    became "the timed one first" and the post numbered the afternoon part 1.

    One hour is not an order. Two are.
    """
    morning = _link(url="https://www.youtube.com/watch?v=morning", label="Morning")
    afternoon = _part_link("afternoon", "14:43")

    partial = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(links=[afternoon, morning]),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    assert "watch?v=morning" in partial
    assert "watch?v=afternoon" in partial
    assert "part" not in partial

    both = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(links=[afternoon, _part_link("morning", "07:15")]),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    first = next(line for line in both.splitlines() if "part 1 of 2" in line)
    assert "watch?v=morning" in first
    assert "part 2 of 2" in both


def test_the_hour_the_row_learned_orders_the_day_the_check_could_not():
    """Half the fix is worthless without the other half, and this is the seam.

    The check gave the afternoon an hour and the morning none, so the bucket
    reached `_stream_links` in that order - `links_by_day` sorts as it fills,
    before any stored row is in reach. Then `live-state` probed the morning and
    the row learned 07:15. Reading the row for *whether* to number and not for
    *what* to number turned the numbering back on over the old order, and the
    post said `part 1 of 2` over the afternoon exactly as before.
    """
    morning = "https://www.youtube.com/watch?v=morning"
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _part_link("afternoon", "14:43"),
                _link(url=morning, label="Morning"),
            ]
        ),
        streams=[
            _stored_row("https://www.youtube.com/watch?v=afternoon", "14:43"),
            # On air at 07:15 as scheduled. Without that stamp this row is a
            # broadcast four hours past its hour that nothing ever saw start,
            # which is a no-show and drops out of the post entirely
            # (`render.is_missed`) - a different bug from the one under test.
            _stored_row(morning, "07:15", live="07:15"),
        ],
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    first = next(line for line in text.splitlines() if "part 1 of 2" in line)
    assert morning in first
    assert "part 2 of 2" in text


def test_a_mirror_that_joined_late_is_still_a_mirror():
    """Proof of the second kind: it started before the main feed had ended.

    Only the stored rows know that - a link carries when a broadcast was due,
    the row carries when it started and stopped - so this is the reading that
    gets better once `live-state` has been round.
    """
    rows = [
        {
            "day_number": 2,
            "stream_day": "2026-08-29",
            "url": "https://www.youtube.com/watch?v=main",
            "starts_at": "2026-08-29T14:43:00+00:00",
            "live_at": "2026-08-29T14:43:00+00:00",
            "ended_at": "2026-08-29T22:51:00+00:00",
        },
        {
            "day_number": 2,
            "stream_day": "2026-08-29",
            "url": "https://www.facebook.com/org/videos/1",
            "starts_at": "2026-08-29T16:10:00+00:00",
            "live_at": "2026-08-29T16:10:00+00:00",
            "ended_at": None,
        },
    ]
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _mirror("www.youtube.com", "watch?v=main", "14:43", "youtube"),
                _mirror("www.facebook.com", "org/videos/1", "16:10", "facebook"),
            ]
        ),
        streams=rows,
        now=dt.datetime(2026, 8, 29, 17, tzinfo=dt.timezone.utc),
    )
    assert "part" not in text
    assert "also on <a" in text


def test_a_mirror_is_named_by_the_platform_the_check_reported():
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _mirror("www.youtube.com", "watch?v=main", "14:43", "youtube"),
                _mirror("vk.com", "video-1", "14:43", "vk"),
            ]
        ),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    assert "(also on <a" in text and ">VK</a>)" in text


def test_a_platform_the_vocabulary_has_no_name_for_is_named_by_its_host():
    """"also on other" tells a reader nothing; the host tells them where."""
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _mirror("www.youtube.com", "watch?v=main", "14:43", "youtube"),
                _mirror("live.iwwf.sport", "na-2026", "14:43", "other"),
            ]
        ),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    assert ">live.iwwf.sport</a>)" in text


def test_two_mirrors_on_one_platform_are_numbered_apart():
    """Otherwise a reader cannot tell which of two "Facebook"s they opened."""
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _mirror("www.youtube.com", "watch?v=main", "14:43", "youtube"),
                _mirror("www.facebook.com", "one/videos/1", "14:43", "facebook"),
                _mirror("www.facebook.com", "two/videos/2", "14:43", "facebook"),
            ]
        ),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    assert ">Facebook</a>" in text
    assert ">Facebook 2</a>" in text


def test_a_mirror_on_the_days_own_platform_is_numbered_and_not_named():
    """`(also on YouTube, YouTube 2)` names the platform the reader is on.

    The 2026 Chinese Taipei run: ten broadcasts across three days, every one of
    them on one YouTube channel. Naming the platform there offers no choice, so
    the mirrors are numbered as ways in instead.
    """
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _mirror("www.youtube.com", "watch?v=main", "14:43", "youtube"),
                _mirror("www.youtube.com", "watch?v=two", "14:43", "youtube"),
                _mirror("www.youtube.com", "watch?v=three", "14:43", "youtube"),
            ]
        ),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    assert ">feed 2</a>" in text
    assert ">feed 3</a>" in text
    assert "YouTube" not in text
    # Nothing is being named, so nothing is being sent anywhere.
    assert "(also: " in text
    assert "also on" not in text


def test_a_day_carried_both_ways_names_one_mirror_and_numbers_the_other():
    """The counter runs over every mirror, so the number stays the way in."""
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _mirror("www.youtube.com", "watch?v=main", "14:43", "youtube"),
                _mirror("www.facebook.com", "org/videos/1", "14:43", "facebook"),
                _mirror("www.youtube.com", "watch?v=three", "14:43", "youtube"),
            ]
        ),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    # Facebook is somewhere to be sent; the second YouTube feed is not.
    assert ">Facebook</a>" in text
    assert ">feed 3</a>" in text
    assert "also on" in text
    assert ">YouTube" not in text


def test_the_parenthesis_does_not_run_away_with_the_line():
    """A day found on six platforms still only needs somewhere to watch it."""
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(
            links=[
                _mirror("www.youtube.com", "watch?v=main", "14:43", "youtube"),
                _mirror("www.facebook.com", "org/videos/1", "14:43", "facebook"),
                _mirror("www.twitch.tv", "org", "14:43", "twitch"),
                _mirror("www.tiktok.com", "@org/video/1", "14:43", "tiktok"),
                _mirror("vk.com", "video-1", "14:43", "vk"),
            ]
        ),
        now=dt.datetime(2026, 8, 29, 12, tzinfo=dt.timezone.utc),
    )
    assert text.count("also on") == 1
    assert ">VK</a>" not in text


def _stored_row(
    url: str, starts: str | None, ended: str | None = None, live: str | None = None
) -> dict:
    """One stored broadcast. `live` is the hour the probe first saw it on air.

    Null by default, which is a broadcast nothing has caught in the act - and,
    once it is far enough past its own start, one that never went out at all
    (`render.is_missed`). A test describing a broadcast that really ran has to
    say so.
    """
    return {
        "day_number": 2,
        "stream_day": "2026-08-29",
        "url": url,
        "starts_at": f"2026-08-29T{starts}:00+00:00" if starts else None,
        "live_at": f"2026-08-29T{live}:00+00:00" if live else None,
        "ended_at": f"2026-08-29T{ended}:00+00:00" if ended else None,
    }


def test_the_stored_rows_are_shaped_like_the_checks_answer():
    """The two describe the same day and a reader cannot tell them apart.

    Four rows on one day used to be four identical `Live stream` lines with
    nothing to choose between them - and until the morning check lands, the rows
    are all the post has.
    """
    text = render_day(
        _part_event(),
        today=PART_DAY,
        streams=[
            _stored_row("https://www.youtube.com/watch?v=one", "14:43"),
            _stored_row("https://www.youtube.com/watch?v=two", "15:43"),
            _stored_row("https://www.facebook.com/org/videos/1", "14:45"),
        ],
        now=dt.datetime(2026, 8, 29, 14, tzinfo=dt.timezone.utc),
    )
    assert "part 1 of 2" in text
    assert "part 2 of 2" in text
    assert "part 3" not in text
    assert '(also on <a href="https://www.facebook.com/org/videos/1">Facebook</a>)' in text


def test_the_stored_rows_number_a_same_platform_mirror_the_way_the_check_does():
    """A stored row carries a URL and an hour, which is enough to compare hosts.

    `platform_of` reads the row's host where the check's `platform` is absent,
    so the day the operator sees off the rows names as little as the day they
    would have seen off the check.
    """
    text = render_day(
        _part_event(),
        today=PART_DAY,
        streams=[
            _stored_row("https://www.youtube.com/watch?v=one", "14:43"),
            _stored_row("https://www.youtube.com/watch?v=two", "15:43"),
            _stored_row("https://www.youtube.com/watch?v=three", "14:45"),
        ],
        now=dt.datetime(2026, 8, 29, 14, tzinfo=dt.timezone.utc),
    )
    assert "part 1 of 2" in text
    assert "part 2 of 2" in text
    assert '(also: <a href="https://www.youtube.com/watch?v=three">feed 2</a>)' in text
    assert "YouTube" not in text


def test_a_stored_row_with_no_hour_costs_the_day_its_numbers_too():
    """The rule is the day's, not the check's, so both paths obey it alike.

    A reader cannot tell which of the two produced the post in front of them,
    and a day numbered off the rows and unnumbered off the check would be two
    posts about the same broadcasts.
    """
    text = render_day(
        _part_event(),
        today=PART_DAY,
        streams=[
            _stored_row("https://www.youtube.com/watch?v=one", "14:43"),
            _stored_row("https://www.youtube.com/watch?v=two", None),
        ],
        now=dt.datetime(2026, 8, 29, 14, tzinfo=dt.timezone.utc),
    )
    assert "watch?v=one" in text
    assert "watch?v=two" in text
    assert "part" not in text


def test_a_placeholder_row_contributes_no_line_at_all():
    """An hour with no link behind it is not a part of anything, and not a link.

    It used to go last, as "Stream starts 20:00 UTC". With no timing copy left
    in a post it has nothing to say, so the day reads as the one broadcast it
    actually has - and is not numbered "part 1 of 2" against a phantom.
    """
    text = render_day(
        _part_event(),
        today=PART_DAY,
        streams=[
            _stored_row(None, "20:00"),
            _stored_row("https://www.youtube.com/watch?v=one", "14:43"),
        ],
        now=dt.datetime(2026, 8, 29, 14, tzinfo=dt.timezone.utc),
    )
    assert "part" not in text
    assert "20:00" not in text
    assert text.rstrip().endswith(
        '<a href="https://www.youtube.com/watch?v=one">Live stream</a>'
    )


def test_a_past_day_carried_in_two_places_does_not_read_as_two_parts():
    """The archive has the same defect one section down, and the same fix.

    A stored row carries no platform - `record_check` keeps the URL and the hour
    and throws the rest away - so the name comes off the host.
    """
    event = _event(start_date="2026-08-28", end_date="2026-08-30")
    rows = [
        {
            "day_number": 1,
            "stream_day": "2026-08-28",
            "url": "https://www.youtube.com/watch?v=one",
            "starts_at": "2026-08-28T14:00:00+00:00",
            "live_at": "2026-08-28T14:00:00+00:00",
            "ended_at": "2026-08-28T20:00:00+00:00",
        },
        {
            "day_number": 1,
            "stream_day": "2026-08-28",
            "url": "https://www.facebook.com/org/videos/1",
            "starts_at": "2026-08-28T14:02:00+00:00",
            "live_at": "2026-08-28T14:02:00+00:00",
            "ended_at": "2026-08-28T20:00:00+00:00",
        },
    ]
    text = render_day(event, today=dt.date(2026, 8, 29), streams=rows)
    assert "part 1" not in text
    assert '>replay</a> (also on <a href="https://www.facebook.com/org/videos/1">Facebook</a>)' in text


def test_a_past_day_in_parts_hangs_its_mirror_off_the_first_part():
    """One line for the day, and the parenthesis still belongs to its first link.

    At the end of the line - where this used to put it - `part 1, part 2 (also
    …)` reads as a claim about part 2, and a numbered feed reads as a third
    part, which is what the whole section refuses to say.
    """
    event = _event(start_date="2026-08-28", end_date="2026-08-30")
    day = "2026-08-28"
    rows = [
        # Two parts: the feed dropped at 17:00 and came back.
        {
            "day_number": 1,
            "stream_day": day,
            "url": "https://www.youtube.com/watch?v=one",
            "starts_at": f"{day}T14:00:00+00:00",
            "live_at": f"{day}T14:00:00+00:00",
            "ended_at": f"{day}T17:00:00+00:00",
        },
        {
            "day_number": 1,
            "stream_day": day,
            "url": "https://www.youtube.com/watch?v=two",
            "starts_at": f"{day}T17:30:00+00:00",
            "live_at": f"{day}T17:30:00+00:00",
            "ended_at": f"{day}T20:00:00+00:00",
        },
        # And a mirror of the first, two minutes behind it.
        {
            "day_number": 1,
            "stream_day": day,
            "url": "https://www.youtube.com/watch?v=three",
            "starts_at": f"{day}T14:02:00+00:00",
            "live_at": f"{day}T14:02:00+00:00",
            "ended_at": f"{day}T20:00:00+00:00",
        },
    ]
    text = render_day(event, today=dt.date(2026, 8, 29), streams=rows)
    archive = [line for line in text.splitlines() if "part 1" in line][0]
    assert archive.index("part 1") < archive.index("also:") < archive.index("part 2")
    # All three are on one channel, so the mirror is a way in and not a place.
    assert ">feed 2</a>" in archive
    assert "YouTube" not in archive


# --- the final version, once the run is over ------------------------------
#
# The end of the one message's life. `render_day` moved it through the run - the
# counter, today's broadcast in the headline, the days already gone underneath -
# and once the competition is over none of those three is what a reader wants. It
# becomes a record of the run: every day of it, in order, with what survives to
# watch back.


#: Inside `_running()`'s run, and the whole point of it: the post cannot go final
#: for a reader who has not reached the last day yet.
MID_RUN = _noon(dt.date(2026, 8, 22))

#: The last day of `_running()`, and the morning after it.
LAST_DAY = dt.date(2026, 8, 23)
EVENING = dt.datetime(2026, 8, 23, 20, 0, tzinfo=dt.timezone.utc)
NEXT_MORNING = dt.datetime(2026, 8, 24, 7, 0, tzinfo=dt.timezone.utc)


def _closed(day: str, url: str, **overrides) -> dict:
    """A stored row for a broadcast that went out and is over."""
    return _row(
        day,
        url,
        starts_at=f"{day}T10:00:00+00:00",
        live_at=f"{day}T10:05:00+00:00",
        ended_at=f"{day}T18:00:00+00:00",
        **overrides,
    )


def _finished_run(**overrides) -> str:
    """`_running()`, on its last evening, with all three days broadcast."""
    return render_day(
        _running(),
        today=LAST_DAY,
        streams=[
            _closed("2026-08-21", "https://youtu.be/one"),
            _closed("2026-08-22", "https://youtu.be/two"),
            _closed("2026-08-23", "https://youtu.be/three"),
        ],
        now=EVENING,
        **overrides,
    )


def test_every_day_of_the_run_is_listed_with_its_replay():
    text = _finished_run()
    archive = text.split(render_mod.ALL_DAYS)[1]
    assert archive.index("Day 1") < archive.index("Day 2") < archive.index("Day 3")
    for url in ("one", "two", "three"):
        assert f"https://youtu.be/{url}" in archive


def test_the_final_day_is_in_the_list_rather_than_in_a_headline():
    """The whole difference from `EARLIER_DAYS`: nothing is earlier any more."""
    text = _finished_run()
    assert render_mod.EARLIER_DAYS not in text
    assert "https://youtu.be/three" in text.split(render_mod.ALL_DAYS)[1]


def test_the_day_counter_and_every_stream_headline_are_gone():
    """All three are claims about today, and a finished competition has none."""
    text = _finished_run(check=_check(links=[_link()]))
    assert "🏁 Finished — 3 days" in text
    assert "Day 3 of 3" not in text
    for headline in render_mod.LIFECYCLE_HEADLINES.values():
        assert headline not in text


def test_the_description_survives_into_the_final_post():
    """Somebody opening it from a search in December still needs to know what it was."""
    text = render_day(
        _running(categories=["Open"], participants_url="https://example.org/start"),
        today=LAST_DAY,
        streams=[_closed("2026-08-23", "https://youtu.be/three")],
        now=EVENING,
    )
    assert "21–23 Aug 2026" in text
    assert "Poland, Gdynia" in text
    assert "Open" not in text
    assert "Start list" in text
    assert "https://example.org/test-cup" in text


def test_a_day_nobody_streamed_is_listed_as_such():
    """A reader counting three days and finding two lines cannot tell why."""
    text = render_day(
        _running(),
        today=LAST_DAY,
        streams=[
            _closed("2026-08-21", "https://youtu.be/one"),
            _closed("2026-08-23", "https://youtu.be/three"),
        ],
        now=EVENING,
    )
    archive = text.split(render_mod.ALL_DAYS)[1]
    assert f"Day 2 — {render_mod.NO_STREAM}" in archive
    assert archive.count("▶️") == 3


def test_an_event_nobody_streamed_at_all_still_goes_final():
    """Otherwise it says "May be streamed" about a competition that is over."""
    text = render_day(
        _running(),
        today=LAST_DAY,
        check=_check(stream_status="likely", links=[_link(kind="channel")]),
        streams=[],
        now=NEXT_MORNING,
    )
    assert "🏁 Finished — 3 days" in text
    assert "May be streamed" not in text
    assert render_mod.ALL_DAYS not in text
    assert render_mod.NO_STREAM not in text


def test_a_broadcast_still_open_keeps_the_post_running():
    """It may yet come back on air, and the archive would be a lie about it."""
    text = render_day(
        _running(),
        today=LAST_DAY,
        streams=[
            _closed("2026-08-21", "https://youtu.be/one"),
            _row("2026-08-23", "https://youtu.be/three", live_at="2026-08-23T10:00:00+00:00"),
        ],
        now=EVENING,
    )
    assert "Day 3 of 3" in text
    assert render_mod.ALL_DAYS not in text


def test_a_last_day_with_no_stream_of_its_own_waits_for_the_calendar():
    """Day 3's streams ending is the trigger, and day 3 has none.

    Without the second half of `run_is_over` this reads "Finished" at breakfast
    on the final day, while the competition is still on the water.
    """
    streams = [_closed("2026-08-21", "https://youtu.be/one")]
    morning = render_day(
        _running(), today=LAST_DAY, streams=streams,
        now=dt.datetime(2026, 8, 23, 6, 0, tzinfo=dt.timezone.utc),
    )
    assert "Day 3 of 3" in morning

    after = render_day(_running(), today=LAST_DAY, streams=streams, now=NEXT_MORNING)
    assert "🏁 Finished — 3 days" in after


def test_a_reader_still_inside_the_run_gets_the_running_post():
    """`--day 2026-08-22` on a finished event is a re-render of day 2, not of the end."""
    text = render_day(
        _running(),
        today=dt.date(2026, 8, 22),
        streams=[
            _closed("2026-08-21", "https://youtu.be/one"),
            _closed("2026-08-22", "https://youtu.be/two"),
            _closed("2026-08-23", "https://youtu.be/three"),
        ],
        now=NEXT_MORNING,
    )
    assert "Day 2 of 3" in text
    assert render_mod.EARLIER_DAYS in text


def test_an_undated_event_never_goes_final():
    """There is no last day to be past, and freezing a post on a guess is worse."""
    assert not render_mod.run_is_over(
        _event(start_date=None, end_date=None), today=LAST_DAY, now=NEXT_MORNING
    )


def test_a_one_day_event_is_not_day_one_of_one_at_the_end_either():
    text = render_day(
        _event(start_date="2026-08-21"),
        today=dt.date(2026, 8, 21),
        streams=[_closed("2026-08-21", "https://youtu.be/only")],
        now=dt.datetime(2026, 8, 21, 20, 0, tzinfo=dt.timezone.utc),
    )
    assert "🏁 Finished" in text and "days" not in text
    assert render_mod.ONE_DAY_REPLAY in text
    assert "Day 1" not in text


def test_a_one_day_event_nobody_streamed_says_nothing_about_streams():
    """One line reading "no stream found" under a heading reading "Replay"."""
    text = render_day(
        _event(start_date="2026-08-21"),
        today=dt.date(2026, 8, 21),
        streams=[],
        now=dt.datetime(2026, 8, 22, 7, 0, tzinfo=dt.timezone.utc),
    )
    assert "🏁 Finished" in text
    assert render_mod.ONE_DAY_REPLAY not in text
    assert render_mod.NO_STREAM not in text


def test_the_final_day_in_parts_is_one_line_of_the_archive():
    """The counterpart of `test_a_day_that_is_over_offers_every_part_as_a_replay`."""
    text = render_day(
        _part_event(),
        today=PART_DAY,
        check=_check(links=FOUR_PARTS),
        streams=[
            _part_row("gfUSrPRWGug", "14:43", "15:37"),
            _part_row("ON-rIqwuMYo", "15:43", "16:02"),
            _part_row("vIOAf5-dbwQ", "16:23", "19:59"),
            _part_row("ELolgpfpTAw", "20:00", "22:51"),
        ],
        now=dt.datetime(2026, 8, 29, 23, 30, tzinfo=dt.timezone.utc),
    )
    archive = text.split(render_mod.ALL_DAYS)[1]
    assert archive.count("▶️") == 2
    assert "Day 1 — no stream found" in archive
    assert "part 1" in archive and "part 4" in archive


def test_a_channel_alias_is_not_an_archive():
    """It resolves to whatever is on the channel now, which by tomorrow is not this."""
    text = render_day(
        _running(),
        today=LAST_DAY,
        streams=[
            _closed("2026-08-21", "https://www.youtube.com/@wakesurf/live"),
            _closed("2026-08-23", "https://youtu.be/three"),
        ],
        now=EVENING,
    )
    assert "@wakesurf/live" not in text
    assert f"Day 1 — {render_mod.NO_STREAM}" in text


def test_an_alias_that_nothing_will_ever_close_cannot_hold_the_post_open():
    """`live-state` refuses to probe one, so it has no `ended_at` and never will."""
    assert render_mod.run_is_over(
        _running(),
        today=LAST_DAY,
        streams=[
            _row("2026-08-21", "https://www.youtube.com/@wakesurf/live"),
            _closed("2026-08-23", "https://youtu.be/three"),
        ],
        now=EVENING,
    )


def test_a_row_with_no_url_is_a_placeholder_not_an_open_broadcast():
    """`streams.upsert` writes one an hour before it knows a link."""
    assert render_mod.run_is_over(
        _running(),
        today=LAST_DAY,
        streams=[_row("2026-08-23", None, starts_at="2026-08-23T10:00:00+00:00")],
        now=NEXT_MORNING,
    )


def test_the_final_post_never_moves_again():
    """The ticker renders every event every quarter hour. This one is done."""
    first = _finished_run()
    later = render_day(
        _running(),
        today=LAST_DAY,
        streams=[
            _closed("2026-08-21", "https://youtu.be/one"),
            _closed("2026-08-22", "https://youtu.be/two"),
            _closed("2026-08-23", "https://youtu.be/three"),
        ],
        now=dt.datetime(2026, 9, 30, 3, 15, tzinfo=dt.timezone.utc),
    )
    assert content_hash(first) == content_hash(later)


def test_a_link_the_check_found_and_nothing_stored_is_still_a_recording():
    """The output file is overwritten every morning; a real broadcast is not lost."""
    text = render_day(
        _euro(),
        today=dt.date(2026, 8, 30),
        check=_check(links=_both_days()),
        streams=[_closed("2026-08-30", EURO_DAY_2)],
        now=dt.datetime(2026, 8, 30, 22, 0, tzinfo=dt.timezone.utc),
    )
    assert render_mod.ALL_DAYS in text
    assert EURO_DAY_1 in text and EURO_DAY_2 in text


def test_every_finished_event_of_a_real_run_fits_telegrams_limit(payload):
    """The same guarantee `render_day` gives, for the post it ends up as."""
    from wsnotifier.telegram import message_length

    for record in payload["new_events"]:
        start = dt.date.fromisoformat(record["start_date"])
        last = dt.date.fromisoformat(record["end_date"] or record["start_date"])
        streams = [
            _closed(day.isoformat(), f"https://youtu.be/{day.isoformat()}-{part}")
            for offset in range((last - start).days + 1)
            for day in [start + dt.timedelta(days=offset)]
            for part in range(4)
        ]
        text = render_day(
            record,
            today=last,
            streams=streams,
            now=dt.datetime.combine(last, dt.time(23), tzinfo=dt.timezone.utc),
        )
        assert render_mod.ALL_DAYS in text or render_mod.ONE_DAY_REPLAY in text
        assert message_length(text) <= 4096


# --- a broadcast that was scheduled and never went out ----------------------
#
# YouTube lets a channel schedule a video and then stream to its default key
# instead of binding to it. The scheduled video stays dark behind a "will begin
# in a few moments" slate for good, and the competition goes out on a different
# video entirely. On 2026-09-04 both day-3 links of the 2026 Chinese Taipei Wake
# Open were that: real videos, right titles, right hours, nothing behind them.
#
# Nothing on the page can tell such a row from a broadcast about to start. Only
# the clock can, and only against a row the probe has been watching - which is
# the whole of what `is_missed` insists on.

MISSED_DAY = dt.date(2026, 9, 4)


def _missed_event() -> dict:
    return _event(start_date="2026-09-04", end_date="2026-09-06")


def _taipei_row(video_id: str, starts: str, *, probed: int | None = 4, **overrides) -> dict:
    """One of the day's dark waiting rooms.

    `probed` is how many hours after `starts` a probe last READ this page, and it
    defaults to having been read rather than to null on purpose: a row the ticker
    has been opening every quarter hour is the ordinary row, and it is the only
    kind a no-show verdict may be passed at all. `probed=None` is the other row -
    the one nothing could reach - which has tests of its own below.
    """
    row = {
        "day_number": 1,
        "stream_day": "2026-09-04",
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "starts_at": f"2026-09-04T{starts}:00+00:00",
        "live_at": None,
        "ended_at": None,
        "last_probed_at": (
            None if probed is None else _hours_after(starts, probed).isoformat()
        ),
    }
    row.update(overrides)
    return row


def _hours_after(starts: str, hours: int) -> dt.datetime:
    moment = dt.datetime.fromisoformat(f"2026-09-04T{starts}:00+00:00")
    return moment + dt.timedelta(hours=hours)


def test_a_broadcast_hours_past_its_hour_and_never_live_is_a_no_show():
    row = _taipei_row("YLBI", "07:15")
    assert render_mod.phase_of(row, now=_hours_after("07:15", 4)) == render_mod.PHASE_MISSED


def test_a_broadcast_still_inside_the_window_is_only_late():
    """Two hours late is late. The window is what separates the two.

    Probed at two hours as well, so the row is consistent with its own clock:
    everything known about it was learned before the deadline it has not reached.
    """
    row = _taipei_row("YLBI", "07:15", probed=2)
    assert render_mod.phase_of(row, now=_hours_after("07:15", 2)) == render_mod.PHASE_STARTING_SOON


def test_a_broadcast_that_was_seen_live_is_never_a_no_show():
    """The stamp outranks the clock, however long ago it was written.

    And outranks the absence of evidence too: `probed=None` here, so the row has
    no successful read behind it at all and is still live, because `live_at` is
    answered before either question is asked.
    """
    row = _taipei_row("YLBI", "07:15", probed=None, live_at="2026-09-04T07:15:00+00:00")
    assert render_mod.phase_of(row, now=_hours_after("07:15", 9)) == render_mod.PHASE_LIVE


def test_the_post_stops_offering_a_broadcast_that_never_started():
    """The bug, as the channel saw it: two links, neither leading anywhere."""
    text = render_day(
        _missed_event(),
        today=MISSED_DAY,
        streams=[_taipei_row("YLBI", "07:15"), _taipei_row("vuzU", "11:45")],
        now=_hours_after("11:45", 5),
    )
    assert "YLBI" not in text
    assert "vuzU" not in text
    # And no empty section left behind where they used to be.
    assert "▶️ <a" not in text
    # The rest of the post is untouched: a competition is still on today.
    assert "Day 1 of 3" in text


def test_one_dead_waiting_room_does_not_take_the_days_live_feed_with_it():
    """The half of the day that is actually on air still gets its line.

    `PHASES` puts `missed` below `scheduled` for exactly this: a verdict about a
    broadcast that never began must not outrank a stream anybody can watch.
    """
    rows = [
        _taipei_row("YLBI", "07:15"),
        _taipei_row("vuzU", "11:45", live_at="2026-09-04T11:45:00+00:00"),
    ]
    now = _hours_after("11:45", 5)
    assert render_mod.phase_of_day(rows, now=now) == render_mod.PHASE_LIVE

    text = render_day(_missed_event(), today=MISSED_DAY, streams=rows, now=now)
    assert "YLBI" not in text
    assert "vuzU" in text
    assert "LIVE NOW" in text


def test_a_day_left_with_one_broadcast_is_not_numbered_as_two():
    """Counting a dead broadcast in the denominator prints a lone `part 2 of 2`.

    Which is why both filters run before the feed is split, not after.
    """
    text = render_day(
        _missed_event(),
        today=MISSED_DAY,
        streams=[
            _taipei_row("YLBI", "07:15"),
            _taipei_row("vuzU", "11:45", live_at="2026-09-04T11:45:00+00:00"),
        ],
        now=_hours_after("11:45", 5),
    )
    assert "part" not in text


def test_the_post_says_nothing_about_a_stream_that_never_started():
    """It takes the link away and stops there.

    `missed` is the one phase this module concludes rather than reads, so it is
    the last thing that should be putting words in a post.
    """
    assert render_mod.PHASE_MISSED not in render_mod.LIFECYCLE_HEADLINES


def test_a_link_the_check_found_is_not_judged_on_a_stamp_it_could_never_carry():
    """A link is not a probe record: no `live_at` on one means nothing at all.

    Judged as a row, every link with a start in the past would be a no-show and
    the section would empty itself on every event this project has.
    """
    assert not render_mod.is_missed(None, now=_hours_after("07:15", 9))
    text = render_day(
        _missed_event(),
        today=MISSED_DAY,
        check=_check(
            links=[_link(url="https://www.youtube.com/watch?v=YLBI",
                         starts_at="2026-09-04T07:15:00+00:00")]
        ),
        now=_hours_after("07:15", 9),
    )
    assert "YLBI" in text


def test_a_url_nothing_was_watching_is_never_called_a_no_show():
    """The verdict is built on an absence, so it needs somewhere the stamp could
    have come from. `live-state` follows a permanent YouTube URL and nothing
    else, so a Facebook stream and a channel alias can never be stamped live -
    and dropping them three hours in would delete a working link.
    """
    now = _hours_after("07:15", 9)
    facebook = _taipei_row("x", "07:15")
    facebook["url"] = "https://www.facebook.com/wake/videos/12345"
    alias = _taipei_row("x", "07:15")
    alias["url"] = "https://www.youtube.com/@sisihahawakeschool/live"

    assert not render_mod.is_missed(facebook, now=now)
    assert not render_mod.is_missed(alias, now=now)

    text = render_day(_missed_event(), today=MISSED_DAY, streams=[facebook], now=now)
    assert "facebook.com" in text


# --- a broadcast nothing could look at --------------------------------------
#
# The other half of the same question, and the one that cost a real post. Every
# fence above asks whether a row is the *kind* of thing the probe follows. None
# of them asked whether it ever actually did, and a row nobody could read leaves
# the same null `live_at` as a stream that never began.
#
# On 2026-09-09 the Nautique Masters day-1 post went out with no link and stayed
# that way while the broadcast ran. The row held the right URL, the page read as
# live from a workstation, and nothing had written to the row since the morning.
# Three hours past its start the post deleted the link on the strength of that
# silence.


def test_a_broadcast_nothing_could_read_is_never_called_a_no_show():
    """The 2026-09-09 incident, in one row.

    Nine hours past its hour, no `live_at`, and no successful read behind it. The
    old rule called that a no-show and took the link out from under a stream that
    was on air. Not looking is not evidence.
    """
    now = _hours_after("07:15", 9)
    row = _taipei_row("YLBI", "07:15", probed=None)

    assert render_mod.phase_of(row, now=now) == render_mod.PHASE_STARTING_SOON
    assert not render_mod.is_missed(row, now=now)

    text = render_day(_missed_event(), today=MISSED_DAY, streams=[row], now=now)
    assert "YLBI" in text


def test_a_probe_from_before_the_deadline_is_not_evidence_about_it():
    """Having been looked at once is not the test; having been looked at *since* is.

    This is the shape the incident row actually had: read when it was stored,
    hours before its start, and never again. A rule that only asked whether the
    column was null would have deleted its link just the same.
    """
    now = _hours_after("07:15", 9)
    row = _taipei_row("YLBI", "07:15", probed=-2)

    assert render_mod.phase_of(row, now=now) == render_mod.PHASE_STARTING_SOON
    assert not render_mod.is_missed(row, now=now)


def test_the_first_probe_past_the_deadline_settles_it():
    """The verdict is delayed until there is evidence, not removed.

    One successful read after the window closes and the no-show verdict is back,
    with the link dropped exactly as before.
    """
    now = _hours_after("07:15", 9)
    row = _taipei_row("YLBI", "07:15", probed=4)

    assert render_mod.phase_of(row, now=now) == render_mod.PHASE_MISSED

    text = render_day(_missed_event(), today=MISSED_DAY, streams=[row], now=now)
    assert "YLBI" not in text


def test_a_day_nothing_could_read_keeps_its_links():
    """And the day as a whole, which is what the post actually renders.

    Both parts unread, so neither can be judged, so the section stays. A day the
    ticker went blind on looks like a day whose streams have not started yet -
    which, as far as anybody here knows, is exactly what it is.
    """
    now = _hours_after("11:45", 5)
    rows = [
        _taipei_row("YLBI", "07:15", probed=None),
        _taipei_row("vuzU", "11:45", probed=None),
    ]

    assert render_mod.phase_of_day(rows, now=now) != render_mod.PHASE_MISSED

    text = render_day(_missed_event(), today=MISSED_DAY, streams=rows, now=now)
    assert "YLBI" in text
    assert "vuzU" in text


def test_one_unread_part_does_not_keep_a_dead_day_alive():
    """`phase_of_day` still answers about the set, and `missed` still sorts lowest.

    A day one of whose parts was watched dark and the other of which could not be
    read is not a day to conclude anything about - `starting_soon` outranks
    `missed` in `PHASES`, so the day keeps both links rather than half of them.
    """
    now = _hours_after("11:45", 5)
    rows = [
        _taipei_row("YLBI", "07:15", probed=9),
        _taipei_row("vuzU", "11:45", probed=None),
    ]

    assert render_mod.phase_of_day(rows, now=now) == render_mod.PHASE_STARTING_SOON

    text = render_day(_missed_event(), today=MISSED_DAY, streams=rows, now=now)
    assert "vuzU" in text


# --- chapters ---------------------------------------------------------------

CHAPTER_EVENT = {"name": "Worlds", "start_date": "2026-09-05", "end_date": "2026-09-06"}
BROADCAST = {"url": "https://www.youtube.com/watch?v=FD6_EYrpuno", "day_number": 2}


def _chapter(offset, label="Women's Surf Final", rider=None):
    return {"offset_seconds": offset, "label": label, "kind": "round", "rider": rider}


def test_a_watch_url_winds_to_the_offset():
    assert render_mod.watch_url(BROADCAST, _chapter(11_208)).endswith(
        "?v=FD6_EYrpuno&t=11208"
    )


def test_a_live_shaped_url_takes_its_own_separator():
    stream = {"url": "https://youtube.com/live/FD6_EYrpuno"}

    assert render_mod.watch_url(stream, _chapter(60)) == (
        "https://youtube.com/live/FD6_EYrpuno?t=60"
    )


def test_a_placeholder_row_has_nowhere_to_link():
    """A `scheduled` check writes a row with an hour and no URL."""
    assert render_mod.watch_url({"url": None}, _chapter(1)) is None


def test_a_chapter_is_its_stamp_linked_to_the_second():
    body, = render_mod.render_timecodes(CHAPTER_EVENT, BROADCAST, [_chapter(11_208)])

    assert "Day 2 of 2" in body
    assert '<a href="https://www.youtube.com/watch?v=FD6_EYrpuno&amp;t=11208">3:06:48</a>' in body


def test_a_confirmed_rider_rides_on_the_line():
    body, = render_mod.render_timecodes(
        CHAPTER_EVENT, BROADCAST, [_chapter(60, rider="Abiko Rena")]
    )

    assert body.endswith("— Abiko Rena")


def test_a_label_is_escaped_like_any_other_channel_copy():
    body, = render_mod.render_timecodes(
        CHAPTER_EVENT, BROADCAST, [_chapter(60, label="Surf & <Skim>")]
    )

    assert "Surf &amp; &lt;Skim&gt;" in body


def test_a_one_day_event_is_not_told_which_day_it_is():
    """The objection `_day_line` already makes to "Day 1 of 1"."""
    body, = render_mod.render_timecodes(
        {"name": "Worlds", "start_date": "2026-09-05"},
        {"url": "https://youtu.be/x", "day_number": 1},
        [_chapter(60)],
    )

    assert "Broadcast" in body and "Day 1" not in body


def test_no_chapters_renders_no_message_at_all():
    assert render_mod.render_timecodes(CHAPTER_EVENT, BROADCAST, []) == []


def test_a_list_too_long_for_one_message_numbers_itself():
    chapters = [_chapter(n * 60, label=f"Heat {n}") for n in range(1, 200)]

    bodies = render_mod.render_timecodes(CHAPTER_EVENT, BROADCAST, chapters)

    assert len(bodies) > 1
    assert "(1/" in bodies[0]
    assert all(message_length(body) <= MAX_MESSAGE_CHARS for body in bodies)
    # Nothing is dropped on the way: every chapter is in one part or another.
    assert sum(body.count("<a href") for body in bodies) == len(chapters)
