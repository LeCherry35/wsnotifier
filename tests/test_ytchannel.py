"""The channel listing, against a saved streams tab. No network anywhere in this file.

The fixture is the CWSA channel as it stood on 2026-08-30, the morning after the
run this module was written for: seven broadcasts across one weekend, four of
them the four parts of the North American final. Every case below is a thing
that actually went wrong or actually had to work that day.
"""

from __future__ import annotations

import datetime as dt

import pytest

from tests.conftest import FIXTURES
from wsnotifier import youtube, ytchannel


#: Captured at import, before `conftest.no_youtube` swaps a stub in per test.
#: This file tests the fetchers themselves and stubs `youtube.read` instead.
_REAL_SEARCH = ytchannel.search


@pytest.fixture(autouse=True)
def real_search(monkeypatch):
    monkeypatch.setattr(ytchannel, "search", _REAL_SEARCH)


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture()
def listing() -> list[ytchannel.ChannelVideo]:
    return ytchannel.parse_listing(_page("youtube-channel-streams.html"))


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # The four shapes a resources row can hold, and the alias a survey
        # copies off the address bar. All one channel, all one tab.
        (
            "https://www.youtube.com/@wakesurf",
            "https://www.youtube.com/@wakesurf/streams",
        ),
        (
            "https://www.youtube.com/@wakesurf/live",
            "https://www.youtube.com/@wakesurf/streams",
        ),
        (
            "https://www.youtube.com/channel/UCDvI34N0RkAhMKRaDlr9g7w",
            "https://www.youtube.com/channel/UCDvI34N0RkAhMKRaDlr9g7w/streams",
        ),
        (
            "https://www.youtube.com/c/SomeSeries/videos",
            "https://www.youtube.com/c/SomeSeries/streams",
        ),
        ("https://www.youtube.com/user/Legacy", "https://www.youtube.com/user/Legacy/streams"),
        # Not channels, and each must be refused rather than turned into a
        # plausible-looking tab URL that 404s.
        ("https://www.youtube.com/watch?v=ELolgpfpTAw", None),
        ("https://www.facebook.com/federation/videos/123", None),
        ("https://www.youtube.com/", None),
        ("", None),
    ],
)
def test_a_channel_url_of_any_shape_becomes_its_streams_tab(url, expected):
    assert ytchannel.streams_url(url) == expected


def test_the_listing_carries_every_broadcast_on_the_channel(listing):
    """The whole point: `/live` shows one of these, and the day needed four."""
    assert [v.video_id for v in listing] == [
        "wne7D18ZqBg",
        "HQ93Jh6VLls",
        "ELolgpfpTAw",
        "R47XgXu6dK8",
        "vIOAf5-dbwQ",
        "ON-rIqwuMYo",
        "gfUSrPRWGug",
        "FD6_EYrpuno",
    ]


def test_three_competitions_on_one_channel_are_told_apart(listing):
    titles = {v.video_id: v.title for v in listing}
    assert "North American" in titles["gfUSrPRWGug"]
    assert "European" in titles["wne7D18ZqBg"]
    assert "ASIAN" in titles["HQ93Jh6VLls"]


def test_the_four_parts_of_one_day_are_four_entries(listing):
    """A stream that drops and restarts. The check must see all of them."""
    parts = [v for v in listing if "North American" in v.title]
    assert len(parts) == 4
    assert len({v.video_id for v in parts}) == 4


def test_state_comes_off_the_badge(listing):
    by_id = {v.video_id: v for v in listing}
    # A live badge has its own style; nothing else does.
    assert by_id["HQ93Jh6VLls"].state == ytchannel.LIVE
    # "Upcoming" is badge text, and the caption says when.
    assert by_id["wne7D18ZqBg"].state == ytchannel.UPCOMING
    assert by_id["wne7D18ZqBg"].note.startswith("Scheduled for")
    # A finished broadcast is badged with its runtime.
    assert by_id["gfUSrPRWGug"].state == ytchannel.ENDED


