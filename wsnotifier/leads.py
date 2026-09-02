"""Platforms a broadcast was found on that the registry does not describe.

The day-of check is the only pass in this project that opens a live event page,
so it is the only one that ever sees a national federation streaming its own
championship on a handle nobody surveyed. That sighting used to last exactly as
long as the run: `streams.record_check` keeps a URL and a start time and drops
the link's `kind`, `platform` and `evidence`, so `event_streams` cannot say
where a broadcast was found, and nothing can turn a `watch?v=` URL back into its
channel. The same channel was rediscovered and forgotten every morning.

This module keeps the sighting, and only the sighting. It writes `resource_leads`
and never `resources`: the live run proposes a platform, `wsnotifier source`
describes one, and a person still aims that. Which is the human floor
`docs/resources.md` argues for - the registry decides what the weekly research
run looks at, so an automatic writer would be how a whole country quietly stops
being searched.

**Nothing here can fail a run.** A fetch that times out costs one lead. A link on
a platform we cannot name costs one lead. The morning post does not depend on
any of it.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier import ytchannel, youtube
from wsnotifier.models import Resource, ResourceLead

#: What a lead is derived from. A `channel` link is where a stream is *expected*
#: and an `announcement` is somebody saying it will happen; neither is proof the
#: platform broadcasts, and this table exists to name broadcasters.
LEAD_LINK_KIND = "event_stream"

#: The columns a stored row can hold a channel URL in. `stream_channel_url` is
#: the one that matters - a surveyed broadcaster is exactly a row with that
#: filled - but a channel surveyed in its own right is the `source_url`.
_RESOURCE_URL_FIELDS = ("source_url", "homepage_url", "stream_channel_url")

#: A watch page read to learn who published it: `(channel url, name) | None`.
Fetcher = Callable[[str], tuple[str, str | None] | None]


@dataclass(frozen=True, slots=True)
class Counts:
    #: Channels proposed for the first time.
    new: int
    #: Channels already in the queue, whose `times_seen` this run bumped.
    seen_again: int
    #: Broadcasts on a platform the registry already describes. The common case,
    #: and the whole reason the queue stays short enough to read.
    known: int
    #: Broadcasts we could not attribute to a platform at all - a Facebook video,
    #: a federation's own player. Counted rather than silently dropped: it is the
    #: measure of what this mechanism cannot see.
    unnamed: int


def canonical(url: str) -> str | None:
    """A channel URL as the one string two sightings of it must agree on.

    None for anything that is not a YouTube channel. That is the whole of the
    coverage today, and deliberately so: `youtube.com/@handle` identifies a
    publisher, while `facebook.com/watch/?v=123` identifies a video whose owner
    is not in the URL at all. A platform we cannot name is counted, not guessed.
    """
    return ytchannel.channel_url(url)


def channel_for(
    link: Mapping[str, Any], record: Mapping[str, Any], *, fetch: Fetcher
) -> tuple[str, str | None] | None:
    """Which channel published this broadcast: `(canonical url, name) | None`.

    Three rules, tried in cost order, and the third is the one that earns this
    module:

    1. **The link is already a channel URL.** The check fetches `/@handle/live`
       when a channel is missing from `channel_streams`, so this is how a channel
       it learned of this run arrives. Free.
    2. **The link is in something the pipeline prefetched.** Both handoff fields
       carry the publisher: `channel_streams` on the entry, `youtube_search` on
       each hit. A video id match names the channel with no request. Free, and
       since a results page is all of YouTube rather than one surveyed channel,
       this now covers the case it used to miss - a broadcast on a channel the
       registry has never heard of, found by searching the event's name.
    3. **A watch URL that is neither.** One GET, and the last resort: a link the
       agent found on the open web, or on a channel whose `/live` it followed,
       is in no prefetch and can be named no other way.
    """
    url = str(link.get("url") or "").strip()
    if not url:
        return None

    direct = canonical(url)
    if direct is not None:
        return direct, None

    known = _from_prefetch(url, record)
    if known is not None:
        return known, None

    if not youtube.is_youtube(url):
        return None
    found = fetch(url)
    if found is None:
        return None
    owner, name = found
    resolved = canonical(owner)
    return None if resolved is None else (resolved, name)


def _prefetched(record: Mapping[str, Any]):
    """Every video the pipeline fetched for this event, with whose channel it is.

    Two handoff fields, two places the channel is written. A `channel_streams`
    entry names its channel once, on the entry, because every video under it came
    off that one tab. A `youtube_search` hit names its own, on the video, because
    a results page is all of YouTube - and that is the field that matters here:
    `channel_urls_for` can only ever read channels already stored, so a search
    hit is the only prefetch that can name a channel the registry has never
    heard of.
    """
    for entry in record.get("channel_streams") or []:
        if not isinstance(entry, Mapping):
            continue
        for video in entry.get("videos") or []:
            if isinstance(video, Mapping):
                yield entry.get("channel_url"), video

    for entry in record.get("youtube_search") or []:
        if not isinstance(entry, Mapping):
            continue
        for video in entry.get("videos") or []:
            if isinstance(video, Mapping):
                yield video.get("channel_url"), video


def _from_prefetch(url: str, record: Mapping[str, Any]) -> str | None:
    """The channel this video came from, if the pipeline already fetched it."""
    video_id = youtube.video_id(url)
    for channel_url, video in _prefetched(record):
        channel = canonical(str(channel_url or ""))
        if channel is None:
            continue
        if str(video.get("url") or "") == url:
            return channel
        if video_id and str(video.get("video_id") or "") == video_id:
            return channel
    return None


def described(session: Session) -> set[str]:
    """Every channel the registry already accounts for, canonicalised.

    **Retired rows count.** `active: false` is somebody having looked and said
    no, and re-proposing it tomorrow would make the queue unreadable. It is also
    how a lead is put down for good: survey it once, retire the row.

    Matching is URL equality after canonicalisation, not the host matching
    `resources.match_resource` does. That function answers "which platform does
    this event belong to", where one host is one organisation; here every YouTube
    channel in the world shares a host, so host matching would call the first
    channel surveyed a match for every channel since.
    """
    urls: set[str] = set()
    for resource in session.scalars(select(Resource)):
        for field in _RESOURCE_URL_FIELDS:
            value = getattr(resource, field, None)
            if isinstance(value, str):
                found = canonical(value)
                if found is not None:
                    urls.add(found)
    return urls


def _note(record: Mapping[str, Any], link: Mapping[str, Any]) -> str:
    """Which broadcast made the case, for an operator reading the queue."""
    name = str(record.get("name") or "an event")
    day = link.get("day_number") or record.get("day_number")
    when = link.get("starts_at") or record.get("stream_day")
    said = f"day {day} of {name}" if day else name
    return f"{said}, {when}" if when else said


def _event_uuid(raw: Any) -> uuid.UUID | None:
    """The export writes ids as strings; the column wants a UUID."""
    try:
        return uuid.UUID(str(raw))
    except (ValueError, AttributeError, TypeError):
        return None


def record(
    session: Session,
    payload: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
    *,
    report_id: int | None = None,
    fetch: Fetcher | None = None,
    now: dt.datetime | None = None,
) -> Counts:
    """Propose every platform this run found a broadcast on. Commits nothing.

    `records` is the events file the agent was given, which is where
    `channel_streams` lives - the database does not hold it, and rule 2 of
    `channel_for` needs it.
    """
    fetch = youtube.owner_of if fetch is None else fetch
    moment = now or dt.datetime.now(dt.timezone.utc)

    by_id = {str(item.get("id")): item for item in records}
    stored = described(session)
    existing = {lead.url: lead for lead in session.scalars(select(ResourceLead))}

    new = seen_again = known = unnamed = 0
    #: Two events on one channel is one lead, and one bump, not two.
    touched: set[str] = set()

    for item in payload.get("checked") or []:
        source = by_id.get(str(item.get("id")), {})
        for link in item.get("links") or []:
            if not isinstance(link, Mapping) or link.get("kind") != LEAD_LINK_KIND:
                continue
            found = channel_for(link, source, fetch=fetch)
            if found is None:
                unnamed += 1
                continue
            url, name = found
            if url in stored:
                known += 1
                continue
            if url in touched:
                continue
            touched.add(url)

            lead = existing.get(url)
            if lead is None:
                fresh = ResourceLead(
                    url=url,
                    name=name,
                    state="pending",
                    event_id=_event_uuid(source.get("id")),
                    first_seen_report_id=report_id,
                    times_seen=1,
                    first_seen_at=moment,
                    last_seen_at=moment,
                    note=_note(source, link),
                )
                session.add(fresh)
                existing[url] = fresh
                new += 1
                continue

            lead.times_seen += 1
            lead.last_seen_at = moment
            lead.note = _note(source, link)
            if lead.name is None and name:
                lead.name = name
            seen_again += 1

    return Counts(new=new, seen_again=seen_again, known=known, unnamed=unnamed)


def mark_surveyed(
    session: Session, urls: Iterable[str], *, now: dt.datetime | None = None
) -> int:
    """Close every pending lead these `source_url`s now describe.

    Called from `resources.ingest_resources` rather than from the CLI, so a lead
    is closed however the survey was aimed: `source --from-live`, or an operator
    typing the URL out by hand months later.
    """
    wanted = {found for url in urls if (found := canonical(url)) is not None}
    if not wanted:
        return 0
    moment = now or dt.datetime.now(dt.timezone.utc)
    closed = 0
    for lead in session.scalars(
        select(ResourceLead).where(ResourceLead.state == "pending")
    ):
        if lead.url in wanted:
            lead.state = "surveyed"
            lead.last_seen_at = moment
            closed += 1
    return closed


def select_leads(
    session: Session, *, states: Sequence[str] = ("pending",), limit: int = 50
) -> list[ResourceLead]:
    """The queue, most recently seen first."""
    stmt = (
        select(ResourceLead)
        .where(ResourceLead.state.in_(tuple(states)))
        .order_by(ResourceLead.last_seen_at.desc(), ResourceLead.id.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt))


def dismiss(session: Session, url: str) -> ResourceLead | None:
    """Say this channel is not worth describing. Returns the lead, or None."""
    found = canonical(url) or url
    lead = session.scalars(
        select(ResourceLead).where(ResourceLead.url == found)
    ).first()
    if lead is None:
        return None
    lead.state = "dismissed"
    return lead


def render_summary(counts: Counts) -> str:
    """One line for the run log. Silent runs say nothing worth a line."""
    parts = []
    if counts.new:
        parts.append(f"{counts.new} platform(s) proposed for survey")
    if counts.seen_again:
        parts.append(f"{counts.seen_again} seen again")
    if counts.known:
        parts.append(f"{counts.known} already described")
    if counts.unnamed:
        parts.append(f"{counts.unnamed} on a platform we cannot name")
    return "; ".join(parts) if parts else "no platforms to propose"
