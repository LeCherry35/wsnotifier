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
    assert asked == [
        "https://www.youtube.com/channel/UCDvI34N0RkAhMKRaDlr9g7w/streams",
        "https://www.youtube.com/feeds/videos.xml?channel_id=UCDvI34N0RkAhMKRaDlr9g7w",
    ]


def test_the_feed_adds_what_the_tab_leaves_out(monkeypatch):
    """A broadcast scheduled ahead is in the feed only (CWSA DAY3, 2026-10-08)."""
    tab = ytchannel.parse_listing(_page("youtube-channel-streams.html"))
    feed = ytchannel.parse_feed(_page("youtube-channel-feed.xml"))

    def read(url, **kwargs):
        if url.endswith("/streams"):
            return _page("youtube-channel-streams.html")
        return _page("youtube-channel-feed.xml")

    monkeypatch.setattr(youtube, "read", read)
    videos = ytchannel.listing("https://www.youtube.com/@wakesurf")

    assert [v.video_id for v in videos] == [
        *(v.video_id for v in tab),
        *(v.video_id for v in feed if v.video_id not in {t.video_id for t in tab}),
    ]
    assert len(videos) > len(tab)


# --- the channel feed ------------------------------------------------------
#
# The fallback that stands behind `[]`. A tab that parses to nothing used to be
# reported as a channel that has never streamed, whether that was true or the
# listing had simply moved to its fourth shape in three years.

FEED = "https://www.youtube.com/feeds/videos.xml?channel_id=UCl3PhFYAJ1FGgUEOnqhBaXQ"


@pytest.fixture()
def feed() -> list[ytchannel.ChannelVideo]:
    return ytchannel.parse_feed(_page("youtube-channel-feed.xml"))


def test_the_feed_carries_every_entry_with_its_own_date(feed):
    assert [video.video_id for video in feed] == [
        "8KpQ3nT1vWs",
        "Q7mR2cLd91A",
        "Zb4hK0sVuE8",
        "Nn9sYxE2QpM",
        "Lc5TgWq0R3o",
    ]
    assert feed[0].title.endswith("Day 1")
    assert feed[0].url == "https://www.youtube.com/watch?v=8KpQ3nT1vWs"
    assert feed[0].published_at == dt.datetime(
        2026, 9, 9, 6, 30, tzinfo=dt.timezone.utc
    )


def test_a_feed_entry_claims_nothing_about_being_on_air(feed):
    """A feed has no badge. Promoting an entry to `ended` would be an invention."""
    assert {video.state for video in feed} == {ytchannel.UNKNOWN}
    assert all(video.starts_at is None and video.ended_at is None for video in feed)


@pytest.mark.parametrize("text", ["", "not xml at all", "<feed></feed>"])
def test_an_unreadable_feed_is_empty_and_never_raises(text):
    assert ytchannel.parse_feed(text) == []


def test_a_limit_stops_the_feed_early(feed):
    assert len(ytchannel.parse_feed(_page("youtube-channel-feed.xml"), limit=2)) == 2


def test_the_channel_id_comes_off_the_page_the_listing_already_read():
    html = _page("youtube-channel-streams.html")
    assert ytchannel.channel_id(html) == "UCDvI34N0RkAhMKRaDlr9g7w"
    assert ytchannel.channel_id("<html></html>") is None


def test_the_id_form_of_a_channel_url_needs_no_page_at_all():
    assert (
        ytchannel.id_from_url("https://www.youtube.com/channel/UCDvI34N0RkAhMKRaDlr9g7w")
        == "UCDvI34N0RkAhMKRaDlr9g7w"
    )
    # A handle says nothing about the id, and neither does a watch URL.
    assert ytchannel.id_from_url("https://www.youtube.com/@wakesurf") is None
    assert ytchannel.id_from_url("https://www.youtube.com/watch?v=abc") is None


def test_a_tab_that_parses_to_nothing_falls_back_to_the_feed(monkeypatch):
    """The false `[]` this exists to stop: a live channel whose listing moved."""
    asked = []

    def read(url, **kwargs):
        asked.append(url)
        if url.endswith("/streams"):
            # A page that renders, states its own id, and lists nothing this
            # parser recognises - a shape change, not a quiet channel.
            return '<html>"externalId":"UCl3PhFYAJ1FGgUEOnqhBaXQ"</html>'
        return _page("youtube-channel-feed.xml")

    monkeypatch.setattr(youtube, "read", read)
    videos = ytchannel.listing("https://www.youtube.com/@wwa")

    assert [video.video_id for video in videos][:1] == ["8KpQ3nT1vWs"]
    assert asked == ["https://www.youtube.com/@wwa/streams", FEED]


