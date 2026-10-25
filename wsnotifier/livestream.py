"""The day-of livestream check: read YouTube for each event, judge, store.

The second pipeline. For every event running today it reads the event's YouTube
channels (the platform's `stream_channel_url` and `youtube_channels_url`, and any
channel already stored for the event) and YouTube's own search, in the event's
name, its English and the country's language. One lane per event - the
`live_lane` brief, no tools - decides which of those videos are this competition
and on which day, and `assemble` builds the day's answer from the lanes. See
`docs/skills.md`.

Its answer is stored by `wsnotifier.streams` in `event_streams`; nothing here
touches the catalogue.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import Date, cast, func, select
from sqlalchemy.orm import Session

from wsnotifier import countries, render
from wsnotifier import resources as resources_mod
from wsnotifier import streams as streams_mod
from wsnotifier import youtube, youtube_api, ytchannel
from wsnotifier.agents import load_schema
from wsnotifier.export import serialize_event
from wsnotifier.models import Event, EventStream, Resource
from wsnotifier.validate import ValidationFailed, load_and_validate

#: Ordered worst-news-last, which is also the order the summary groups them in.
STREAM_STATUSES = (
    "confirmed",
    "scheduled",
    "likely",
    "none_found",
    "unreachable",
)


def resolves_watch(item: Mapping[str, Any]) -> bool:
    """Does this answer end the day's question for its event?

    Only a broadcast does: `confirmed` or `scheduled`, with an `event_stream`
    link to it. `likely` is postable and still not an answer - it names the
    channel a stream would appear on, stores no row and prints no link - so the
    ladder keeps asking. So does a `scheduled` that found an hour and no link.
    """
    return item.get("stream_status") in ("confirmed", "scheduled") and bool(
        render.links_of_kind(item, "event_stream")
    )


def declined_urls(session: Session, event_ids: Iterable) -> dict[str, set[str]]:
    """Each event's declined links, as URLs and YouTube video ids, by event id."""
    ids = [uuid.UUID(str(value)) for value in event_ids]
    if not ids:
        return {}
    found: dict[str, set[str]] = {}
    for event_id, url in session.execute(
        select(EventStream.event_id, EventStream.url).where(
            EventStream.event_id.in_(ids),
            EventStream.review_state == "declined",
            EventStream.url.is_not(None),
        )
    ):
        keys = found.setdefault(str(event_id), set())
        keys.add(url)
        video = youtube.video_id(url)
        if video:
            keys.add(video)
    return found


def drop_declined(session: Session, payload: dict[str, Any]) -> list[str]:
    """Take out of the answer every stream link a person declined, in place.

    A declined row is kept so the link cannot come back, but the lane does not
    know that and will report it again. Left in, it would close the day's watch
    (`resolves_watch`) on the very link that was refused, and be written to the
    day's file, where the next tick carries it over as a settled answer. So
    this runs right after validation, before anything is written.

    An entry left with no stream link drops from `confirmed` or `scheduled` to
    `likely` (it names a channel) or `none_found`, the rule `settle`
    uses. Returns a log line per entry changed; empty means nothing was.
    """
    items = payload.get("checked") or []
    declined = declined_urls(session, [item.get("id") for item in items if item.get("id")])
    lines = []
    for item in items:
        refused = declined.get(str(item.get("id")))
        if not refused:
            continue
        links = item.get("links") or []
        kept = [
            link
            for link in links
            if link.get("kind") != "event_stream"
            or not (
                str(link.get("url") or "") in refused
                or youtube.video_id(str(link.get("url") or "")) in refused
            )
        ]
        if len(kept) == len(links):
            continue
        item["links"] = kept
        status = item.get("stream_status")
        line = f"{item.get('name')}: {len(links) - len(kept)} declined link(s) dropped"
        if status in ("confirmed", "scheduled") and not render.links_of_kind(item, "event_stream"):
            lowered = "likely" if any(link.get("kind") == "channel" for link in kept) else "none_found"
            item["stream_status"] = lowered
            line += f", {status} → {lowered}"
        lines.append(line)
    return lines


#: The resource columns the export reads a platform's channels from.
PLATFORM_FIELDS = ("source_url", "stream_channel_url", "youtube_channels_url")


class EventTargetError(ValueError):
    """A `wsnotifier live <event-id>` argument that cannot be checked."""


@dataclass(frozen=True, slots=True)
class ExportCounts:
    events: int
    #: Events `link_events` could point at a platform this run, and events with
    #: no platform row to point at. The second is the number worth watching: those
    #: events have no platform channel to read, only search.
    linked: int
    unlinked: int
    #: Channels whose broadcast listing was read for this run, and how many of
    #: those reads came back empty-handed (`attach_channel_streams`). Counted per
    #: channel rather than per event: three continental championships on one
    #: federation's channel are one fetch, and the log should say so.
    channels: int = 0
    channels_failed: int = 0
    #: Broadcasts the listings turned up, across every channel. Zero with a
    #: non-zero `channels` is a real answer - the channel is not streaming today
    #: - and is the number to look at when a check reports `none_found`.
    broadcasts: int = 0
    #: YouTube searches run for this export, and how many could not be read.
    #: Counted per query rather than per event, for the reason `channels` is
    #: counted per channel: two events at one venue ask one question.
    searches: int = 0
    searches_failed: int = 0
    #: Results those searches kept - live, upcoming or recent. The rest of the
    #: page was last season and never left `attach_search_hits`.
    search_hits: int = 0
    #: How many of `searches` were the venue fallback. A number that climbs is
    #: the registry failing to name the channels these competitions stream on.
    venue_searches: int = 0
    #: Channels the search named that the registry does not, read anyway
    #: (`attach_found_channels`), how many could not be read, and the broadcasts
    #: they carried. The first number is the registry's backlog made visible:
    #: every one of them is a broadcaster nobody has surveyed.
    found_channels: int = 0
    found_channels_failed: int = 0
    found_broadcasts: int = 0


