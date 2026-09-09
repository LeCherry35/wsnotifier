"""Ask a YouTube URL when it starts, whether it is live, and whether it is over.

The day-of check finds *where* a competition is broadcast. It cannot tell what
that broadcast is doing right now - the agent loads a URL and sees a player, and
a waiting room hours before the first heat looks exactly like a stream in
progress. What this module answers is the whole of what a post says about a
broadcast (`render.LIFECYCLE_HEADLINES`).

YouTube answers all three questions itself, in the JSON its watch page embeds.
No agent, no API key, one GET. The same boundary `iwwf.py` draws and for the
same reason: Python does transport, the agent does judgement. Discovery is hard
and stays with the agent; "is it live" is a boolean on a page.

Every streaming platform in the resources table is YouTube - CWSA, IWWF EMS and
the WWA all broadcast there and nowhere else - so this one module covers the
whole of what the project can currently watch. A platform that moves to Facebook
gets no lifecycle and keeps the post it has always had.

**Nothing here raises.** `probe` returns None for every failure it can meet: a
timeout, a 404, a consent interstitial, a page whose shape has moved on. The
badge is worth a request; it is not worth a tick. `cli.cmd_live_state` treats
None as "learned nothing" and leaves the stored row alone.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

from wsnotifier.render import is_channel_alias

#: Hosts whose watch pages carry `ytInitialPlayerResponse`. `youtu.be` is the
#: share alias and serves the same page.
HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }
)

#: Not a disguise. YouTube serves a consent interstitial - or an outright 429 -
#: to `Python-urllib/3.12` from a datacenter IP, and the interstitial carries no
#: player response at all, so the probe would read every stream as unknown.
#: `iwwf.BROWSER_UA` exists for the same class of problem against a different
#: site; the two are deliberately separate constants, because they are answers to
#: two independent servers and either may need changing alone.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

DEFAULT_TIMEOUT = 15.0

#: The page embeds several JSON blobs; this is the one carrying
#: `liveBroadcastDetails`. Non-greedy up to the `;</script>` that closes it,
#: because the object contains `};` sequences of its own inside string values.
_PLAYER_RESPONSE = re.compile(
    r"ytInitialPlayerResponse\s*=\s*(\{.*?\})\s*;\s*(?:var\s|</script>)", re.DOTALL
)

#: What a probe can conclude. `not_live` is an ordinary uploaded video - a
#: perfectly good URL that is simply not a broadcast, which is what a stored
#: link points at once yesterday's stream became its own recording.
UPCOMING = "upcoming"
LIVE = "live"
ENDED = "ended"
NOT_LIVE = "not_live"

#: `playabilityStatus.status` values a broadcast can actually be read through.
#:
#: `OK` is a page that plays. `LIVE_STREAM_OFFLINE` is the waiting room - a
#: scheduled stream that has not begun - and it must be here, because that page
#: is where the offline slate carries the hour a day-of post orders its parts by,
#: and because a broadcast that never binds sits in it for good. Those two are
#: the whole of what this module can learn something from.
#:
#: **An allowlist, not a denylist, and that is the point.** Every other status is
#: the page declining to tell us anything: `LOGIN_REQUIRED` ("Sign in to confirm
#: you're not a bot", which is what YouTube serves a datacenter IP),
#: `UNPLAYABLE`, `AGE_VERIFICATION_REQUIRED`, `ERROR`. Such a page still parses -
#: it carries a player response, just one with no `liveBroadcastDetails` and no
#: `videoDetails.isLive` - and `parse` used to read that absence as a confident
#: "not a broadcast". On 2026-09-09 that answer, arriving every quarter hour from
#: a bot-walled host, is what took the Nautique Masters day-1 link out of the
#: post while the stream was on air. A refusal is not an observation. Anything
#: not named here means we learned nothing, and a status invented tomorrow must
#: default to that rather than to a verdict.
READABLE_STATUSES = frozenset({"OK", "LIVE_STREAM_OFFLINE"})


@dataclass(frozen=True, slots=True)
class Broadcast:
    """What one URL says about itself, right now.

    `starts_at` is the scheduled start while a broadcast is upcoming and the
    actual start once it is live. Both readings are the answer to "when does
    this start", but they come off two different parts of the page and `parse`
    reads both: the page states the plan on the offline slate until the stream
    begins, and the fact in `liveBroadcastDetails` from then on.
    """

    state: str
    starts_at: dt.datetime | None = None
    ended_at: dt.datetime | None = None

    @property
    def is_live(self) -> bool:
        return self.state == LIVE

    @property
    def is_ended(self) -> bool:
        return self.state == ENDED


def is_youtube(url: str) -> bool:
    """Whether this URL is one this module can read."""
    try:
        host = urlparse(url).netloc.split("@")[-1].split(":")[0].casefold()
    except ValueError:
        return False
    return host in HOSTS


def video_id(url: str) -> str | None:
    """The video this URL points at, whatever shape the URL arrives in.

    `watch?v=ID`, the `youtu.be/ID` share alias, and the `/live/ID`, `/embed/ID`
    and `/shorts/ID` paths. None for a channel URL or anything else, so a caller
    can use it as "is this one video".

    Comparing ids rather than URLs is what lets a link the agent reported with a
    `&t=` on the end still match the entry `ytchannel` built with `watch_url`.
    """
    if not is_youtube(url):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None

    if parsed.path == "/watch":
        found = parse_qs(parsed.query).get("v") or []
        return found[0] or None if found else None

    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None
    if parsed.netloc.casefold().endswith("youtu.be"):
        return parts[0]
    if len(parts) >= 2 and parts[0].casefold() in ("live", "embed", "shorts", "v"):
        return parts[1]
    return None


def request(url: str) -> urllib.request.Request:
    """One GET, dressed the way YouTube will actually answer.

    Public because `ytchannel.py` fetches from the same host and must send the
    same three headers. Two copies of this block would be two places to fix when
    YouTube next tightens what it serves an unrecognised client.
    """
    return urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept-Language": "en-US,en;q=0.9",
            # Skips the EU consent interstitial, which serves no player response.
            "Cookie": "CONSENT=YES+1",
        },
    )


def read(url: str, *, timeout: float) -> str:
    """The page as text. Raises: every caller here decides what a failure means."""
    with urllib.request.urlopen(request(url), timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, "replace")


def _player_response(html: str) -> dict[str, Any] | None:
    match = _PLAYER_RESPONSE.search(html)
    if match is None:
        return None
    try:
        parsed = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _section(payload: Any, *path: str) -> dict[str, Any]:
    """Walk a nested dict, returning {} the moment the path stops existing.

    The page's shape is not a contract - it is minified JSON from a site that
    ships daily - so every read of it is defensive by default.
    """
    node: Any = payload
    for key in path:
        if not isinstance(node, dict):
            return {}
        node = node.get(key)
    return node if isinstance(node, dict) else {}


def _timestamp(value: Any) -> dt.datetime | None:
    """One RFC 3339 timestamp from the page, as a UTC instant.

    YouTube writes these with an offset (`2026-08-30T17:00:00+00:00`). A naive
    one is dropped rather than assumed to be UTC, exactly as
    `streams._starts_at` refuses to guess a zone the source did not state.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        moment = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(dt.timezone.utc)


