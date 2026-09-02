"""Read a YouTube channel's broadcast list: every stream, not just the next one.

`youtube.py` answers "what is this URL doing"; this module answers "what is this
channel broadcasting". They are separate questions and only the second one finds
a stream nobody announced.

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
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from wsnotifier import youtube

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
    """

    video_id: str
    url: str
    title: str
    state: str = UNKNOWN
    note: str | None = None
    starts_at: dt.datetime | None = None
    ended_at: dt.datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        """This entry as the day-of skill receives it (`livestream.py`)."""
        return {
            "video_id": self.video_id,
            "url": self.url,
            "title": self.title,
            "state": self.state,
            "note": self.note,
            "starts_at": self.starts_at.isoformat() if self.starts_at else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
        }


def watch_url(video_id: str) -> str:
    """The permanent URL for a video id.

    Permanent is the whole point. A `/@handle/live` alias is right for as long as
    the broadcast it resolves to is the current one and points at some other
    competition by tomorrow (`render.is_channel_alias`), and `youtube.probe`
    refuses to follow one for that reason - so a day stored as an alias gets no
    lifecycle and a post that rots. A `watch?v=` URL still plays when the stream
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


def listing(
    url: str, *, limit: int = DEFAULT_LIMIT, timeout: float = youtube.DEFAULT_TIMEOUT
) -> list[ChannelVideo] | None:
    """What this channel is broadcasting, or None if the question went unanswered.

    None and `[]` are different answers and the caller wants both: `[]` is a
    channel that has never streamed, which is a real finding, and None is a
    channel we could not read, which is not.
    """
    tab = streams_url(url)
    if tab is None:
        return None
    try:
        html = youtube.read(tab, timeout=timeout)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return parse_listing(html, limit=limit)


def enrich(
    videos: list[ChannelVideo], *, timeout: float = youtube.DEFAULT_TIMEOUT
) -> list[ChannelVideo]:
    """Fill exact start and end times from each broadcast's own watch page.

    One GET per video, so the caller decides which ones are worth it - see
    `near`. The listing gives a relative time and this gives YouTube's own zoned
    RFC 3339 timestamps, which is what the day-of check needs: a `starts_at` is
    what arms a watch on the retry ladder, and it is what tells four parts of one
    day apart so the first can be the one stored.

    A probe that fails leaves the entry exactly as the listing described it.
    """
    filled = []
    for video in videos:
        broadcast = youtube.probe(video.url, timeout=timeout)
        if broadcast is None:
            filled.append(video)
            continue
        filled.append(
            ChannelVideo(
                video_id=video.video_id,
                url=video.url,
                title=video.title,
                # The watch page is the better witness of state as well: the tab
                # is cached and can still show a duration for a stream that has
                # restarted. `not_live` is not one of ours - an ordinary upload
                # in a streams tab is a finished broadcast - so it maps to ended.
                state=ENDED if broadcast.state == youtube.NOT_LIVE else broadcast.state,
                note=video.note,
                starts_at=broadcast.starts_at,
                ended_at=broadcast.ended_at,
            )
        )
    return filled


def near(videos: list[ChannelVideo], *, days: int = 2) -> list[ChannelVideo]:
    """The entries plausibly about today, worth spending a watch-page GET on.

    A channel's tab is mostly history - the CWSA one carries last October's world
    championship - and probing all thirty entries of every channel every quarter
    hour would be the most expensive thing in this pipeline. Anything live or
    upcoming qualifies, and so does anything the tab describes in hours or in a
    small number of days.

    Deliberately generous: `days` is a filter on what to *look* at, not a claim
    about which day a broadcast belongs to. The check's own day matching happens
    downstream, against real timestamps.
    """
    kept = []
    for video in videos:
        if video.state in (LIVE, UPCOMING):
            kept.append(video)
            continue
        note = (video.note or "").casefold()
        if "hour" in note or "minute" in note or "second" in note:
            kept.append(video)
            continue
        match = re.search(r"(\d+)\s+day", note)
        if match and int(match.group(1)) <= days:
            kept.append(video)
    return kept
