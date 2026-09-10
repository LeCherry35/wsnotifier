"""Fetch a broadcast's auto-generated subtitles, as cues with timecodes.

A wakesurf broadcast is one nine-to-twelve hour video with no chapters, and the
commentary is the only thing in it that says where the divisions change. This
module gets that commentary; deciding where a division actually starts is
judgement and belongs to the `wakesurf-timecodes` skill, on the same boundary
`youtube.py` draws - Python does transport, the agent does judgement.

**Two requests, no credentials.** The watch page still carries a caption
`baseUrl`, but fetching it now returns zero bytes: the web client is expected to
present a proof-of-origin token. The InnerTube player endpoint answers the
ANDROID client without one, and the URL it hands back fetches normally. No API
key - the endpoint was verified to answer with the `key` parameter omitted
entirely - and no OAuth. The official Data API is not an alternative:
`captions.download` requires OAuth as the *channel owner*, which is IWWF and
CWSA, not us.

**This runs where the operator is, not on the server.** YouTube serves the
production host `LOGIN_REQUIRED` - "Sign in to confirm you're not a bot", what a
datacenter IP gets - and the caption URL it hands back there carries nothing.
The same video read 3457 cues from a laptop on the same day. There is no proxy,
cookie jar or key that changes this, so the fetch has moved off the server
entirely: `wsnotifier transcripts` fills `Config.transcripts_dir` somewhere
YouTube will talk, the files are copied over, and `wsnotifier timecodes` reads
one. `wsnotifier transcript-check` is what tells a walled host apart from a
video that genuinely has no track, which the `None` below cannot.

**Most broadcasts have no captions at all.** Of the three stored streams this
was built against, one carried an English ASR track and two carried none - and
the two include a broadcast from 2024, so this is not processing lag: YouTube
declines ASR on some long live archives and never revisits the decision. `None`
is therefore the ordinary answer, not the failure case, and no caller should
treat it as one.

**Nothing here raises**, exactly as in `youtube.py`: a timeout, a 404, a moved
payload shape and a video with no captions all come back as None.

One more difference from the lifecycle probe, which matters operationally: a
transcript is ~1.5 MB, where `youtube.probe` is a page read and thrown away.
Fetch once per finished broadcast and keep the result. Never on a `live-state`
tick.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, NamedTuple
from xml.etree.ElementTree import ParseError

from wsnotifier import youtube
#: The channel post spells timecodes the same way, so there is one of these.
from wsnotifier.render import stamp as stamp

#: The InnerTube player endpoint. Undocumented, and the reason every read below
#: is defensive: this is minified JSON from a site that ships daily.
PLAYER_URL = "https://www.youtube.com/youtubei/v1/player"

#: The client whose player response still carries usable caption URLs. WEB comes
#: back `UNPLAYABLE` to an unrecognised caller and TVHTML5 `ERROR`; IOS works and
#: is the fallback if this one stops. The version string ages - when captions
#: vanish for every video at once, this is the line to bump.
CLIENT = {
    "clientName": "ANDROID",
    "clientVersion": "20.10.38",
    "androidSdkVersion": 30,
    "hl": "en",
    "gl": "US",
}

#: Matching UA. Not a disguise, for the same reason `youtube.BROWSER_UA` is not:
#: the endpoint answers the client it is told about, and a mismatched pair is
#: what gets a caller served something other than a player response.
CLIENT_UA = "com.google.android.youtube/20.10.38 (Linux; U; Android 11)"

#: The transcript language to prefer. Commentary on these broadcasts is English;
#: anything else present is a machine translation of it, which stacks a second
#: layer of error on top of the ASR.
PREFERRED_LANGUAGE = "en"

DEFAULT_TIMEOUT = 30.0


class Cue(NamedTuple):
    """One line of commentary, and the second of the broadcast it was said at."""

    start: float
    text: str


def _player(video_id: str, *, timeout: float) -> dict[str, Any] | None:
    """The player response for one video. Raises: `fetch` decides what failure means."""
    body = json.dumps({"videoId": video_id, "context": {"client": CLIENT}}).encode()
    request = urllib.request.Request(
        PLAYER_URL,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": CLIENT_UA},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8", "replace"))
    return payload if isinstance(payload, dict) else None


def _fetch_track(url: str, *, timeout: float) -> str:
    """One caption track as text. Raises, like `_player`."""
    request = urllib.request.Request(url, headers={"User-Agent": CLIENT_UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def caption_url(payload: dict[str, Any] | None) -> str | None:
    """The track to fetch out of a player response, or None if it carries none.

    Split out so the choice is testable without a network. English first, then
    whatever is there - a single non-English track is still worth having for
    finding where a division starts, because division names survive translation
    in a way rider names do not.
    """
    tracks = youtube._section(payload, "captions", "playerCaptionsTracklistRenderer")
    found = tracks.get("captionTracks")
    if not isinstance(found, list):
        return None

    usable = [
        track
        for track in found
        if isinstance(track, dict) and isinstance(track.get("baseUrl"), str)
    ]
    if not usable:
        return None

    for track in usable:
        if track.get("languageCode") == PREFERRED_LANGUAGE:
            return str(track["baseUrl"])
    return str(usable[0]["baseUrl"])


def parse(xml: str) -> list[Cue]:
    """Cues out of a timedtext format-3 body. `[]` for anything unreadable.

    The endpoint serves this XML by default and that is what it is asked for:
    the documented-looking `&fmt=json3` came back empty in testing, so the shape
    handled here is the one that actually arrives.

    A cue is a `<p>` with a start in milliseconds; its text is split across `<s>`
    children, one per word, which is why the text is gathered with `itertext`
    rather than read off the element. Cues with no words are the format's
    position markers and are dropped.
    """
    try:
        root = ET.fromstring(xml)
    except ParseError:
        return []

    cues: list[Cue] = []
    for element in root.iter("p"):
        text = " ".join("".join(element.itertext()).split())
        if not text:
            continue
        try:
            start = int(element.get("t") or 0) / 1000.0
        except (TypeError, ValueError):
            continue
        cues.append(Cue(start, text))
    return cues


def video_id_of(url_or_id: str) -> str | None:
    """The video a caller means, from a stored stream URL or a bare id.

    `youtube.video_id` answers the URL question and returns None for anything
    that is not one, which a bare `FD6_EYrpuno` is. Both are things a caller
    legitimately holds - `event_streams.url` is the first, a hand-typed id the
    second - so this settles which was meant rather than making the caller do
    it. A channel alias is refused by `youtube.video_id` already, which is what
    stops `/@handle/live` transcribing whatever that channel is showing now.
    """
    found = youtube.video_id(url_or_id)
    if found is not None:
        return found

    candidate = url_or_id.strip()
    if not candidate or len(candidate) > 32:
        return None
    # A bare id, or nothing we should send anywhere. Ids are the URL-safe base64
    # alphabet; a slash, colon or dot means this was a URL we failed to read.
    if not all(char.isalnum() or char in "-_" for char in candidate):
        return None
    return candidate


def fetch(url_or_id: str, *, timeout: float = DEFAULT_TIMEOUT) -> list[Cue] | None:
    """A broadcast's subtitles, or None if it has none we can read.

    None covers a video with no caption track - the common case, two broadcasts
    in three - alongside every genuine failure, because the caller does the same
    thing with both: no timecodes for this broadcast.
    """
    video_id = video_id_of(url_or_id)
    if video_id is None:
        return None

    try:
        payload = _player(video_id, timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None

    track = caption_url(payload)
    if track is None:
        return None

    try:
        xml = _fetch_track(track, timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None

    cues = parse(xml)
    # An empty body is what the *web* client's caption URL returns now, and would
    # reach a reader as "this broadcast was silent" rather than "we could not
    # read it". Those are different answers and only one of them is true.
    return cues or None


def to_text(cues: list[Cue]) -> str:
    """The transcript as the skill reads it: one `H:MM:SS  line` per cue.

    The timecode is spelled the way the answer is - a reader scrubbing a nine
    hour video thinks in hours - so the agent copies a stamp back rather than
    doing arithmetic on milliseconds and getting it wrong at the hour boundary.
    """
    return "\n".join(f"{stamp(cue.start)}  {cue.text}" for cue in cues)
