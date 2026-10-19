"""Rendering tests. No network, no database - the real agent output is enough."""

from __future__ import annotations

import datetime as dt

import pytest

from wsnotifier import render as render_mod
from wsnotifier import streams as streams_mod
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
    # The title is the link's text in the post. Most tests name a link by its
    # label and mean the same words, so the title follows it unless given.
    record.setdefault("title", record["label"])
    record.setdefault("title_en", None)
    return record


def _stored(
    event: dict,
    check: dict | None,
    *,
    today: dt.date,
    streams=(),
    now: dt.datetime | None = None,
) -> list[dict]:
    """`streams` once `check` has been stored beside them.

    A check reaches the post only through the table: `streams.file_links`
    decides each link's day, start and title, and this merges the answer in the
    way `streams.upsert` does - keyed on the URL, a None never unsaying a value
    except a placeholder start. URL-less placeholder rows are left out: the post
    has nothing to link for them.
    """
    rows = [dict(row) for row in streams]
    if check is None:
        return rows
    filing = streams_mod.file_links(
        check, event=event, today=today, now=now or _noon(today)
    )
    for broadcast in filing.broadcasts:
        if broadcast.url is None:
            continue
        row = next((r for r in rows if r.get("url") == broadcast.url), None)
        if row is None:
            row = {"url": broadcast.url, "starts_at": None, "title": None, "title_en": None}
            rows.append(row)
        row["day_number"] = broadcast.day_number
        row["stream_day"] = broadcast.stream_day.isoformat()
        if broadcast.clear_start:
            row["starts_at"] = None
        elif broadcast.starts_at is not None:
            row["starts_at"] = broadcast.starts_at.isoformat()
        for key in ("title", "title_en"):
            if getattr(broadcast, key) is not None:
                row[key] = getattr(broadcast, key)
    return rows


def _day_post(
    event: dict,
    *,
    today: dt.date,
    check: dict | None = None,
    streams=(),
    now: dt.datetime | None = None,
) -> str:
    """The post for `today` once `check` has been stored (`_stored`)."""
    return render_day(
        event, today=today, streams=_stored(event, check, today=today, streams=streams, now=now), now=now
    )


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


@pytest.mark.parametrize(
    "zone, day, label",
    [
        ("Asia/Shanghai", dt.date(2026, 10, 12), "UTC+8"),
        ("America/Los_Angeles", dt.date(2026, 8, 22), "UTC-7"),
        ("America/Los_Angeles", dt.date(2026, 12, 1), "UTC-8"),
        ("Asia/Kolkata", dt.date(2026, 8, 22), "UTC+5:30"),
        ("Europe/London", dt.date(2026, 12, 1), "UTC+0"),
    ],
)
def test_the_venues_offset_is_read_on_the_day(zone, day, label):
    assert render_mod.utc_offset_label(_event(timezone=zone), day) == label


def test_an_event_with_no_timezone_claims_no_offset():
    assert render_mod.utc_offset_label(_event(), dt.date(2026, 8, 22)) == ""
    assert render_mod.utc_offset_label(_event(timezone="Nowhere/Atlantis"), dt.date(2026, 8, 22)) == ""
    assert "UTC" not in render_day(_running(), today=dt.date(2026, 8, 22))


def test_the_day_post_ends_the_place_line_with_the_venues_offset():
    text = render_day(_running(timezone="Europe/Warsaw"), today=dt.date(2026, 8, 22))
    assert "\U0001f1f5\U0001f1f1 Poland, Gdynia · UTC+2\n" in text


def test_the_announcement_carries_no_offset():
    assert "UTC" not in render_event(_event(timezone="Europe/Warsaw"))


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


def test_the_second_day_links_to_the_current_results():
    """No per-day page exists; the timetable holds every heat ridden so far."""
    text = render_day(
        _running(iwwf_ea_code="26UKR003"),
        today=dt.date(2026, 8, 22),
        now=_noon(dt.date(2026, 8, 22)),
    )
    assert f'<a href="{TIMETABLE_26UKR003}">Current results</a>' in text


def test_the_final_day_still_says_current_results():
    text = render_day(
        _running(iwwf_ea_code="26UKR003"),
        today=dt.date(2026, 8, 23),
        now=_noon(dt.date(2026, 8, 23)),
    )
    assert ">Current results</a>" in text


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


