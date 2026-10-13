"""The retry ladder: when to look again, and when to stop.

Two things are being pinned down here. The timezone arithmetic, because it
happens exactly once per watch and everything downstream trusts it blindly - a
`deadline_at` an hour out is a stream nobody finds. And the two branches of the
flow: an event whose start time is known waits for it, an event whose start time
is not waits a fixed interval.

The start time now comes from `event_streams`, one row per day, rather than from
a single column on the event - so day two of a championship can have its own,
which is what `test_day_two_of_a_run_can_have_its_own_start` is about.
"""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import func, select

from wsnotifier import streams, watches
from wsnotifier.models import Event, EventStream, Report, StreamWatch

DAY = dt.date(2026, 9, 1)
#: 06:00 UTC on the day - a plausible moment for the morning sweep, and before
#: every deadline the tests below build.
MORNING = dt.datetime(2026, 9, 1, 6, 0, tzinfo=dt.timezone.utc)
#: 09:00 in Warsaw on the day, as the instant a check would have stored. The
#: conversion is the check's, not this module's, which is the change.
AT_NINE_LOCAL = dt.datetime(2026, 9, 1, 7, 0, tzinfo=dt.timezone.utc)
#: An evening final, past the 20:00 deadline hour the guessing is bounded by.
AT_NINE_PM = dt.datetime(2026, 9, 1, 21, 0, tzinfo=dt.timezone.utc)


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


@pytest.fixture
def make_stream(session):
    """One day's stored stream row - what the check writes and the ladder reads."""

    def build(event, day_number, *, url=None, starts_at=None) -> EventStream:
        row = EventStream(
            event_id=event.id,
            day_number=day_number,
            stream_day=streams.day_for(event, day_number),
            url=url or "https://youtube.example/live/day-%d" % day_number,
            starts_at=starts_at,
        )
        session.add(row)
        session.flush()
        return row

    return build


# --- the timezone conversion ---------------------------------------------


def test_the_deadline_is_local_and_stored_as_utc(make_event):
    """20:00 in Tokyo is 11:00 UTC. The ticker only ever sees the second one."""
    event = make_event(timezone="Asia/Tokyo")
    assert watches.deadline_for(event, DAY, 20) == dt.datetime(
        2026, 9, 1, 11, 0, tzinfo=dt.timezone.utc
    )


def test_a_western_deadline_lands_on_the_following_utc_day(make_event):
    """20:00 in Los Angeles is 03:00 UTC tomorrow - the case a UTC-day query drops."""
    event = make_event(timezone="America/Los_Angeles")
    assert watches.deadline_for(event, DAY, 20) == dt.datetime(
        2026, 9, 2, 3, 0, tzinfo=dt.timezone.utc
    )


def test_no_timezone_deadlines_in_utc(make_event):
    """Every row stored before the column existed lands here, so it is the common case."""
    event = make_event(timezone=None)
    assert watches.deadline_for(event, DAY, 20) == dt.datetime(
        2026, 9, 1, 20, 0, tzinfo=dt.timezone.utc
    )


def test_an_unrecognised_zone_falls_back_rather_than_raising(make_event):
    """Ingest should have caught it. If it did not, one wrong deadline beats a dead tick."""
    event = make_event(timezone="Mars/Olympus")
    assert watches.deadline_for(event, DAY, 20) == dt.datetime(
        2026, 9, 1, 20, 0, tzinfo=dt.timezone.utc
    )


def test_the_deadline_hour_is_configurable(make_event):
    event = make_event(timezone="Europe/Warsaw")  # UTC+2 in September
    assert watches.deadline_for(event, DAY, 18) == dt.datetime(
        2026, 9, 1, 16, 0, tzinfo=dt.timezone.utc
    )


# --- start times -----------------------------------------------------------


def test_a_stored_start_is_the_instant_it_was_stored_as(make_stream, make_event):
    """No conversion here any more: the check stored an instant."""
    stream = make_stream(make_event(), 1, starts_at=AT_NINE_LOCAL)
    assert watches.start_instant(stream) == AT_NINE_LOCAL