# --- choosing the events -------------------------------------------------


def resolve_event_ids(raw: Sequence[str] | None) -> list[uuid.UUID] | None:
    """Parse `wsnotifier live <id> ...` arguments. None means "today's events".

    Called before the lock and before any work, the way `cmd_source` validates
    its targets: a mistyped id should cost nothing. Deduplicated, order kept -
    an id named twice is a slip, not a request for two entries, and the pipeline
    forbids two entries for one event anyway.
    """
    if not raw:
        return None
    seen: dict[uuid.UUID, None] = {}
    for item in raw:
        try:
            seen.setdefault(uuid.UUID(str(item).strip()), None)
        except (ValueError, AttributeError) as exc:
            raise EventTargetError(f"not an event id: {item!r}") from exc
    return list(seen)


def select_todays_events(session: Session) -> list[Event]:
    """Every event running today in UTC, multi-day events included.

    An event is running today when it has started and has not finished:
    `start_date <= today <= end_date`, with a null `end_date` meaning a single
    day. A three-day championship is therefore checked on each of its three
    days - a stream that does not exist on day one often does by the final.
    """
    today_utc = cast(func.timezone("utc", func.now()), Date)
    stmt = (
        select(Event)
        .where(Event.cancelled.is_(False))
        .where(Event.start_date <= today_utc)
        .where(func.coalesce(Event.end_date, Event.start_date) >= today_utc)
        .order_by(Event.start_date, Event.name)
    )
    return list(session.scalars(stmt))


def select_events(
    session: Session, event_ids: Sequence[uuid.UUID] | None = None
) -> list[Event]:
    """The events this run checks: today's, or exactly the ones named.

    A targeted run ignores dates entirely - naming an event is the whole point,
    and "found nothing at 07:00" is a question worth asking again at 14:00 or
    the day before.

    An id that matches no row raises. Unlike a URL handed to `wsnotifier
    source`, which is a discovery, an event id is a claim about a row that
    should already exist; running the check against the rest and saying nothing
    would answer a question nobody asked.
    """
    if event_ids is None:
        return select_todays_events(session)

    stmt = (
        select(Event)
        .where(Event.id.in_(list(event_ids)))
        .order_by(Event.start_date, Event.name)
    )
    events = list(session.scalars(stmt))

    missing = [str(i) for i in event_ids if i not in {e.id for e in events}]
    if missing:
        raise EventTargetError("no such event(s): " + ", ".join(missing))
    return events


# --- what the lanes are handed -------------------------------------------


def serialize_platform(resource: Resource) -> dict[str, Any]:
    """One platform as `channel_urls_for` reads it."""
    record: dict[str, Any] = {}
    for field in PLATFORM_FIELDS:
        value = getattr(resource, field)
        record[field] = list(value) if isinstance(value, list) else value
    return record


def build_platform_records(
    session: Session, events: Iterable[Event]
) -> list[dict[str, Any]]:
    """The platforms these events were found on."""
    ids = {e.resource_id for e in events if e.resource_id is not None}
    if not ids:
        return []
    return [
        serialize_platform(r)
        for r in session.scalars(select(Resource).where(Resource.id.in_(ids)))
    ]


def build_event_records(
    session: Session,
    events: Sequence[Event],
    day: dt.date,
    days: Mapping[uuid.UUID, dt.date] | None = None,
) -> list[dict[str, Any]]:
    """Today's events as Python's records: the event, its day, its stored streams.

    `day_number`, `stream_day` and `total_days` say which day is asked about
    (`day_errors` checks the answer against it). `known_streams` is every day
    already stored: day one's URL names the channel on day two, and is not day
    two's answer. `platform_urls` keys the event's platform for
    `channel_urls_for`.
    """
    source_urls = {
        r.id: r.source_url
        for r in session.scalars(
            select(Resource).where(
                Resource.id.in_({e.resource_id for e in events if e.resource_id})
            )
        )
    }
    stored = streams_mod.select_for_events(session, [e.id for e in events])

    records = []
    for event in events:
        record = serialize_event(event)
        url = source_urls.get(event.resource_id) if event.resource_id else None
        record["platform_urls"] = [url] if url else []
        record["day_number"] = streams_mod.day_number_for(
            event, streams_mod.day_of(event, day, days)
        )
        record["stream_day"] = streams_mod.day_for(
            event, record["day_number"]
        ).isoformat()
        record["total_days"] = streams_mod.total_days(event)
        record["known_streams"] = [
            streams_mod.serialize(row) for row in stored.get(event.id, [])
        ]
        record["channel_streams"] = []
        record["youtube_search"] = []
        records.append(record)
    return records


def channel_urls_for(
    record: Mapping[str, Any], platforms: Sequence[Mapping[str, Any]]
) -> list[str]:
    """Every YouTube channel worth reading for this event, best lead first.

    The platform row's `stream_channel_url` (a survey's standing channel), then
    its `youtube_channels_url` (every channel this platform's events were ever
    found streaming on), then a channel stored against another day of this same
    competition. Deduplicated by the tab they resolve to, so `/@handle/live` and
    `/@handle` are one fetch; `attach_channel_streams` also drops a second URL
    form of a channel it has already read, by channel id.
    """
    wanted = {str(url) for url in record.get("platform_urls") or []}
    urls: list[str] = []

    for platform in platforms:
        if str(platform.get("source_url") or "") not in wanted:
            continue
        channels = [
            platform.get("stream_channel_url"),
            *(platform.get("youtube_channels_url") or []),
        ]
        for channel in channels:
            if isinstance(channel, str) and ytchannel.streams_url(channel):
                urls.append(channel)

    for stream in record.get("known_streams") or []:
        stored = stream.get("url") if isinstance(stream, Mapping) else None
        if isinstance(stored, str) and ytchannel.streams_url(stored):
            urls.append(stored)

    seen: dict[str, str] = {}
    for url in urls:
        seen.setdefault(str(ytchannel.streams_url(url)), url)
    return list(seen.values())