def test_every_url_is_permanent(listing):
    """Not a `/live` alias. The link has to still play tomorrow."""
    for video in listing:
        assert video.url == f"https://www.youtube.com/watch?v={video.video_id}"
        assert not youtube.is_channel_alias(video.url)


def test_the_listing_alone_never_invents_a_timestamp(listing):
    """The tab prints "6 hours ago"; guessing an instant from that is not reading."""
    assert all(v.starts_at is None and v.ended_at is None for v in listing)


def test_last_seasons_broadcasts_are_not_worth_a_request(listing):
    near = ytchannel.near(listing)
    assert "FD6_EYrpuno" not in {v.video_id for v in near}  # "Streamed 10 months ago"
    assert len(near) == 7


def test_near_keeps_a_broadcast_that_has_not_started(listing):
    """An upcoming stream has no elapsed time to filter on and must survive anyway."""
    assert "wne7D18ZqBg" in {v.video_id for v in ytchannel.near(listing)}


def test_a_limit_stops_the_walk_early(listing):
    assert len(ytchannel.parse_listing(_page("youtube-channel-streams.html"), limit=3)) == 3


@pytest.mark.parametrize(
    "html",
    [
        "",
        "<html><body>nothing here</body></html>",
        # The consent interstitial: a real page, no listing.
        '<html><body><script>var ytcfg = {"x":1};</script></body></html>',
        # Truncated mid-blob - the connection dropped. Counting braces must run
        # off the end and give up rather than parse half an object.
        '<html><script>var ytInitialData = {"contents":{"a":[{"b":',
        # A blob that is not JSON at all.
        "<html><script>var ytInitialData = {not json};</script></html>",
    ],
)
def test_an_unreadable_page_is_empty_and_never_raises(html):
    assert ytchannel.parse_listing(html) == []


def test_a_brace_inside_a_string_does_not_end_the_blob():
    """Why this counts braces instead of matching a regex.

    The real page is half a megabyte of minified JSON whose string values are
    full of `};` and `</script>`. Every regex that looks right closes on one.
    """
    html = (
        '<html><script>var ytInitialData = {"contents":[{"lockupViewModel":'
        '{"contentId":"abcdefghijk","metadata":{"lockupMetadataViewModel":'
        '{"title":{"content":"Finals };</script> Day 1"}}}}}]};</script></html>'
    )
    videos = ytchannel.parse_listing(html)
    assert [v.title for v in videos] == ["Finals };</script> Day 1"]


def test_a_lockup_with_no_title_is_not_a_broadcast():
    html = (
        '<html><script>var ytInitialData = {"contents":['
        '{"lockupViewModel":{"contentId":"aaaaaaaaaaa"}},'
        '{"lockupViewModel":{"contentId":"bbbbbbbbbbb","metadata":'
        '{"lockupMetadataViewModel":{"title":{"content":"Real"}}}}}]};</script></html>'
    )
    assert [v.video_id for v in ytchannel.parse_listing(html)] == ["bbbbbbbbbbb"]


def test_listing_refuses_a_non_channel_url_without_fetching(monkeypatch):
    def explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("fetched a URL that is not a channel")

    monkeypatch.setattr(youtube, "read", explode)
    assert ytchannel.listing("https://www.youtube.com/watch?v=abc") is None


def test_listing_swallows_a_network_failure(monkeypatch):
    import urllib.error

    def refuse(*args, **kwargs):
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(youtube, "read", refuse)
    assert ytchannel.listing("https://www.youtube.com/@wakesurf") is None


def test_a_channel_read_and_empty_is_not_a_channel_that_failed(monkeypatch):
    """`[]` and None are different answers and the caller needs both."""
    monkeypatch.setattr(youtube, "read", lambda *a, **k: "<html></html>")
    assert ytchannel.listing("https://www.youtube.com/@wakesurf") == []


def test_listing_asks_for_the_streams_tab(monkeypatch):
    asked = []

    def record(url, **kwargs):
        asked.append(url)
        return _page("youtube-channel-streams.html")

    monkeypatch.setattr(youtube, "read", record)
    ytchannel.listing("https://www.youtube.com/channel/UCDvI34N0RkAhMKRaDlr9g7w/live")
    assert asked == ["https://www.youtube.com/channel/UCDvI34N0RkAhMKRaDlr9g7w/streams"]