def test_day_two_of_a_run_can_have_its_own_start(make_stream, make_event):
    """The whole point of the per-day table.

    `events.start_time` described `start_date` and nothing else, so day two of a
    championship fell back to the retry interval however clearly its schedule
    said 09:00. A row per day is what lets each day be waited on.
    """
    event = make_event(start_date=DAY, end_date=DAY + dt.timedelta(days=2))
    day_two = make_stream(event, 2, starts_at=AT_NINE_LOCAL + dt.timedelta(days=1))

    assert watches.start_instant(day_two) == AT_NINE_LOCAL + dt.timedelta(days=1)


def test_no_stored_row_is_unknown():
    assert watches.start_instant(None) is None


def test_a_row_with_a_url_and_no_time_is_still_unknown(make_stream, make_event):
    """A stream was found; when it starts was not. Those are separate facts."""
    stream = make_stream(make_event(), 1, url="https://youtube.example/live/x")
    assert watches.start_instant(stream) is None


# --- which branch a watch takes -------------------------------------------


def test_a_known_start_ahead_of_us_is_when_we_look_again(make_stream, make_event):
    stream = make_stream(
        make_event(), 1, starts_at=dt.datetime(2026, 9, 1, 14, 0, tzinfo=dt.timezone.utc)
    )
    assert watches.first_attempt_at(stream, now=MORNING, retry_hours=3) == dt.datetime(
        2026, 9, 1, 14, 0, tzinfo=dt.timezone.utc
    )


def test_an_unknown_start_falls_back_to_the_interval():
    assert watches.first_attempt_at(None, now=MORNING, retry_hours=3) == dt.datetime(
        2026, 9, 1, 9, 0, tzinfo=dt.timezone.utc
    )


def test_a_start_already_past_falls_back_to_the_interval(make_stream, make_event):
    """The sweep has just looked. Looking again in the same minute buys nothing."""
    stream = make_stream(
        make_event(), 1, starts_at=dt.datetime(2026, 9, 1, 5, 0, tzinfo=dt.timezone.utc)
    )
    assert watches.first_attempt_at(stream, now=MORNING, retry_hours=3) == dt.datetime(
        2026, 9, 1, 9, 0, tzinfo=dt.timezone.utc
    )


# --- seeding ---------------------------------------------------------------


def _seed(session, events, resolved=(), *, now=MORNING, hour=20, retry=3):
    counts = watches.seed(
        session, events, set(resolved), day=DAY,
        deadline_hour=hour, retry_hours=retry, now=now,
    )
    session.flush()
    return counts


def test_an_unresolved_event_earns_a_pending_watch(session, make_event):
    event = make_event(timezone="UTC")
    counts = _seed(session, [event])

    assert (counts.opened, counts.resolved, counts.expired) == (1, 0, 0)
    watch = session.scalars(select(StreamWatch)).one()
    assert watch.state == "pending"
    assert watch.event_id == event.id
    assert watch.watch_day == DAY
    assert watch.attempts == 0


def test_a_resolved_event_earns_no_watch(session, make_event):
    """A stream was found. The question is answered and the post carries the link."""
    event = make_event()
    counts = _seed(session, [event], resolved=[str(event.id)])

    assert (counts.opened, counts.resolved) == (0, 1)
    assert session.scalar(select(func.count()).select_from(StreamWatch)) == 0


def test_seeding_twice_on_one_day_opens_one_watch(session, make_event):
    """A cron tick that fires twice, or a sweep re-run by hand, costs nothing."""
    event = make_event()
    _seed(session, [event])
    counts = _seed(session, [event])

    assert (counts.opened, counts.existing) == (0, 1)
    assert session.scalar(select(func.count()).select_from(StreamWatch)) == 1


