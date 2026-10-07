"""The per-day stream table: which day a row is about, and what earns one.

Two things are being pinned down. The day arithmetic, because a row filed under
the wrong day is tomorrow's post linking today's finished broadcast. And what
the check's answer is allowed to become: a `channel` link is where a stream is
expected to appear, and storing one in the column a post links to would send a
reader to an empty channel.
"""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from wsnotifier import streams
from wsnotifier.models import Event, EventStream, Report

DAY = dt.date(2026, 9, 1)
NOW = dt.datetime(2026, 9, 1, 6, 0, tzinfo=dt.timezone.utc)
AT_FIVE = dt.datetime(2026, 9, 1, 17, 0, tzinfo=dt.timezone.utc)


@pytest.fixture
def make_event(session):
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()

    def build(**overrides) -> Event:
        event = Event(
            name=overrides.pop("name", "Test Cup"),
            name_en=None,
            level="local",
            start_date=overrides.pop("start_date", DAY),
            end_date=overrides.pop("end_date", None),
            timezone=overrides.pop("timezone", None),
            date_confidence="announced",
            country="Poland",
            city="Somewhere",
            venue=None,
            organizer=None,
            sanctioning_body=None,
            registration_deadline=None,
            registration_url=None,
            participants_url=None,
            judges_url=None,
            categories=[],
            source_url="https://example.org/test-cup",
            notes=None,
            wakesurf_only=True,
            first_seen_report_id=report.id,
            **overrides,
        )
        session.add(event)
        session.flush()
        return event

    return build


def _link(**overrides) -> dict:
    record = {
        "url": "https://youtube.com/watch?v=abc",
        "kind": "event_stream",
        "platform": "youtube",
        "title": "Finals",
        "title_en": None,
        "label": "Finals",
        "day_number": None,
        "starts_at": None,
        "evidence": "the page carries the player",
    }
    record.update(overrides)
    return record


def _check(event, status="confirmed", links=None, day_number=1) -> dict:
    return {
        "id": str(event.id),
        "name": event.name,
        "day_number": day_number,
        "platforms_used": [],
        "stream_status": status,
        "stored_url_status": "absent",
        "links": [_link()] if links is None else links,
        "pages_checked": ["https://example.org/test-cup"],
        "note": None,
    }


def _payload(*checks) -> dict:
    return {"checked": list(checks), "report": {"comment": "", "platform_notes": []}}


# --- which day a row is about ---------------------------------------------


@pytest.mark.parametrize(
    ("day", "expected"),
    [(DAY, 1), (DAY + dt.timedelta(days=1), 2), (DAY + dt.timedelta(days=2), 3)],
)
def test_each_day_of_a_run_gets_its_own_number(make_event, day, expected):
    event = make_event(end_date=DAY + dt.timedelta(days=2))
    assert streams.day_number_for(event, day) == expected


def test_a_single_day_event_is_day_one(make_event):
    assert streams.day_number_for(make_event(), DAY) == 1


def test_a_day_outside_the_run_is_clamped_into_it(make_event):
    """A targeted `wsnotifier live` can name an event that is not running today.

    Day 0 and day 4-of-3 are not days the competition has, and the unique index
    would store either happily.
    """
    event = make_event(end_date=DAY + dt.timedelta(days=2))
    assert streams.day_number_for(event, DAY - dt.timedelta(days=5)) == 1
    assert streams.day_number_for(event, DAY + dt.timedelta(days=9)) == 3


def test_the_day_number_and_the_date_are_inverses(make_event):
    event = make_event(end_date=DAY + dt.timedelta(days=2))
    for number in (1, 2, 3):
        assert streams.day_number_for(event, streams.day_for(event, number)) == number


def test_an_end_date_before_the_start_is_one_day_not_a_crash(make_event):
    """A contradiction in the row is worth a wrong span, not a broken ticker."""
    event = make_event(end_date=DAY - dt.timedelta(days=3))
    assert streams.total_days(event) == 1


# --- writing a row ---------------------------------------------------------


def test_a_row_is_written_with_the_date_its_number_implies(session, make_event):
    event = make_event(end_date=DAY + dt.timedelta(days=2))
    row, created = streams.upsert(
        session, event, day_number=2, url="https://x.example/s", starts_at=None
    )
    session.flush()

    assert created
    assert row.stream_day == DAY + dt.timedelta(days=1)


