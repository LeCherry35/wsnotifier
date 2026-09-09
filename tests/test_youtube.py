"""The probe, against saved watch pages. No network anywhere in this file."""

from __future__ import annotations

import datetime as dt

import pytest

from tests.conftest import FIXTURES
from wsnotifier import youtube


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/live/abc123", True),
        ("https://youtube.com/watch?v=abc123", True),
        ("https://youtu.be/abc123", True),
        ("https://m.youtube.com/watch?v=abc123", True),
        # The one that matters: a platform this module cannot read must be
        # refused rather than fetched and misparsed.
        ("https://www.facebook.com/federation/videos/123", False),
        ("https://vimeo.com/event/123", False),
        ("not a url at all", False),
    ],
)
def test_only_youtube_urls_are_probed(url, expected):
    assert youtube.is_youtube(url) is expected


def test_an_upcoming_broadcast_states_when_it_starts():
    broadcast = youtube.parse(_page("youtube-upcoming.html"))
    assert broadcast is not None
    assert broadcast.state == youtube.UPCOMING
    assert broadcast.starts_at == dt.datetime(2026, 8, 30, 17, 0, tzinfo=dt.timezone.utc)
    assert broadcast.ended_at is None
    assert not broadcast.is_live


def test_a_stream_that_has_not_started_states_its_hour_on_the_slate():
    """What YouTube actually serves before a broadcast begins, and it is not the
    shape above.

    `liveBroadcastDetails` is `{"isLiveNow": false}` and nothing more until the
    stream starts; the hour the page is counting down to sits on the offline
    slate, as seconds since the epoch. Reading only the details block returned
    None for every scheduled stream, `event_streams.starts_at` stayed null
    wherever the research agent had not filled it, and the 2026 Chinese Taipei
    day-3 post numbered its afternoon session part 1 over its morning one.

    1788477300 is that morning session: 23:15 UTC, 07:15 in Taipei.
    """
    broadcast = youtube.parse(_page("youtube-upcoming-slate.html"))
    assert broadcast is not None
    assert broadcast.state == youtube.UPCOMING
    assert broadcast.starts_at == dt.datetime(2026, 9, 3, 23, 15, tzinfo=dt.timezone.utc)
    assert broadcast.ended_at is None
    assert not broadcast.is_live


def test_a_live_broadcast_says_so():
    broadcast = youtube.parse(_page("youtube-live.html"))
    assert broadcast is not None
    assert broadcast.state == youtube.LIVE
    assert broadcast.is_live
    # Live means no end, whatever a stale field on the page might claim.
    assert broadcast.ended_at is None


def test_an_ended_broadcast_carries_its_end():
    broadcast = youtube.parse(_page("youtube-ended.html"))
    assert broadcast is not None
    assert broadcast.state == youtube.ENDED
    assert broadcast.is_ended
    assert broadcast.ended_at == dt.datetime(
        2026, 8, 30, 19, 31, 55, tzinfo=dt.timezone.utc
    )


def test_an_ordinary_upload_is_not_a_broadcast():
    """`not_live` is a real answer and must not be confused with None.

    A stored URL becomes its own recording the day after, and that page has no
    liveBroadcastDetails at all. Reading it as "could not check" would leave the
    probe retrying a URL that is never going to be live again.
    """
    broadcast = youtube.parse(_page("youtube-not-live.html"))
    assert broadcast is not None
    assert broadcast.state == youtube.NOT_LIVE
    assert not broadcast.is_live
    assert not broadcast.is_ended


def test_a_page_with_no_player_response_is_unreadable():
    """The consent interstitial: a 200 carrying nothing we can use.

    None rather than a Broadcast, because the caller must leave the stored row
    alone - this is exactly the case that would otherwise walk a live post back
    to `scheduled`.
    """
    assert youtube.parse(_page("youtube-interstitial.html")) is None


# --- a page that parsed and still told us nothing ---------------------------
#
# The harder half of the same problem, and the one that cost a post. A bot wall
# is not an interstitial: it carries a full `ytInitialPlayerResponse`, so it
# parses cleanly. What it does not carry is `liveBroadcastDetails` or
# `videoDetails.isLive` - and an absent live block is exactly what an ordinary
# uploaded video looks like, so `parse` used to answer `not_live` with complete
# confidence.
#
# On 2026-09-09 that answer arrived every quarter hour from a bot-walled host
# while the Nautique Masters day 1 was on air. `live-state` logged `0 unreadable,
# 1 not started`, the row never got a `live_at`, and three hours past its start
# the post deleted the link. `playabilityStatus` is the field that knew all
# along.


