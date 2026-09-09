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
    """`live-state` read it off the watch page; a later check that did not must not unsay it."""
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


# --- record_broadcast: the lifecycle only ever moves forwards --------------
#
# `youtube.probe` answers None for a timeout, a 404 and a page whose shape has
# changed alike. If a row could be walked backwards, one failed request would
# turn a post that says LIVE NOW into one that says the stream is scheduled.
# Nothing below is allowed to un-live or un-end a broadcast.

LIVE_AT = dt.datetime(2026, 9, 1, 17, 4, tzinfo=dt.timezone.utc)
ENDED_AT = dt.datetime(2026, 9, 1, 19, 31, tzinfo=dt.timezone.utc)


class _Broadcast:
    """Stands in for youtube.Broadcast; record_broadcast reads it by attribute."""

    def __init__(self, *, state, starts_at=None, ended_at=None):
        self.state = state
        self.starts_at = starts_at
        self.ended_at = ended_at

    @property
    def is_live(self) -> bool:
        return self.state == "live"

    @property
    def is_ended(self) -> bool:
        return self.state == "ended"


def _stream_row(**overrides) -> EventStream:
    record = {"event_id": None, "day_number": 1, "stream_day": DAY, "url": "u"}
    record.update(overrides)
    return EventStream(**record)


def test_a_start_time_is_taken_when_the_row_has_none():
    row = _stream_row()
    changed = streams.record_broadcast(
        row, _Broadcast(state="upcoming", starts_at=AT_FIVE), now=NOW
    )
    assert changed is True
    assert row.starts_at == AT_FIVE


def test_the_agents_start_time_is_not_overwritten():
    """They usually agree, and when they do not the post must not flap.

    The stored one came off a schedule somebody published; overwriting it every
    tick would make the printed start time jump between ticks for no gain.
    """
    row = _stream_row(starts_at=AT_FIVE)
    other = dt.datetime(2026, 9, 1, 18, 30, tzinfo=dt.timezone.utc)

    changed = streams.record_broadcast(
        row, _Broadcast(state="upcoming", starts_at=other), now=NOW
    )

    assert changed is False
    assert row.starts_at == AT_FIVE


def test_going_live_stamps_the_moment_it_was_seen():
    row = _stream_row(starts_at=AT_FIVE)
    assert streams.record_broadcast(row, _Broadcast(state="live"), now=LIVE_AT)
    assert row.live_at == LIVE_AT
    assert row.ended_at is None


def test_live_at_records_the_first_sighting_not_the_last():
    """Otherwise the column would say when the probe last looked, not when it started."""
    row = _stream_row(starts_at=AT_FIVE)
    streams.record_broadcast(row, _Broadcast(state="live"), now=LIVE_AT)

    later = LIVE_AT + dt.timedelta(minutes=45)
    changed = streams.record_broadcast(row, _Broadcast(state="live"), now=later)

    assert changed is False
    assert row.live_at == LIVE_AT


def test_ending_takes_the_pages_own_end_time():
    row = _stream_row(starts_at=AT_FIVE, live_at=LIVE_AT)
    changed = streams.record_broadcast(
        row, _Broadcast(state="ended", ended_at=ENDED_AT), now=ENDED_AT + dt.timedelta(minutes=9)
    )
    assert changed is True
    assert row.ended_at == ENDED_AT


def test_a_broadcast_that_ended_between_ticks_still_counts_as_having_run():
    """A stream shorter than the tick, or a first look after it finished.

    Without back-filling `live_at` the post would go from scheduled straight to
    finished having never once said live, and `phase_of` would read the null as
    though the broadcast never happened.
    """
    row = _stream_row(starts_at=AT_FIVE)
    streams.record_broadcast(row, _Broadcast(state="ended", ended_at=ENDED_AT), now=ENDED_AT)
    assert row.ended_at == ENDED_AT
    assert row.live_at == AT_FIVE


@pytest.mark.parametrize("state", ["upcoming", "not_live"])
def test_a_broadcast_can_never_be_walked_backwards(state):
    """The guarantee the whole lifecycle rests on."""
    row = _stream_row(starts_at=AT_FIVE, live_at=LIVE_AT, ended_at=ENDED_AT)

    changed = streams.record_broadcast(row, _Broadcast(state=state), now=NOW)

    assert changed is False
    assert row.live_at == LIVE_AT
    assert row.ended_at == ENDED_AT


def test_a_run_that_learned_nothing_leaves_updated_at_alone():
    row = _stream_row(starts_at=AT_FIVE, live_at=LIVE_AT)
    assert streams.record_broadcast(row, _Broadcast(state="live"), now=NOW) is False
    assert row.updated_at is None


# --- record_probe: that we looked, apart from what we saw -------------------
#
# The column above only ever moves on news, which is right for a fact about a
# broadcast and useless for the question `render.phase_of` has to answer before
# it deletes a link: was anything watching this at all? A stream that stayed dark
# all morning and a stream nothing could reach both leave `live_at` null and
# `updated_at` null, and on 2026-09-09 the post treated the second as the first.