def test_enrich_fills_the_exact_times_the_listing_only_hinted_at(monkeypatch):
    started = dt.datetime(2026, 8, 29, 14, 43, 17, tzinfo=dt.timezone.utc)
    ended = dt.datetime(2026, 8, 29, 15, 37, 46, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(
        youtube,
        "probe",
        lambda url, **kw: youtube.Broadcast(youtube.ENDED, starts_at=started, ended_at=ended),
    )
    video = ytchannel.ChannelVideo(
        video_id="gfUSrPRWGug",
        url=ytchannel.watch_url("gfUSrPRWGug"),
        title="LIVE: 2026 CWSA North American Championship",
        state=ytchannel.ENDED,
        note="Streamed 13 hours ago",
    )
    (filled,) = ytchannel.enrich([video])
    assert filled.starts_at == started
    assert filled.ended_at == ended
    assert filled.note == "Streamed 13 hours ago"


def test_enrich_keeps_what_it_had_when_a_probe_fails(monkeypatch):
    monkeypatch.setattr(youtube, "probe", lambda url, **kw: None)
    video = ytchannel.ChannelVideo("abc", ytchannel.watch_url("abc"), "Finals", ytchannel.LIVE)
    assert ytchannel.enrich([video]) == [video]


def test_an_ordinary_upload_in_a_streams_tab_is_a_finished_broadcast(monkeypatch):
    """`not_live` is `youtube.py`'s vocabulary, not this module's."""
    monkeypatch.setattr(
        youtube, "probe", lambda url, **kw: youtube.Broadcast(youtube.NOT_LIVE)
    )
    video = ytchannel.ChannelVideo("abc", ytchannel.watch_url("abc"), "Day 1")
    assert ytchannel.enrich([video])[0].state == ytchannel.ENDED


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/@wakesurf", "https://www.youtube.com/@wakesurf"),
        ("https://www.youtube.com/@wakesurf/live", "https://www.youtube.com/@wakesurf"),
        ("https://www.youtube.com/@wakesurf/streams", "https://www.youtube.com/@wakesurf"),
        ("http://youtube.com/@wakesurf/videos", "https://www.youtube.com/@wakesurf"),
        (
            "https://www.youtube.com/channel/UCDvI34N0RkAhMKRaDlr9g7w",
            "https://www.youtube.com/channel/UCDvI34N0RkAhMKRaDlr9g7w",
        ),
        ("https://www.youtube.com/watch?v=ELolgpfpTAw", None),
        ("https://www.facebook.com/federation/videos/123", None),
        ("", None),
    ],
)
def test_one_channel_has_one_identity_however_it_was_written(url, expected):
    """What two sightings of a channel have to agree on, and a `source_url`."""
    assert ytchannel.channel_url(url) == expected


# --- the results page -----------------------------------------------------


@pytest.fixture()
def results() -> list[ytchannel.ChannelVideo]:
    """A search page as YouTube ships one: four videos, and nothing else read."""
    return ytchannel.parse_search(_page("youtube-search.html"))


def test_a_results_page_is_not_a_channel_tab(results):
    """The finding this parser exists for: search ships `videoRenderer`.

    `parse_listing` walks `lockupViewModel`, which a results page never carries,
    so pointing it at a search would report an empty answer rather than a
    failure - the exact shape of bug the channel prefetch was written to fix.
    """
    assert ytchannel.parse_listing(_page("youtube-search.html")) == []
    assert [video.video_id for video in results] == [
        "aaaaaaaaaaa",
        "bbbbbbbbbbb",
        "ccccccccccc",
        "ddddddddddd",
    ]


