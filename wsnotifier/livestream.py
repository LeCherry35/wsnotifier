"""The day-of livestream check: export the events and their platforms, verify the answer.

The second pipeline. It exports the competitions to check, the platforms those
competitions were found on, hands both to the `wakesurf-livestream-check` skill,
and prints what came back - see `docs/skills.md`.

Its answer is the one an agent writes to a table directly: `wsnotifier.streams`
stores each day's stream URL and start time in `event_streams`. Nothing here
touches the catalogue, though. The events are still research's to write, and a
day-of check that disagreed with a stored date would be re-verifying an event,
which is explicitly not its job.

The platforms half is the point of the rewrite. `resources` holds nine
`stream_*` columns describing, per platform, *where a competition's stream link
is found on it* - which page, which section, what the link is labelled, and how
far ahead of the event it appears. The check used to re-derive all of that from
scratch for every event of every run. Now it is handed it.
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
from urllib.parse import parse_qs, urlparse

from sqlalchemy import Date, cast, func, or_, select
from sqlalchemy.orm import Session

from wsnotifier import iwwf
from wsnotifier import render
from wsnotifier import resources as resources_mod
from wsnotifier import streams as streams_mod
from wsnotifier import ytchannel
from wsnotifier.export import serialize_event
from wsnotifier.models import TRUST_LEVELS, Event, Resource
from wsnotifier.validate import ValidationFailed, load_and_validate

#: Ordered worst-news-last, which is also the order the summary groups them in.
#: `too_early` sits between a positive answer and a negative one because that is
#: what it is: nothing found, and the platform's own `stream_lead_time` says
#: nothing was due to be found yet.
STREAM_STATUSES = (
    "confirmed",
    "scheduled",
    "likely",
    "too_early",
    "none_found",
    "unreachable",
)

#: `too_early` is a claim about a platform's habits, so it is only available to
#: an entry that leaned on a platform with a stored lead time. Enforced in
#: `platform_errors`, not by the schema, which never sees the platforms file.
LEAD_TIME_STATUS = "too_early"

#: What a `platform_notes` entry can say about the stored directions. The two
#: that mean the survey needs re-running are surfaced in the run summary.
ACTIONABLE_DIRECTIONS = ("stale", "too_vague")

#: The resource columns the check is shown, in the order they are written. The
#: names are the column names verbatim - unlike `registry.py`, which renames
#: them for the event collectors - so the survey skill and the check skill argue
#: about the same field when they disagree.
PLATFORM_FIELDS = (
    "source_url",
    "name",
    "homepage_url",
    "organization",
    "organization_type",
    "resource_type",
    "scope",
    "country",
    "languages",
    "trust",
    "notes",
    "last_verified_at",
    "stream_role",
    "stream_link_location",
    "stream_platforms",
    "stream_channel_url",
    "stream_schedule_url",
    "stream_access",
    "stream_lead_time",
    "stream_archive",
    "stream_notes",
)

#: Roughly a third of stored events point their source_url here, and the agent
#: cannot read any of them: Cloudflare serves 403 to WebFetch on every path.
#: See wsnotifier/iwwf.py - the pipeline fetches these pages the same way it
#: fetches the calendar, and hands over the text.
IWWF_HOST = "ems.iwwf.sport"


class EventTargetError(ValueError):
    """A `wsnotifier live <event-id>` argument that cannot be checked."""


@dataclass(frozen=True, slots=True)
class ExportCounts:
    events: int
    platforms: int
    #: IWWF pages the pipeline fetched on the agent's behalf, and how many of
    #: those fetches failed.
    fetched: int
    failed: int
    #: Events `link_events` could point at a platform this run, and events with
    #: no platform row to point at. The second is the number worth watching: it
    #: is how much of today's check is running without any stored directions.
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
    #: Events handed what an earlier run today already answered for them. Zero on
    #: a sweep, which is the day's first look and has nothing to carry.
    previous_checks: int = 0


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


# --- what the skill is handed --------------------------------------------


def _jsonable(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def serialize_platform(resource: Resource) -> dict[str, Any]:
    """One platforms-file entry: the row as a day-of agent needs to see it."""
    record: dict[str, Any] = {}
    for field in PLATFORM_FIELDS:
        value = getattr(resource, field)
        record[field] = list(value) if isinstance(value, list) else _jsonable(value)
    return record


def _platform_order(resource: Resource) -> tuple[int, str]:
    """Highest trust first, as `registry.py` orders its lanes."""
    try:
        rank = TRUST_LEVELS.index(resource.trust)
    except ValueError:  # pragma: no cover - a CHECK constraint forbids it
        rank = len(TRUST_LEVELS)
    return rank, (resource.name or "").casefold()


def select_stream_platforms(session: Session) -> list[Resource]:
    """Every active platform that has something to say about streams.

    A row is worth showing when the survey gave it a `stream_role` other than
    `unknown`, or when it has a standing channel. `unknown` is the
    not-yet-researched state rather than an answer, so a row carrying only that
    would cost prompt space and tell the agent nothing - unless an event points
    at it, which `build_platform_records` handles separately.
    """
    stmt = (
        select(Resource)
        .where(Resource.active.is_(True))
        .where(
            or_(
                Resource.stream_role != "unknown",
                Resource.stream_channel_url.is_not(None),
            )
        )
    )
    return list(session.scalars(stmt))


def build_platform_records(
    session: Session, events: Iterable[Event]
) -> list[dict[str, Any]]:
    """The platforms file: everything that streams, plus everything linked.

    The union is what makes the file's one invariant hold - **every
    `platform_urls` entry an event carries is in this file**. A linked platform
    whose stream knowledge is still `unknown`, or one retired since the link was
    made, would otherwise leave an event pointing at a row the agent cannot see.

    It also puts the un-surveyed platforms in front of the agent, which is where
    `report.platform_notes` earns its keep: the check is the only thing that
    ever looks at a live event page on these platforms again.
    """
    by_id = {r.id: r for r in select_stream_platforms(session)}

    linked_ids = {e.resource_id for e in events if e.resource_id is not None}
    missing = linked_ids - set(by_id)
    if missing:
        for resource in session.scalars(select(Resource).where(Resource.id.in_(missing))):
            by_id[resource.id] = resource

    return [serialize_platform(r) for r in sorted(by_id.values(), key=_platform_order)]


def build_event_records(
    session: Session,
    events: Sequence[Event],
    day: dt.date,
    days: Mapping[uuid.UUID, dt.date] | None = None,
) -> list[dict[str, Any]]:
    """Today's events as the skill receives them.

    The known-events shape - id plus the schema fields - so the skill reads a
    format it already knows, plus what only the day-of check needs.

    **The day itself, which used to be invisible to the skill.** It ran once per
    day and answered per event, so it never had to know *which* day it was
    answering for - and on day two of a championship it would happily hand back
    day one's link. `day_number`, `stream_day` and `total_days` are what let it
    tell the days apart, and the pipeline checks the number it echoes
    (`day_errors`).

    **`known_streams`**, every day of this event already stored, replacing the
    single `livestream_url` the skill used to read. All of the days on purpose:
    day one's URL is real context on day two, because it names the channel worth
    probing, and it is emphatically not day two's answer. Handing over the array
    is what lets the skill draw that line; a scalar could not express it.

    `platform_urls` is the platform this event was found on, keyed into the
    platforms file, and `source_text` is what the pipeline fetched on the
    agent's behalf (see `attach_source_text`). `platform_urls` is an array
    holding at most one entry today. An array because the second entry is
    already visible from here - a sanctioning body's channel alongside the
    platform that listed the event - and growing a scalar into a list later
    would be another contract change for the skill.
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
        record["source_text"] = None
        record["channel_streams"] = []
        record["youtube_search"] = []
        records.append(record)
    return records


