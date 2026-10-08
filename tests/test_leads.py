"""Turning a found broadcast back into the platform that published it.

The day-of check stores a URL and forgets where it came from, so this is the one
place that answers "whose channel was that" - and the one place that decides
whether the answer is worth an operator's attention.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from wsnotifier import leads as leads_mod
from wsnotifier.models import Event, Report, Resource, ResourceLead

EVENT_ID = "11111111-1111-1111-1111-111111111111"
CHANNEL = "https://www.youtube.com/@ukrwake"
WATCH = "https://www.youtube.com/watch?v=abc123XYZ"


@pytest.fixture
def stored_event(session):
    """A real row behind the exported record: `resource_leads.event_id` is a FK.

    The export the live run reads is built out of these rows, so an id that
    matches nothing cannot arise in production - and the FK is what says so.
    """
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()

    def build(event_id: str, name: str = "Кубок України з вейксерфінгу") -> Event:
        event = Event(
            id=uuid.UUID(event_id),
            name=name,
            name_en=None,
            level="national",
            start_date=dt.date(2026, 8, 29),
            end_date=dt.date(2026, 8, 31),
            timezone="Europe/Kyiv",
            date_confidence="confirmed",
            country="Ukraine",
            city="Kyiv",
            venue=None,
            organizer=None,
            sanctioning_body=None,
            registration_deadline=None,
            registration_url=None,
            participants_url=None,
            judges_url=None,
            categories=[],
            source_url="https://ukrwake.example/cup",
            notes=None,
            wakesurf_only=True,
            first_seen_report_id=report.id,
        )
        session.add(event)
        session.flush()
        return event

    build(EVENT_ID)
    return build


def _link(url: str, **overrides) -> dict:
    link = {
        "url": url,
        "kind": "event_stream",
        "platform": "youtube",
        "title": None,
        "title_en": None,
        "label": None,
        "day_number": 2,
        "starts_at": "2026-08-30T09:00:00+03:00",
        "evidence": "titled for this event's finals day on the federation channel",
    }
    link.update(overrides)
    return link


def _event(**overrides) -> dict:
    record = {
        "id": "11111111-1111-1111-1111-111111111111",
        "name": "Кубок України з вейксерфінгу",
        "day_number": 2,
        "stream_day": "2026-08-30",
        "channel_streams": [],
        "youtube_search": [],
        "known_streams": [],
    }
    record.update(overrides)
    return record


def _payload(*links: dict, event_id: str | None = None) -> dict:
    return {
        "checked": [
            {
                "id": event_id or "11111111-1111-1111-1111-111111111111",
                "name": "Кубок України з вейксерфінгу",
                "day_number": 2,
                "platforms_used": [],
                "stream_status": "confirmed",
                "stored_url_status": "absent",
                "links": list(links),
                "pages_checked": [],
                "note": None,
            }
        ],
        "report": {"comment": "", "platform_notes": []},
    }


def _never(url: str):
    raise AssertionError(f"should not have fetched {url}")


def _resource(**overrides) -> Resource:
    fields = {
        "name": "CWSA",
        "source_url": "https://cwsa.example/calendar",
        "homepage_url": None,
        "organization": "CWSA",
        "organization_type": "federation",
        "resource_type": "calendar",
        "scope": "world",
        "country": None,
        "languages": ["en"],
        "disciplines": ["wakesurf"],
        "wakesurf_coverage": "dedicated",
        "fetch_method": "web",
        "feed_url": None,
        "access": "open",
        "access_notes": None,
        "update_frequency": None,
        "participants_url_notes": None,
        "judges_url_notes": None,
        "results_url_notes": None,
        "athletes_url_notes": None,
        "stream_role": "broadcaster",
        "stream_link_location": "The red LIVE pill under the event title.",
        "stream_platforms": ["youtube"],
        "stream_channel_url": None,
        "stream_schedule_url": None,
        "stream_access": "free",
        "stream_lead_time": None,
        "stream_archive": True,
        "stream_notes": None,
        "trust": "high",
        "notes": None,
    }
    fields.update(overrides)
    return Resource(**fields)


# --- naming the channel behind a link ------------------------------------


def test_a_link_that_is_itself_a_channel_costs_no_fetch():
    found = leads_mod.channel_for(
        _link("https://www.youtube.com/@ukrwake/live"), _event(), fetch=_never
    )
    assert found == (CHANNEL, None)


def test_a_video_the_pipeline_already_listed_costs_no_fetch():
    """Rule 2. The listing was fetched by the export and carries its channel."""
    record = _event(
        channel_streams=[
            {
                "channel_url": "https://www.youtube.com/@ukrwake/streams",
                "videos": [{"video_id": "abc123XYZ", "url": WATCH, "title": "Day 2"}],
            }
        ]
    )
    assert leads_mod.channel_for(_link(WATCH), record, fetch=_never) == (CHANNEL, None)


def test_a_tracking_parameter_does_not_hide_a_listed_video():
    record = _event(
        channel_streams=[
            {
                "channel_url": CHANNEL,
                "videos": [{"video_id": "abc123XYZ", "url": WATCH}],
            }
        ]
    )
    found = leads_mod.channel_for(_link(f"{WATCH}&t=900s"), record, fetch=_never)
    assert found == (CHANNEL, None)


def test_a_hit_the_pipeline_searched_up_costs_no_fetch():
    """The case rule 2 could not reach before the search rung existed.

    `channel_streams` is built out of `stream_channel_url` and `known_streams`,
    so it can only ever recognise a channel somebody already surveyed. A results
    page is all of YouTube and names the publisher on the hit itself, so a
    federation's brand-new channel is now free too.
    """
    record = _event(
        youtube_search=[
            {
                "basis": "name",
                "query": "Кубок України з вейксерфінгу",
                "videos": [
                    {
                        "video_id": "abc123XYZ",
                        "url": WATCH,
                        "title": "Кубок України з вейксерфінгу - День 2",
                        "state": "live",
                        "channel_url": "https://www.youtube.com/@ukrwake/live",
                        "channel_name": "Ukrainian Wakesurf Federation",
                    }
                ],
            }
        ]
    )

    assert leads_mod.channel_for(_link(WATCH), record, fetch=_never) == (CHANNEL, None)


def test_a_link_off_the_open_web_is_the_case_the_fetch_exists_for():
    """Rule 3. Nothing prefetched it, so the watch page is the only witness."""
    asked = []

    def _fetch(url: str):
        asked.append(url)
        return "https://www.youtube.com/@ukrwake", "Ukrainian Wakesurf Federation"

    found = leads_mod.channel_for(_link(WATCH), _event(), fetch=_fetch)
    assert found == (CHANNEL, "Ukrainian Wakesurf Federation")
    assert asked == [WATCH]


def test_a_platform_we_cannot_name_is_not_guessed_at():
    """A Facebook video URL names a video, not its publisher. No lead."""
    link = _link("https://www.facebook.com/100064123/videos/778899", platform="facebook")
    assert leads_mod.channel_for(link, _event(), fetch=_never) is None


def test_a_watch_page_that_will_not_load_costs_one_lead_and_no_more():
    assert leads_mod.channel_for(_link(WATCH), _event(), fetch=lambda url: None) is None


# --- what reaches the queue ----------------------------------------------


def test_a_new_channel_is_proposed_once(session, stored_event):
    counts = leads_mod.record(
        session, _payload(_link("https://www.youtube.com/@ukrwake/live")), [_event()]
    )
    session.flush()

    assert (counts.new, counts.known, counts.unnamed) == (1, 0, 0)
    lead = session.query(ResourceLead).one()
    assert lead.url == CHANNEL
    assert lead.state == "pending"
    assert lead.times_seen == 1
    assert "day 2 of" in lead.note


def test_a_second_sighting_bumps_the_count_rather_than_queueing_twice(session, stored_event):
    payload = _payload(_link("https://www.youtube.com/@ukrwake/live"))
    leads_mod.record(session, payload, [_event()])
    session.flush()
    counts = leads_mod.record(session, payload, [_event()])
    session.flush()

    assert (counts.new, counts.seen_again) == (0, 1)
    lead = session.query(ResourceLead).one()
    assert lead.times_seen == 2


def test_two_events_on_one_channel_are_one_lead(session, stored_event):
    """A federation streaming three championships on one channel is one platform."""
    other = "22222222-2222-2222-2222-222222222222"
    stored_event(other, name="Another")
    payload = _payload(_link("https://www.youtube.com/@ukrwake/live"))
    payload["checked"].append({**payload["checked"][0], "id": other})

    counts = leads_mod.record(
        session, payload, [_event(), _event(id=other, name="Another")]
    )
    session.flush()

    assert counts.new == 1
    assert session.query(ResourceLead).count() == 1


def test_a_channel_the_registry_already_describes_is_not_proposed(session, stored_event):
    session.add(_resource(stream_channel_url="https://www.youtube.com/@ukrwake/streams"))
    session.flush()

    counts = leads_mod.record(
        session, _payload(_link("https://www.youtube.com/@ukrwake/live")), [_event()]
    )
    session.flush()

    assert (counts.new, counts.known) == (0, 1)
    assert session.query(ResourceLead).count() == 0


def test_a_retired_row_still_suppresses_its_channel(session, stored_event):
    """`active: false` is somebody having looked and said no.

    Re-proposing it every morning is exactly what would make the queue
    unreadable, and surveying-then-retiring is how a lead is put down for good.
    """
    session.add(_resource(source_url=CHANNEL, active=False))
    session.flush()

    counts = leads_mod.record(
        session, _payload(_link("https://www.youtube.com/@ukrwake/live")), [_event()]
    )
    session.flush()

    assert (counts.new, counts.known) == (0, 1)


def test_another_channel_on_the_same_host_is_a_different_platform(session, stored_event):
    """Host matching would call one surveyed channel a match for all of YouTube."""
    session.add(_resource(stream_channel_url="https://www.youtube.com/@cwsa"))
    session.flush()

    counts = leads_mod.record(
        session, _payload(_link("https://www.youtube.com/@ukrwake/live")), [_event()]
    )
    session.flush()

    assert counts.new == 1
    assert session.query(ResourceLead).one().url == CHANNEL


def test_only_a_broadcast_proposes_a_platform(session, stored_event):
    """A channel a stream is *expected* on is not evidence that it broadcasts."""
    counts = leads_mod.record(
        session,
        _payload(
            _link("https://www.youtube.com/@ukrwake/live", kind="channel"),
            _link("https://fed.example/news/stream-soon", kind="announcement"),
        ),
        [_event()],
    )
    session.flush()

    assert (counts.new, counts.unnamed) == (0, 0)
    assert session.query(ResourceLead).count() == 0


# --- leaving the queue ---------------------------------------------------


def test_surveying_a_platform_closes_its_lead(session, stored_event):
    leads_mod.record(
        session, _payload(_link("https://www.youtube.com/@ukrwake/live")), [_event()]
    )
    session.flush()

    assert leads_mod.mark_surveyed(session, [f"{CHANNEL}/streams"]) == 1
    session.flush()
    assert session.query(ResourceLead).one().state == "surveyed"


def test_a_dismissed_lead_leaves_the_queue_without_being_surveyed(session, stored_event):
    payload = _payload(_link("https://www.youtube.com/@ukrwake/live"))
    leads_mod.record(session, payload, [_event()])
    session.flush()

    assert leads_mod.dismiss(session, CHANNEL) is not None
    session.flush()
    assert leads_mod.select_leads(session) == []


def test_a_dismissed_lead_is_not_re_proposed_tomorrow(session, stored_event):
    """The queue has to be able to empty, or nobody reads it."""
    payload = _payload(_link("https://www.youtube.com/@ukrwake/live"))
    leads_mod.record(session, payload, [_event()])
    session.flush()
    leads_mod.dismiss(session, CHANNEL)
    session.flush()

    counts = leads_mod.record(session, payload, [_event()])
    session.flush()

    assert counts.new == 0
    assert session.query(ResourceLead).one().state == "dismissed"


def test_a_channel_on_a_rows_youtube_channels_url_is_not_proposed(session, stored_event):
    session.add(_resource(youtube_channels_url=[CHANNEL]))
    session.flush()

    counts = leads_mod.record(
        session, _payload(_link("https://www.youtube.com/@ukrwake/live")), [_event()]
    )

    assert (counts.new, counts.known) == (0, 1)


# --- the resource's channels (`streams.record_channels`) --------------------


def _linked(session, stored_event, **overrides) -> Resource:
    from wsnotifier.models import Event as EventRow

    resource = _resource(**overrides)
    session.add(resource)
    session.flush()
    session.get(EventRow, uuid.UUID(EVENT_ID)).resource_id = resource.id
    session.flush()
    return resource


def test_a_found_stream_adds_its_channel_to_the_events_resource_once(session, stored_event):
    from wsnotifier import streams

    resource = _linked(session, stored_event)
    record = _event(
        channel_streams=[{"channel_url": "https://www.youtube.com/@ukrwake", "videos": [
            {"video_id": "abc123XYZ", "url": WATCH, "title": "Day 2"}]}]
    )

    first = streams.record_channels(session, _payload(_link(WATCH)), [record], fetch=_never)
    again = streams.record_channels(session, _payload(_link(WATCH)), [record], fetch=_never)

    assert (first.added, again.added) == (1, 0)
    assert resource.youtube_channels_url == [CHANNEL]


def test_a_stream_off_the_prefetch_is_named_by_one_fetch(session, stored_event):
    from wsnotifier import streams

    resource = _linked(session, stored_event)
    counts = streams.record_channels(
        session,
        _payload(_link(WATCH)),
        [_event()],
        fetch=lambda url: ("https://www.youtube.com/@ukrwake", "Ukrwake"),
    )

    assert counts.added == 1
    assert resource.youtube_channels_url == [CHANNEL]


def test_an_event_with_no_resource_and_a_non_youtube_link_add_nothing(session, stored_event):
    from wsnotifier import streams

    counts = streams.record_channels(
        session,
        _payload(_link(WATCH), _link("https://www.facebook.com/ukrwake/videos/1")),
        [_event()],
        fetch=_never,
    )

    assert (counts.added, counts.unlinked) == (0, 1)


def test_the_backfill_reads_every_stored_youtube_stream_once(session, stored_event):
    from wsnotifier import streams
    from wsnotifier.models import EventStream

    resource = _linked(session, stored_event)
    for n, url in enumerate((WATCH, "https://www.youtube.com/watch?v=second", None), start=1):
        # A row with no URL is an hour only, and needs one.
        starts = None if url else dt.datetime(2026, 8, 31, 9, tzinfo=dt.timezone.utc)
        session.add(EventStream(event_id=uuid.UUID(EVENT_ID), day_number=n,
                                stream_day=dt.date(2026, 8, 28 + n), url=url, starts_at=starts))
    session.flush()
    asked = []

    def fetch(url):
        asked.append(url)
        return "https://www.youtube.com/@ukrwake/featured", None

    added = streams.backfill_channels(session, fetch=fetch)

    assert added == [("CWSA", CHANNEL)]
    assert asked == [WATCH, "https://www.youtube.com/watch?v=second"]
    assert resource.youtube_channels_url == [CHANNEL]
    assert streams.backfill_channels(session, fetch=fetch) == []