def test_every_hit_names_the_channel_that_published_it(results):
    """The field a channel tab cannot give and `leads` would otherwise pay for."""
    assert [video.channel_url for video in results] == [
        "https://www.youtube.com/@wakesurf",
        "https://www.youtube.com/@wakesurf",
        "https://www.youtube.com/channel/UCzzzzzzzzzzzzzzzzzzzzzz",
        "https://www.youtube.com/@wakesurf",
    ]
    assert results[2].channel_name == "Wakesurf Serbia"


def test_state_comes_off_a_badge_an_overlay_or_the_caption(results):
    live, upcoming, ended, upload = results
    assert live.state == ytchannel.LIVE
    assert upcoming.state == ytchannel.UPCOMING
    assert ended.state == ytchannel.ENDED
    # A duration is not `ended` here. Every upload has one, and a results page is
    # all of YouTube rather than one channel's broadcasts.
    assert upload.state == ytchannel.UNKNOWN


def test_an_upcoming_broadcast_states_its_own_start(results):
    """`upcomingEventData` is an exact zoned start at no extra request."""
    assert results[1].starts_at == dt.datetime(2026, 9, 3, tzinfo=dt.timezone.utc)
    assert results[0].starts_at is None


def test_a_hit_url_is_permanent_not_the_pages_tracked_link(results):
    assert results[0].url == "https://www.youtube.com/watch?v=aaaaaaaaaaa"


def test_a_result_with_no_title_is_not_a_broadcast(results):
    """A shelf header carries a video id and no title. Nothing can match on it."""
    assert "eeeeeeeeeee" not in [video.video_id for video in results]


def test_search_asks_youtube_the_question_it_was_given(monkeypatch):
    asked = []

    def record(url, **kwargs):
        asked.append(url)
        return _page("youtube-search.html")

    monkeypatch.setattr(youtube, "read", record)
    assert len(ytchannel.search("CWSA European Championship")) == 4
    assert asked == [
        "https://www.youtube.com/results?search_query=CWSA+European+Championship"
    ]


def test_search_swallows_a_network_failure(monkeypatch):
    import urllib.error

    def refuse(*args, **kwargs):
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(youtube, "read", refuse)
    assert ytchannel.search("anything") is None


def test_a_search_that_ran_and_matched_nothing_is_not_a_search_that_failed(monkeypatch):
    """`[]` opens the venue rung; None does not close the question either."""
    monkeypatch.setattr(youtube, "read", lambda *a, **k: "<html></html>")
    assert ytchannel.search("anything") == []


def test_an_empty_query_is_never_asked(monkeypatch):
    def explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("searched for nothing")

    monkeypatch.setattr(youtube, "read", explode)
    assert ytchannel.search("   ") is None


@pytest.mark.parametrize(
    ("note", "kept"),
    [
        # The channel tab's dialect.
        ("Streamed 6 hours ago", True),
        ("Streamed 2 days ago", True),
        ("Streamed 3 days ago", False),
        ("45 minutes ago", True),
        # The results page's, which the filter used to miss entirely.
        ("14h ago", True),
        ("1d ago", True),
        ("6d ago", False),
        # And the ones that must stay out: a week or a month is not near today,
        # and `2mo` must not read as two minutes.
        ("2w ago", False),
        ("2mo ago", False),
        ("10 months ago", False),
        ("5 years ago", False),
    ],
)
def test_near_reads_both_of_youtubes_caption_dialects(note, kept):
    video = ytchannel.ChannelVideo(
        video_id="x", url=ytchannel.watch_url("x"), title="t", state=ytchannel.UNKNOWN,
        note=note,
    )
    assert bool(ytchannel.near([video])) is kept


def test_enrich_carries_the_publisher_through(monkeypatch):
    """`enrich` rebuilds the record field by field, and the channel is the point."""
    monkeypatch.setattr(
        youtube,
        "probe",
        lambda url, **kwargs: youtube.Broadcast(
            state=youtube.LIVE, starts_at=dt.datetime(2026, 9, 2, 8, tzinfo=dt.timezone.utc)
        ),
    )
    video = ytchannel.ChannelVideo(
        video_id="x",
        url=ytchannel.watch_url("x"),
        title="t",
        channel_url="https://www.youtube.com/@wakesurf",
        channel_name="CWSA",
    )
    (filled,) = ytchannel.enrich([video])
    assert filled.channel_url == "https://www.youtube.com/@wakesurf"
    assert filled.channel_name == "CWSA"
    assert filled.starts_at is not None