def _refused(status: str) -> str:
    """A watch page whose player response refuses to play, as YouTube serves one.

    Shaped after the real thing: the status and its reason, and none of the live
    fields - no `liveBroadcastDetails`, no `isLive`, no `isUpcoming`.
    """
    return (
        '<script>var ytInitialPlayerResponse = {"playabilityStatus":'
        f'{{"status":"{status}","reason":"Sign in to confirm you\'re not a bot"}},'
        '"videoDetails":{"videoId":"BWGMcSw65yI"}};</script>'
    )


@pytest.mark.parametrize(
    "status",
    ["LOGIN_REQUIRED", "UNPLAYABLE", "ERROR", "AGE_VERIFICATION_REQUIRED"],
)
def test_a_page_that_refused_to_play_is_unreadable_not_a_verdict(status):
    """A refusal is a fact about our access, never about the broadcast."""
    assert youtube.parse(_refused(status)) is None


def test_the_bot_wall_no_longer_reads_as_an_ordinary_video():
    """The 2026-09-09 page, in the shape the server actually received it.

    `not_live` was the old answer and it is the whole bug: the caller treats it
    as a successful reading, stamps the row as observed, and `render.phase_of`
    goes on to conclude the broadcast never started.
    """
    assert youtube.parse(_refused("LOGIN_REQUIRED")) is None

    # And the same page minus the refusal is what it used to be taken for: a
    # readable page with nothing live on it. That is the answer this status is
    # now the whole of the difference from.
    ordinary = _refused("LOGIN_REQUIRED").replace('"status":"LOGIN_REQUIRED",', "")
    broadcast = youtube.parse(ordinary)
    assert broadcast is not None
    assert broadcast.state == youtube.NOT_LIVE


def test_a_waiting_room_is_still_read():
    """`LIVE_STREAM_OFFLINE` must survive the filter, and is the reason it is a list.

    It is the status of every scheduled stream that has not begun - the page
    carrying the offline slate whose `scheduledStartTime` orders a day's parts,
    and the page a stood-up broadcast sits in for good. Refusing it would blind
    the probe to the one case `render.is_missed` exists for.
    """
    html = (
        '<script>var ytInitialPlayerResponse = {"playabilityStatus":'
        '{"status":"LIVE_STREAM_OFFLINE","liveStreamability":'
        '{"liveStreamabilityRenderer":{"offlineSlate":'
        '{"liveStreamOfflineSlateRenderer":{"scheduledStartTime":"1788001200"}}}}},'
        '"videoDetails":{"isUpcoming":true}};</script>'
    )
    broadcast = youtube.parse(html)
    assert broadcast is not None
    assert broadcast.state == youtube.UPCOMING
    assert broadcast.starts_at is not None


def test_a_page_that_names_no_status_is_still_read():
    """Absence of the field is not a refusal - the older fixtures carry no status."""
    html = (
        '<script>var ytInitialPlayerResponse = {"videoDetails":'
        '{"isLive":true}};</script>'
    )
    broadcast = youtube.parse(html)
    assert broadcast is not None
    assert broadcast.state == youtube.LIVE


@pytest.mark.parametrize(
    "html",
    [
        "",
        "<html><body>nothing here</body></html>",
        # Truncated JSON: present but unparseable.
        "<script>var ytInitialPlayerResponse = {\"microformat\": ;</script>",
        "<script>var ytInitialPlayerResponse = [1,2,3];</script>",
    ],
)
def test_garbage_never_raises(html):
    assert youtube.parse(html) is None


def test_a_naive_timestamp_is_dropped_not_guessed():
    """Same refusal `streams._starts_at` makes: no zone, no time."""
    html = (
        '<script>var ytInitialPlayerResponse = {"microformat":'
        '{"playerMicroformatRenderer":{"liveBroadcastDetails":'
        '{"isLiveNow":false,"startTimestamp":"2026-08-30T17:00:00"}}},'
        '"videoDetails":{"isUpcoming":true}};</script>'
    )
    broadcast = youtube.parse(html)
    assert broadcast is not None
    assert broadcast.state == youtube.UPCOMING
    assert broadcast.starts_at is None


def test_probe_refuses_a_non_youtube_url_without_fetching(monkeypatch):
    def explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("probe fetched a URL it cannot read")

    monkeypatch.setattr(youtube, "read", explode)
    assert youtube.probe("https://www.facebook.com/x/videos/1") is None