def test_a_second_answer_about_one_broadcast_corrects_its_row(session, make_event):
    """The check re-runs all day; the 15:00 answer corrects the 07:00 one.

    Keyed on the URL, so this is the same broadcast learning a start time rather
    than the day learning a second one.
    """
    event = make_event()
    streams.upsert(
        session, event, day_number=1, url="https://x.example/s", starts_at=None
    )
    session.flush()

    row, created = streams.upsert(
        session, event, day_number=1, url="https://x.example/s", starts_at=AT_FIVE
    )
    session.flush()

    assert not created
    assert row.starts_at == AT_FIVE
    assert row.updated_at is not None
    assert session.scalar(select(func.count()).select_from(EventStream)) == 1


def test_a_second_broadcast_on_one_day_is_a_second_row(session, make_event):
    """A feed that drops and restarts is two videos, not one corrected one.

    This is the regression the per-broadcast key exists for: when the row was
    keyed on the day, part 2 overwrote part 1 and the post could only ever link
    whichever the last check happened to mention.
    """
    event = make_event()
    streams.upsert(
        session, event, day_number=1, url="https://x.example/part-1", starts_at=None
    )
    streams.upsert(
        session, event, day_number=1, url="https://x.example/part-2", starts_at=AT_FIVE
    )
    session.flush()

    assert session.scalar(select(func.count()).select_from(EventStream)) == 2


def test_a_link_fills_the_days_placeholder_rather_than_sitting_beside_it(
    session, make_event
):
    """A `scheduled` check knows the hour first; the link arrives on a later tick.

    Two rows would leave the day carrying a phantom broadcast with a time and
    nowhere to watch it, for the rest of its life.
    """
    event = make_event()
    streams.upsert(session, event, day_number=1, url=None, starts_at=AT_FIVE)
    session.flush()

    row, created = streams.upsert(
        session, event, day_number=1, url="https://x.example/s", starts_at=None
    )
    session.flush()

    assert not created
    assert (row.url, row.starts_at) == ("https://x.example/s", AT_FIVE)
    assert session.scalar(select(func.count()).select_from(EventStream)) == 1


def test_a_missing_start_time_never_clears_a_stored_one(session, make_event):
    """An earlier check read it; a later check that did not must not unsay it."""
    event = make_event()
    streams.upsert(
        session, event, day_number=1, url="https://x.example/s", starts_at=AT_FIVE
    )
    session.flush()

    row, _ = streams.upsert(
        session, event, day_number=1, url="https://x.example/s", starts_at=None
    )
    session.flush()

    assert row.starts_at == AT_FIVE


def test_two_days_of_one_event_are_two_rows(session, make_event):
    """The whole point: a three-day championship keeps one event row and gains three."""
    event = make_event(end_date=DAY + dt.timedelta(days=2))
    streams.upsert(session, event, day_number=1, url="https://x.example/1", starts_at=None)
    streams.upsert(session, event, day_number=2, url="https://x.example/2", starts_at=None)
    session.flush()

    assert session.scalar(select(func.count()).select_from(EventStream)) == 2


def test_an_answer_with_nothing_in_it_writes_no_row(session, make_event):
    """A row says something or it does not exist - and the CHECK agrees."""
    row, created = streams.upsert(
        session, make_event(), day_number=1, url=None, starts_at=None
    )
    session.flush()

    assert (row, created) == (None, False)
    assert session.scalar(select(func.count()).select_from(EventStream)) == 0


def test_the_database_refuses_a_second_row_for_one_broadcast(session, make_event):
    """`upsert` corrects a broadcast's row; the index is what makes that the only way."""
    event = make_event()
    for _ in range(2):
        session.add(
            EventStream(
                event_id=event.id,
                day_number=1,
                stream_day=DAY,
                url="https://x.example/s",
                starts_at=None,
            )
        )
    with pytest.raises(IntegrityError):
        session.flush()


def test_the_database_refuses_a_second_placeholder_for_one_day(session, make_event):
    """A day waiting for its link waits once, however many ticks ask."""
    event = make_event()
    for _ in range(2):
        session.add(
            EventStream(
                event_id=event.id,
                day_number=1,
                stream_day=DAY,
                url=None,
                starts_at=AT_FIVE,
            )
        )
    with pytest.raises(IntegrityError):
        session.flush()