def _iwwf_competition_id(source_url: str) -> str | None:
    """The EMS competition id in a stored source_url, if that is what it is."""
    parsed = urlparse(source_url or "")
    if parsed.hostname != IWWF_HOST:
        return None
    ids = parse_qs(parsed.query).get("Id") or []
    return ids[0] if ids and ids[0].strip() else None


def attach_source_text(records: list[dict[str, Any]]) -> tuple[int, int]:
    """Fill `source_text` for the source the agent is locked out of.

    Transport only: the
    page text goes over as text and the agent still does all of the reading.
    Without it an EMS-sourced event can only ever come back `unreachable`,
    because WebFetch gets a 403 there every time.

    Best-effort. Returns (attempted, failed); a failure leaves `source_text`
    null, which the skill reads as a page it could not open.
    """
    attempted = failed = 0
    for record in records:
        competition_id = _iwwf_competition_id(record.get("source_url", ""))
        if competition_id is None:
            continue
        attempted += 1
        text = iwwf.fetch_detail_text(competition_id)
        record["source_text"] = text
        if text is None:
            failed += 1
    return attempted, failed


def channel_urls_for(
    record: Mapping[str, Any], platforms: Sequence[Mapping[str, Any]]
) -> list[str]:
    """Every YouTube channel worth reading for this event, best lead first.

    Two sources, and the order is the confidence order. The platform row's
    `stream_channel_url` is what a survey established as the standing channel for
    this organisation. A channel URL already stored against another day of this
    same competition is weaker as a *link* - it is emphatically not today's
    stream - but it is direct evidence of where this competition, specifically,
    broadcasts, which is exactly the case `known_streams` exists to serve.
    """
    wanted = {str(url) for url in record.get("platform_urls") or []}
    urls: list[str] = []

    for platform in platforms:
        if str(platform.get("source_url") or "") not in wanted:
            continue
        channel = platform.get("stream_channel_url")
        if isinstance(channel, str) and ytchannel.streams_url(channel):
            urls.append(channel)

    for stream in record.get("known_streams") or []:
        stored = stream.get("url") if isinstance(stream, Mapping) else None
        if isinstance(stored, str) and ytchannel.streams_url(stored):
            urls.append(stored)

    # Deduplicated by the tab they resolve to, not by the URL: a row holding
    # `/channel/UC.../live` and a stored `/@handle/live` are one channel and must
    # not be two fetches.
    seen: dict[str, str] = {}
    for url in urls:
        seen.setdefault(str(ytchannel.streams_url(url)), url)
    return list(seen.values())


