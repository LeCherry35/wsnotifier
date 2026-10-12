"""Read what YouTube itself will tell us: a channel's broadcasts, and a search.

`youtube.py` answers "what is this URL doing"; this module answers "what is this
channel broadcasting" and "what does YouTube know about this name". They are
separate questions, and the second and third are the only ones that find a
stream nobody announced on a channel nobody surveyed.

**Why this exists.** The day-of check's only way to see a channel used to be
`https://www.youtube.com/@<handle>/live`, which the agent can fetch and read a
title off. That URL is a *single slot*: YouTube resolves it server-side to the
channel's current or next broadcast, one video. On 2026-08-29 the CWSA channel
was carrying seven - four consecutive parts of the North American Championship
final, both days of the European Championship and the Asian Championship - so
`/live` showed one competition while the check was asking about another, and the
check correctly, and uselessly, reported `none_found`.

The channel's `/streams` tab holds all of them. The agent cannot read it: its
fetcher renders the page to markdown and the listing is built in JavaScript, so
it comes back as footer links. But the *page* ships the whole listing as JSON in
a `ytInitialData` blob, which a plain GET gets in one request. So this is the
same boundary `iwwf.py` and `youtube.py` already draw - Python does transport,
the agent does judgement. We hand over ids, titles and states; which broadcast is
this competition's is still the agent's to decide, because titles are prose.

**Search is here for the same reason and reads the same blob.** A federation
that streams on a handle nobody surveyed has no channel for `listing` to read -
`channel_urls_for` can only ever name channels already stored - so the check
used to fall straight through to the open web, where a broadcast that went up
this morning is not indexed yet. `/results?search_query=` is YouTube asking
itself, and it answers with the video id, the title, the state, the date and,
free, **the channel that published it**. The results are not shaped like a tab:
they arrive as `videoRenderer` where the tab uses `lockupViewModel`, so the two
parsers are siblings rather than one function reading both.

**Nothing here raises.** `listing` returns None for a failure of any kind and
`parse_listing` returns [] for a page whose shape has moved on, exactly as
`youtube.probe` returns None: a channel we could not read costs the run a lead,
never the run.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import urllib.error
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import quote_plus, urlparse

from wsnotifier import youtube, youtube_api

#: The blob the channel page ships its listing in. Located by hand rather than
#: by regex because the object runs to hundreds of kilobytes and contains every
#: `};` and `</script>` sequence you might close on - see `_initial_data`.
_INITIAL_DATA = re.compile(r"ytInitialData\s*=\s*\{")

#: Channel URL shapes YouTube serves, in the order they turn up in the resources
#: table. `@handle` is what a survey copies off the page; `/channel/UC...` is
#: what the share sheet gives; `/c/` and `/user/` are the legacy two.
_CHANNEL_PREFIXES = ("channel", "c", "user")

#: Tab paths that are a channel's own pages rather than part of its identity.
#: `/live` is here because a resources row may store the alias itself - it is a
#: channel URL to a human - and `<base>/live/streams` is not a page.
_CHANNEL_TABS = frozenset(
    {"live", "streams", "videos", "featured", "playlists", "community", "about", "shorts"}
)

LIVE = youtube.LIVE
UPCOMING = youtube.UPCOMING
ENDED = youtube.ENDED
UNKNOWN = "unknown"

#: `THUMBNAIL_OVERLAY_BADGE_STYLE_LIVE` is the only badge style that means
#: anything on its own. The rest carry their meaning as text: the word
#: "Upcoming", or a running time like `2:50:29` on a broadcast that has finished
#: and become its own recording.
_LIVE_BADGE_STYLE = "THUMBNAIL_OVERLAY_BADGE_STYLE_LIVE"
_DURATION = re.compile(r"^\d+(:\d{2}){1,2}$")

#: How many entries of a channel's listing to keep. The tab is ordered live and
#: upcoming first, then most recent, so a competition running today is always
#: near the top and the tail is last season.
DEFAULT_LIMIT = 30

#: One page of results, which is all a plain GET returns - the rest arrives by a
#: continuation request nobody here makes. Twenty is what the page ships.
SEARCH_URL = "https://www.youtube.com/results?search_query={}"
DEFAULT_SEARCH_LIMIT = 20

#: The channel's RSS feed: the same channel, as XML nobody has to render. Fifteen
#: entries, no badges, no continuation - but it lists a broadcast scheduled
#: ahead, which the tab leaves out, so `read_channel` always merges it in.
FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={}"

#: The channel's own id, as the page states it about itself, in the three places
#: it says it. `externalId` is the channel's own field; `browse_id` is what its
#: navigation is keyed on; the canonical URL is what the page tells a share
#: sheet. All three are the same id, and a page carries at least one of them
#: whatever else moves - which is the point, since this is what the fallback
#: rests on.
_EXTERNAL_ID = re.compile(
    r'"(?:externalId|browse_id|channelId)"\s*:\s*"(UC[\w-]{16,})"'
    r"|youtube\.com/channel/(UC[\w-]{16,})"
)

#: A channel id as it appears in a `/channel/UC...` URL, which is the one shape
#: that carries the id without a fetch.
_ID_IN_URL = re.compile(r"^UC[\w-]{16,}$")

_ATOM = "{http://www.w3.org/2005/Atom}"
_YT = "{http://www.youtube.com/xml/schemas/2015}"

#: What `near` reads a caption date out of, in both of YouTube's dialects. The
#: single-letter forms are the results page's ("14h ago", "6d ago"); the word
#: forms are the channel tab's. `\b` after the letter is what keeps `2mo` and
#: `2w` out - a month or a week ago is not near today.
_WITHIN_HOURS = re.compile(r"\b\d+\s*(?:h|m|s|hours?|minutes?|seconds?)\b")
_WITHIN_DAYS = re.compile(r"\b(\d+)\s*(?:d|days?)\b")

#: Search marks a live result with a badge and an upcoming one with an overlay
#: style; the tab marks both with `thumbnailBadgeViewModel`, which never appears
#: here. Two disjoint vocabularies for one question, hence two `_state`s.
_SEARCH_LIVE_BADGE = "LIVE"
_UPCOMING_OVERLAY = "UPCOMING"


@dataclass(frozen=True, slots=True)
class ChannelVideo:
    """One broadcast on a channel, as the listing describes it.

    `state` is what the tab's badge says, which is coarse: live, upcoming, or
    finished. `starts_at` and `ended_at` are null until `enrich` fills them from
    the watch page, because the listing prints only a relative time ("Streamed 6
    hours ago") and this project does not guess at a timestamp a source did not
    state.

    `note` is that relative time verbatim. It is not parsed and it is not the
    answer to anything; it is there so the agent reading the handoff file can see
    what the tab said, and so `near` has something to filter on before spending a
    request per video.

    `published_at` is filled by `parse_feed` alone and is the only timestamp a
    feed states. It is deliberately not `starts_at`: a feed says when the entry
    was published, which for a broadcast scheduled days ahead is not when it goes
    out. It is here so `near` can date a feed entry, which has no "Streamed 6
    hours ago" caption to read.

    `channel_url` and `channel_name` are filled by `parse_search` and left null
    by `parse_listing`: a tab entry's channel is the tab, and `attach_channel_streams`
    already carries it on the enclosing entry. A search hit has no such enclosure,
    and its publisher is the most valuable thing on the page - it is how a
    broadcast on a channel the registry has never heard of names that channel,
    with no second request (`leads.channel_for`).
    """

    video_id: str
    url: str
    title: str
    state: str = UNKNOWN
    note: str | None = None
    starts_at: dt.datetime | None = None
    #: When the broadcast actually began, which only the Data API states
    #: (`enrich` with a key). `starts_at` is then the same instant; before the
    #: broadcast begins `starts_at` is the schedule and this is null.
    started_at: dt.datetime | None = None
    ended_at: dt.datetime | None = None
    published_at: dt.datetime | None = None
    channel_url: str | None = None
    channel_name: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """This entry as the export writes it (`livestream.py`)."""
        return {
            "video_id": self.video_id,
            "url": self.url,
            "title": self.title,
            "state": self.state,
            "note": self.note,
            "starts_at": self.starts_at.isoformat() if self.starts_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
            "published_at": (
                self.published_at.isoformat() if self.published_at else None
            ),
            "channel_url": self.channel_url,
            "channel_name": self.channel_name,
        }


def watch_url(video_id: str) -> str:
    """The permanent URL for a video id.

    Permanent is the whole point. A `/@handle/live` alias is right for as long as
    the broadcast it resolves to is the current one and points at some other
    competition by tomorrow (`render.is_channel_alias`), and `youtube.probe`
    refuses to follow one for that reason - so a day stored as an alias is a post
    that rots. A `watch?v=` URL still plays when the stream
    is over, which is what a channel post is read for.
    """
    return f"https://www.youtube.com/watch?v={video_id}"


def channel_url(url: str) -> str | None:
    """A channel URL of any shape, as the channel's own canonical URL.

    None when this is not a YouTube channel URL at all - a watch URL, another
    platform, nonsense. The caller treats that as "this platform has no channel
    I can read", which is the same thing it does with a fetch that fails.

    This is the identity, not a page: `https://www.youtube.com/@wakesurf`, which
    is what a `resources` row stores as its `source_url` and what two sightings
    of the same channel have to agree on. `/@wakesurf`, `/@wakesurf/live` and
    `/@wakesurf/streams` are one channel and come back identical.
    """
    if not url or not youtube.is_youtube(url):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None

    parts = [p for p in parsed.path.split("/") if p]
    # Drop a trailing tab so `/@wakesurf/live` and `/@wakesurf` are one channel.
    if parts and parts[-1].casefold() in _CHANNEL_TABS:
        parts = parts[:-1]

    if not parts:
        return None
    if parts[0].startswith("@"):
        base = parts[0]
    elif parts[0].casefold() in _CHANNEL_PREFIXES and len(parts) >= 2:
        base = f"{parts[0]}/{parts[1]}"
    else:
        return None
    return f"https://www.youtube.com/{base}"


def streams_url(url: str) -> str | None:
    """The same channel, as the URL of its live/streams tab.

    Built on `channel_url` rather than beside it: the two answer the same
    question about what counts as a channel, and two copies of that answer
    would be two places for a URL shape to be accepted by one and refused by
    the other.
    """
    base = channel_url(url)
    return None if base is None else f"{base}/streams"


def _initial_data(html: str) -> dict[str, Any] | None:
    """The `ytInitialData` object, matched by counting braces rather than regex.

    `youtube._player_response` can get away with a non-greedy regex because a
    player response is small and ends predictably. This blob is half a megabyte
    of minified JSON full of `};` inside string values, and every regex that
    looks right stops early on one of them. Counting braces - while skipping the
    contents of strings, which is where the unbalanced ones live - is the only
    read of it that is not a guess.
    """
    match = _INITIAL_DATA.search(html)
    if match is None:
        return None

    start = match.end() - 1
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(html)):
        char = html[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(html[start : index + 1])
                except json.JSONDecodeError:
                    return None
                return parsed if isinstance(parsed, dict) else None
    # Ran off the end of a truncated page.
    return None


def _walk(node: Any, key: str):
    """Every value stored under `key`, anywhere in the tree, in document order.

    The listing's nesting is not a contract - it moved from `gridVideoRenderer`
    to `richItemRenderer` to `lockupViewModel` in three years - so this looks for
    the leaf it needs rather than the path it was last found at.
    """
    if isinstance(node, dict):
        if key in node:
            yield node[key]
        for value in node.values():
            yield from _walk(value, key)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value, key)


def _text_parts(metadata: Any) -> list[str]:
    """The tab's own caption lines: "2.4K views", "Streamed 9 hours ago"."""
    found = []
    for part in _walk(metadata, "text"):
        content = part.get("content") if isinstance(part, dict) else None
        if isinstance(content, str) and content.strip():
            found.append(content.strip())
    return found


def _state(lockup: Any, note: str | None) -> str:
    """Live, upcoming or finished, from the badge over the thumbnail.

    Three signals and all three are read, because they fail in different places:
    the badge *style* is the only unambiguous one but marks live and nothing
    else; the badge *text* names an upcoming broadcast and gives a duration for a
    finished one; and the caption is what is left when a badge is missing.
    """
    texts = []
    for badge in _walk(lockup, "thumbnailBadgeViewModel"):
        if not isinstance(badge, dict):
            continue
        if badge.get("badgeStyle") == _LIVE_BADGE_STYLE:
            return LIVE
        text = badge.get("text")
        if isinstance(text, str) and text.strip():
            texts.append(text.strip())

    for text in texts:
        if text.casefold() == "live":
            return LIVE
        if text.casefold() in ("upcoming", "scheduled"):
            return UPCOMING
        if _DURATION.match(text):
            # A broadcast with a runtime is over and is now its own recording.
            return ENDED

    caption = (note or "").casefold()
    if caption.startswith("scheduled for"):
        return UPCOMING
    if "watching" in caption:
        return LIVE
    if caption.startswith("streamed"):
        return ENDED
    return UNKNOWN


def parse_listing(html: str, *, limit: int = DEFAULT_LIMIT) -> list[ChannelVideo]:
    """Read one channel tab. `[]` for a page this cannot make sense of.

    Split from the fetch so the whole of the interesting logic is testable
    against saved HTML with no network, exactly as `youtube.parse` is -
    `tests/test_ytchannel.py` drives it off a capture of the CWSA channel taken
    the morning after the run that failed.
    """
    data = _initial_data(html)
    if data is None:
        return []

    videos: list[ChannelVideo] = []
    seen: set[str] = set()
    for lockup in _walk(data, "lockupViewModel"):
        if not isinstance(lockup, dict):
            continue
        video_id = lockup.get("contentId")
        if not isinstance(video_id, str) or not video_id or video_id in seen:
            continue

        metadata = lockup.get("metadata")
        title = None
        for candidate in _walk(metadata, "title"):
            if isinstance(candidate, dict) and isinstance(candidate.get("content"), str):
                title = candidate["content"].strip()
                break
        if not title:
            # A lockup with no title is a shelf header or a playlist card, not a
            # broadcast. Nothing downstream could match on it anyway.
            continue

        captions = _text_parts(metadata)
        # The last caption is the temporal one - "2.4K views" comes first when a
        # video has both, and an upcoming broadcast has only "Scheduled for ...".
        note = captions[-1] if captions else None

        seen.add(video_id)
        videos.append(
            ChannelVideo(
                video_id=video_id,
                url=watch_url(video_id),
                title=title,
                state=_state(lockup, note),
                note=note,
            )
        )
        if len(videos) >= limit:
            break
    return videos


def channel_id(html: str) -> str | None:
    """The channel's own `UC...` id, as its page states it. None if it does not.

    Free, because `listing` has the page in hand already, and it is what turns a
    handle into a feed URL - the feed is keyed on the id and nothing else.
    """
    match = _EXTERNAL_ID.search(html or "")
    return (match.group(1) or match.group(2)) if match else None


def id_from_url(url: str) -> str | None:
    """The `UC...` id in a `/channel/UC...` URL, the one shape that carries it."""
    base = channel_url(url)
    if base is None:
        return None
    parts = [p for p in urlparse(base).path.split("/") if p]
    if len(parts) == 2 and parts[0].casefold() == "channel" and _ID_IN_URL.match(parts[1]):
        return parts[1]
    return None


def feed_url(external_id: str) -> str:
    """The channel's RSS feed."""
    return FEED_URL.format(external_id)


def parse_feed(xml: str, *, limit: int = DEFAULT_LIMIT) -> list[ChannelVideo]:
    """Read one channel feed. `[]` for anything this cannot make sense of.

    Split from the fetch exactly as `parse_listing` is, and deliberately modest:
    a feed states an id, a title and a publish time, and nothing about whether the
    entry is a broadcast at all. So every entry comes back `unknown` and the agent
    decides, which is the same boundary the rest of this module draws.
    """
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []

    videos: list[ChannelVideo] = []
    seen: set[str] = set()
    for entry in root.iter(f"{_ATOM}entry"):
        node = entry.find(f"{_YT}videoId")
        video_id = (node.text or "").strip() if node is not None else ""
        if not video_id or video_id in seen:
            continue
        node = entry.find(f"{_ATOM}title")
        title = (node.text or "").strip() if node is not None else ""
        if not title:
            continue

        node = entry.find(f"{_ATOM}published")
        published = None
        if node is not None and node.text:
            try:
                published = dt.datetime.fromisoformat(node.text.strip())
            except ValueError:
                published = None

        seen.add(video_id)
        videos.append(
            ChannelVideo(
                video_id=video_id,
                url=watch_url(video_id),
                title=title,
                # A feed carries no badge, so this says nothing about the state
                # and must not pretend to. `enrich` is what fills one in.
                state=UNKNOWN,
                note=f"Published {published.isoformat()}" if published else None,
                published_at=published,
            )
        )
        if len(videos) >= limit:
            break
    return videos


def feed(
    external_id: str,
    *,
    limit: int = DEFAULT_LIMIT,
    timeout: float = youtube.DEFAULT_TIMEOUT,
) -> list[ChannelVideo] | None:
    """One channel's feed, or None if it could not be read."""
    try:
        xml = youtube.read(feed_url(external_id), timeout=timeout)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return parse_feed(xml, limit=limit)


def _from_uploads(external_id: str, *, api_key: str, limit: int, timeout: float) -> list[ChannelVideo]:
    """The channel's uploads playlist as feed-shaped entries; `[]` on any failure."""
    found = youtube_api.uploads(external_id, key=api_key, limit=limit, timeout=timeout)
    return [
        ChannelVideo(
            video_id=upload.video_id,
            url=watch_url(upload.video_id),
            title=upload.title,
            state=UNKNOWN,
            note=(
                f"Published {upload.published_at.isoformat()}"
                if upload.published_at
                else None
            ),
            published_at=upload.published_at,
        )
        for upload in found or ()
    ]


def read_channel(
    url: str,
    *,
    limit: int = DEFAULT_LIMIT,
    timeout: float = youtube.DEFAULT_TIMEOUT,
    api_key: str | None = None,
) -> tuple[list[ChannelVideo] | None, str | None]:
    """The channel's broadcasts and its own id: `(videos, channel_id)`.

    The videos are the `/streams` tab's, then the feed's entries the tab lacks,
    then - with an `api_key` - the uploads playlist's entries both lack.
    None when none could be read, `[]` when something was read and is empty
    (see `listing`). The id is read off the tab, or the `/channel/UC...` URL; it
    keys the feed, and lets the check treat two URL forms as one channel.
    """
    tab = streams_url(url)
    if tab is None:
        return None, None

    html = None
    try:
        html = youtube.read(tab, timeout=timeout)
    except (urllib.error.URLError, OSError, ValueError):
        pass

    external_id = channel_id(html) if html is not None else None
    if external_id is None:
        external_id = id_from_url(url)

    videos = parse_listing(html, limit=limit) if html is not None else None

    # The feed always, not only when the tab is empty: the tab leaves out a
    # broadcast scheduled ahead (CWSA's DAY3 and DAY4 on 2026-10-08 were in the
    # feed only). Its entries the tab lacks go after the tab's own.
    from_feed = feed(external_id, limit=limit, timeout=timeout) if external_id else None
    # And the uploads playlist, which is neither rendered nor walled: a tab
    # whose shape moved on and a feed that stops at fifteen both leave it whole.
    from_api = (
        _from_uploads(external_id, api_key=api_key, limit=limit, timeout=timeout)
        if external_id and api_key
        else []
    )
    extra = [*(from_feed or ()), *from_api]
    if extra:
        merged = list(videos or ())
        have = {video.video_id for video in merged}
        for video in extra:
            if video.video_id not in have:
                have.add(video.video_id)
                merged.append(video)
        return merged, external_id

    # The tab was read and carries nothing, and the feed agreed or was not
    # reachable. `[]` only when something was actually read.
    return videos, external_id


def listing(
    url: str,
    *,
    limit: int = DEFAULT_LIMIT,
    timeout: float = youtube.DEFAULT_TIMEOUT,
    api_key: str | None = None,
) -> list[ChannelVideo] | None:
    """What this channel is broadcasting, or None if the question went unanswered.

    None and `[]` are different answers and the caller wants both: `[]` is a
    channel that has never streamed, which is a real finding, and None is a
    channel we could not read, which is not.

    **The feed stands behind that distinction.** A tab that parses to nothing
    may be a quiet channel or a page that moved on again (the listing is
    `lockupViewModel` today and was `gridVideoRenderer` twice before), and a
    false `[]` loses a broadcast outright, because it reads as a finding. The
    feed is static XML keyed on the channel id and survives both; it says less
    (fifteen entries, no live badge), so the tab's entries come first.
    """
    return read_channel(url, limit=limit, timeout=timeout, api_key=api_key)[0]


def _first_text(node: Any) -> str | None:
    """One of YouTube's two text shapes - `simpleText`, or the first `run`."""
    if not isinstance(node, dict):
        return None
    simple = node.get("simpleText")
    if isinstance(simple, str) and simple.strip():
        return simple.strip()
    for run in node.get("runs") or []:
        text = run.get("text") if isinstance(run, dict) else None
        if isinstance(text, str) and text.strip():
            return text.strip()
    return None


def _search_channel(renderer: dict[str, Any]) -> tuple[str | None, str | None]:
    """Who published this result: `(canonical channel URL, channel name)`.

    The byline is a link, and the link is the channel's own path - `/@wakesurf`.
    This is the field that makes a search worth more than a web search: `leads`
    otherwise spends a watch-page GET to learn it, and `channel_urls_for` cannot
    learn it at all, because it builds its list out of channels already stored.
    """
    for key in ("longBylineText", "ownerText", "shortBylineText"):
        byline = renderer.get(key)
        name = _first_text(byline)
        for endpoint in _walk(byline, "webCommandMetadata"):
            path = endpoint.get("url") if isinstance(endpoint, dict) else None
            if isinstance(path, str) and path.startswith("/"):
                found = channel_url(f"https://www.youtube.com{path}")
                if found is not None:
                    return found, name
        if name:
            return None, name
    return None, None


def _search_state(renderer: dict[str, Any], note: str | None) -> str:
    """Live, upcoming or finished, in the vocabulary a result page uses.

    Nothing here overlaps `_state`: a result marks live with a metadata badge and
    upcoming with an overlay style, where the tab marks both with a
    `thumbnailBadgeViewModel` that never appears on this page. One function
    reading both would be one function reading two disjoint sets of keys.

    A duration is deliberately **not** read as `ended` the way it is on a tab.
    Every ordinary upload has one, and a streams tab is all broadcasts while a
    result page is all of YouTube - so an upload here stays `unknown` rather than
    being promoted to a finished broadcast the agent then has to demote.
    """
    for badge in _walk(renderer.get("badges"), "metadataBadgeRenderer"):
        if not isinstance(badge, dict):
            continue
        if str(badge.get("label") or "").strip().upper() == _SEARCH_LIVE_BADGE:
            return LIVE

    overlays = renderer.get("thumbnailOverlays")
    for overlay in _walk(overlays, "thumbnailOverlayTimeStatusRenderer"):
        if not isinstance(overlay, dict):
            continue
        style = str(overlay.get("style") or "").strip().upper()
        if style == _SEARCH_LIVE_BADGE:
            return LIVE
        if style == _UPCOMING_OVERLAY:
            return UPCOMING

    if renderer.get("upcomingEventData"):
        return UPCOMING
    if (note or "").casefold().startswith("streamed"):
        return ENDED
    return UNKNOWN


def _scheduled_for(renderer: dict[str, Any]) -> dt.datetime | None:
    """`upcomingEventData.startTime`, a unix second count YouTube states itself.

    Worth reading here rather than leaving to `enrich`: it is an exact zoned
    start for a premiere that has not happened, at no request at all, and it is
    what tells the agent which day of the run an upcoming broadcast belongs to.
    """
    raw = renderer.get("upcomingEventData")
    if not isinstance(raw, dict):
        return None
    try:
        return dt.datetime.fromtimestamp(int(raw.get("startTime")), dt.timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def parse_search(html: str, *, limit: int = DEFAULT_SEARCH_LIMIT) -> list[ChannelVideo]:
    """Read one results page. `[]` for a page this cannot make sense of.

    Split from the fetch for the reason `parse_listing` is, and tested the same
    way, against saved HTML with no network.
    """
    data = _initial_data(html)
    if data is None:
        return []

    videos: list[ChannelVideo] = []
    seen: set[str] = set()
    for renderer in _walk(data, "videoRenderer"):
        if not isinstance(renderer, dict):
            continue
        video_id = renderer.get("videoId")
        if not isinstance(video_id, str) or not video_id or video_id in seen:
            continue
        title = _first_text(renderer.get("title"))
        if not title:
            continue

        note = _first_text(renderer.get("publishedTimeText"))
        channel, channel_name = _search_channel(renderer)
        seen.add(video_id)
        videos.append(
            ChannelVideo(
                video_id=video_id,
                # The page's own link carries a `&pp=` tracking blob keyed to the
                # query. `watch_url` is the URL a stored row has to match.
                url=watch_url(video_id),
                title=title,
                state=_search_state(renderer, note),
                note=note,
                starts_at=_scheduled_for(renderer),
                channel_url=channel,
                channel_name=channel_name,
            )
        )
        if len(videos) >= limit:
            break
    return videos


def search(
    query: str,
    *,
    limit: int = DEFAULT_SEARCH_LIMIT,
    timeout: float = youtube.DEFAULT_TIMEOUT,
) -> list[ChannelVideo] | None:
    """What YouTube returns for one query, or None if the question went unanswered.

    None and `[]` are different answers, as they are for `listing`: `[]` is a
    query that ran and matched nothing, which is a real finding and the gate the
    venue query waits on, and None is a page we could not read, which is not.
    """
    text = str(query or "").strip()
    if not text:
        return None
    try:
        html = youtube.read(SEARCH_URL.format(quote_plus(text)), timeout=timeout)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return parse_search(html, limit=limit)


def from_api(video: ChannelVideo, found: youtube_api.ApiVideo) -> ChannelVideo:
    """This entry with the Data API's state and times in place of the listing's.

    An ordinary upload the streams tab listed is a finished broadcast, as it is
    for a probe below. One that only a feed or the uploads playlist listed
    (`unknown`) was never a broadcast at all, and stays `not_live` so the caller
    can leave it out: a busy channel's week of clips is not what a lane judges.
    """
    state = found.state
    if state == youtube.NOT_LIVE and video.state != UNKNOWN:
        state = ENDED
    return replace(
        video,
        state=state,
        starts_at=found.starts_at,
        started_at=found.started_at,
        ended_at=found.ended_at,
    )


def enrich(
    videos: list[ChannelVideo],
    *,
    timeout: float = youtube.DEFAULT_TIMEOUT,
    api_key: str | None = None,
) -> list[ChannelVideo]:
    """Fill exact start and end times: from the Data API, else each watch page.

    **With an `api_key`, one request for all of them** (`youtube_api.videos`),
    and it is the better answer as well as the cheaper one: it works from a host
    whose watch pages are bot-walled, and it states when a broadcast *actually*
    began, which the page only did while it could be read. A video the API does
    not return is left as the listing described it. If the API cannot be asked
    at all, the watch pages are read as before.

    Without one, one GET per video, so the caller decides which ones are worth it - see
    `near`. The listing gives a relative time and this gives YouTube's own exact
    ones, which is what the day-of check needs: a `starts_at` is what arms a
    watch on the retry ladder, and it is what tells four parts of one day apart
    so the first can be the one stored. That holds for a broadcast that has not
    started too, now that `youtube.parse` reads the scheduled hour off the
    offline slate - which is the state most of a morning's finds are in.

    A probe that fails leaves the entry exactly as the listing described it.
    """
    if api_key and videos:
        answered = youtube_api.videos(
            (video.video_id for video in videos), key=api_key, timeout=timeout
        )
        if answered is not None:
            return [
                from_api(video, answered[video.video_id])
                if video.video_id in answered
                else video
                for video in videos
            ]

    filled = []
    for video in videos:
        broadcast = youtube.probe(video.url, timeout=timeout)
        if broadcast is None:
            filled.append(video)
            continue
        filled.append(
            # `replace`, so a field the listing filled and this knows nothing
            # about - a feed entry's `published_at` - survives the probe rather
            # than being dropped by a constructor that forgot to name it.
            replace(
                video,
                # The watch page is the better witness of state as well: the tab
                # is cached and can still show a duration for a stream that has
                # restarted. `not_live` is not one of ours - an ordinary upload
                # in a streams tab is a finished broadcast - so it maps to ended.
                state=ENDED if broadcast.state == youtube.NOT_LIVE else broadcast.state,
                starts_at=broadcast.starts_at,
                # The page states the actual start once a broadcast has begun
                # (`youtube.Broadcast`), and only the plan before that.
                started_at=(
                    broadcast.starts_at if broadcast.state in (LIVE, ENDED) else None
                ),
                ended_at=broadcast.ended_at,
            )
        )
    return filled


#: How far either side of today a feed entry's publish date may be and still be
#: near (`near`).
FEED_DAYS = 7


def near(
    videos: list[ChannelVideo],
    *,
    days: int = 2,
    feed_days: int = FEED_DAYS,
    now: dt.datetime | None = None,
) -> list[ChannelVideo]:
    """The entries plausibly about today, worth spending a watch-page GET on.

    A channel's tab is mostly history - the CWSA one carries last October's world
    championship - and probing all thirty entries of every channel every quarter
    hour would be the most expensive thing in this pipeline. Anything live or
    upcoming qualifies, and so does anything the tab describes in hours or in a
    small number of days.

    Deliberately generous: `days` is a filter on what to *look* at, not a claim
    about which day a broadcast belongs to. The check's own day matching happens
    downstream, against real timestamps.

    **Both of YouTube's caption dialects.** A channel tab writes "Streamed 6
    hours ago"; a results page writes "14h ago", "6d ago", "2w ago". Read only
    the long form and every search hit falls through as not-recent.

    **And a feed's absolute date**, which is neither dialect: an entry from
    `parse_feed` has no caption at all and would otherwise fall through the same
    way. It gets
    `feed_days` rather than `days`: a feed dates an entry when it was published,
    and a channel schedules a whole championship's days at once, ahead of it.
    """
    today = (now or dt.datetime.now(dt.timezone.utc)).date()

    kept = []
    for video in videos:
        if video.state in (LIVE, UPCOMING):
            kept.append(video)
            continue
        if video.published_at is not None:
            # Whole days, which is the granularity the captions beside this one
            # are read at: "Streamed 2 days ago" and a feed entry dated two days
            # back are the same claim, and an exact delta would keep one and drop
            # the other over half an hour. Either side of today, because a
            # broadcast scheduled ahead is as near as one behind.
            if abs((today - video.published_at.date()).days) <= feed_days:
                kept.append(video)
            continue
        note = (video.note or "").casefold()
        if _WITHIN_HOURS.search(note):
            kept.append(video)
            continue
        match = _WITHIN_DAYS.search(note)
        if match and int(match.group(1)) <= days:
            kept.append(video)
    return kept