def test_the_database_refuses_a_row_that_says_nothing(session, make_event):
    """An empty row and a stream that was taken down would look the same."""
    session.add(
        EventStream(
            event_id=make_event().id,
            day_number=1,
            stream_day=DAY,
            url=None,
            starts_at=None,
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


def test_the_database_refuses_a_day_number_below_one(session, make_event):
    session.add(
        EventStream(
            event_id=make_event().id,
            day_number=0,
            stream_day=DAY,
            url="https://x.example/s",
            starts_at=None,
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


# --- what the check's answer becomes --------------------------------------


def test_a_confirmed_check_stores_its_stream(session, make_event):
    event = make_event()
    counts = streams.record_check(
        session, [event], _payload(_check(event)), day=DAY, now=NOW
    )
    session.flush()

    assert (counts.written, counts.skipped) == (1, 0)
    row = session.scalars(select(EventStream)).one()
    assert row.url == "https://youtube.com/watch?v=abc"
    assert row.day_number == 1


def test_a_permanent_url_beats_a_channel_alias(session, make_event):
    """`/@handle/live` resolves to whatever is live *now*.

    It is right today and points at some other competition next week, and a row
    outlives the post that printed it.
    """
    event = make_event()
    counts = streams.record_check(
        session,
        [event],
        _payload(
            _check(
                event,
                links=[
                    _link(url="https://www.youtube.com/@wakesurf/live"),
                    _link(url="https://www.youtube.com/live/real-video-id"),
                ],
            )
        ),
        day=DAY,
        now=NOW,
    )
    session.flush()

    assert counts.written == 1
    assert session.scalars(select(EventStream)).one().url == (
        "https://www.youtube.com/live/real-video-id"
    )


def test_an_alias_is_still_stored_when_it_is_all_there_is(session, make_event):
    event = make_event()
    streams.record_check(
        session,
        [event],
        _payload(
            _check(event, links=[_link(url="https://www.youtube.com/@wakesurf/live")])
        ),
        day=DAY,
        now=NOW,
    )
    session.flush()

    assert session.scalars(select(EventStream)).one().url == (
        "https://www.youtube.com/@wakesurf/live"
    )


def test_a_likely_check_with_only_a_channel_stores_nothing(session, make_event):
    """A channel is where a stream would appear. It is not one.

    `likely` is the honest status for "this organizer streams comparable
    events", and putting its channel link in the column a post links to would
    send a reader to an empty page.
    """
    event = make_event()
    counts = streams.record_check(
        session,
        [event],
        _payload(
            _check(
                event,
                status="likely",
                links=[_link(kind="channel", url="https://www.youtube.com/@wakesurf")],
            )
        ),
        day=DAY,
        now=NOW,
    )
    session.flush()

    assert (counts.written, counts.skipped) == (0, 1)
    assert session.scalar(select(func.count()).select_from(EventStream)) == 0


def test_a_scheduled_check_with_only_a_time_still_earns_a_row(session, make_event):
    """It knows the hour before it knows the link, and the hour is worth having."""
    event = make_event()
    counts = streams.record_check(
        session,
        [event],
        _payload(
            _check(
                event,
                status="scheduled",
                links=[
                    _link(
                        kind="announcement",
                        url="https://example.org/news",
                        starts_at="2026-09-01T17:00:00+00:00",
                    )
                ],
            )
        ),
        day=DAY,
        now=NOW,
    )
    session.flush()

    assert counts.written == 1
    row = session.scalars(select(EventStream)).one()
    assert (row.url, row.starts_at) == (None, AT_FIVE)


def test_a_time_on_another_link_still_reaches_the_row(session, make_event):
    """The announcement prints the schedule; the stream URL carries no time."""
    event = make_event()
    streams.record_check(
        session,
        [event],
        _payload(
            _check(
                event,
                links=[
                    _link(),
                    _link(
                        kind="announcement",
                        url="https://example.org/news",
                        starts_at="2026-09-01T17:00:00+00:00",
                    ),
                ],
            )
        ),
        day=DAY,
        now=NOW,
    )
    session.flush()

    row = session.scalars(select(EventStream)).one()
    assert (row.url, row.starts_at) == ("https://youtube.com/watch?v=abc", AT_FIVE)


def test_a_start_time_with_no_offset_is_not_stored(session, make_event):
    """The skill emits null rather than a guessed zone, so this should not arise.

    If it does, a time nobody can place is worse than no time: it would arm the
    retry ladder at an hour that means nothing.
    """
    event = make_event()
    streams.record_check(
        session,
        [event],
        _payload(_check(event, links=[_link(starts_at="2026-09-01T17:00:00")])),
        day=DAY,
        now=NOW,
    )
    session.flush()

    assert session.scalars(select(EventStream)).one().starts_at is None


@pytest.mark.parametrize("status", ["too_early", "none_found", "unreachable"])
def test_a_status_outside_the_whitelist_stores_nothing_of_its_own(
    session, make_event, status
):
    """checked-and-nothing, checked-and-too-soon, could-not-check.

    None of the three is a fact about where or when a broadcast is, so none of
    them earns the placeholder row a `scheduled` check gets. The whitelist is the
    same one that puts a stream in the channel.
    """
    event = make_event()
    counts = streams.record_check(
        session,
        [event],
        _payload(_check(event, status=status, links=[])),
        day=DAY,
        now=NOW,
    )
    session.flush()

    assert (counts.written, counts.skipped) == (0, 1)
    assert session.scalar(select(func.count()).select_from(EventStream)) == 0


@pytest.mark.parametrize("status", ["too_early", "none_found", "unreachable"])
def test_a_broadcast_found_on_a_verdictless_day_is_still_stored(
    session, make_event, status
):
    """The day-3 premiere found by a day-1 sweep that came up empty for day 1.

    `stream_status` answers for the day the check was asked about; a link is a
    fact about a broadcast, and `SKILL.md` asks for every day of the run. The two
    disagreeing is the ordinary case on a multi-day competition, not a
    contradiction - and the sweep's one real finding must not be thrown away for
    the sake of the day's verdict.
    """
    event = make_event(end_date=DAY + dt.timedelta(days=2))
    counts = streams.record_check(
        session,
        [event],
        _payload(
            _check(
                event,
                status=status,
                links=[_link(url="https://x.example/day-3", day_number=3)],
            )
        ),
        day=DAY,
        now=NOW,
    )
    session.flush()

    row = session.scalars(select(EventStream)).one()
    assert (row.day_number, row.url) == (3, "https://x.example/day-3")
    assert (counts.written, counts.other_day) == (1, 1)


def test_day_two_is_stored_beside_day_one_not_over_it(session, make_event):
    """The competition this whole table exists for."""
    event = make_event(end_date=DAY + dt.timedelta(days=2))
    streams.record_check(
        session,
        [event],
        _payload(_check(event, links=[_link(url="https://x.example/day-1")])),
        day=DAY,
        now=NOW,
    )
    streams.record_check(
        session,
        [event],
        _payload(_check(event, day_number=2, links=[_link(url="https://x.example/day-2")])),
        day=DAY + dt.timedelta(days=1),
        now=NOW,
    )
    session.flush()

    rows = session.scalars(select(EventStream).order_by(EventStream.day_number)).all()
    assert [(r.day_number, r.url) for r in rows] == [
        (1, "https://x.example/day-1"),
        (2, "https://x.example/day-2"),
    ]


def test_a_per_event_day_override_files_the_answer_on_its_own_day(session, make_event):
    """The retry ladder's case: one tick, two watches, two different days.

    `watches.select_due` is deliberately unfiltered by `watch_day`, so a venue
    whose local day has not turned over is re-checked alongside one whose has.
    """
    event = make_event(end_date=DAY + dt.timedelta(days=2))
    yesterday = DAY  # this event's day 1, while the tick itself runs on day 2
    counts = streams.record_check(
        session,
        [event],
        _payload(_check(event, links=[_link()])),
        day=DAY + dt.timedelta(days=1),
        days={event.id: yesterday},
        now=NOW,
    )
    session.flush()

    assert counts.written == 1
    assert session.scalars(select(EventStream)).one().day_number == 1


def test_an_id_the_export_never_sent_is_skipped(session, make_event):
    """`livestream.id_errors` fails the run first; this is the second line."""
    event = make_event()
    stranger = _check(event)
    stranger["id"] = "8f2a1c44-9e3b-4d17-a0c5-1b6e2f7d3a90"

    counts = streams.record_check(session, [event], _payload(stranger), day=DAY, now=NOW)
    session.flush()

    assert (counts.written, counts.skipped) == (0, 1)
    assert session.scalar(select(func.count()).select_from(EventStream)) == 0


# --- which day the check's links belong to --------------------------------
#
# The CWSA European Championship of 2026-08-30: the day-2 answer carried day 1's
# broadcast, `best_stream_link` preferred it for starting earlier, and the day-2
# post linked it as live. Every link is dated before any of it is stored now.

EURO_DAY_1 = "https://www.youtube.com/watch?v=R47XgXu6dK8"
EURO_DAY_2 = "https://www.youtube.com/watch?v=wne7D18ZqBg"
SECOND = DAY + dt.timedelta(days=1)


def _all(session) -> list[EventStream]:
    return list(session.scalars(select(EventStream).order_by(EventStream.url)))


def _at(day: dt.date, hour: int, minute: int = 0) -> str:
    return dt.datetime.combine(
        day, dt.time(hour, minute), tzinfo=dt.timezone.utc
    ).isoformat()


def test_another_days_broadcast_never_becomes_this_days(session, make_event):
    """The reported bug at the table: day 2's row held day 1's video."""
    event = make_event(end_date=SECOND, timezone="Europe/Belgrade")
    check = _check(
        event,
        day_number=2,
        links=[
            _link(url=EURO_DAY_2, label="… - Day 2", starts_at=_at(SECOND, 8)),
            _link(url=EURO_DAY_1, label="… - Day 1", starts_at=_at(DAY, 8, 6)),
        ],
    )

    counts = streams.record_check(session, [event], _payload(check), day=SECOND, now=NOW)
    session.flush()

    rows = {row.url: row for row in _all(session)}
    assert rows[EURO_DAY_2].stream_day == SECOND
    assert rows[EURO_DAY_1].stream_day == DAY
    assert counts.other_day == 1


def test_tomorrows_broadcast_is_stored_against_tomorrow(session, make_event):
    """The same rule pointing forwards, which is the half the skill now works.

    A premiere scheduled for day 2 is on the channel while day 1 is on air, and
    the check reports both. Day 1's post never shows it (`render.render_day`
    stops at today), and day 2's sweep finds the row already waiting.
    """
    event = make_event(end_date=SECOND, timezone="Europe/Belgrade")
    check = _check(
        event,
        links=[
            _link(url=EURO_DAY_1, label="… - Day 1", starts_at=_at(DAY, 8, 6)),
            _link(url=EURO_DAY_2, label="… - Day 2", starts_at=_at(SECOND, 8)),
        ],
    )

    counts = streams.record_check(session, [event], _payload(check), day=DAY, now=NOW)
    session.flush()

    rows = {row.url: row for row in _all(session)}
    assert rows[EURO_DAY_1].day_number == 1
    assert rows[EURO_DAY_2].day_number == 2
    assert counts.other_day == 1


def test_a_links_own_day_number_files_it_without_a_timestamp(session, make_event):
    """A schedule row naming day 3 and no hour anyone could place.

    Before the field existed this landed on the day being checked, which is where
    a link with nothing to date it still goes.
    """
    event = make_event(end_date=DAY + dt.timedelta(days=2))
    check = _check(
        event,
        links=[_link(url="https://x.example/day-3", label="Pro final", day_number=3)],
    )

    counts = streams.record_check(session, [event], _payload(check), day=DAY, now=NOW)
    session.flush()

    row = session.scalars(select(EventStream)).one()
    assert (row.day_number, row.stream_day) == (3, DAY + dt.timedelta(days=2))
    assert counts.other_day == 1


def test_the_venues_zone_decides_which_day_a_broadcast_belongs_to(session, make_event):
    """19:00 in America/Chicago is midnight UTC. Dated in UTC it is tomorrow's."""
    event = make_event(end_date=SECOND, timezone="America/Chicago")
    check = _check(
        event, links=[_link(url="https://x.example/final", starts_at=_at(SECOND, 1))]
    )

    streams.record_check(session, [event], _payload(check), day=DAY, now=NOW)
    session.flush()

    assert [row.stream_day for row in _all(session)] == [DAY]


def test_a_broadcast_dated_outside_the_run_is_not_a_day_of_it(session, make_event):
    """Whatever it is, there is no row it could honestly occupy."""
    event = make_event()
    check = _check(
        event,
        links=[_link(url="https://x.example/last-year", starts_at=_at(DAY, 9))],
    )
    check["links"][0]["starts_at"] = _at(DAY - dt.timedelta(days=40), 9)

    counts = streams.record_check(session, [event], _payload(check), day=DAY, now=NOW)
    session.flush()

    assert _all(session) == []
    assert counts.other_day == 1


def test_every_part_of_a_day_earns_its_own_row(session, make_event):
    """Four broadcasts, four rows. One row per day kept whichever came last."""
    event = make_event()
    parts = [
        _link(url=f"https://x.example/{n}", starts_at=_at(DAY, 14 + n))
        for n in range(4)
    ]

    counts = streams.record_check(
        session, [event], _payload(_check(event, links=parts)), day=DAY, now=NOW
    )
    session.flush()

    assert counts.written == 4
    assert len(_all(session)) == 4


def test_a_part_reported_once_is_not_deleted_when_the_next_check_forgets_it(
    session, make_event
):
    """Additive: a part the afternoon check does not mention is history, not a correction."""
    event = make_event()
    first = _link(url="https://x.example/1", starts_at=_at(DAY, 14))
    second = _link(url="https://x.example/2", starts_at=_at(DAY, 16))

    streams.record_check(
        session, [event], _payload(_check(event, links=[first, second])), day=DAY, now=NOW
    )
    session.flush()
    streams.record_check(
        session, [event], _payload(_check(event, links=[second])), day=DAY, now=NOW
    )
    session.flush()

    assert {row.url for row in _all(session)} == {
        "https://x.example/1",
        "https://x.example/2",
    }


def test_a_wrong_link_can_be_forgotten(session, make_event):
    """The escape hatch additive storage needs."""
    event = make_event()
    streams.record_check(
        session,
        [event],
        _payload(_check(event, links=[_link(url="https://x.example/wrong")])),
        day=DAY,
        now=NOW,
    )
    session.flush()

    assert streams.forget(session, event.id, "https://x.example/wrong")
    session.flush()
    assert _all(session) == []
    assert not streams.forget(session, event.id, "https://x.example/wrong")


def test_a_time_read_off_another_days_link_never_becomes_this_days(session, make_event):
    """An announcement prints the whole schedule; only this day's hour is this day's."""
    event = make_event(end_date=SECOND)
    check = _check(
        event,
        status="scheduled",
        links=[
            _link(
                url="https://x.example/news",
                kind="announcement",
                starts_at=_at(SECOND, 9),
            )
        ],
    )

    streams.record_check(session, [event], _payload(check), day=DAY, now=NOW)
    session.flush()

    assert _all(session) == []


def test_a_part_never_borrows_another_parts_start_time(session, make_event):
    """Give part 2 part 1's hour and the post says the day starts twice."""
    event = make_event()
    timed = _link(url="https://x.example/1", starts_at=_at(DAY, 14))
    untimed = _link(url="https://x.example/2", starts_at=None)

    streams.record_check(
        session, [event], _payload(_check(event, links=[timed, untimed])), day=DAY, now=NOW
    )
    session.flush()

    rows = {row.url: row for row in _all(session)}
    assert rows["https://x.example/1"].starts_at is not None
    assert rows["https://x.example/2"].starts_at is None


# --- the broadcast's title ------------------------------------------------


def test_a_links_title_and_its_english_reach_the_row(session, make_event):
    event = make_event()
    link = _link(
        title="Dia 3 - Campeonato Brasileiro",
        title_en="Day 3 - Brazilian Championship",
    )
    streams.record_check(session, [event], _payload(_check(event, links=[link])), day=DAY)
    (row,) = _all(session)
    assert row.title == "Dia 3 - Campeonato Brasileiro"
    assert row.title_en == "Day 3 - Brazilian Championship"


def test_a_later_check_with_no_title_does_not_erase_the_stored_one(session, make_event):
    """A None never unsays what an earlier check knew - the rule `starts_at` follows."""
    event = make_event()
    titled = _link(title="Finals day", title_en=None)
    streams.record_check(session, [event], _payload(_check(event, links=[titled])), day=DAY)
    untitled = _link(title=None, title_en=None)
    streams.record_check(session, [event], _payload(_check(event, links=[untitled])), day=DAY)
    (row,) = _all(session)
    assert row.title == "Finals day"


def test_a_blank_title_is_no_title(session, make_event):
    event = make_event()
    link = _link(title="   ", title_en="")
    streams.record_check(session, [event], _payload(_check(event, links=[link])), day=DAY)
    (row,) = _all(session)
    assert row.title is None
    assert row.title_en is None


# --- placeholder starts ------------------------------------------------------
#
# The 2026 CWSA World Championship, 6-10 October on the Edo River. CWSA
# batch-scheduled Day2, DAY3 and DAY4 on YouTube within three minutes of each
# other on 6 October; at the 07:02 UTC check on the 7th all three were still
# `upcoming`. The timestamp outranked the titles, all three were filed under
# day 2, and the post read `Day2 (feed 2, feed 3)`.

CWSA_START = dt.date(2026, 10, 6)
CWSA_CHECK = dt.datetime(2026, 10, 7, 7, 7, tzinfo=dt.timezone.utc)
CWSA_DAY2 = "https://www.youtube.com/watch?v=LcKzkF_zgjw"
CWSA_DAY3 = "https://www.youtube.com/watch?v=x_sIJN6phFA"
CWSA_DAY4 = "https://www.youtube.com/watch?v=Yr-Venqdg40"
CWSA_VIDEOS = [
    (CWSA_DAY2, "2026 CWSA World Championship Day2", "2026-10-06T20:00:00+00:00", 2),
    (CWSA_DAY3, "2026 CWSA World Championship DAY3", "2026-10-06T20:01:16+00:00", 3),
    (CWSA_DAY4, "2026 CWSA World Championship DAY4", "2026-10-06T20:03:19+00:00", 4),
]


def _cwsa(make_event) -> Event:
    return make_event(
        name="2026 CWSA World Championship",
        start_date=CWSA_START,
        end_date=dt.date(2026, 10, 10),
        timezone="Asia/Tokyo",
    )


def _cwsa_links(*, day_numbers: bool = True) -> list[dict]:
    return [
        _link(
            url=url,
            title=title,
            label=None,
            starts_at=start,
            day_number=number if day_numbers else None,
        )
        for url, title, start, number in CWSA_VIDEOS
    ]


def _cwsa_videos(state: str = "upcoming") -> dict[str, dict]:
    """What the pipeline itself read off the channel, by video id."""
    return {
        url.rsplit("=", 1)[1]: {
            "video_id": url.rsplit("=", 1)[1],
            "url": url,
            "title": title,
            "state": state,
            "starts_at": start,
        }
        for url, title, start, _ in CWSA_VIDEOS
    }


def _by_url(session) -> dict[str, EventStream]:
    return {row.url: row for row in _all(session)}


def _days(session) -> list[int]:
    rows = _by_url(session)
    return [rows[url].day_number for url in (CWSA_DAY2, CWSA_DAY3, CWSA_DAY4)]


def _record_cwsa(session, event, links, *, videos=None, now=CWSA_CHECK):
    return streams.record_check(
        session,
        [event],
        _payload(_check(event, links=links, day_number=2)),
        day=dt.date(2026, 10, 7),
        now=now,
        videos=videos,
    )


def _utc(day: dt.date, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour, minute), tzinfo=dt.timezone.utc)


def test_a_batch_scheduled_run_files_each_video_under_its_own_day(session, make_event):
    """The 2026-10-07 incident, end to end at the table."""
    event = _cwsa(make_event)

    counts = _record_cwsa(session, event, _cwsa_links(), videos=_cwsa_videos())

    assert _days(session) == [2, 3, 4]
    assert _by_url(session)[CWSA_DAY3].stream_day == dt.date(2026, 10, 8)
    # Every one was still waiting eleven hours past its "start": none of those
    # times is stored, Day2's included.
    assert all(row.starts_at is None for row in _all(session))
    assert counts.distrusted == 3
    assert counts.moves == ()


def test_the_titles_alone_still_file_the_run_correctly(session, make_event):
    """No pipeline read and no day numbers: the `Day N` titles have to do it.

    Day2's clock lands on 7 October in Tokyo, the day its title names, so it is
    kept. DAY3's and DAY4's land before the days theirs name.
    """
    event = _cwsa(make_event)

    counts = _record_cwsa(session, event, _cwsa_links(day_numbers=False))

    rows = _by_url(session)
    assert _days(session) == [2, 3, 4]
    assert rows[CWSA_DAY2].starts_at == _utc(dt.date(2026, 10, 6), 20)
    assert rows[CWSA_DAY3].starts_at is None
    assert rows[CWSA_DAY4].starts_at is None
    assert counts.distrusted == 2


def test_the_next_morning_keeps_the_hand_repair(session, make_event):
    """Rows 43 and 44 were moved by hand. The next check must not move them back."""
    event = _cwsa(make_event)
    for url, title, _, number in CWSA_VIDEOS:
        streams.upsert(
            session, event, day_number=number, url=url, starts_at=None,
            title=title, now=CWSA_CHECK,
        )

    counts = _record_cwsa(
        session,
        event,
        _cwsa_links(),
        videos=_cwsa_videos(),
        now=CWSA_CHECK + dt.timedelta(days=1),
    )

    assert _days(session) == [2, 3, 4]
    assert all(row.starts_at is None for row in _all(session))
    assert counts.moves == ()


def test_the_misfiled_rows_heal_and_the_move_is_reported(session, make_event):
    """Prod as it stood before the repair: all three on day 2 with the fake times."""
    event = _cwsa(make_event)
    for url, title, start, _ in CWSA_VIDEOS:
        streams.upsert(
            session, event, day_number=2, url=url,
            starts_at=dt.datetime.fromisoformat(start), title=title, now=CWSA_CHECK,
        )

    counts = _record_cwsa(session, event, _cwsa_links(), videos=_cwsa_videos())

    assert _days(session) == [2, 3, 4]
    assert all(row.starts_at is None for row in _all(session))
    assert sorted(counts.moves) == [
        "2026 CWSA World Championship DAY3 day 2→3",
        "2026 CWSA World Championship DAY4 day 2→4",
    ]


def test_an_aired_video_still_carrying_a_placeholder_is_filed_by_its_title(
    session, make_event
):
    """Tomorrow's likely shape: DAY3 has aired, and its link still carries the
    batch time. The title-day signal does not depend on the video's state."""
    event = _cwsa(make_event)
    links = [link for link in _cwsa_links(day_numbers=False) if link["url"] == CWSA_DAY3]

    _record_cwsa(session, event, links, videos=_cwsa_videos(state="ended"))

    assert _by_url(session)[CWSA_DAY3].day_number == 3


# The clock must still win wherever it is not a placeholder.


def test_a_day_one_title_airing_on_calendar_day_two_keeps_its_clock(session, make_event):
    """Stored dates that include a practice day: the organiser's Day 1 is our day 2.

    The title names an *earlier* day than the clock, and placeholders are only
    ever scheduled ahead, so this is a real time and it decides.
    """
    event = make_event(end_date=DAY + dt.timedelta(days=2))
    link = _link(title="Test Cup Day 1", label=None, starts_at=_at(SECOND, 10))

    counts = streams.record_check(
        session,
        [event],
        _payload(_check(event, links=[link], day_number=2)),
        day=SECOND,
        now=_utc(SECOND, 12),
    )

    (row,) = _all(session)
    assert row.day_number == 2
    assert row.starts_at == _utc(SECOND, 10)
    assert counts.distrusted == 0


def test_a_stream_running_late_keeps_its_scheduled_time(session, make_event):
    """Thirty minutes past its start and still waiting is a late start, not a fake."""
    event = make_event()
    link = _link(starts_at=_at(DAY, 10))
    videos = {"abc": {"video_id": "abc", "state": "upcoming", "starts_at": _at(DAY, 10)}}

    counts = streams.record_check(
        session, [event], _payload(_check(event, links=[link])), day=DAY,
        now=_utc(DAY, 10, 30), videos=videos,
    )

    (row,) = _all(session)
    assert row.starts_at == _utc(DAY, 10)
    assert counts.distrusted == 0


def test_a_live_broadcast_is_never_judged_a_stale_schedule(session, make_event):
    """Stale means still `upcoming`. A stream that went live hours ago is on air."""
    event = make_event()
    link = _link(starts_at=_at(DAY, 6))
    videos = {"abc": {"video_id": "abc", "state": "live", "starts_at": _at(DAY, 6)}}

    counts = streams.record_check(
        session, [event], _payload(_check(event, links=[link])), day=DAY,
        now=_utc(DAY, 15), videos=videos,
    )

    (row,) = _all(session)
    assert row.starts_at == _utc(DAY, 6)
    assert counts.distrusted == 0


def test_an_untitled_link_is_dated_by_its_clock(session, make_event):
    event = make_event(end_date=SECOND)
    link = _link(title=None, label=None, starts_at=_at(SECOND, 9))

    streams.record_check(
        session, [event], _payload(_check(event, links=[link])), day=DAY, now=NOW
    )

    (row,) = _all(session)
    assert row.day_number == 2


def test_a_missing_time_still_never_unsays_a_stored_one(session, make_event):
    """Clearing is for a placeholder only; a check that read no time keeps the old."""
    event = make_event()
    streams.record_check(
        session, [event], _payload(_check(event, links=[_link(starts_at=_at(DAY, 10))])),
        day=DAY, now=NOW,
    )

    streams.record_check(
        session, [event], _payload(_check(event, links=[_link(starts_at=None)])),
        day=DAY, now=NOW,
    )

    (row,) = _all(session)
    assert row.starts_at == _utc(DAY, 10)


def test_a_placeholder_never_clears_an_announced_hour_on_a_url_less_row(
    session, make_event
):
    """A `scheduled` row's hour came off an announcement, not off this video."""
    event = _cwsa(make_event)
    announced = dt.datetime(2026, 10, 8, 0, 30, tzinfo=dt.timezone.utc)
    streams.upsert(
        session, event, day_number=3, url=None, starts_at=announced, now=CWSA_CHECK
    )
    links = [link for link in _cwsa_links() if link["url"] == CWSA_DAY3]

    _record_cwsa(session, event, links, videos=_cwsa_videos())

    (row,) = _all(session)
    assert row.url == CWSA_DAY3
    assert row.starts_at == announced