def test_looking_is_recorded_even_when_nothing_was_learned():
    """The whole point: a tick that changed nothing still says it happened."""
    row = _stream_row(starts_at=AT_FIVE)
    streams.record_probe(row, read=True, now=NOW)

    assert row.last_probed_at == NOW
    assert row.probe_failures == 0
    # Untouched, because nothing about the broadcast moved.
    assert row.updated_at is None


def test_a_page_that_would_not_load_is_not_a_look():
    """A failure counts itself and leaves the evidence column alone.

    If `probe_failures` moved `last_probed_at` the count would be the evidence,
    and a row would be convicted of never starting for having failed to load -
    which is the reasoning this whole column exists to remove.
    """
    row = _stream_row(starts_at=AT_FIVE)
    streams.record_probe(row, read=False, now=NOW)

    assert row.last_probed_at is None
    assert row.probe_failures == 1
    assert row.updated_at is None


def test_failures_stop_counting_once_the_page_comes_back():
    row = _stream_row(starts_at=AT_FIVE)
    streams.record_probe(row, read=False, now=NOW)
    streams.record_probe(row, read=False, now=NOW)
    assert row.probe_failures == 2

    streams.record_probe(row, read=True, now=NOW)
    assert row.probe_failures == 0
    assert row.last_probed_at == NOW


def test_folding_in_a_reading_is_not_itself_the_record_of_looking():
    """`record_broadcast` stamps nothing, and the split is deliberate.

    It is also called from the recovery pass with a broadcast synthesised from a
    channel listing rather than from this row's page, so letting it stamp would
    file a look at one video as a look at another. `cmd_live_state` calls
    `record_probe` where the request actually happened.
    """
    row = _stream_row(starts_at=AT_FIVE)
    streams.record_broadcast(row, _Broadcast(state="upcoming"), now=NOW)
    assert row.last_probed_at is None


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


# --- closing a broadcast, and finding the ones still open -------------------


def test_closing_a_row_stamps_the_moment_when_the_page_named_none():
    """A forced close knows the broadcast is over, not when it ended."""
    row = _stream_row(live_at=NOW)
    assert streams.close(row, now=AT_FIVE) is True
    assert row.ended_at == AT_FIVE
    assert row.updated_at == AT_FIVE


def test_closing_prefers_the_end_the_page_stated():
    row = _stream_row(live_at=NOW)
    streams.close(row, ended_at=AT_FIVE, now=NOW)
    assert row.ended_at == AT_FIVE


def test_closing_backfills_a_broadcast_never_seen_live():
    """Otherwise the post jumps from scheduled to finished, never having said live."""
    row = _stream_row(starts_at=AT_FIVE)
    streams.close(row, now=NOW)
    assert row.live_at == AT_FIVE


def test_closing_a_finished_row_changes_nothing():
    row = _stream_row(live_at=NOW, ended_at=AT_FIVE)
    assert streams.close(row, now=NOW) is False
    assert row.ended_at == AT_FIVE


def test_open_rows_span_the_window_and_skip_the_finished(session, make_event):
    """The query `live-state` runs: somewhere to look, and still worth asking.

    Spanning days rather than matching one is the whole point - a broadcast that
    crossed UTC midnight is filed under the day it began, and `select_for_day`
    would strand it a day early.
    """
    event = make_event()
    yesterday = DAY - dt.timedelta(days=1)

    open_today, _ = streams.upsert(
        session=session, event=event, day_number=1, url="https://x.example/today",
        starts_at=None,
    )
    open_yesterday = EventStream(
        event_id=event.id, day_number=1, stream_day=yesterday,
        url="https://x.example/yesterday",
    )
    closed = EventStream(
        event_id=event.id, day_number=1, stream_day=yesterday,
        url="https://x.example/over", live_at=NOW, ended_at=AT_FIVE,
    )
    placeholder = EventStream(
        event_id=event.id, day_number=1, stream_day=DAY, url=None, starts_at=AT_FIVE,
    )
    session.add_all([open_yesterday, closed, placeholder])
    session.flush()

    found = streams.select_open_between(session, [event.id], yesterday, DAY)

    assert sorted(row.url for row in found[event.id]) == [
        "https://x.example/today",
        "https://x.example/yesterday",
    ]
    assert open_today.url in {row.url for row in found[event.id]}


def test_open_rows_outside_the_window_are_left_alone(session, make_event):
    event = make_event()
    session.add(
        EventStream(
            event_id=event.id, day_number=1, stream_day=DAY - dt.timedelta(days=5),
            url="https://x.example/ancient",
        )
    )
    session.flush()

    assert streams.select_open_between(session, [event.id], DAY, DAY) == {}


def test_a_broadcast_is_found_by_its_url(session, make_event):
    event = make_event()
    row, _ = streams.upsert(
        session=session, event=event, day_number=1, url="https://x.example/1",
        starts_at=None,
    )
    session.flush()

    assert streams.select_by_url(session, event.id, "https://x.example/1") is row
    assert streams.select_by_url(session, event.id, "https://x.example/nope") is None