def _read_broadcasts(
    url: str, *, limit: int
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """One channel as the handoff carries it: `(videos, channel_id)`.

    None for a channel that could not be read, `[]` for one that was and carries
    nothing near today - `ytchannel.listing`'s distinction, preserved. Only the
    entries plausibly about today earn a watch-page request: the tail of a
    channel's tab is last season, and the exact timestamps are what make this
    expensive.
    """
    videos, external_id = ytchannel.read_channel(url, limit=limit)
    if videos is None:
        return None, external_id
    enriched = ytchannel.enrich(ytchannel.near(videos))
    return [video.as_dict() for video in enriched], external_id


def attach_channel_streams(
    records: list[dict[str, Any]],
    platforms: Sequence[Mapping[str, Any]],
    *,
    limit: int = ytchannel.DEFAULT_LIMIT,
) -> tuple[int, int, int]:
    """Fill `channel_streams` - what each event's channels are broadcasting.

    Transport, like `attach_source_text` beside it, and for a stricter version of
    the same reason. The agent is not merely blocked from the channel's listing
    the way it is blocked from EMS; it is blocked *silently*. Its fetcher renders
    the tab to markdown and the listing is built in JavaScript, so the page comes
    back as footer links and an absence there looks exactly like a channel that
    is not streaming. The skill used to forbid reading those tabs for precisely
    that reason, which left `/@handle/live` as the only channel URL it could use
    - and that is a single slot, resolving to the channel's current or next
    broadcast and no others. On 2026-08-29 the CWSA channel carried seven at
    once, so the slot showed the Asian Championship while the check was asking
    about the North American final, and the final went unreported all day.

    Returns (channels read, channels that failed, broadcasts found).

    **Cached per channel across the whole run.** The three continental
    championships that weekend all key into one federation row, and a per-event
    fetch would have asked the same tab the same question three times.
    """
    listings: dict[str, list[dict[str, Any]] | None] = {}
    ids: dict[str, str | None] = {}
    broadcasts = 0

    for record in records:
        attached = []
        for url in channel_urls_for(record, platforms):
            tab = str(ytchannel.streams_url(url))
            if tab not in listings:
                listings[tab], ids[tab] = _read_broadcasts(url, limit=limit)
                broadcasts += len(listings[tab] or ())
            videos_json = listings[tab]
            if videos_json is not None:
                attached.append(
                    {
                        "channel_url": url,
                        # What lets a collector read this channel itself: the feed
                        # is keyed on the id and is the only channel listing its
                        # fetcher can parse (collector brief, rung 5).
                        "channel_id": ids.get(tab),
                        "videos": videos_json,
                    }
                )
        record["channel_streams"] = attached

    failed = sum(1 for value in listings.values() if value is None)
    return len(listings) - failed, failed, broadcasts


#: The two questions asked of YouTube's own search, in the order they are asked.
#: The venue one is a fallback and is spent only when the name one comes back
#: empty - see `attach_search_hits`.
SEARCH_BASES = ("name", "venue")

#: How many of a query's results to hand over, after `near` has dropped the ones
#: the page dates outside a few days. A results page is all of YouTube rather
#: than one channel's tab, so the tail is not last season - it is everything.
SEARCH_HITS_PER_QUERY = 6

#: The states worth a watch-page request. A search result with none of them is an
#: ordinary upload that happened to match the words, and `ytchannel.enrich` would
#: promote it to `ended` - true of an upload in a streams tab, false here.
BROADCAST_STATES = (ytchannel.LIVE, ytchannel.UPCOMING, ytchannel.ENDED)


def _name_query(record: Mapping[str, Any]) -> str | None:
    """The event's name, verbatim. What a person would type."""
    return str(record.get("name") or "").strip() or None


def _venue_query(record: Mapping[str, Any]) -> str | None:
    """The venue, qualified. A bare venue name returns a decade of lake footage.

    The discipline word is what makes it a wakesurf question and the year is what
    makes it this season's. Null for an event with no venue, which is common
    enough that it is not worth a log line.
    """
    venue = str(record.get("venue") or "").strip()
    if not venue:
        return None
    try:
        year = dt.date.fromisoformat(str(record.get("stream_day"))).year
    except (TypeError, ValueError):
        return f"{venue} wakesurf"
    return f"{venue} wakesurf {year}"


def _search_hits(query: str, *, limit: int) -> list[dict[str, Any]] | None:
    """One query's results, filtered to what is plausibly about today."""
    results = ytchannel.search(query, limit=limit)
    if results is None:
        return None
    kept = ytchannel.near(results)[:SEARCH_HITS_PER_QUERY]
    filled = {
        video.video_id: video
        for video in ytchannel.enrich([v for v in kept if v.state in BROADCAST_STATES])
    }
    return [filled.get(video.video_id, video).as_dict() for video in kept]


def attach_search_hits(
    records: list[dict[str, Any]], *, limit: int = ytchannel.DEFAULT_SEARCH_LIMIT
) -> tuple[int, int, int, int]:
    """Fill `youtube_search` - what YouTube itself knows about this competition.

    The rung between the channel the registry names and the open web, and it
    exists because the rung above it can only ever read a channel somebody
    already surveyed: `channel_urls_for` builds its list out of stored
    `stream_channel_url`s and stored `known_streams`, so a federation broadcasting
    on a handle nobody has described is invisible to it. The agent's fallback was
    a general web search, which does not index a stream that went up this
    morning. YouTube's own search does, and it names the publishing channel in
    the result - which is also how that channel reaches `resource_leads` without
    a second request (`leads.channel_for`).

    **The venue query is spent only when the name query comes back empty.** That
    gate is a fact rather than a judgement - "this query returned no live,
    upcoming or recent broadcast" - and which of the hits is *this* competition's
    stays the agent's to decide, because titles are prose. A name query that
    could not be read at all does not close the gate either: the question went
    unanswered, so the fallback is still worth asking.

    Returns (queries run, queries that failed, broadcasts kept, venue queries).

    Cached per query across the run, as `attach_channel_streams` caches per
    channel: two events at one venue are one fetch.
    """
    cache: dict[str, list[dict[str, Any]] | None] = {}
    venue_queries = 0

    for record in records:
        attached: list[dict[str, Any]] = []
        for basis in SEARCH_BASES:
            query = _name_query(record) if basis == "name" else _venue_query(record)
            if query is None:
                continue
            if query not in cache:
                cache[query] = _search_hits(query, limit=limit)
                venue_queries += basis == "venue"
            videos = cache[query]
            # `[]` is a query that ran and matched nothing near today, which is a
            # real finding; `null` is one that could not be read, which is not;
            # a basis absent from the list was never asked. The agent needs all
            # three to tell `none_found` from `unreachable`.
            attached.append({"basis": basis, "query": query, "videos": videos})
            if videos:
                break
        record["youtube_search"] = attached

    failed = sum(1 for value in cache.values() if value is None)
    hits = sum(len(value) for value in cache.values() if value is not None)
    return len(cache) - failed, failed, hits, venue_queries


#: How many unsurveyed channels one event's search hits may cost, and how many
#: the whole run may. A results page is all of YouTube, so a query that matched
#: loosely names a dozen channels and every one of them would otherwise be a
#: fetch. Two is enough for the case this exists for - one broadcaster, sometimes
#: mirrored by a second - and the run cap stops a bad day compounding.
FOUND_CHANNELS_PER_EVENT = 2
FOUND_CHANNELS_PER_RUN = 6


def _searched_channels(record: Mapping[str, Any]) -> list[str]:
    """The channels this event's search hits were published on, best hit first."""
    found: dict[str, None] = {}
    for entry in record.get("youtube_search") or []:
        if not isinstance(entry, Mapping):
            continue
        for video in entry.get("videos") or []:
            if not isinstance(video, Mapping):
                continue
            url = video.get("channel_url")
            if isinstance(url, str):
                canonical = ytchannel.channel_url(url)
                if canonical:
                    found.setdefault(canonical, None)
    return list(found)


def attach_found_channels(
    records: list[dict[str, Any]],
    *,
    limit: int = ytchannel.DEFAULT_LIMIT,
    per_event: int = FOUND_CHANNELS_PER_EVENT,
    per_run: int = FOUND_CHANNELS_PER_RUN,
) -> tuple[int, int, int]:
    """Read the channels the search found, and file them beside the known ones.

    Returns (channels read, channels that failed, broadcasts found).

    The rung that was missing. `attach_channel_streams` can only ever read a
    channel somebody already surveyed, and a search hit names the channel that
    published it - so the pipeline knew the broadcaster's handle and still handed
    the agent one video off a results page. The channel's other broadcasts, which
    is to say the rest of the competition, were a fetch away and nobody made it.

    On 2026-09-09 the Nautique Masters run was exactly this: the search surfaced
    WWA's own channel, which carried one video per day for all five days, and the
    lane had to dig each one out of a results page by hand.

    Appended to `channel_streams` rather than kept apart, because it is the same
    evidence read the same way; `found_by` is what says nobody has surveyed it,
    and it is the agent's cue to name the channel for a survey. Capped per event
    and per run, and cached across both, for the reason the passes above it are.
    """
    listings: dict[str, tuple[list[dict[str, Any]] | None, str | None]] = {}
    broadcasts = 0

    for record in records:
        known = {
            ytchannel.channel_url(str(entry.get("channel_url") or ""))
            for entry in record.get("channel_streams") or []
            if isinstance(entry, Mapping)
        }
        spent = 0
        for url in _searched_channels(record):
            if url in known or spent >= per_event:
                continue
            if url not in listings and len(listings) >= per_run:
                continue
            if url not in listings:
                listings[url] = _read_broadcasts(url, limit=limit)
                broadcasts += len(listings[url][0] or ())
            videos_json, external_id = listings[url]
            spent += 1
            if videos_json is not None:
                record["channel_streams"].append(
                    {
                        "channel_url": url,
                        "channel_id": external_id,
                        "videos": videos_json,
                        # Not in the registry. The agent reads it as evidence like
                        # any other channel and reports it as a platform worth
                        # surveying; `leads.record` proposes it either way.
                        "found_by": "search",
                    }
                )

    failed = sum(1 for videos, _ in listings.values() if videos is None)
    return len(listings) - failed, failed, broadcasts


def attach_previous_checks(records: list[dict[str, Any]], path: Path) -> int:
    """Fill `previous_check` from the day's answers so far. Returns how many.

    The retry ladder asks the same question again a few hours later, and until
    now it asked it from nothing: the 07:00 run that found a federation's channel,
    read an organizer's site and ruled out a venue's Facebook handed none of that
    to the 13:30 run, which paid to learn it again.

    What it is emphatically not is an answer to copy. The links an earlier run
    found are stored already (`streams.record_check` is additive), so re-reporting
    them would file old evidence as a fresh find - and the brief says so in those
    words. This says where to look, and the lane still reads any page a platform's
    directions name, because a stream announced at noon is the whole reason the
    ladder exists.

    Never raises: a day whose sweep failed, or a file nothing can read, costs the
    retry its context and nothing else.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        checked = {str(item["id"]): item for item in payload["checked"]}
    except (FileNotFoundError, json.JSONDecodeError, KeyError, TypeError):
        return 0

    attached = 0
    for record in records:
        previous = checked.get(str(record.get("id")))
        if previous is None:
            continue
        record["previous_check"] = {
            field: previous.get(field)
            for field in ("stream_status", "note", "pages_checked", "links")
        }
        attached += 1
    return attached


#: What each event's own file holds and the index does not. Everything here is
#: bulk the orchestrator has no use for: it plans lanes, checks ids and merges
#: answers, and every one of these fields is a collector's business.
RECORD_FIELDS = (
    "source_text",
    "channel_streams",
    "youtube_search",
    "known_streams",
    "previous_check",
)

#: Where the per-event file's path is named in the index.
RECORD_PATH_FIELD = "record_path"

_SLUG = re.compile(r"[^\w]+", re.UNICODE)


def record_filename(index: int, name: str) -> str:
    """`event-07-кубок-россии.json`: the lane naming rule, applied by the pipeline.

    The same shape the skill already uses for its findings files, so a run's
    input and its working notes sort side by side and an operator reading a
    directory listing sees one scheme rather than two.
    """
    slug = _SLUG.sub("-", (name or "").casefold()).strip("-")
    return f"event-{index:02d}-{slug or 'event'}.json"


def write_event_files(records: list[dict[str, Any]], directory: Path) -> int:
    """Write one file per event and leave the index pointing at them.

    Returns the number written. **Mutates the records**: each loses the bulk
    fields and gains `record_path`, so what `write_json_array` writes afterwards
    is the index.

    The point is the prompt. A lane is handed one event, and the orchestrator
    used to copy that whole record into the subagent's prompt - the channel
    listings, the search hits, the page text, every byte of it, as output tokens,
    for every event of every run. A path costs a line.

    Each file holds the record **whole**, the index fields included, so what a
    lane reads is exactly what it was handed before: the contract the collector
    brief describes does not change, only where the bytes come from.
    """
    directory.mkdir(parents=True, exist_ok=True)
    # Yesterday's names are not today's - a different event list makes different
    # slugs - and a stale file beside a fresh index is a lane reading last
    # night's answer. Same hazard `agent._run` clears the findings for.
    for stale in directory.glob("*.json"):
        stale.unlink(missing_ok=True)

    for index, record in enumerate(records, start=1):
        path = directory / record_filename(index, str(record.get("name") or ""))
        _write_json(path, record)

        for field in RECORD_FIELDS:
            record.pop(field, None)
        record[RECORD_PATH_FIELD] = str(path)
    return len(records)


def _write_json(path: Path, data: Any) -> None:
    """Write one handoff file, write-then-replace as in export.py.

    The agent never sees a half-written file, and a crash mid-write leaves the
    previous one intact.
    """
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def write_json_array(path: Path, records: list[dict[str, Any]]) -> int:
    """Write one handoff array. Returns the number of records."""
    _write_json(path, records)
    return len(records)


def export_events(
    session: Session,
    events_path: Path,
    platforms_path: Path,
    *,
    day: dt.date,
    days: Mapping[uuid.UUID, dt.date] | None = None,
    event_ids: Sequence[uuid.UUID] | None = None,
    with_source_text: bool = True,
    previous_path: Path | None = None,
    records_dir: Path | None = None,
) -> ExportCounts:
    """Link, build, fetch what the agent cannot, write both files.

    The link pass runs here as well as at ingest because this is the last
    chance: a platform surveyed since the event was stored is exactly the case
    that makes today's check better than yesterday's, and `link_events` only
    fills nulls, so running it again costs a query and changes nothing else.

    `day` is which day the check is answering for, and it is the caller's to
    decide for the same reason the event list is: which day it is, and which
    events count as running on it, are settled before the agent starts.

    `days` overrides it per event, and the retry ladder needs it. `select_due`
    is deliberately not filtered by `watch_day` - a watch is due when its own
    clock says so - so one tick can hold a watch opened yesterday in UTC beside
    one opened today, and each must answer for the day it was opened for.
    """
    linked, unlinked = resources_mod.link_events(session)
    session.flush()

    events = select_events(session, event_ids)
    records = build_event_records(session, events, day, days)
    platforms = build_platform_records(session, events)

    # Before the fetching, and cheap: it is read off a file this pipeline wrote
    # earlier today, and a retry's whole point is to start from what is known.
    previous = attach_previous_checks(records, previous_path) if previous_path else 0

    attempted = failed = 0
    channels = channels_failed = broadcasts = 0
    searches = searches_failed = search_hits = venue_searches = 0
    found = found_failed = found_broadcasts = 0
    if with_source_text:
        attempted, failed = attach_source_text(records)
        # Under the same flag, because it is the same thing: a page the agent
        # cannot read, fetched here and handed over as data. Tests that want a
        # pure export set the flag and reach the network for neither.
        channels, channels_failed, broadcasts = attach_channel_streams(records, platforms)
        # After the channels, and only after: the ladder is ordered by cost and
        # by confidence, and a channel a survey named is both cheaper and better
        # evidence than a name YouTube happened to match.
        searches, searches_failed, search_hits, venue_searches = attach_search_hits(records)
        # Last, because it is the only pass whose input is another pass's output:
        # a channel is worth following only once the search has named it.
        found, found_failed, found_broadcasts = attach_found_channels(records)

    # Last of all, and after every pass that fills a record: this is what splits
    # the bulk out of the index, so nothing may write to a record after it.
    if records_dir is not None:
        write_event_files(records, records_dir)

    return ExportCounts(
        events=write_json_array(events_path, records),
        platforms=write_json_array(platforms_path, platforms),
        fetched=attempted,
        failed=failed,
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
        previous_checks=previous,
    )


# --- checking the answer -------------------------------------------------


def load_events(events_path: Path) -> list[dict[str, Any]]:
    """The events file back as records, for a reader that wants the whole thing.

    `_exported_ids` and `day_context` each take one field out of this file;
    `leads.record` needs `channel_streams`, which is in the export and nowhere
    else - the pipeline fetches those listings, hands them to the agent and does
    not store them. Raises, like `_exported_ids` and unlike `day_context`: the
    caller decides what an unreadable export costs it.

    **Follows `record_path` where the index carries one** (`write_event_files`),
    so a caller sees the record whole whether the export split it or not. A file
    that has gone missing costs that event its bulk fields and nothing else: the
    index still has the id, and the leads pass this serves is explicitly never
    worth a run.
    """
    records = json.loads(events_path.read_text(encoding="utf-8"))
    whole = []
    for record in records:
        if not isinstance(record, dict):
            continue
        path = record.get(RECORD_PATH_FIELD)
        if isinstance(path, str):
            try:
                loaded = json.loads(Path(path).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                loaded = None
            if isinstance(loaded, dict):
                record = {**record, **loaded}
        whole.append(record)
    return whole


def videos_by_id(events_path: Path) -> dict[str, dict[str, Any]]:
    """Every video the pipeline itself read for the agent, by YouTube video id.

    From `channel_streams` and `youtube_search`, the listings this host can
    still read. `streams.placeholder_starts` checks a link's `state` against
    these rather than taking the agent's word for it.

    **Never raises**: an unreadable export costs the stale-schedule signal and
    nothing else, the way it costs `_record_leads` its leads. When two entries
    describe one video, a non-`unknown` state is kept over `unknown`.
    """
    try:
        records = load_events(events_path)
    except (OSError, ValueError, TypeError):
        return {}
    found: dict[str, dict[str, Any]] = {}
    for record in records:
        for key in ("channel_streams", "youtube_search"):
            for entry in record.get(key) or []:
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
    """Confirm the agent returned exactly the events it was given.

    JSON Schema cannot express this: it never sees the input file. Without the
    check a run that quietly skipped half the events reads as a clean pass, and
    "no stream found" and "never looked" become indistinguishable.
    """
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
    """Confirm every entry answers for the day it was handed.

    `day_number` is the export's, not the agent's: the pipeline works out which
    day of the competition today is and writes it into the record, and the skill
    copies it back the way it copies `id` and `name`. A returned number that
    does not match is not a disagreement worth resolving, it is an entry whose
    subject is unknown - and it would be stored against the wrong day, where the
    next morning's post would read it as that day's answer.

    Not expressible in JSON Schema for the same reason `id_errors` is not: the
    schema never sees the input file.
    """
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
            # `id_errors` reports this one; saying it twice helps nobody.
            continue
        if item.get("day_number") != expected[id_]:
            errors.append(
                f"checked: {id_} answered for day {item.get('day_number')}, "
                f"but was handed day {expected[id_]}"
            )
    return errors


def platform_errors(payload: dict[str, Any], platforms_path: Path) -> list[str]:
    """Confirm every platform the agent cited is one it was actually given.

    Two rules, and neither is expressible in JSON Schema for the same reason
    `id_errors` is not: the schema never sees the platforms file.

    - **A cited platform must exist.** `platforms_used` and `platform_notes` both
      carry claims *about* stored rows. This is the same hallucination detector
      `resources.unmatched_count` is, except here it fails the run rather than
      being counted: a platform the agent invented invalidates the entry that
      leaned on it, and that entry is the whole answer for one event.
    - **`too_early` needs a lead time.** The status means "the platform says the
      link is not up yet", so it is only available to an entry citing a platform
      whose stored `stream_lead_time` is non-null. Without the rule it decays
      into a softer `none_found` and the distinction stops meaning anything.
    """
    try:
        records = json.loads(platforms_path.read_text(encoding="utf-8"))
        known = {str(record["source_url"]): record for record in records}
    except FileNotFoundError:
        return [f"{platforms_path} does not exist, so the platforms cannot be checked"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        return [f"{platforms_path} is not a usable platforms file: {exc}"]

    errors = []
    for item in payload["checked"]:
        for url in item["platforms_used"]:
            if url not in known:
                errors.append(
                    f"checked: event {item['id']} cites platform {url}, "
                    f"which is not in {platforms_path.name}"
                )
        if item["stream_status"] == LEAD_TIME_STATUS:
            lead = [
                url
                for url in item["platforms_used"]
                if known.get(url, {}).get("stream_lead_time")
            ]
            if not lead:
                errors.append(
                    f"checked: event {item['id']} is {LEAD_TIME_STATUS} but cites no "
                    f"platform with a stored stream_lead_time to justify it"
                )

    for note in payload["report"]["platform_notes"]:
        if note["source_url"] not in known:
            errors.append(
                f"report.platform_notes: {note['source_url']} is not in "
                f"{platforms_path.name}"
            )
    return errors


def merge_checked(day_path: Path, payload: dict[str, Any]) -> tuple[int, int]:
    """Fold a subset run's answers into the day's file, keyed on event id.

    Returns (replaced, added).

    The file is the day's answer for every event - the run summary, the next
    tick's `previous_checks` - so a retry that re-checked three events cannot
    simply write it: the other twelve would lose theirs. That is the hazard
    `live_target_output_path` sidesteps by writing somewhere else entirely
    (docs/commands.md) - which is right for an operator's ad-hoc question, and
    wrong for the retry ladder, whose whole purpose is to improve the day's
    answer.

    Merging by id is the version that lets the answer through. An event this run
    did not look at keeps whatever the morning sweep found for it, and an event
    it did look at is replaced outright rather than combined - the newer check
    looked more recently, and half of one answer plus half of another describes
    no run that ever happened.

    The `report` is taken from this run for the same reason: it is commentary on
    the most recent look. Nothing parses it; the summary has already printed it.

    Written the same write-then-replace way as every other handoff file, so a
    crash mid-merge leaves the morning's answers intact rather than truncated.
    """
    try:
        existing = json.loads(day_path.read_text(encoding="utf-8"))
        checked = list(existing["checked"])
    except (FileNotFoundError, json.JSONDecodeError, KeyError, TypeError):
        # No sweep today, or a file nothing can read. The retry's answers are
        # then the whole of the day's answers, which is better than none.
        checked = []

    by_id = {str(item.get("id")): index for index, item in enumerate(checked)}
    replaced = added = 0
    for item in payload["checked"]:
        index = by_id.get(str(item["id"]))
        if index is None:
            checked.append(item)
            replaced_this = False
        else:
            checked[index] = item
            replaced_this = True
        replaced += replaced_this
        added += not replaced_this

    merged = {"checked": checked, "report": payload["report"]}
    body = json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
    tmp = day_path.with_suffix(day_path.suffix + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, day_path)
    return replaced, added


def load_and_verify(
    output_path: Path,
    schema_path: Path,
    events_path: Path,
    platforms_path: Path,
) -> dict[str, Any]:
    """Schema-validate the agent's output, then cross-check it against both inputs.

    Three checks the schema cannot make, because it never sees the inputs: the
    ids match the export exactly, each entry answers for the day it was handed,
    and every platform cited was one handed over.
    """
    payload = load_and_validate(output_path, schema_path)
    errors = (
        id_errors(payload, events_path)
        + day_errors(payload, events_path)
        + platform_errors(payload, platforms_path)
    )
    if errors:
        raise ValidationFailed(output_path, errors)
    return payload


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
            # The same placeholder test `streams.record_check` applies, so the
            # day printed here is the day the row is stored under.
            distrusted = streams_mod.placeholder_starts(
                item,
                event=where.event,
                zone=where.zone,
                now=now or dt.datetime.now(dt.timezone.utc),
                videos=videos,
            )
            buckets = render.links_by_day(
                item,
                event=where.event,
                zone=where.zone,
                today=where.day,
                distrusted=distrusted,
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
        if item["stored_url_status"] == "dead":
            lines.append(f"      stored URL for day {item.get('day_number')} is dead")
        if item["note"]:
            lines.append(f"      note: {item['note']}")

    report = payload["report"]

    # The loop back into `wsnotifier source`. The day-of check is the only thing
    # that opens a live event page on these platforms, so a stored
    # stream_link_location that has gone stale is only ever discovered here -
    # and it is only worth discovering if the operator sees it.
    stale = [
        note
        for note in report.get("platform_notes", [])
        if note["directions"] in ACTIONABLE_DIRECTIONS
    ]
    if stale:
        lines.extend(["", f"platforms worth re-surveying ({len(stale)}):"])
        for note in stale:
            # Deliberately not the `  [status] name` shape the event lines use:
            # two different meanings for one prefix makes the log ambiguous to
            # read and to grep.
            lines.append(f"  {note['directions']}: {note['source_url']}")
            lines.append(f"      {note['note']}")

    if report["comment"]:
        lines.extend(["", "agent comment:", f"  {report['comment']}"])
    return "\n".join(lines)