#: How many of a quiet channel's latest broadcasts to hand over as `recent`. What
#: lets the lane say `likely`: the channel streamed this body's other events.
RECENT_PER_CHANNEL = 3


def _read_broadcasts(
    url: str, *, limit: int, api_key: str | None = None
) -> tuple[list[dict[str, Any]] | None, str | None, list[dict[str, Any]]]:
    """One channel as the handoff carries it: `(videos, channel_id, recent)`.

    `videos` is None for a channel that could not be read and `[]` for one that
    was and carries nothing near today. Only the near entries are asked about
    (`ytchannel.enrich`). `recent` is the channel's latest few when nothing is
    near.
    """
    videos, external_id = ytchannel.read_channel(url, limit=limit, api_key=api_key)
    if videos is None:
        return None, external_id, []
    near = [
        # What the Data API says was never a broadcast (`ytchannel.from_api`).
        video
        for video in ytchannel.enrich(ytchannel.near(videos), api_key=api_key)
        if video.state != youtube.NOT_LIVE
    ]
    if not near:
        return [], external_id, [v.as_dict() for v in videos[:RECENT_PER_CHANNEL]]
    return [video.as_dict() for video in near], external_id, []


def _channel_entry(
    url: str, read: tuple[list[dict[str, Any]] | None, str | None, list[dict[str, Any]]]
) -> dict[str, Any]:
    videos, external_id, recent = read
    entry: dict[str, Any] = {"channel_url": url, "channel_id": external_id, "videos": videos}
    if recent:
        entry["recent"] = recent
    return entry


def attach_channel_streams(
    records: list[dict[str, Any]],
    platforms: Sequence[Mapping[str, Any]],
    *,
    limit: int = ytchannel.DEFAULT_LIMIT,
    api_key: str | None = None,
) -> tuple[int, int, int]:
    """Fill `channel_streams` - what each event's channels are broadcasting.

    Transport: the channel tab is built in JavaScript, so the pipeline reads it
    (and its feed) and hands the broadcasts over. Cached per channel across the
    run. A channel that could not be read is absent from the record.

    Returns (channels read, channels that failed, broadcasts found).
    """
    listings: dict[str, tuple[list[dict[str, Any]] | None, str | None, list[dict[str, Any]]]] = {}
    broadcasts = 0

    for record in records:
        attached = []
        ids: set[str] = set()
        for url in channel_urls_for(record, platforms):
            tab = str(ytchannel.streams_url(url))
            if tab not in listings:
                listings[tab] = _read_broadcasts(url, limit=limit, api_key=api_key)
                broadcasts += len(listings[tab][0] or ())
            read = listings[tab]
            if read[0] is None or (read[1] and read[1] in ids):
                continue
            if read[1]:
                ids.add(read[1])
            attached.append(_channel_entry(url, read))
        record["channel_streams"] = attached

    failed = sum(1 for read in listings.values() if read[0] is None)
    return len(listings) - failed, failed, broadcasts


#: The questions asked of YouTube's own search. The first three are always
#: asked - the name as published, its English, and the sport in the country's
#: language at the place - and `venue` only when all three find nothing near
#: today (`attach_search_hits`).
SEARCH_BASES = ("name", "name_en", "local", "venue")

#: "Wakesurf" in a country's own script, keyed by ISO 3166-1 alpha-2. A country
#: absent here writes the sport in Latin letters, as `wakesurf`.
LOCAL_TERMS = {
    "RU": "вейксерф",
    "UA": "вейксерф",
    "BY": "вейксерф",
    "KZ": "вейксерф",
    "CN": "尾波冲浪",
    "TW": "尾波衝浪",
    "HK": "尾波衝浪",
    "MO": "尾波衝浪",
    "JP": "ウェイクサーフィン",
    "KR": "웨이크서핑",
    "TH": "เวคเซิร์ฟ",
}

#: How many of a query's results to hand over, after `near` has dropped the ones
#: the page dates outside a few days.
SEARCH_HITS_PER_QUERY = 6

#: The states worth a watch-page request. A search result with none of them is an
#: ordinary upload that happened to match the words.
BROADCAST_STATES = (ytchannel.LIVE, ytchannel.UPCOMING, ytchannel.ENDED)


def _year(record: Mapping[str, Any]) -> int | None:
    try:
        return dt.date.fromisoformat(str(record.get("stream_day"))).year
    except (TypeError, ValueError):
        return None


def _query(record: Mapping[str, Any], basis: str) -> str | None:
    """One search question for this event, or None when it has nothing to ask."""
    name = str(record.get("name") or "").strip()
    if basis == "name":
        return name or None
    if basis == "name_en":
        english = str(record.get("name_en") or "").strip()
        return english if english and english.casefold() != name.casefold() else None
    year = _year(record)
    if basis == "local":
        place = str(record.get("city") or record.get("venue") or "").strip()
        if not place:
            return None
        term = LOCAL_TERMS.get(countries.iso2(record.get("country")) or "", "wakesurf")
        return " ".join(str(part) for part in (term, place, year) if part)
    # A bare venue name returns a decade of lake footage: the discipline and the
    # year make it this season's wakesurf question.
    venue = str(record.get("venue") or "").strip()
    if not venue:
        return None
    return f"{venue} wakesurf {year}" if year else f"{venue} wakesurf"