def _epoch(value: Any) -> dt.datetime | None:
    """One unix timestamp from the page, as a UTC instant.

    The other way YouTube writes a time. `liveBroadcastDetails` uses RFC 3339
    (`_timestamp` above); the offline slate a scheduled stream sits behind
    states its hour as seconds since the epoch, in a string. Nothing about
    either shape is a contract, so this is as defensive as its neighbour: an
    epoch needs no zone stated, so unlike `_timestamp` there is nothing here to
    refuse, only a value that will not convert.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return dt.datetime.fromtimestamp(int(raw), dt.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def parse(html: str) -> Broadcast | None:
    """Read one watch page. None if it would not tell us anything.

    That is two cases, not one: a page carrying no player response at all, and a
    page carrying one that refuses to play (`READABLE_STATUSES`). The second used
    to come back `not_live`, which reads as a fact about the broadcast rather
    than about our access to it - and is how a bot-walled host talked a live
    broadcast's link out of the post.

    Split out of `probe` so the whole of the interesting logic is testable
    against saved HTML, with no network - `tests/test_youtube.py`.

    Two sources for the same three facts, and both are read because they fail
    differently. `liveBroadcastDetails` is the authoritative one and carries the
    timestamps *of a broadcast that has begun*, but it is absent entirely from an
    ordinary video; `videoDetails.isLiveContent`/`isUpcoming` are always present
    and are what tells a plain upload from a broadcast whose details were
    withheld.

    **A stream that has not started keeps its hour somewhere else**, and reading
    only the first source is what put the 2026 Chinese Taipei day-3 post in the
    wrong order. Before a broadcast begins, `liveBroadcastDetails` is
    `{"isLiveNow": false}` and nothing more - `startTimestamp` appears when the
    stream does - while the hour YouTube is counting down to sits on the offline
    slate the page shows in the player. So the slate is read whenever the
    details block has no start, which is exactly the case a day-of post needs
    one: `starts_at` orders the parts of a day (`render.stream_link_order`) and
    tells a mirror from a part (`render.runs_alongside`), and a day missing one
    of them can do neither.
    """
    payload = _player_response(html)
    if payload is None:
        return None

    # A page that refused to play told us nothing, and must not be mistaken for
    # one that played and showed no broadcast. Both parse; both leave
    # `liveBroadcastDetails` empty and `videoDetails.isLive` unset; and the
    # answer below cannot tell them apart, so it is told them apart here. See
    # `READABLE_STATUSES` - `LOGIN_REQUIRED` is what a datacenter IP gets, and
    # believing it is how a live final lost its link.
    status = _section(payload, "playabilityStatus").get("status")
    if status is not None and status not in READABLE_STATUSES:
        return None

    details = _section(payload, "microformat", "playerMicroformatRenderer", "liveBroadcastDetails")
    video = _section(payload, "videoDetails")

    starts_at = _timestamp(details.get("startTimestamp"))
    ended_at = _timestamp(details.get("endTimestamp"))

    if starts_at is None:
        slate = _section(
            payload,
            "playabilityStatus",
            "liveStreamability",
            "liveStreamabilityRenderer",
            "offlineSlate",
            "liveStreamOfflineSlateRenderer",
        )
        starts_at = _epoch(slate.get("scheduledStartTime"))

    if details.get("isLiveNow") is True or video.get("isLive") is True:
        # A live broadcast has no end yet, whatever a stale field says.
        return Broadcast(state=LIVE, starts_at=starts_at, ended_at=None)

    if ended_at is not None:
        return Broadcast(state=ENDED, starts_at=starts_at, ended_at=ended_at)

    if video.get("isUpcoming") is True or (details and starts_at is not None):
        return Broadcast(state=UPCOMING, starts_at=starts_at)

    # A real page, read successfully, that is not a broadcast: an ordinary
    # upload, or yesterday's stream now serving as its own recording without
    # the details block. Distinct from None, which means "could not read".
    return Broadcast(state=NOT_LIVE, starts_at=starts_at, ended_at=ended_at)


def parse_owner(html: str) -> tuple[str, str | None] | None:
    """Who published this video: `(channel URL, channel name)`, or None.

    The other half of a watch page, and the half `parse` deliberately ignores:
    `Broadcast` answers what the URL is *doing*, this answers whose it *is*.
    Kept a sibling rather than a field on `Broadcast` so the lifecycle path,
    which asks the first question a few hundred times a day, carries nothing it
    does not use.

    `ownerProfileUrl` is preferred because it is the `@handle` form - what a
    survey would copy off the page and what a `resources` row already stores -
    and `channelId` is the fallback that is always there. Both are canonicalised
    by the caller (`ytchannel.channel_url`); this only reads them.
    """
    payload = _player_response(html)
    if payload is None:
        return None

    micro = _section(payload, "microformat", "playerMicroformatRenderer")
    video = _section(payload, "videoDetails")

    name = str(video.get("author") or micro.get("ownerChannelName") or "").strip() or None

    profile = str(micro.get("ownerProfileUrl") or "").strip()
    if profile:
        return profile, name

    channel_id = str(video.get("channelId") or "").strip()
    if channel_id:
        return f"https://www.youtube.com/channel/{channel_id}", name
    return None


def owner_of(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> tuple[str, str | None] | None:
    """One GET, to learn which channel published a video.

    None on every failure alike, for the reason `probe` gives: the caller loses
    one lead, never the run. A channel alias is refused here too - it resolves
    to whatever that channel is broadcasting now, which is the right channel by
    accident and the wrong video to have asked about.
    """
    if not is_youtube(url) or is_channel_alias(url):
        return None
    try:
        html = read(url, timeout=timeout)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return parse_owner(html)


def probe_page(
    url: str, *, timeout: float = DEFAULT_TIMEOUT
) -> tuple[Broadcast | None, tuple[str, str | None] | None]:
    """`probe` and `owner_of` in one GET: `(what it is doing, whose it is)`.

    The two readings come off the same watch page and `probe` throws the page
    away, so a caller that wants both was paying for two identical requests.
    `cli.cmd_live_state` wants both and only sometimes: it probes every open
    broadcast every quarter hour, and the channel matters solely for the handful
    that turn out to have been stood up (`render.PHASE_MISSED`), which is when
    it goes looking for what went out instead. Asking here costs that lookup
    nothing at all.

    Fails exactly as its two halves do - `(None, None)` for a URL this module
    will not follow, a timeout, a 404, an interstitial or a page whose shape has
    moved. Either half may be None on a page that parsed: an ordinary video has
    no owner block worth the name, and a channel that hides its player still
    names itself.
    """
    if not is_youtube(url) or is_channel_alias(url):
        return None, None
    try:
        html = read(url, timeout=timeout)
    except (urllib.error.URLError, OSError, ValueError):
        return None, None
    return parse(html), parse_owner(html)


def probe(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> Broadcast | None:
    """What this URL is doing now, or None if the question could not be answered.

    None covers every failure alike - not a YouTube URL, a channel alias, network
    down, 404, interstitial, page shape moved - because the caller does the same
    thing with all of them: nothing. A stream whose state cannot be read keeps the
    state it was last seen in, which is what stops a timeout from unsaying
    "LIVE NOW".

    **A channel alias is refused rather than followed.** `/@handle/live` resolves
    server-side to whatever that channel is broadcasting at this moment
    (`render.is_channel_alias`), so following one would happily report some other
    competition's stream as this event's - and the lifecycle writes `live_at`
    once and never clears it, so that mistake would not wash out. An event whose
    only stored URL is an alias gets no lifecycle, which is the honest answer.
    """
    if not is_youtube(url) or is_channel_alias(url):
        return None
    try:
        html = read(url, timeout=timeout)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return parse(html)