def _finished(banned: frozenset[str] = frozenset(), **overrides) -> str:
    return render_day(
        _running(iwwf_ea_code="26UKR003", **overrides),
        today=dt.date(2026, 8, 23),
        streams=[],
        now=dt.datetime(2026, 8, 24, 7, 0, tzinfo=dt.timezone.utc),
        banned=banned,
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
    assert "Current results" not in text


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


def test_a_placing_with_no_country_has_no_flag():
    podiums = [
        {
            "division": "Open Women's Wakesurf SKIM",
            "placings": [
                {"rank": 1, "name": "Yuka Kagawa", "country": "JPN"},
                {"rank": 2, "name": "Yana Lapikova", "country": None},
            ],
        }
    ]
    text = _finished(iwwf_ea_podiums=podiums) + "\n"
    assert "🥇 Yuka Kagawa 🇯🇵\n🥈 Yana Lapikova\n" in text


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


def test_cwsa_professional_finals_reach_the_post():
    """CWSA spells the headline tier out; Outlaw, Amateur and the rest stay behind."""
    placings = [{"rank": 1, "name": "Winner", "country": "USA"}]
    divisions = [
        "Masters Male Skim",
        "Amateur Female Surf",
        "Outlaw Male Surf",
        "Professional Male Skim",
        "Professional Female Surf",
        "Juniors Male",
    ]
    text = _finished(podiums=[{"division": d, "placings": placings} for d in divisions])
    shown = [d for d in divisions if f"{d}\n🥇" in text]
    assert shown == ["Professional Male Skim", "Professional Female Surf"]


def test_a_medallist_from_a_banned_country_keeps_the_line_and_loses_the_flag():
    podiums = [
        {
            "division": "Professional Female Skim",
            "placings": [
                {"rank": 1, "name": "Ava Stewart", "country": "USA"},
                {"rank": 2, "name": "Maria Ivanova", "country": "RUS"},
            ],
        }
    ]
    assert "🥇 Ava Stewart 🇺🇸\n🥈 Maria Ivanova 🇷🇺" in _finished(podiums=podiums)
    text = _finished(banned=frozenset({"russia"}), podiums=podiums)
    assert "🥇 Ava Stewart 🇺🇸\n🥈 Maria Ivanova 🏳️" in text
    assert "🇷🇺" not in text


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
    text = _day_post(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(links=[_link(starts_at="2026-08-22T17:00:00+00:00")]),
    )
    assert "watch?v=abc" in text


def test_a_broadcast_is_a_bare_link_with_no_promise_over_it():
    """No headline and no start time: both were claims the post could not keep.

    A start time came off a schedule somebody published, and "LIVE NOW" rested
    on a probe YouTube bot-walls. The link and its title are what is known.
    """
    text = _day_post(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(links=[_link(starts_at="2026-08-22T17:00:00+00:00")]),
        now=_noon(dt.date(2026, 8, 22)),
    )
    assert "watch?v=abc" in text
    assert "17:00" not in text
    assert "LIVE NOW" not in text
    assert "Starts in an hour" not in text


def test_a_stored_broadcast_the_check_did_not_repeat_stays_in_the_post():
    """The post is the table, and a check adds to the table rather than replacing it.

    It used to be the other way round: today's check file replaced today's rows,
    which also kept a correction made to the rows out of the post until the next
    morning (the 2026-10-07 CWSA post). A row that is wrong is removed with
    `stream-forget`, not by a check that happened not to mention it.
    """
    text = _day_post(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(links=[_link()]),
        streams=[_stream(url="https://earlier.example/this-morning")],
    )
    assert "earlier.example" in text
    assert "watch?v=abc" in text


def test_a_batch_scheduled_run_never_reads_as_mirrors_of_one_day():
    """Message 156, from the check as it came back: no `feed 2`, no `feed 3`."""
    event = _event(start_date="2026-10-06", end_date="2026-10-10", timezone="Asia/Tokyo")
    links = [
        _link(url="https://www.youtube.com/watch?v=LcKzkF_zgjw",
              title="2026 CWSA World Championship Day2", label=None,
              starts_at="2026-10-06T20:00:00+00:00"),
        _link(url="https://www.youtube.com/watch?v=x_sIJN6phFA",
              title="2026 CWSA World Championship DAY3", label=None,
              starts_at="2026-10-06T20:01:16+00:00"),
        _link(url="https://www.youtube.com/watch?v=Yr-Venqdg40",
              title="2026 CWSA World Championship DAY4", label=None,
              starts_at="2026-10-06T20:03:19+00:00"),
    ]
    day = dt.date(2026, 10, 7)

    text = _day_post(event, today=day, check=_check(links=links), now=_noon(day))

    assert "Day2</a>" in text
    assert "feed" not in text
    assert "x_sIJN6phFA" not in text and "Yr-Venqdg40" not in text


def test_the_post_follows_a_row_moved_to_another_day():
    """The 2026-10-07 repair: DAY3 and DAY4 moved off day 2 in the table alone."""
    event = _event(start_date="2026-10-06", end_date="2026-10-10", timezone="Asia/Tokyo")
    rows = [
        _row("2026-10-07", "https://www.youtube.com/watch?v=LcKzkF_zgjw",
             title="2026 CWSA World Championship Day2"),
        _row("2026-10-08", "https://www.youtube.com/watch?v=x_sIJN6phFA",
             title="2026 CWSA World Championship DAY3"),
        _row("2026-10-09", "https://www.youtube.com/watch?v=Yr-Venqdg40",
             title="2026 CWSA World Championship DAY4"),
    ]
    day_two = render_day(event, today=dt.date(2026, 10, 7), streams=rows,
                         now=_noon(dt.date(2026, 10, 7)))
    assert "LcKzkF_zgjw" in day_two
    assert "x_sIJN6phFA" not in day_two and "Yr-Venqdg40" not in day_two
    assert "feed" not in day_two

    day_three = render_day(event, today=dt.date(2026, 10, 8), streams=rows,
                           now=_noon(dt.date(2026, 10, 8)))
    assert "DAY3</a>" in day_three
    assert "Yr-Venqdg40" not in day_three
    assert "07.10 — <a" in day_three and "feed" not in day_three


def test_a_confirmed_check_does_not_claim_the_stream_has_started():
    """`confirmed` covers a waiting room too: the agent saw a player, not a race."""
    text = _day_post(_running(), today=dt.date(2026, 8, 22), check=_check(links=[_link()]))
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
    text = _day_post(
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
    text = _day_post(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(links=[_link(url="https://www.youtube.com/@wakesurf/live")]),
    )
    assert "@wakesurf/live" in text


def test_a_live_video_url_is_permanent_despite_the_word_in_its_path():
    """`/live/<id>` names one broadcast; `/@handle/live` names whatever is on."""
    text = _day_post(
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
    text = _day_post(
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
    text = _day_post(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(stream_status=status),
        streams=[_stream(url="https://stored.example/stream")],
    )
    assert "stored.example" in text
    assert f">{render_mod.DEFAULT_LINK_LABEL}</a>" in text


def test_the_stored_rows_start_time_stays_out_of_the_post_too():
    """The row's start time is as unreliable as the link's, and as unnecessary."""
    text = _day_post(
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
    text = _day_post(
        _running(),
        today=dt.date(2026, 8, 22),
        check=_check(stream_status="none_found"),
        streams=[_stream(url=None, starts_at="2026-08-22T17:00:00+00:00")],
    )
    assert "17:00" not in text
    assert "Stream starts" not in text


def test_no_stored_row_means_no_stream_line():
    text = _day_post(
        _running(), today=dt.date(2026, 8, 22), check=_check(stream_status="none_found")
    )
    assert "▶️ <a" not in text
    assert "Stream starts" not in text


def test_the_agents_note_never_reaches_the_channel():
    note = "The organiser's page 403s and the Rideline app returns only a title."
    text = _day_post(_running(), today=dt.date(2026, 8, 22), check=_check(note=note))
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
    text = _day_post(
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
    text = _day_post(
        _euro(),
        today=dt.date(2026, 8, 30),
        check=_check(links=_both_days()),
        now=_noon(dt.date(2026, 8, 30)),
    )
    headline, _, archive = text.partition(render_mod.EARLIER_DAYS)

    assert EURO_DAY_2 in headline
    assert EURO_DAY_1 not in headline
    assert EURO_DAY_1 in archive
    assert "29.08 — " in archive


def test_a_broadcast_titled_for_another_day_is_dated_by_its_title():
    """`starts_at` is null on most links the skill emits, so the title is the net."""
    text = _day_post(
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
    text = _day_post(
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
    text = _day_post(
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

    today = _day_post(event, today=dt.date(2026, 8, 30), check=_check(links=[heat]))
    assert render_mod.EARLIER_DAYS not in today
    assert "x.example/heat" in today

    yesterday = _day_post(event, today=dt.date(2026, 8, 29), check=_check(links=[heat]))
    assert "x.example/heat" not in yesterday


def test_an_event_with_no_timezone_dates_its_links_in_utc():
    """Most stored rows predate the column, so this is the common path."""
    assert render_mod.zone_of(_event()) is dt.timezone.utc
    assert render_mod.zone_of(_event(timezone="Nowhere/Atlantis")) is dt.timezone.utc


def test_a_link_that_cannot_be_dated_is_todays():
    """A `/@handle/live` alias has no time and no day, and it is the common find."""
    text = _day_post(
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
    text = _day_post(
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
    text = _day_post(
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
    text = _day_post(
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
    text = _day_post(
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
    }
    record.update(overrides)
    return record


def test_the_days_already_run_stay_in_the_post_as_replays():
    """Stored rows are the only place they survive: the check file is overwritten."""
    text = _day_post(
        _euro(),
        today=dt.date(2026, 8, 30),
        check=_check(links=[_both_days()[0]]),
        streams=[_row("2026-08-29", EURO_DAY_1)],
        now=_noon(dt.date(2026, 8, 30)),
    )
    assert render_mod.EARLIER_DAYS in text
    assert "29.08 — " in text and EURO_DAY_1 in text


def test_a_past_day_in_several_parts_is_one_line_with_every_part_on_it():
    """One line, because this is the archive - and every part still reachable."""
    text = render_day(
        _event(start_date="2026-08-28", end_date="2026-08-29"),
        today=dt.date(2026, 8, 29),
        streams=[
            _row("2026-08-28", "https://x.example/p1", starts_at="2026-08-28T14:43:00+00:00"),
            _row("2026-08-28", "https://x.example/p2", starts_at="2026-08-28T15:43:00+00:00"),
        ],
        now=_noon(dt.date(2026, 8, 29)),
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


# --- several broadcasts on one day, while the day is running --------------
#
# A day that dropped and restarted is several broadcasts, one line each, in the
# order they went out. A broadcast carried in two places at once is one line
# with the other place in brackets: `(feed 2)`.

PART_DAY = dt.date(2026, 8, 29)
PART_NOON = _noon(PART_DAY)


def _part_event() -> dict:
    return _event(start_date="2026-08-28", end_date="2026-08-29")


def _part_link(video_id: str, starts: str | None, **overrides) -> dict:
    record = {
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "label": None,
        "title": f"CWSA North American Championship {video_id}",
        "starts_at": f"2026-08-29T{starts}:00+00:00" if starts else None,
    }
    record.update(overrides)
    return _link(**record)


def _part_row(video_id: str, starts: str | None, **overrides) -> dict:
    record = {
        "day_number": 2,
        "stream_day": "2026-08-29",
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "starts_at": f"2026-08-29T{starts}:00+00:00" if starts else None,
        "title": None,
        "title_en": None,
    }
    record.update(overrides)
    return record


def _stream_lines(text: str) -> list[str]:
    """Today's stream lines: everything above the archive that links somewhere."""
    today = text.split(render_mod.EARLIER_DAYS)[0]
    return [line for line in today.splitlines() if line.startswith("▶️ <a")]


FOUR_PARTS = [
    _part_link("gfUSrPRWGug", "14:43"),
    _part_link("ON-rIqwuMYo", "15:43"),
    _part_link("vIOAf5-dbwQ", "16:23"),
    _part_link("ELolgpfpTAw", "20:00"),
]


def test_each_part_of_a_day_is_its_own_line_in_the_order_it_went_out():
    text = _day_post(
        _part_event(),
        today=PART_DAY,
        check=_check(links=list(reversed(FOUR_PARTS))),
        now=PART_NOON,
    )
    lines = _stream_lines(text)
    assert len(lines) == 4
    for line, video in zip(lines, ("gfUSrPRWGug", "ON-rIqwuMYo", "vIOAf5-dbwQ", "ELolgpfpTAw")):
        assert video in line
    assert "part" not in text


def test_a_link_is_named_by_its_title_with_the_english_in_brackets():
    link = _part_link(
        "abc",
        None,
        title="Dia 3 - Campeonato Brasileiro",
        title_en="Day 3 - Brazilian Championship",
    )
    text = _day_post(_part_event(), today=PART_DAY, check=_check(links=[link]), now=PART_NOON)
    (line,) = _stream_lines(text)
    assert line == (
        '▶️ <a href="https://www.youtube.com/watch?v=abc">Dia 3 - Campeonato Brasileiro</a>'
        " (Day 3 - Brazilian Championship)"
    )


def test_an_english_title_has_no_brackets():
    link = _part_link("abc", None, title="European Wakesurf Cup - Finals", title_en=None)
    text = _day_post(_part_event(), today=PART_DAY, check=_check(links=[link]), now=PART_NOON)
    (line,) = _stream_lines(text)
    assert line.endswith(">European Wakesurf Cup - Finals</a>")


def test_a_day_named_in_the_title_dates_the_link():
    """Titles now live in `title`, not `label`; both are read for a `Day N`."""
    link = _part_link("abc", None, title="Cup - Day 1", label=None)
    assert render_mod.labelled_day(link) == 1
    text = _day_post(_part_event(), today=PART_DAY, check=_check(links=[link]), now=PART_NOON)
    assert _stream_lines(text) == []
    assert "28.08 — " in text


def test_a_title_and_its_translation_are_escaped():
    link = _part_link("abc", None, title="Q&A <live>", title_en="Q&A <en>")
    text = _day_post(_part_event(), today=PART_DAY, check=_check(links=[link]), now=PART_NOON)
    (line,) = _stream_lines(text)
    assert ">Q&amp;A &lt;live&gt;</a> (Q&amp;A &lt;en&gt;)" in line


def test_a_link_with_no_title_borrows_the_stored_rows():
    """The check's link came without one; an earlier check remembered it."""
    text = _day_post(
        _part_event(),
        today=PART_DAY,
        check=_check(links=[_part_link("abc", None, title=None)]),
        streams=[_part_row("abc", None, title="Final Day", title_en="Último día")],
        now=PART_NOON,
    )
    (line,) = _stream_lines(text)
    assert ">Final Day</a> (Último día)" in line


def test_a_link_nothing_named_says_watch():
    text = _day_post(
        _part_event(),
        today=PART_DAY,
        check=_check(links=[_part_link("abc", None, title=None)]),
        now=PART_NOON,
    )
    (line,) = _stream_lines(text)
    assert line.endswith(f">{render_mod.DEFAULT_LINK_LABEL}</a>")


def test_a_caption_is_never_the_link_text():
    """The 2026-09-27 post read `32 watching`: a caption, stored as the label."""
    link = _part_link("abc", None, title=None, label="32 watching")
    text = _day_post(_part_event(), today=PART_DAY, check=_check(links=[link]), now=PART_NOON)
    assert "32 watching" not in text


def test_a_mirror_hangs_off_the_first_line_as_a_numbered_feed():
    """Same start, another URL: one broadcast in two places, not two parts."""
    links = [
        _part_link("main", "14:43"),
        _part_link("fb", "14:44", url="https://www.facebook.com/org/videos/1", platform="facebook"),
        _part_link("later", "17:00"),
    ]
    text = _day_post(_part_event(), today=PART_DAY, check=_check(links=links), now=PART_NOON)
    lines = _stream_lines(text)
    assert len(lines) == 2
    assert "watch?v=main" in lines[0]
    assert lines[0].endswith(' (<a href="https://www.facebook.com/org/videos/1">feed 2</a>)')
    assert "watch?v=later" in lines[1]
    assert "feed" not in lines[1]
    # Never named by its platform: the title already says what it is.
    assert "Facebook" not in text


def test_several_mirrors_are_numbered_in_turn_and_capped():
    links = [_part_link("main", "14:43")] + [
        _part_link(f"m{n}", "14:43") for n in range(2, 7)
    ]
    text = _day_post(_part_event(), today=PART_DAY, check=_check(links=links), now=PART_NOON)
    (line,) = _stream_lines(text)
    for n in range(2, 2 + render_mod.MAX_ALTERNATES):
        assert f">feed {n}</a>" in line
    assert f">feed {2 + render_mod.MAX_ALTERNATES}</a>" not in text


def test_parts_an_hour_apart_are_parts_not_mirrors():
    links = [_part_link("one", "14:43"), _part_link("two", "15:43")]
    text = _day_post(_part_event(), today=PART_DAY, check=_check(links=links), now=PART_NOON)
    assert len(_stream_lines(text)) == 2
    assert "feed" not in text


def test_links_with_no_time_are_never_folded_into_a_mirror():
    """A start nobody knows proves nothing, so every link keeps its own line."""
    links = [_part_link("one", None), _part_link("two", None)]
    text = _day_post(_part_event(), today=PART_DAY, check=_check(links=links), now=PART_NOON)
    assert len(_stream_lines(text)) == 2
    assert "feed" not in text


def test_the_hour_the_row_knows_orders_the_link_that_has_none():
    links = [_part_link("late", "18:00"), _part_link("early", None)]
    text = _day_post(
        _part_event(),
        today=PART_DAY,
        check=_check(links=links),
        streams=[_part_row("early", "09:00")],
        now=PART_NOON,
    )
    lines = _stream_lines(text)
    assert "early" in lines[0] and "late" in lines[1]


def test_the_stored_rows_are_shaped_like_the_checks_answer():
    """With no check, the rows print the same lines: title, parts, mirrors."""
    rows = [
        _part_row("one", "14:43", title="Day 2 - morning"),
        _part_row("mirror", "14:44"),
        _part_row("two", "17:00", title="Día 2 - tarde", title_en="Day 2 - afternoon"),
    ]
    text = render_day(_part_event(), today=PART_DAY, streams=rows, now=PART_NOON)
    lines = _stream_lines(text)
    assert len(lines) == 2
    assert ">Day 2 - morning</a>" in lines[0] and ">feed 2</a>" in lines[0]
    assert ">Día 2 - tarde</a> (Day 2 - afternoon)" in lines[1]


def test_a_placeholder_row_contributes_no_line_at_all():
    rows = [_part_row("one", "14:43"), {**_part_row("x", "17:00"), "url": None}]
    text = render_day(_part_event(), today=PART_DAY, streams=rows, now=PART_NOON)
    assert len(_stream_lines(text)) == 1


def test_a_past_day_in_parts_hangs_its_mirror_off_the_first_part():
    """One archive line for the day; the bracket belongs to its first link."""
    event = _event(start_date="2026-08-28", end_date="2026-08-30")
    day = "2026-08-28"
    rows = [
        _row(day, "https://www.youtube.com/watch?v=one", starts_at=f"{day}T14:00:00+00:00"),
        _row(day, "https://www.youtube.com/watch?v=two", starts_at=f"{day}T17:30:00+00:00"),
        _row(day, "https://www.facebook.com/org/videos/1", starts_at=f"{day}T14:02:00+00:00"),
    ]
    text = render_day(
        event, today=dt.date(2026, 8, 29), streams=rows, now=_noon(dt.date(2026, 8, 29))
    )
    (archive,) = [line for line in text.splitlines() if "part 1" in line]
    assert archive.index("part 1") < archive.index(">feed 2</a>") < archive.index("part 2")
    assert "Facebook" not in archive


def test_a_past_day_carried_in_two_places_is_one_replay_with_a_feed():
    event = _event(start_date="2026-08-28", end_date="2026-08-30")
    day = "2026-08-28"
    rows = [
        _row(day, "https://www.youtube.com/watch?v=one", starts_at=f"{day}T14:00:00+00:00"),
        _row(day, "https://www.facebook.com/org/videos/1", starts_at=f"{day}T14:02:00+00:00"),
    ]
    text = render_day(
        event, today=dt.date(2026, 8, 29), streams=rows, now=_noon(dt.date(2026, 8, 29))
    )
    assert "part 1" not in text
    assert '>replay</a> (<a href="https://www.facebook.com/org/videos/1">feed 2</a>)' in text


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
    """A stored row for a broadcast that went out on `day`."""
    return _row(day, url, starts_at=f"{day}T10:00:00+00:00", **overrides)


def _finished_run(**overrides) -> str:
    """`_running()`, the morning after, with all three days broadcast."""
    return _day_post(
        _running(),
        today=LAST_DAY,
        streams=[
            _closed("2026-08-21", "https://youtu.be/one"),
            _closed("2026-08-22", "https://youtu.be/two"),
            _closed("2026-08-23", "https://youtu.be/three"),
        ],
        now=NEXT_MORNING,
        **overrides,
    )


def test_every_day_of_the_run_is_listed_with_its_replay():
    text = _finished_run()
    archive = text.split(render_mod.ALL_DAYS)[1]
    assert archive.index("21.08") < archive.index("22.08") < archive.index("23.08")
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
    assert "watch?v=abc" not in text.split(render_mod.ALL_DAYS)[0]


def test_the_description_survives_into_the_final_post():
    """Somebody opening it from a search in December still needs to know what it was."""
    text = render_day(
        _running(categories=["Open"], participants_url="https://example.org/start"),
        today=LAST_DAY,
        streams=[_closed("2026-08-23", "https://youtu.be/three")],
        now=NEXT_MORNING,
    )
    assert "21–23 Aug 2026" in text
    assert "Poland, Gdynia" in text
    assert "Open" not in text
    assert "Start list" in text
    assert "https://example.org/test-cup" in text


@pytest.mark.parametrize("confidence", ["announced", "tentative"])
@pytest.mark.parametrize(("today", "headline"), [("2026-08-22", "Day 2 of 3"), ("2026-08-23", "Finished")])
def test_a_run_that_has_started_carries_no_date_caveat(confidence, today, headline):
    """`date_confidence` is about a date still ahead. Nobody goes back to settle
    it, and "Finished ... (tentative)" is what the 2026-10-10 review tripped on."""
    day = dt.date.fromisoformat(today)
    text = render_day(
        _running(date_confidence=confidence),
        today=day,
        now=NEXT_MORNING if day == LAST_DAY else None,
    )
    assert headline in text
    assert "📅 21–23 Aug 2026" in text
    assert "(tentative)" not in text and "(announced)" not in text


def test_a_day_nobody_streamed_is_left_out():
    """A `no stream found` line is noise; the dates say which days are there."""
    text = render_day(
        _running(),
        today=LAST_DAY,
        streams=[
            _closed("2026-08-21", "https://youtu.be/one"),
            _closed("2026-08-23", "https://youtu.be/three"),
        ],
        now=NEXT_MORNING,
    )
    archive = text.split(render_mod.ALL_DAYS)[1]
    assert render_mod.NO_STREAM not in archive
    assert "22.08" not in archive
    assert archive.count("▶️") == 2


def test_an_event_nobody_streamed_at_all_still_goes_final():
    """Otherwise it says "May be streamed" about a competition that is over."""
    text = _day_post(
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


def test_the_last_evening_is_still_the_running_post():
    """The run is over when the venue's calendar says so, not when a stream ends."""
    streams = [_closed("2026-08-21", "https://youtu.be/one")]
    evening = render_day(_running(), today=LAST_DAY, streams=streams, now=EVENING)
    assert "Day 3 of 3" in evening

    after = render_day(_running(), today=LAST_DAY, streams=streams, now=NEXT_MORNING)
    assert "🏁 Finished — 3 days" in after


def test_the_calendar_is_read_at_the_venue():
    """20:00 UTC on the last day is already the next morning in Tokyo."""
    tokyo = _running(timezone="Asia/Tokyo")
    assert render_mod.run_is_over(tokyo, today=LAST_DAY, now=EVENING)
    assert not render_mod.run_is_over(_running(), today=LAST_DAY, now=EVENING)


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
        now=dt.datetime(2026, 8, 22, 7, 0, tzinfo=dt.timezone.utc),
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
    text = render_day(
        _part_event(),
        today=PART_DAY,
        streams=[
            _part_row("gfUSrPRWGug", "14:43"),
            _part_row("ON-rIqwuMYo", "15:43"),
            _part_row("vIOAf5-dbwQ", "16:23"),
            _part_row("ELolgpfpTAw", "20:00"),
        ],
        now=dt.datetime(2026, 8, 30, 7, 0, tzinfo=dt.timezone.utc),
    )
    archive = text.split(render_mod.ALL_DAYS)[1]
    assert archive.count("▶️") == 1
    assert "28.08" not in archive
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
        now=NEXT_MORNING,
    )
    assert "@wakesurf/live" not in text
    assert "21.08" not in text.split(render_mod.ALL_DAYS)[1]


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
    text = _day_post(
        _euro(),
        today=dt.date(2026, 8, 30),
        check=_check(links=_both_days()),
        streams=[_closed("2026-08-30", EURO_DAY_2)],
        now=dt.datetime(2026, 8, 31, 7, 0, tzinfo=dt.timezone.utc),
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
            now=dt.datetime.combine(
                last + dt.timedelta(days=1), dt.time(12), tzinfo=dt.timezone.utc
            ),
        )
        assert render_mod.ALL_DAYS in text or render_mod.ONE_DAY_REPLAY in text
        assert message_length(text) <= 4096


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


# --- LIVE NOW ----------------------------------------------------------------
#
# Back, and on different evidence: the YouTube Data API saying `live`, stamped on
# the row each time it does (`streams.sync_times`). The post repeats it only
# while that stamp is recent and the broadcast has no end.

LIVE_TODAY = dt.date(2026, 8, 22)


def _on_air(seen: dt.datetime, **overrides) -> dict:
    fields = {
        "day_number": 2,
        "title": "Test Cup Finals",
        "started_at": "2026-08-22T09:00:00+00:00",
        "live_seen_at": seen.isoformat(),
        **overrides,
    }
    return _row(
        fields.pop("stream_day", LIVE_TODAY.isoformat()),
        "https://www.youtube.com/watch?v=abc",
        **fields,
    )


def _live_post(row: dict, now: dt.datetime, today: dt.date = LIVE_TODAY) -> str:
    return render_day(_running(), today=today, streams=[row], now=now)


def test_a_broadcast_on_air_opens_the_post_with_live_now():
    now = _noon(LIVE_TODAY)
    text = _live_post(_on_air(now - dt.timedelta(minutes=10)), now)

    first = text.splitlines()[0]
    assert first.startswith("\U0001f534 LIVE NOW · \U0001f3c4 ")
    assert "Test Cup" in first
    # And the part that is on air is the one marked.
    assert '\U0001f534 <a href="https://www.youtube.com/watch?v=abc">Test Cup Finals</a>' in text


def test_a_broadcast_not_on_air_keeps_its_ordinary_mark():
    row = _row(LIVE_TODAY.isoformat(), "https://www.youtube.com/watch?v=abc", title="Finals")
    text = _live_post(row, _noon(LIVE_TODAY))

    assert "LIVE NOW" not in text
    assert '▶️ <a href="https://www.youtube.com/watch?v=abc">Finals</a>' in text


def test_live_now_goes_quiet_when_the_reads_stop():
    """Two missed half-hourly reads, and nothing vouches for it any more."""
    now = _noon(LIVE_TODAY)
    assert "LIVE NOW" in _live_post(_on_air(now - dt.timedelta(minutes=44)), now)
    assert "LIVE NOW" not in _live_post(_on_air(now - dt.timedelta(minutes=46)), now)


def test_a_broadcast_with_an_end_is_never_live():
    now = _noon(LIVE_TODAY)
    row = _on_air(now - dt.timedelta(minutes=5), ended_at="2026-08-22T11:58:00+00:00")
    assert "LIVE NOW" not in _live_post(row, now)


def test_a_broadcast_filed_under_yesterday_is_still_the_event_on_air():
    """One that began before midnight at the venue and is still going."""
    now = _noon(LIVE_TODAY)
    row = _on_air(now - dt.timedelta(minutes=5), stream_day="2026-08-21", day_number=1)
    text = _live_post(row, now)

    assert text.splitlines()[0].startswith("\U0001f534 LIVE NOW")
    assert "21.08 — <a" in text


def test_a_finished_run_never_says_live_now():
    after = _noon(dt.date(2026, 8, 25))
    text = _live_post(_on_air(after - dt.timedelta(minutes=5)), after, dt.date(2026, 8, 23))

    assert "Finished" in text
    assert "LIVE NOW" not in text


def test_an_archived_day_is_labelled_by_its_date_not_a_day_number():
    """The broadcaster numbers its days from its first stream: on the 2026 IWWF
    Worlds the video on day 4 of the run was titled `Day 1`. The date is the one
    label both counts agree on."""
    event = _event(
        name="2026 IWWF World Wakesurf Championships",
        start_date="2026-10-09",
        end_date="2026-10-17",
        timezone="Asia/Shanghai",
    )
    rows = [
        _row("2026-10-12", "https://www.youtube.com/watch?v=IdjBMbtNr48",
             day_number=4, title="Worlds - Day 1"),
        _row("2026-10-13", "https://www.youtube.com/watch?v=QUXKjYyksDg",
             day_number=5, title="Worlds - Day 2 - Opening Ceremony"),
    ]

    text = render_day(event, today=dt.date(2026, 10, 13), streams=rows,
                      now=_noon(dt.date(2026, 10, 13)))

    archive = text.split(render_mod.EARLIER_DAYS)[1]
    assert archive.strip() == (
        '▶️ 12.10 — <a href="https://www.youtube.com/watch?v=IdjBMbtNr48">replay</a>'
    )
    assert "Day 4 —" not in text
    # The header still counts the run's own days.
    assert "▶️ Day 5 of 9" in text