def _search_hits(
    query: str, *, limit: int, api_key: str | None = None
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """One query: `(hits near today, every result's channel)`.

    The channels are read off the whole page, before `near` filters it, so a
    broadcaster whose last stream of this series was a fortnight ago is still
    named - on 2026-10-08 every hit for the IWWF Worlds was @IWWFsport's, all
    older than two days.
    """
    results = ytchannel.search(query, limit=limit)
    if results is None:
        return None, []
    channels = list(dict.fromkeys(v.channel_url for v in results if v.channel_url))
    kept = ytchannel.near(results)[:SEARCH_HITS_PER_QUERY]
    filled = {
        video.video_id: video
        for video in ytchannel.enrich(
            [v for v in kept if v.state in BROADCAST_STATES], api_key=api_key
        )
    }
    return [filled.get(video.video_id, video).as_dict() for video in kept], channels


def attach_search_hits(
    records: list[dict[str, Any]],
    *,
    limit: int = ytchannel.DEFAULT_SEARCH_LIMIT,
    api_key: str | None = None,
) -> tuple[int, int, int, int]:
    """Fill `youtube_search` - what YouTube itself knows about this competition.

    It names the channel behind each hit, which is how a broadcaster nobody
    surveyed is found. `search_channels` keeps every result's channel, in query
    order, for `attach_found_channels`.

    `[]` is a query that ran and matched nothing near today; `null` one that
    could not be read; a basis absent was never asked.

    Returns (queries run, queries that failed, broadcasts kept, venue queries).
    Cached per query across the run.
    """
    cache: dict[str, tuple[list[dict[str, Any]] | None, list[str]]] = {}
    venue_queries = 0

    for record in records:
        attached: list[dict[str, Any]] = []
        channels: dict[str, None] = {}
        found = False
        for basis in SEARCH_BASES:
            if basis == "venue" and found:
                break
            query = _query(record, basis)
            if query is None:
                continue
            if query not in cache:
                cache[query] = _search_hits(query, limit=limit, api_key=api_key)
                venue_queries += basis == "venue"
            videos, named = cache[query]
            attached.append({"basis": basis, "query": query, "videos": videos})
            channels.update(dict.fromkeys(named))
            found = found or bool(videos)
        record["youtube_search"] = attached
        record["search_channels"] = list(channels)

    failed = sum(1 for videos, _ in cache.values() if videos is None)
    hits = sum(len(videos) for videos, _ in cache.values() if videos is not None)
    return len(cache) - failed, failed, hits, venue_queries


#: How many unsurveyed channels one event's search may cost, and the whole run.
FOUND_CHANNELS_PER_EVENT = 2
FOUND_CHANNELS_PER_RUN = 6


def attach_found_channels(
    records: list[dict[str, Any]],
    *,
    limit: int = ytchannel.DEFAULT_LIMIT,
    per_event: int = FOUND_CHANNELS_PER_EVENT,
    per_run: int = FOUND_CHANNELS_PER_RUN,
    api_key: str | None = None,
) -> tuple[int, int, int]:
    """Read the channels the search named, and file them beside the known ones.

    Appended to `channel_streams` with `found_by: "search"`. A channel already
    there - by URL or, once read, by channel id (`/channel/UC…` and `@handle` are
    one channel) - is skipped. Capped per event and per run, cached across both.

    Returns (channels read, channels that failed, broadcasts found).
    """
    listings: dict[str, tuple[list[dict[str, Any]] | None, str | None, list[dict[str, Any]]]] = {}
    broadcasts = 0

    for record in records:
        entries = record.setdefault("channel_streams", [])
        known = {ytchannel.channel_url(str(e.get("channel_url") or "")) for e in entries}
        ids = {e.get("channel_id") for e in entries if e.get("channel_id")}
        spent = 0
        for url in record.get("search_channels") or []:
            if url in known or spent >= per_event:
                continue
            if url not in listings and len(listings) >= per_run:
                continue
            if url not in listings:
                listings[url] = _read_broadcasts(url, limit=limit, api_key=api_key)
                broadcasts += len(listings[url][0] or ())
            read = listings[url]
            if read[1] and read[1] in ids:
                continue
            spent += 1
            if read[0] is not None:
                entries.append({**_channel_entry(url, read), "found_by": "search"})
                if read[1]:
                    ids.add(read[1])

    failed = sum(1 for read in listings.values() if read[0] is None)
    return len(listings) - failed, failed, broadcasts


def _read_videos(record: Mapping[str, Any]) -> set[str]:
    """The ids of every video this record already carries a read of."""
    return {
        str(video.get("video_id"))
        for key in ("channel_streams", "youtube_search")
        for entry in record.get(key) or []
        for video in entry.get("videos") or []
        if video.get("video_id")
    }


def attach_known_videos(records: list[dict[str, Any]], *, api_key: str | None) -> int:
    """Fill `known_videos` - the Data API's read of each stored broadcast.

    A stored broadcast leaves the channel tab and the search page within days,
    and from then on nothing the lanes are handed says when it aired. One
    `youtube_api.videos` call for the whole run asks about every `known_streams`
    URL no listing already answered for. Not handed to the lanes:
    `videos_by_id` reads it, and that is what `streams.file_links` dates a link
    by. Returns how many were read; 0 with no key or no answer.
    """
    wanted: dict[str, None] = {}
    for record in records:
        record["known_videos"] = []
        have = _read_videos(record)
        for stream in record.get("known_streams") or []:
            video_id = youtube.video_id(str(stream.get("url") or ""))
            if video_id and video_id not in have:
                wanted[video_id] = None
    if not api_key or not wanted:
        return 0
    answered = youtube_api.videos(wanted, key=api_key)
    if not answered:
        return 0

    for record in records:
        have = _read_videos(record)
        for stream in record.get("known_streams") or []:
            url = str(stream.get("url") or "")
            video_id = youtube.video_id(url)
            found = answered.get(video_id) if video_id and video_id not in have else None
            if found is None:
                continue
            have.add(video_id)
            record["known_videos"].append(
                ytchannel.from_api(
                    ytchannel.ChannelVideo(
                        video_id=video_id, url=url, title=found.title or ""
                    ),
                    found,
                ).as_dict()
            )
    return len(answered)


#: A video as a lane sees it: the URL is its identity, the rest is evidence.
#: `started_at` is when it actually began, which outranks its title's `Day N`.
LANE_VIDEO_FIELDS = ("url", "title", "state", "starts_at", "started_at", "published_at")

#: The event as a lane sees it. Everything else in the record is Python's.
LANE_EVENT_FIELDS = (
    "id",
    "name",
    "start_date",
    "end_date",
    "total_days",
    "day_number",
    "stream_day",
    "country",
    "city",
    "venue",
    "timezone",
    "organizer",
    "sanctioning_body",
)


def _lane_video(video: Mapping[str, Any], *extra: str) -> dict[str, Any]:
    return {field: video.get(field) for field in (*LANE_VIDEO_FIELDS, *extra)}


def lane_input(record: Mapping[str, Any]) -> dict[str, Any]:
    """What one lane is handed: the event, its channels, the other search hits.

    Only what the judgement needs. A search hit already under `channels` is not
    repeated; a video's `video_id`, captions and end time, and every field of the
    event the lane has no use for, stay in Python's record.
    """
    event = {field: record.get(field) for field in LANE_EVENT_FIELDS}
    event["known_streams"] = [
        {
            field: stream.get(field)
            for field in ("day_number", "url", "title", "started_at")
        }
        for stream in record.get("known_streams") or []
    ]

    channels = []
    seen: set[str] = set()
    for entry in record.get("channel_streams") or []:
        channel: dict[str, Any] = {"channel_url": entry.get("channel_url")}
        if entry.get("found_by"):
            channel["found_by"] = entry["found_by"]
        channel["videos"] = [_lane_video(v) for v in entry.get("videos") or []]
        if entry.get("recent"):
            channel["recent"] = [_lane_video(v) for v in entry["recent"]]
        seen.update(str(v.get("url")) for v in entry.get("videos") or [])
        channels.append(channel)

    search = []
    for entry in record.get("youtube_search") or []:
        videos = entry.get("videos")
        search.append(
            {
                "query": entry.get("query"),
                "videos": None
                if videos is None
                else [
                    _lane_video(v, "channel_url", "channel_name")
                    for v in videos
                    if str(v.get("url")) not in seen
                ],
            }
        )
    return {"event": event, "channels": channels, "search": search}


def videos_seen(lane: Mapping[str, Any]) -> list[str]:
    """Every video URL a lane was handed, the ladder gate's memory (`cmd_live_due`)."""
    urls = [
        str(video.get("url"))
        for channel in lane.get("channels") or []
        for video in channel.get("videos") or []
    ]
    urls += [
        str(video.get("url"))
        for entry in lane.get("search") or []
        for video in entry.get("videos") or []
    ]
    return sorted(set(urls))


def _handed(lane: Mapping[str, Any]) -> tuple[set[str], set[str], set[str]]:
    """What a lane's links may name: `(video ids, URLs, channels)` it was handed."""
    videos = [
        video
        for channel in lane.get("channels") or []
        for key in ("videos", "recent")
        for video in channel.get(key) or []
    ]
    videos += [v for entry in lane.get("search") or [] for v in entry.get("videos") or []]
    urls = {str(v.get("url")) for v in videos}
    urls |= {str(s.get("url")) for s in (lane.get("event") or {}).get("known_streams") or []}
    ids = {found for found in map(youtube.video_id, urls) if found}
    channels = [c.get("channel_url") for c in lane.get("channels") or []]
    channels += [v.get("channel_url") for v in videos]
    channels += list(urls)
    named = {found for found in map(ytchannel.channel_url, map(str, channels)) if found}
    return ids, urls, named


def handed_links(
    lane: Mapping[str, Any], links: Sequence[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], int]:
    """The links whose URL the lane was handed: `(kept, how many dropped)`.

    A lane has no tools, so a URL it was not handed is invented, or copied out
    of a video title. A `channel` link must be one of its channels, by
    canonical URL; any other link one of its videos or stored streams.
    """
    ids, urls, channels = _handed(lane)
    kept = []
    for link in links:
        url = str(link.get("url") or "")
        if link.get("kind") == "channel":
            ok = ytchannel.channel_url(url) in channels
        else:
            ok = url in urls or youtube.video_id(url) in ids
        if ok:
            kept.append(dict(link))
    return kept, len(links) - len(kept)


def nothing_read(record: Mapping[str, Any]) -> bool:
    """No channel read and every search unanswered: the lane has nothing to judge."""
    return not record.get("channel_streams") and all(
        entry.get("videos") is None for entry in record.get("youtube_search") or [{"videos": None}]
    )


def needs_lane(record: Mapping[str, Any]) -> bool:
    """Whether a lane has anything to judge: a channel or a search hit."""
    lane = lane_input(record)
    return bool(lane["channels"]) or any(entry["videos"] for entry in lane["search"])


_SLUG = re.compile(r"[^\w]+", re.UNICODE)


def record_filename(index: int, name: str) -> str:
    """`event-07-кубок-россии.json`: one lane's input file."""
    slug = _SLUG.sub("-", (name or "").casefold()).strip("-")
    return f"event-{index:02d}-{slug or 'event'}.json"


def lane_key(index: int) -> str:
    """`event-07`: the findings file stem of the lane at this 1-based index."""
    return f"event-{index:02d}"


def write_lane_inputs(records: list[dict[str, Any]], directory: Path) -> int:
    """One `lane_input` file per event, in record order. Returns how many.

    The directory is cleared first: yesterday's names are not today's, and a
    stale file is a lane answering last night's question.
    """
    directory.mkdir(parents=True, exist_ok=True)
    for stale in directory.glob("*.json"):
        stale.unlink(missing_ok=True)
    for index, record in enumerate(records, start=1):
        write_json(
            directory / record_filename(index, str(record.get("name") or "")),
            lane_input(record),
        )
    return len(records)


def write_json(path: Path, data: Any) -> None:
    """Write one handoff file, write-then-replace as in export.py."""
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def write_json_array(path: Path, records: list[dict[str, Any]]) -> int:
    """Write one handoff array. Returns the number of records."""
    write_json(path, records)
    return len(records)


def export_events(
    session: Session,
    events_path: Path,
    *,
    day: dt.date,
    days: Mapping[uuid.UUID, dt.date] | None = None,
    event_ids: Sequence[uuid.UUID] | None = None,
    fetch_youtube: bool = True,
    records_dir: Path | None = None,
    api_key: str | None = None,
) -> ExportCounts:
    """Link, build, read YouTube for the lanes, write the records and lane inputs.

    `events_path` gets Python's whole records (the checks, `videos_by_id` and the
    leads read it); `records_dir`, one `lane_input` file per event.

    The link pass runs here as well as at ingest: a platform surveyed since the
    event was stored makes today's check better, and `link_events` only fills
    nulls. `day` is which day the check answers for; `days` overrides it per
    event for the retry ladder. `api_key` is the YouTube Data API's
    (`ytchannel.enrich`, `attach_known_videos`); None reads watch pages instead.
    """
    linked, unlinked = resources_mod.link_events(session)
    session.flush()

    events = select_events(session, event_ids)
    records = build_event_records(session, events, day, days)
    platforms = build_platform_records(session, events)

    channels = channels_failed = broadcasts = 0
    searches = searches_failed = search_hits = venue_searches = 0
    found = found_failed = found_broadcasts = 0
    if fetch_youtube:
        channels, channels_failed, broadcasts = attach_channel_streams(
            records, platforms, api_key=api_key
        )
        searches, searches_failed, search_hits, venue_searches = attach_search_hits(
            records, api_key=api_key
        )
        # Last: its input is the search's output.
        found, found_failed, found_broadcasts = attach_found_channels(
            records, api_key=api_key
        )
        attach_known_videos(records, api_key=api_key)

    if records_dir is not None:
        write_lane_inputs(records, records_dir)

    return ExportCounts(
        events=write_json_array(events_path, records),
        linked=linked,
        unlinked=unlinked,
        channels=channels,
        channels_failed=channels_failed,
        broadcasts=broadcasts,
        searches=searches,
        searches_failed=searches_failed,
        search_hits=search_hits,
        venue_searches=venue_searches,
        found_channels=found,
        found_channels_failed=found_failed,
        found_broadcasts=found_broadcasts,
    )


# --- checking the answer -------------------------------------------------


def load_events(events_path: Path) -> list[dict[str, Any]]:
    """The events file back as records. Raises: the caller decides what an
    unreadable export costs it."""
    records = json.loads(events_path.read_text(encoding="utf-8"))
    return [record for record in records if isinstance(record, dict)]


def videos_by_id(events_path: Path) -> dict[str, dict[str, Any]]:
    """Every video the pipeline itself read for the agent, by YouTube video id.

    From `channel_streams`, `youtube_search` and `known_videos`.
    `streams.file_links` dates a link by these rather than taking the agent's
    word. Never raises; a non-`unknown` state is kept over `unknown`.
    """
    try:
        records = load_events(events_path)
    except (OSError, ValueError, TypeError):
        return {}
    found: dict[str, dict[str, Any]] = {}
    for record in records:
        entries = [
            entry
            for key in ("channel_streams", "youtube_search")
            for entry in record.get(key) or []
        ]
        entries.append({"videos": record.get("known_videos")})
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            for video in entry.get("videos") or []:
                if not isinstance(video, Mapping):
                    continue
                video_id = video.get("video_id")
                if not isinstance(video_id, str) or not video_id:
                    continue
                known = found.get(video_id)
                if known is None or known.get("state") == ytchannel.UNKNOWN:
                    found[video_id] = dict(video)
    return found


def _exported_ids(events_path: Path) -> list[str]:
    records = json.loads(events_path.read_text(encoding="utf-8"))
    return [str(record["id"]) for record in records]


def id_errors(payload: dict[str, Any], events_path: Path) -> list[str]:
    """Confirm the answer holds exactly the events exported, each once."""
    try:
        expected = _exported_ids(events_path)
    except FileNotFoundError:
        return [f"{events_path} does not exist, so the ids cannot be checked"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        return [f"{events_path} is not a usable today's-events file: {exc}"]

    returned = [item["id"] for item in payload["checked"]]
    errors = []

    duplicates = sorted(id_ for id_, n in Counter(returned).items() if n > 1)
    for id_ in duplicates:
        errors.append(f"checked: id {id_} appears more than once")

    expected_set, returned_set = set(expected), set(returned)
    for id_ in sorted(expected_set - returned_set):
        errors.append(f"checked: no entry for exported event {id_}")
    for id_ in sorted(returned_set - expected_set):
        errors.append(f"checked: id {id_} was not in {events_path.name}")
    return errors


def day_errors(payload: dict[str, Any], events_path: Path) -> list[str]:
    """Confirm every entry answers for the day its event was exported with."""
    try:
        records = json.loads(events_path.read_text(encoding="utf-8"))
        expected = {str(record["id"]): record["day_number"] for record in records}
    except FileNotFoundError:
        return [f"{events_path} does not exist, so the days cannot be checked"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        return [f"{events_path} is not a usable today's-events file: {exc}"]

    errors = []
    for item in payload["checked"]:
        id_ = str(item["id"])
        if id_ not in expected:
            continue
        if item.get("day_number") != expected[id_]:
            errors.append(
                f"checked: {id_} answered for day {item.get('day_number')}, "
                f"but was handed day {expected[id_]}"
            )
    return errors


def assemble(
    records: Sequence[Mapping[str, Any]],
    lanes: Mapping[str, Mapping[str, Any]],
    failed: Mapping[str, str] | None = None,
    carried: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The livestream output from the lanes' findings: every record once.

    `lanes`, `failed` and `carried` are keyed by event id. An entry's id, name
    and day number are the record's, never a lane's. A record with no lane is:
    the previous answer, when the ladder carried one (`carried`); `unreachable`
    when the lane failed or nothing could be read; `none_found` when YouTube was
    read and named nothing.
    """
    failed = failed or {}
    carried = carried or {}
    checked: list[dict[str, Any]] = []
    lines: list[str] = []
    for index, record in enumerate(records, start=1):
        event_id = str(record.get("id"))
        name = str(record.get("name") or "")
        handed = lane_input(record)
        seen = videos_seen(handed)
        entry: dict[str, Any] = {
            "id": event_id,
            "name": name,
            "day_number": record.get("day_number"),
            "stream_status": "none_found",
            "links": [],
            "note": None,
            "videos_seen": seen,
        }
        lane = lanes.get(event_id)
        if lane is not None:
            entry["stream_status"] = lane["stream_status"]
            entry["note"] = lane.get("note")
            links, dropped = handed_links(handed, lane.get("links") or [])
            # `label` is not the lane's to fill any more; downstream still reads it.
            entry["links"] = [{**link, "label": None} for link in links]
            if dropped and entry["stream_status"] in ("confirmed", "scheduled") and not any(
                link.get("kind") == "event_stream" for link in links
            ):
                # Its only proof was a URL it was never handed.
                entry["stream_status"] = (
                    "likely" if any(link.get("kind") == "channel" for link in links) else "none_found"
                )
            dropped_note = f" ({dropped} link(s) not in its input dropped)" if dropped else ""
            lines.append(f"{lane_key(index)}: {entry['stream_status']}{dropped_note}")
        elif event_id in carried:
            entry = {**carried[event_id], "videos_seen": seen}
            lines.append(f"{lane_key(index)}: no new videos, {entry['stream_status']} carried")
        elif event_id in failed or nothing_read(record):
            reason = failed.get(event_id) or "nothing on YouTube could be read"
            entry["stream_status"] = "unreachable"
            entry["note"] = f"lane failed: {reason}"[:300] if event_id in failed else reason
            lines.append(f"{lane_key(index)}: unreachable ({reason})")
        else:
            lines.append(f"{lane_key(index)}: none_found (no candidate video)")
        checked.append(entry)
    return {"checked": checked, "report": {"comment": "\n".join(lines)}}


_LANE_FILE = re.compile(r"^event-(\d+)\.json$")


def read_findings(directory: Path) -> tuple[dict[int, dict[str, Any]], list[str]]:
    """The lane files in `directory` that match the lane schema, by lane number,
    and why the rest do not."""
    validator = Draft202012Validator(load_schema("live_lane"), format_checker=FormatChecker())
    found: dict[int, dict[str, Any]] = {}
    problems: list[str] = []
    for path in sorted(directory.glob("*.json")):
        match = _LANE_FILE.match(path.name)
        if match is None:
            problems.append(f"{path.name}: not a lane file name")
            continue
        try:
            lane = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{path.name}: unreadable ({exc})")
            continue
        error = next(iter(validator.iter_errors(lane)), None)
        if error is not None:
            problems.append(f"{path.name}: invalid ({error.message[:200]})")
        else:
            found[int(match.group(1))] = lane
    return found, problems


def merge_checked(day_path: Path, payload: dict[str, Any]) -> tuple[int, int]:
    """Fold a subset run's answers into the day's file, keyed on event id.

    Returns (replaced, added). An event this run did not look at keeps the
    sweep's answer; one it did is replaced outright. The `report` is this run's.
    Written write-then-replace, so a crash leaves the morning's file intact.
    """
    try:
        existing = json.loads(day_path.read_text(encoding="utf-8"))
        checked = list(existing["checked"])
    except (FileNotFoundError, json.JSONDecodeError, KeyError, TypeError):
        checked = []

    by_id = {str(item.get("id")): index for index, item in enumerate(checked)}
    replaced = added = 0
    for item in payload["checked"]:
        index = by_id.get(str(item["id"]))
        if index is None:
            checked.append(item)
            added += 1
        else:
            checked[index] = item
            replaced += 1

    write_json(day_path, {"checked": checked, "report": payload["report"]})
    return replaced, added


def day_answers(day_path: Path) -> dict[str, dict[str, Any]]:
    """The day's answers so far, by event id. `{}` when there are none."""
    try:
        payload = json.loads(day_path.read_text(encoding="utf-8"))
        return {str(item["id"]): item for item in payload["checked"]}
    except (FileNotFoundError, json.JSONDecodeError, KeyError, TypeError):
        return {}


def load_and_verify(output_path: Path, schema_path: Path, events_path: Path) -> dict[str, Any]:
    """Schema-validate the output, then check its ids and days against the export."""
    payload = load_and_validate(output_path, schema_path)
    errors = id_errors(payload, events_path) + day_errors(payload, events_path)
    if errors:
        raise ValidationFailed(output_path, errors)
    return payload


def settle(
    payload: dict[str, Any],
    events_path: Path,
    *,
    now: dt.datetime | None = None,
) -> list[str]:
    """Hold each entry's verdict to the day its links are filed under.

    A lane answers for one day and reports every broadcast of the run, and it
    reads a title's `Day N` as that day: on day 3 of the 2026 IWWF Worlds it
    answered `scheduled` off a video titled `Day 1` that was going out on day
    4, which closed the day's watch on a broadcast that was not the day's.
    `streams.dated` is what says which day a link is for, so the verdict is
    checked against it, in place:

    - `confirmed` or `scheduled` with stream links, none of them filed under the
      asked day and no stored broadcast there either, becomes `likely` (it
      named a channel) or `none_found`. The watch stays open.
    - `confirmed` whose broadcasts for the day have not begun - the pipeline's
      own read says `upcoming` - becomes `scheduled`.

    Returns a log line per entry changed. Never raises: an unreadable export
    leaves every verdict as the lane gave it.
    """
    context = day_context(events_path)
    videos = videos_by_id(events_path)
    moment = now or dt.datetime.now(dt.timezone.utc)
    lines = []
    for item in payload.get("checked") or []:
        where = context.get(str(item.get("id")))
        status = item.get("stream_status")
        if where is None or status not in ("confirmed", "scheduled"):
            continue
        known = [s for s in where.event.get("known_streams") or [] if s.get("url")]
        buckets, _ = streams_mod.dated(
            item, event=where.event, today=where.day, now=moment, videos=videos, stored=known
        )
        if not buckets:
            continue
        todays = [
            *buckets.get(where.day, []),
            *(s for s in known if s.get("stream_day") == where.day.isoformat()),
        ]
        if not todays:
            kinds = {link.get("kind") for link in item.get("links") or []}
            lowered = "likely" if "channel" in kinds else "none_found"
        elif status == "confirmed" and not any(render.link_started(b) for b in todays):
            states = {
                (videos.get(youtube.video_id(str(b.get("url") or "")) or "") or {}).get("state")
                for b in todays
            }
            if states != {ytchannel.UPCOMING}:
                continue
            lowered = "scheduled"
        else:
            continue
        item["stream_status"] = lowered
        lines.append(
            f"{item.get('name')}: {status} → {lowered} "
            f"(day {where.day_number} has no broadcast of its own yet)"
            if lowered != "scheduled"
            else f"{item.get('name')}: confirmed → scheduled (day {where.day_number}'s "
            "broadcast has not begun)"
        )
    return lines


# --- the run's whole output ----------------------------------------------


@dataclass(frozen=True, slots=True)
class DayRef:
    """Which day, and at which venue, one exported event was asked about.

    Carries the exported record itself because `render.links_by_day` reads the
    run off it - `start_date` is what turns a broadcast titled "Day 1" into a
    date - and rebuilding a stand-in event from the day number would be a second
    place for that arithmetic to be wrong.
    """

    day: dt.date
    day_number: int
    zone: dt.tzinfo
    event: Mapping[str, Any]


def day_context(events_path: Path) -> dict[str, DayRef]:
    """Which day each exported event is being answered for, keyed by event id.

    Read out of the export rather than re-derived, for the reason `day_errors`
    reads the same file: it is the pipeline's own statement of the question, and
    a second derivation is a second thing to keep in step.

    Never raises. A missing or unreadable file means the summary prints what it
    always printed, which is the right failure for a log line.
    """
    try:
        records = json.loads(events_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, TypeError):
        return {}

    found: dict[str, DayRef] = {}
    for record in records:
        try:
            day = dt.date.fromisoformat(str(record["stream_day"]))
            number = int(record["day_number"])
        except (KeyError, TypeError, ValueError):
            continue
        found[str(record.get("id"))] = DayRef(
            day=day, day_number=number, zone=render.zone_of(record), event=record
        )
    return found


def render_summary(
    payload: dict[str, Any],
    today: dt.date | None = None,
    *,
    context: Mapping[str, DayRef] | None = None,
    videos: Mapping[str, Mapping[str, Any]] | None = None,
    now: dt.datetime | None = None,
) -> str:
    """The run's answer, for the cron log. This is the pipeline's whole output.

    With a `context` - `day_context` off the file the agent was handed - the link
    printed is the one for the day it was asked about, and any link belonging to
    another day of the run is named underneath. That second line is the operator's
    only sight of the agent answering off-day: the links are filed under the day
    they belong to rather than dropped, so nothing downstream is wrong, and a
    count that climbs means the check needs looking at.
    """
    checked = payload["checked"]
    day = (today or dt.datetime.now(dt.timezone.utc).date()).isoformat()
    if not checked:
        return f"livestream check {day}: no events running today"

    counts = Counter(item["stream_status"] for item in checked)
    tally = " ".join(
        f"{status}={counts[status]}" for status in STREAM_STATUSES if counts[status]
    )
    lines = [f"livestream check {day}: {len(checked)} event(s) — {tally}"]

    order = {status: i for i, status in enumerate(STREAM_STATUSES)}
    for item in sorted(checked, key=lambda i: (order.get(i["stream_status"], 99), i["name"])):
        day = item.get("day_number")
        which = f" (day {day})" if day and day > 1 else ""
        lines.append(f"  [{item['stream_status']}] {item['name']}{which}")

        where = (context or {}).get(str(item.get("id")))
        if where is None:
            buckets = {}
            link = render.best_stream_link(item)
        else:
            # The same dating `streams.record_check` applies, so the day
            # printed here is the day the row is stored under.
            buckets, _ = streams_mod.dated(
                item,
                event=where.event,
                today=where.day,
                now=now or dt.datetime.now(dt.timezone.utc),
                videos=videos,
                stored=where.event.get("known_streams") or [],
            )
            link = render.best_stream_link(
                {"links": buckets.get(where.day, [])}
            ) or render.best_stream_link(item, ("channel", "announcement"))
        if link is not None:
            name = link.get("title") or link["label"]
            label = f" — {name}" if name else ""
            starts = f" (starts {link['starts_at']})" if link["starts_at"] else ""
            lines.append(f"      {link['kind']}: {link['url']}{label}{starts}")
        for found, group in sorted(buckets.items()):
            if found == where.day:
                continue
            for other in group:
                lines.append(
                    f"      filed under {found.isoformat()}, not this day: {other['url']}"
                    + (
                        f" — {other.get('title') or other['label']}"
                        if other.get("title") or other["label"]
                        else ""
                    )
                )
        if item["note"]:
            lines.append(f"      note: {item['note']}")

    report = payload["report"]
    if report["comment"]:
        lines.extend(["", "lanes:", *(f"  {line}" for line in report["comment"].splitlines())])
    return "\n".join(lines)