def test_a_channel_that_could_not_be_fetched_is_still_asked_by_feed(monkeypatch):
    """The id is in the URL, so a dead tab does not have to end the question."""

    def read(url, **kwargs):
        if url.endswith("/streams"):
            raise OSError("connection reset")
        return _page("youtube-channel-feed.xml")

    monkeypatch.setattr(youtube, "read", read)
    videos = ytchannel.listing(
        "https://www.youtube.com/channel/UCl3PhFYAJ1FGgUEOnqhBaXQ"
    )
    assert len(videos) == 5


def test_a_quiet_tab_and_a_quiet_feed_is_still_a_real_finding(monkeypatch):
    """Both read, neither carries anything: `[]` means what it always meant."""
    monkeypatch.setattr(
        youtube,
        "read",
        lambda url, **kw: (
            '<html>"externalId":"UCl3PhFYAJ1FGgUEOnqhBaXQ"</html>'
            if url.endswith("/streams")
            else "<feed></feed>"
        ),
    )
    assert ytchannel.listing("https://www.youtube.com/@wwa") == []


def test_a_channel_read_no_way_at_all_is_none(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("connection reset")

    monkeypatch.setattr(youtube, "read", refuse)
    # A handle, so there is no id to fall back on and nothing was read.
    assert ytchannel.listing("https://www.youtube.com/@wwa") is None


def test_read_channel_returns_the_id_beside_the_videos(monkeypatch):
    monkeypatch.setattr(
        youtube, "read", lambda url, **kw: _page("youtube-channel-streams.html")
    )
    videos, external_id = ytchannel.read_channel("https://www.youtube.com/@wakesurf")

    assert external_id == "UCDvI34N0RkAhMKRaDlr9g7w"
    assert videos and videos[0].video_id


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


@pytest.mark.parametrize(
    ("published", "kept"),
    [
        # A feed entry has no caption at all, so its own date is the only thing
        # that can place it. Without this rule the fallback empties itself.
        (dt.datetime(2026, 9, 11, 6, 30, tzinfo=dt.timezone.utc), True),
        (dt.datetime(2026, 9, 9, 6, 30, tzinfo=dt.timezone.utc), True),
        # Tomorrow: a broadcast scheduled ahead is as near as one behind.
        (dt.datetime(2026, 9, 12, 6, 30, tzinfo=dt.timezone.utc), True),
        # A week either side (FEED_DAYS): a championship is scheduled at once.
        (dt.datetime(2026, 9, 4, 6, 30, tzinfo=dt.timezone.utc), True),
        (dt.datetime(2026, 9, 3, 6, 30, tzinfo=dt.timezone.utc), False),
        (dt.datetime(2026, 7, 2, 15, 11, tzinfo=dt.timezone.utc), False),
        (dt.datetime(2025, 10, 4, 18, 2, tzinfo=dt.timezone.utc), False),
    ],
)
def test_near_dates_a_feed_entry_by_its_own_timestamp(published, kept):
    now = dt.datetime(2026, 9, 11, 7, 0, tzinfo=dt.timezone.utc)
    video = ytchannel.ChannelVideo(
        video_id="x",
        url=ytchannel.watch_url("x"),
        title="t",
        state=ytchannel.UNKNOWN,
        published_at=published,
    )
    assert bool(ytchannel.near([video], now=now)) is kept


def test_enrich_carries_the_publisher_through(monkeypatch):
    """A search hit's publisher is the point of it; the probe must not drop it."""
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


def test_enrich_keeps_a_feed_entrys_publication_date(monkeypatch):
    """The feed fallback's only timestamp must reach the handoff after the probe."""
    monkeypatch.setattr(
        youtube, "probe", lambda url, **kwargs: youtube.Broadcast(youtube.UPCOMING)
    )
    published = dt.datetime(2026, 9, 12, 18, tzinfo=dt.timezone.utc)
    video = ytchannel.ChannelVideo(
        video_id="x", url=ytchannel.watch_url("x"), title="Day 2", published_at=published
    )
    (filled,) = ytchannel.enrich([video])
    assert filled.published_at == published
    assert filled.state == ytchannel.UPCOMING


# --- the Data API in place of the watch page ----------------------------------


def _api_video(video_id: str, state: str, **times):
    from wsnotifier import youtube_api

    return youtube_api.ApiVideo(video_id=video_id, state=state, **times)


def _no_watch_pages(monkeypatch):
    def explode(url, **kwargs):
        raise AssertionError(f"read a watch page with a key: {url}")

    monkeypatch.setattr(youtube, "probe", explode)


def test_enrich_with_a_key_asks_the_api_once_for_all_of_them(monkeypatch):
    from wsnotifier import youtube_api

    _no_watch_pages(monkeypatch)
    began = dt.datetime(2026, 10, 7, 0, 5, tzinfo=dt.timezone.utc)
    plan = dt.datetime(2026, 10, 8, 0, 0, tzinfo=dt.timezone.utc)
    asked = []

    def videos(ids, *, key, timeout):
        asked.append((list(ids), key))
        return {
            "day1": _api_video("day1", youtube.LIVE, started_at=began, scheduled_at=began),
            "day2": _api_video("day2", youtube.UPCOMING, scheduled_at=plan),
        }

    monkeypatch.setattr(youtube_api, "videos", videos)
    listed = [
        ytchannel.ChannelVideo(i, ytchannel.watch_url(i), f"Cup {i}", note="Scheduled")
        for i in ("day1", "day2", "gone")
    ]

    live, upcoming, gone = ytchannel.enrich(listed, api_key="k")

    assert asked == [(["day1", "day2", "gone"], "k")]
    assert (live.state, live.started_at, live.starts_at) == (ytchannel.LIVE, began, began)
    assert (upcoming.state, upcoming.started_at, upcoming.starts_at) == (
        ytchannel.UPCOMING, None, plan,
    )
    assert live.note == "Scheduled"
    # One the API does not return is left as the listing described it.
    assert gone == listed[2]


def test_enrich_falls_back_to_the_watch_page_when_the_api_does_not_answer(monkeypatch):
    from wsnotifier import youtube_api

    began = dt.datetime(2026, 8, 29, 14, 43, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(youtube_api, "videos", lambda ids, **kw: None)
    monkeypatch.setattr(
        youtube, "probe", lambda url, **kw: youtube.Broadcast(youtube.LIVE, starts_at=began)
    )
    video = ytchannel.ChannelVideo("abc", ytchannel.watch_url("abc"), "Finals")

    (filled,) = ytchannel.enrich([video], api_key="k")

    assert filled.state == ytchannel.LIVE
    # A page that plays states the actual start once the broadcast has begun.
    assert filled.started_at == began


def test_a_scheduled_start_off_the_watch_page_is_not_an_actual_one(monkeypatch):
    plan = dt.datetime(2026, 8, 30, 17, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(
        youtube, "probe", lambda url, **kw: youtube.Broadcast(youtube.UPCOMING, starts_at=plan)
    )
    video = ytchannel.ChannelVideo("abc", ytchannel.watch_url("abc"), "Finals")

    (filled,) = ytchannel.enrich([video])

    assert (filled.starts_at, filled.started_at) == (plan, None)


def test_the_uploads_playlist_stands_in_for_a_tab_and_feed_that_cannot_be_read(monkeypatch):
    from wsnotifier import youtube_api

    def refuse(url, **kwargs):
        raise OSError("walled")

    published = dt.datetime(2026, 10, 6, 20, 3, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(youtube, "read", refuse)
    monkeypatch.setattr(
        youtube_api,
        "uploads",
        lambda channel_id, **kw: [youtube_api.Upload("Yr-Venqdg40", "DAY4", published)],
    )

    videos, external_id = ytchannel.read_channel(
        "https://www.youtube.com/channel/UCDvI34N0RkAhMKRaDlr9g7w", api_key="k"
    )

    assert external_id == "UCDvI34N0RkAhMKRaDlr9g7w"
    (video,) = videos
    assert (video.video_id, video.title, video.state) == ("Yr-Venqdg40", "DAY4", "unknown")
    assert video.published_at == published


def test_without_a_key_the_uploads_playlist_is_never_asked(monkeypatch):
    from wsnotifier import youtube_api

    def refuse(url, **kwargs):
        raise OSError("walled")

    def explode(*args, **kwargs):
        raise AssertionError("asked the API without a key")

    monkeypatch.setattr(youtube, "read", refuse)
    monkeypatch.setattr(youtube_api, "uploads", explode)

    assert ytchannel.read_channel("https://www.youtube.com/@wakesurf") == (None, None)


def test_the_api_tells_a_clip_from_a_finished_broadcast(monkeypatch):
    """A tab entry with no broadcast details is yesterday's stream as its own
    recording; a feed entry with none was only ever an upload."""
    from wsnotifier import youtube_api

    _no_watch_pages(monkeypatch)
    monkeypatch.setattr(
        youtube_api,
        "videos",
        lambda ids, **kw: {i: _api_video(i, youtube.NOT_LIVE) for i in ids},
    )
    on_tab = ytchannel.ChannelVideo("tab", ytchannel.watch_url("tab"), "Day 1", ytchannel.ENDED)
    in_feed = ytchannel.ChannelVideo("feed", ytchannel.watch_url("feed"), "Highlights")

    tab, feed = ytchannel.enrich([on_tab, in_feed], api_key="k")

    assert tab.state == ytchannel.ENDED
    assert feed.state == youtube.NOT_LIVE