# --- what went out when the scheduled video did not ------------------------
#
# A channel can schedule a video and then stream to its default key instead of
# binding to it: the scheduled one stays dark and the competition goes out on a
# different video, which on 2026-09-04 carried the channel's own default title
# and so matched nothing anybody searched for. `aired_on` is what finds it, and
# it matches on the channel and the clock precisely because the title is what
# failed.


def _aired(monkeypatch, probes, *, day, zone=dt.timezone.utc):
    """Run `aired_on` over the stored channel fixture. Returns (found, asked)."""
    asked = []

    def probe(url, **kwargs):
        asked.append(url)
        return probes.get(url.rsplit("=", 1)[-1])

    monkeypatch.setattr(youtube, "read", lambda *a, **k: _page("youtube-channel-streams.html"))
    monkeypatch.setattr(youtube, "probe", probe)
    found = ytchannel.aired_on(
        "https://www.youtube.com/@wakesurf", zone=zone, day=day
    )
    return found, asked


def test_a_waiting_room_is_never_worth_a_watch_page_request(monkeypatch):
    """The economy guard, and the whole reason this is affordable.

    Every dead waiting room on a tab is `upcoming` - including the very rows that
    sent us here - so the `LIVE`/`ENDED` filter runs before `enrich` and none of
    them costs a request. The fixture's upcoming Day 2 stands in for all of them.
    """
    _, asked = _aired(monkeypatch, {}, day=dt.date(2026, 8, 29))
    assert not any("wne7D18ZqBg" in url for url in asked)
    # And the ten-month-old broadcast is out too, on `near` rather than on state.
    assert not any("FD6_EYrpuno" in url for url in asked)


def test_aired_on_keeps_only_what_ran_on_the_venues_day(monkeypatch):
    """Dated at the venue, like everything else that asks which day it is."""
    ran = dt.datetime(2026, 8, 29, 14, 43, tzinfo=dt.timezone.utc)
    other = dt.datetime(2026, 8, 28, 9, 0, tzinfo=dt.timezone.utc)
    found, _ = _aired(
        monkeypatch,
        {
            "gfUSrPRWGug": youtube.Broadcast(youtube.ENDED, starts_at=ran, ended_at=ran),
            "ELolgpfpTAw": youtube.Broadcast(youtube.ENDED, starts_at=other, ended_at=other),
        },
        day=dt.date(2026, 8, 29),
    )
    assert [video.video_id for video in found] == ["gfUSrPRWGug"]


def test_aired_on_reports_a_broadcast_whose_title_names_nothing(monkeypatch):
    """The point of the whole exercise: the match is the channel and the clock.

    The fixture's entry is titled for the CWSA, but nothing here reads a title -
    the broadcast that prompted this carried 「嘻嘻哈哈國際滑水學校」正在直播！and
    named neither its competition nor its day.
    """
    ran = dt.datetime(2026, 8, 29, 14, 43, tzinfo=dt.timezone.utc)
    found, _ = _aired(
        monkeypatch,
        {"gfUSrPRWGug": youtube.Broadcast(youtube.ENDED, starts_at=ran, ended_at=ran)},
        day=dt.date(2026, 8, 29),
    )
    assert found and found[0].url == ytchannel.watch_url("gfUSrPRWGug")


def test_a_channel_that_could_not_be_read_is_not_a_channel_that_aired_nothing(monkeypatch):
    """None and `[]` stay different answers all the way up."""
    def refuse(*args, **kwargs):
        raise OSError("boom")

    monkeypatch.setattr(youtube, "read", refuse)
    assert (
        ytchannel.aired_on(
            "https://www.youtube.com/@wakesurf",
            zone=dt.timezone.utc,
            day=dt.date(2026, 8, 29),
        )
        is None
    )