def test_a_sweep_after_the_venues_deadline_opens_an_expired_watch(session, make_event):
    """Recorded, not skipped: "looked once, day was over" is its own story."""
    event = make_event(timezone="Asia/Tokyo")  # 20:00 local is 11:00 UTC
    counts = _seed(session, [event], now=dt.datetime(2026, 9, 1, 12, 0, tzinfo=dt.timezone.utc))

    assert (counts.opened, counts.expired) == (0, 1)
    watch = session.scalars(select(StreamWatch)).one()
    assert watch.state == "expired"
    assert watch.closed_at is not None


def test_a_late_start_time_outlives_the_deadline_hour(session, make_event, make_stream):
    """20:00 bounds the guessing. It must not overrule a published start time.

    An evening final at 21:00 would otherwise be given up on before the first
    heat, which is exactly backwards.
    """
    event = make_event(timezone="UTC")
    make_stream(event, 1, starts_at=AT_NINE_PM)
    counts = _seed(session, [event])

    assert (counts.opened, counts.expired) == (1, 0)
    watch = session.scalars(select(StreamWatch)).one()
    assert watch.next_attempt_at == dt.datetime(2026, 9, 1, 21, 0, tzinfo=dt.timezone.utc)
    assert watch.deadline_at > watch.next_attempt_at, "the attempt must be reachable"


def test_a_late_start_gets_its_look_and_then_closes(session, make_event, make_stream):
    """One attempt, at the start. The ladder does not run on into the night."""
    event = make_event(timezone="UTC")
    make_stream(event, 1, starts_at=AT_NINE_PM)
    _seed(session, [event])
    watch = session.scalars(select(StreamWatch)).one()

    watches.record_attempt(
        watch, "none_found", resolved=False, retry_hours=3,
        now=dt.datetime(2026, 9, 1, 21, 0, tzinfo=dt.timezone.utc),
    )
    assert watch.state == "expired"


def test_a_next_attempt_past_the_deadline_never_becomes_pending(session, make_event):
    """17:00 UTC + 3h is past a 20:00 UTC deadline, so there is no look left to make."""
    event = make_event(timezone="UTC")
    counts = _seed(session, [event], now=dt.datetime(2026, 9, 1, 17, 30, tzinfo=dt.timezone.utc))

    assert (counts.opened, counts.expired) == (0, 1)


# --- the ticker's queries --------------------------------------------------


def test_only_due_watches_are_selected(session, make_event, make_stream):
    soon = make_event(name="Soon", timezone="UTC")
    later = make_event(name="Later", timezone="UTC")
    make_stream(
        later, 1, starts_at=dt.datetime(2026, 9, 1, 18, 0, tzinfo=dt.timezone.utc)
    )
    _seed(session, [soon, later])

    # 09:00: the interval watch has come due, the 18:00 one has not.
    due = watches.select_due(session, now=dt.datetime(2026, 9, 1, 9, 30, tzinfo=dt.timezone.utc))
    assert [w.event_id for w in due] == [soon.id]


def test_a_watch_past_its_deadline_is_closed_not_returned(session, make_event):
    event = make_event(timezone="UTC")
    _seed(session, [event])
    evening = dt.datetime(2026, 9, 1, 21, 0, tzinfo=dt.timezone.utc)

    assert watches.expire_overdue(session, now=evening) == 1
    session.flush()
    assert watches.select_due(session, now=evening) == []
    assert session.scalars(select(StreamWatch)).one().state == "expired"


# --- closing a watch -------------------------------------------------------


def test_finding_a_stream_resolves_the_watch(session, make_event):
    event = make_event(timezone="UTC")
    _seed(session, [event])
    watch = session.scalars(select(StreamWatch)).one()

    watches.record_attempt(
        watch, "confirmed", resolved=True, retry_hours=3,
        now=dt.datetime(2026, 9, 1, 9, 0, tzinfo=dt.timezone.utc),
    )

    assert watch.state == "resolved"
    assert watch.last_status == "confirmed"
    assert watch.attempts == 1
    assert watch.closed_at is not None


