"""Ask the YouTube Data API what a video is doing: scheduled, live, over, and when.

`youtube.py` reads the watch page, which YouTube bot-walls on the host the
pipeline runs on (`LOGIN_REQUIRED`). The Data API answers a datacenter IP, with
an API key and no login, and it states the one fact the watch page was read for
and the listings never carry: **when a broadcast actually began**
(`liveStreamingDetails.actualStartTime`). That time stays on the video after
the broadcast is over, which is what lets a broadcast be filed under the day it
aired rather than the day its title names (`streams.file_links`).

Discovery is not here. Finding a competition's videos is still the channel tab,
its feed and YouTube's own search page (`ytchannel.py`): the API's search costs
100 quota units a query against a daily 10,000, and `videos.list` costs one unit
for fifty videos. The one listing read here is a channel's uploads playlist, at
one unit, as a third witness beside the tab and the feed.

**Nothing here raises**, and the key never reaches a log: a failure is `None`,
the caller falls back to what it did before there was a key.
"""

from __future__ import annotations

import datetime as dt
import json
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from wsnotifier import youtube

API_URL = "https://www.googleapis.com/youtube/v3/{}?{}"

#: `videos.list` takes at most fifty ids a call, and a call is one quota unit.
BATCH = 50

#: What is asked of each video. `status` is what tells a public video from one
#: taken private since it was stored.
VIDEO_PARTS = "snippet,liveStreamingDetails,status"


@dataclass(frozen=True, slots=True)
class ApiVideo:
    """One video as the API describes it, right now.

    `started_at` and `ended_at` are what happened; `scheduled_at` is the plan,
    and for a batch-scheduled broadcast it is a placeholder nobody meant
    (`streams.placeholder_starts`). They are kept apart for that reason.
    `viewers` is `concurrentViewers`, sent only while on air; None when the
    channel hides the count.
    """

    video_id: str
    state: str
    title: str | None = None
    channel_id: str | None = None
    scheduled_at: dt.datetime | None = None
    started_at: dt.datetime | None = None
    ended_at: dt.datetime | None = None
    public: bool = True
    viewers: int | None = None

    @property
    def starts_at(self) -> dt.datetime | None:
        """When this starts: the fact once it has begun, the plan until then."""
        return self.started_at or self.scheduled_at


@dataclass(frozen=True, slots=True)
class Upload:
    """One entry of a channel's uploads playlist."""

    video_id: str
    title: str
    published_at: dt.datetime | None = None


def _state(broadcast: str, started: dt.datetime | None, ended: dt.datetime | None) -> str:
    """Live, upcoming, over, or never a broadcast.

    `liveBroadcastContent` is the API's own word and the two timestamps are its
    evidence; a video is live only when all three agree. One that began and is no
    longer `live` is over even before `actualEndTime` is written.
    """
    if ended is not None:
        return youtube.ENDED
    if broadcast == "live" and started is not None:
        return youtube.LIVE
    if broadcast == "upcoming":
        return youtube.UPCOMING
    if started is not None:
        return youtube.ENDED
    return youtube.NOT_LIVE


def _count(value: Any) -> int | None:
    """A count the API sends as a string, or None."""
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _items(text: str) -> list[dict[str, Any]] | None:
    """The answer's `items`, or None for anything that is not an answer."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or "error" in payload:
        return None
    items = payload.get("items")
    if not isinstance(items, list):
        return None
    return [item for item in items if isinstance(item, dict)]


def parse_videos(text: str) -> dict[str, ApiVideo] | None:
    """Read one `videos.list` answer, by video id. None if it is not one.

    A video the question named and the answer leaves out is deleted or private:
    absence from a dict that is not None is a finding.
    """
    items = _items(text)
    if items is None:
        return None

    found: dict[str, ApiVideo] = {}
    for item in items:
        video_id = item.get("id")
        if not isinstance(video_id, str) or not video_id:
            continue
        snippet = youtube._section(item, "snippet")
        details = youtube._section(item, "liveStreamingDetails")
        status = youtube._section(item, "status")

        started = youtube._timestamp(details.get("actualStartTime"))
        ended = youtube._timestamp(details.get("actualEndTime"))
        privacy = str(status.get("privacyStatus") or "public")
        found[video_id] = ApiVideo(
            video_id=video_id,
            state=_state(str(snippet.get("liveBroadcastContent") or ""), started, ended),
            title=str(snippet.get("title") or "").strip() or None,
            channel_id=str(snippet.get("channelId") or "").strip() or None,
            scheduled_at=youtube._timestamp(details.get("scheduledStartTime")),
            started_at=started,
            ended_at=ended,
            public=privacy == "public",
            viewers=_count(details.get("concurrentViewers")),
        )
    return found


def parse_uploads(text: str) -> list[Upload] | None:
    """Read one `playlistItems.list` answer, newest first as the API orders it."""
    items = _items(text)
    if items is None:
        return None

    found: list[Upload] = []
    for item in items:
        content = youtube._section(item, "contentDetails")
        snippet = youtube._section(item, "snippet")
        video_id = str(content.get("videoId") or "").strip()
        title = str(snippet.get("title") or "").strip()
        if not video_id or not title:
            continue
        found.append(
            Upload(
                video_id=video_id,
                title=title,
                published_at=youtube._timestamp(
                    content.get("videoPublishedAt") or snippet.get("publishedAt")
                ),
            )
        )
    return found


def _get(resource: str, params: dict[str, str], *, key: str, timeout: float) -> str | None:
    """One API GET as text, or None. The URL carries the key and is never logged."""
    url = API_URL.format(resource, urlencode({**params, "key": key}))
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError):
        # A 403 is here too: a spent quota, or a key the API was not enabled for.
        return None


def videos(
    ids: Iterable[str], *, key: str, timeout: float = youtube.DEFAULT_TIMEOUT
) -> dict[str, ApiVideo] | None:
    """What these videos are doing, by id. None if any part of it went unanswered.

    All or nothing, because an id missing from the answer means the video is
    gone, and half an answer would say that about every id in the half that
    failed.
    """
    wanted = list(dict.fromkeys(i for i in ids if i))
    if not key:
        return None
    found: dict[str, ApiVideo] = {}
    for start in range(0, len(wanted), BATCH):
        text = _get(
            "videos",
            {"part": VIDEO_PARTS, "id": ",".join(wanted[start : start + BATCH])},
            key=key,
            timeout=timeout,
        )
        batch = parse_videos(text) if text is not None else None
        if batch is None:
            return None
        found.update(batch)
    return found


def uploads_playlist(channel_id: str) -> str | None:
    """A channel's uploads playlist: its `UC...` id with the prefix `UU`."""
    if not channel_id.startswith("UC") or len(channel_id) < 3:
        return None
    return "UU" + channel_id[2:]


def uploads(
    channel_id: str,
    *,
    key: str,
    limit: int = BATCH,
    timeout: float = youtube.DEFAULT_TIMEOUT,
) -> list[Upload] | None:
    """A channel's latest uploads, broadcasts included, or None if unanswered."""
    playlist = uploads_playlist(channel_id or "")
    if playlist is None or not key:
        return None
    text = _get(
        "playlistItems",
        {
            "part": "snippet,contentDetails",
            "playlistId": playlist,
            "maxResults": str(max(1, min(limit, BATCH))),
        },
        key=key,
        timeout=timeout,
    )
    return parse_uploads(text) if text is not None else None