def test_probe_swallows_a_network_failure(monkeypatch):
    """A badge is worth a request; it is not worth the tick."""
    import urllib.error

    def refuse(*args, **kwargs):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(youtube, "read", refuse)
    assert youtube.probe("https://www.youtube.com/live/abc123") is None


def test_probe_reads_a_live_page(monkeypatch):
    monkeypatch.setattr(youtube, "read", lambda *a, **k: _page("youtube-live.html"))
    broadcast = youtube.probe("https://www.youtube.com/live/abc123")
    assert broadcast is not None and broadcast.is_live


def test_a_channel_alias_is_refused_not_followed(monkeypatch):
    """`/@handle/live` is whatever that channel is streaming right now.

    Following one would report another competition's broadcast as this event's,
    and `live_at` is written once and never cleared - so the mistake would stick
    for the rest of the day.
    """
    def explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("probe followed a channel alias")

    monkeypatch.setattr(youtube, "read", explode)
    assert youtube.probe("https://www.youtube.com/@wakesurf/live") is None
    assert youtube.probe("https://www.youtube.com/channel/UCabc/live") is None


def test_a_permanent_live_url_is_not_an_alias(monkeypatch):
    """`/live/<id>` ends in the id and is the one to follow."""
    monkeypatch.setattr(youtube, "read", lambda *a, **k: _page("youtube-live.html"))
    assert youtube.probe("https://www.youtube.com/live/abc123") is not None


# --- who published it ----------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/watch?v=abc123XYZ", "abc123XYZ"),
        # The shape a link comes back in when the agent copied it out of a
        # search result rather than out of `channel_streams`.
        ("https://www.youtube.com/watch?v=abc123XYZ&t=900s", "abc123XYZ"),
        ("https://youtu.be/abc123XYZ", "abc123XYZ"),
        ("https://www.youtube.com/live/abc123XYZ", "abc123XYZ"),
        ("https://www.youtube.com/embed/abc123XYZ", "abc123XYZ"),
        # A channel is not a video, and this is what says so.
        ("https://www.youtube.com/@ukrwake", None),
        ("https://www.youtube.com/@ukrwake/live", None),
        ("https://www.facebook.com/fed/videos/123", None),
    ],
)
def test_a_video_id_survives_the_shape_its_url_arrived_in(url, expected):
    assert youtube.video_id(url) == expected


def test_a_watch_page_names_the_channel_that_published_it():
    """The half `parse` ignores, and the only way a search hit names a channel."""
    assert youtube.parse_owner(_page("youtube-owned.html")) == (
        "http://www.youtube.com/@ukrwake",
        "Ukrainian Wakesurf Federation",
    )


def test_a_page_without_a_handle_still_names_the_channel_by_id():
    url, name = youtube.parse_owner(_page("youtube-owned-by-id.html"))
    assert url == "https://www.youtube.com/channel/UCDvI34N0RkAhMKRaDlr9g7w"
    assert name is None


def test_a_page_that_says_nothing_about_its_owner_is_not_guessed_at():
    assert youtube.parse_owner(_page("youtube-live.html")) is None
    assert youtube.parse_owner(_page("youtube-interstitial.html")) is None


def test_probe_page_reads_the_broadcast_and_its_owner_from_one_request(monkeypatch):
    """Two readings, one GET. The recovery pass is what needs both.

    `cmd_live_state` probes every open broadcast every quarter hour and wants the
    channel only for the handful that turn out to have been stood up. Asking here
    costs that lookup nothing; asking `owner_of` afterwards would have doubled
    the requests of the tick that never needed it.
    """
    reads = []

    def record(url, **kwargs):
        reads.append(url)
        return _page("youtube-owned.html")

    monkeypatch.setattr(youtube, "read", record)
    broadcast, owner = youtube.probe_page("https://www.youtube.com/watch?v=abc")
    assert len(reads) == 1
    assert broadcast is not None
    assert owner is not None


def test_probe_page_refuses_an_alias_the_way_probe_does(monkeypatch):
    """A `/live` alias resolves to whatever is on the channel now, so following
    one would report some other competition as this event's.
    """
    monkeypatch.setattr(
        youtube, "read", lambda *a, **k: pytest.fail("should not have been fetched")
    )
    assert youtube.probe_page("https://www.youtube.com/@wakesurf/live") == (None, None)


def test_probe_page_answers_twice_none_when_the_page_cannot_be_read(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("boom")

    monkeypatch.setattr(youtube, "read", refuse)
    assert youtube.probe_page("https://www.youtube.com/watch?v=abc") == (None, None)