def test_finding_nothing_re_arms_the_watch(session, make_event):
    event = make_event(timezone="UTC")
    _seed(session, [event])
    watch = session.scalars(select(StreamWatch)).one()

    watches.record_attempt(
        watch, "too_early", resolved=False, retry_hours=3,
        now=dt.datetime(2026, 9, 1, 9, 0, tzinfo=dt.timezone.utc),
    )

    assert watch.state == "pending"
    assert watch.last_status == "too_early"
    assert watch.next_attempt_at == dt.datetime(2026, 9, 1, 12, 0, tzinfo=dt.timezone.utc)


def test_a_re_arm_that_would_land_past_the_deadline_closes_instead(session, make_event):
    """Same outcome as leaving it pending, one fewer agent call."""
    event = make_event(timezone="UTC")
    _seed(session, [event])
    watch = session.scalars(select(StreamWatch)).one()

    watches.record_attempt(
        watch, "none_found", resolved=False, retry_hours=3,
        now=dt.datetime(2026, 9, 1, 18, 0, tzinfo=dt.timezone.utc),
    )

    assert watch.state == "expired"
    assert watch.closed_at is not None


def test_select_by_event_ids_ignores_closed_watches(session, make_event):
    """A watch the deadline closed mid-run must not be reopened by its own result."""
    event = make_event(timezone="UTC")
    _seed(session, [event])
    watch = session.scalars(select(StreamWatch)).one()
    watch.state = "resolved"
    session.flush()

    assert watches.select_by_event_ids(session, [str(event.id)]) == []


# --- the day that begins with no stream link -------------------------------


def _open(session, event, day=DAY, *, now=MORNING, hour=18):
    return watches.open_today(session, [(event, day)], deadline_hour=hour, now=now)


def test_a_day_with_no_link_gets_a_watch_due_at_once(session, make_event):
    event = make_event()
    assert _open(session, event) == 1
    session.flush()

    watch = session.scalars(select(StreamWatch)).one()
    assert (watch.watch_day, watch.state) == (DAY, "pending")
    assert watch.next_attempt_at == MORNING
    assert watches.select_due(session, now=MORNING) == [watch]


def test_a_day_with_a_link_gets_no_watch(session, make_event, make_stream):
    event = make_event()
    make_stream(event, 1)
    assert _open(session, event) == 0
    assert session.scalar(select(func.count()).select_from(StreamWatch)) == 0


def test_another_days_link_does_not_answer_today(session, make_event, make_stream):
    """Day one's broadcast is on the post as a replay. Day two is still open."""
    event = make_event(end_date=DAY + dt.timedelta(days=1))
    make_stream(event, 1)
    assert _open(session, event, DAY + dt.timedelta(days=1)) == 1


def test_a_day_already_watched_is_left_alone(session, make_event):
    """Every tick asks. A closed watch included: the day has had its answer."""
    event = make_event()
    _open(session, event)
    session.flush()
    session.scalars(select(StreamWatch)).one().state = "expired"
    session.flush()

    assert _open(session, event) == 0
    assert session.scalar(select(func.count()).select_from(StreamWatch)) == 1


def test_past_the_deadline_hour_the_day_is_not_searched(session, make_event):
    event = make_event()
    late = dt.datetime(2026, 9, 1, 18, 0, tzinfo=dt.timezone.utc)
    assert _open(session, event, now=late) == 0
    session.flush()
    assert session.scalars(select(StreamWatch)).one().state == "expired"


def test_the_deadline_is_the_venues_evening(session, make_event):
    """Midnight in Hangzhou is 16:00 UTC the day before; 18:00 there is 10:00 UTC."""
    event = make_event(timezone="Asia/Shanghai")
    midnight = dt.datetime(2026, 8, 31, 16, 0, tzinfo=dt.timezone.utc)
    assert _open(session, event, now=midnight) == 1
    session.flush()
    assert session.scalars(select(StreamWatch)).one().deadline_at == dt.datetime(
        2026, 9, 1, 10, 0, tzinfo=dt.timezone.utc
    )
