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


# --- a day broadcast in several parts -------------------------------------
#
# The row stores the first part, because that is the link worth publishing. The
# day, though, is over only when the last part is - and on 2026-08-29 that was
# seven hours and three restarts later than the first part's end.


def _b(state, starts_at=None, ended_at=None):
    return youtube.Broadcast(state=state, starts_at=starts_at, ended_at=ended_at)


def _at(hour, minute=0):
    return dt.datetime(2026, 8, 29, hour, minute, tzinfo=dt.timezone.utc)


def test_a_day_is_live_while_any_of_its_parts_is():
    """The regression: part 1 ended at 15:37 with three hours of final to come."""
    day = youtube.combine([
        _b(youtube.ENDED, _at(14, 43), _at(15, 37)),
        _b(youtube.ENDED, _at(15, 43), _at(16, 2)),
        _b(youtube.LIVE, _at(16, 23)),
    ])
    assert day.is_live
    assert day.ended_at is None


def test_a_day_ends_only_when_its_last_part_has():
    day = youtube.combine([
        _b(youtube.ENDED, _at(14, 43), _at(15, 37)),
        _b(youtube.ENDED, _at(20, 0), _at(22, 51)),
    ])
    assert day.is_ended
    assert day.ended_at == _at(22, 51)


def test_a_day_starts_when_its_earliest_part_did():
    day = youtube.combine([
        _b(youtube.ENDED, _at(20, 0), _at(22, 51)),
        _b(youtube.ENDED, _at(14, 43), _at(15, 37)),
    ])
    assert day.starts_at == _at(14, 43)


def test_a_scheduled_next_part_does_not_end_the_day():
    day = youtube.combine([
        _b(youtube.ENDED, _at(14, 43), _at(15, 37)),
        _b(youtube.UPCOMING, _at(16, 30)),
    ])
    assert day.state == youtube.UPCOMING
    assert day.ended_at is None


def test_a_part_that_could_not_be_read_never_ends_the_day():
    """A timeout must not be the thing that says a broadcast is over."""
    day = youtube.combine([_b(youtube.ENDED, _at(14, 43), _at(15, 37)), None])
    assert day.is_ended
    day = youtube.combine([None, _b(youtube.LIVE, _at(16, 23))])
    assert day.is_live


def test_a_day_nothing_could_be_read_for_is_unanswered():
    assert youtube.combine([None, None]) is None
    assert youtube.combine([]) is None


def test_one_part_behaves_exactly_as_a_bare_probe_did():
    one = _b(youtube.LIVE, _at(16, 23))
    day = youtube.combine([one])
    assert (day.state, day.starts_at, day.ended_at) == (one.state, one.starts_at, None)


def test_an_ordinary_recording_among_the_parts_does_not_end_the_day():
    day = youtube.combine([_b(youtube.ENDED, _at(14, 43), _at(15, 37)), _b(youtube.NOT_LIVE)])
    assert not day.is_ended
