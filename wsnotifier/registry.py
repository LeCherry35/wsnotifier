"""Project the `resources` table into the registry file the research agent reads.

The table is the single registry. There is no hand-maintained worklist any more:
a platform enters the pipeline by being researched into `resources` (a targeted
`wsnotifier source` run, see `docs/resources.md`), and every active row that can
be read for events becomes a lane in the next research run.

This module is a projection, not a join. One flat entry per row, carrying only
what helps *find events*:

- how to reach it - `url`, `fetch`, `access`, `access_notes`, `homepage_url`
- how to read it - `languages`, `update_frequency`, `last_verified_at`, and the
  survey's directions for finding an event's entry list and judging panel on
  this platform (`participants_url_notes`, `judges_url_notes`)
- what to expect on it - `type`, `scope`, `country`, `organization`,
  `disciplines`, `wakesurf_coverage`, `trust`, `notes`

The nine `stream_*` columns are withheld, and research no longer carries a
stream field at all: a channel is not an event's stream, and where a broadcast
is on a given day is the livestream check's question, answered on the day and
stored per day (`wsnotifier/streams.py`). The check gets these columns in its
own projection (`wsnotifier/livestream.py:PLATFORM_FIELDS`).

The two `*_url_notes` columns are carried, and the difference is worth stating,
because they look like stream columns and are not. They hold no URL at all: they
are directions for finding an event's entry list and judging panel on this
platform, and following them lands the collector on a page about the event in
front of it. That is reading the platform, which is what this projection is for.

A table with no active row is a RegistryError. A table whose active rows make
no lane is not: once Python reads both known calendars (`iwwf_research`,
`cwsa_research`, both `prefetch`), a research run is the search lane and the
merge, and the prefetch steps log their own counts. When the CWSA step fails,
`research` forces that row back in as a `web` lane for the run (`force`).
"""

from __future__ import annotations

import datetime as dt
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier.models import TRUST_LEVELS, Resource
from wsnotifier.research_merge import LANE_FETCH, lane_key

#: Every key of a registry entry, in the order `project` writes them. The names
#: are the registry's own - `url`, `type`, `fetch` - not the column names, so a
#: collector brief goes on describing an entry the way it always has.
REGISTRY_FIELDS = (
    "name",
    "url",
    "type",
    "scope",
    "country",
    "trust",
    "fetch",
    "notes",
    "source_url",
    "homepage_url",
    "organization",
    "languages",
    "disciplines",
    "wakesurf_coverage",
    "access",
    "access_notes",
    "update_frequency",
    "participants_url_notes",
    "judges_url_notes",
    "last_verified_at",
)

#: Fetch methods whose `feed_url` is the thing to fetch. A machine-readable feed
#: is always preferred over scraping the human page, so when the survey verified
#: one it becomes the entry's `url`.
FEED_FETCH_METHODS = frozenset({"ics", "rss", "api"})

#: What a row has to *be* to make an event lane. A `streaming_channel` or a
#: `social_profile` row is in the table for the livestream check; pointing an
#: event collector at one yields a channel, not a calendar.
LANE_RESOURCE_TYPES = frozenset({"calendar", "results_portal", "news", "other"})

#: `manual` means a human reads this one. There is nothing for a collector to
#: fetch, so a lane would burn a subagent to report that it could not.
#: `prefetch` means Python reads it end to end - IWWF's EMS calendar, which
#: `iwwf-research` turns into events before the agent starts - so a lane would
#: only re-read what is already stored.
EXCLUDED_FETCH_METHODS = frozenset({"manual", "prefetch"})


class RegistryError(RuntimeError):
    """The table could not produce a registry to run against."""


@dataclass(frozen=True, slots=True)
class Counts:
    #: Lanes the research run will get.
    entries: int
    #: Every row in the table, whatever its state.
    rows: int
    #: Rows with `active: false`. Retired deliberately, so not a warning.
    retired: int
    #: Active rows the lane filter excluded - a streaming channel, a `manual`
    #: fetch. Worth seeing: it is the gap between what is catalogued and what
    #: is searched.
    skipped: int
    #: Entries the survey found `blocked`. They still get a lane, and they are
    #: still expected to fail one by one.
    blocked: int
    #: Entries no survey has ever confirmed. Their fields are whatever put the
    #: row there, which is the state a targeted `source` run exists to fix.
    unverified: int
    #: `prefetch` rows forced back in as lanes for this run (`build_registry`).
    forced: int = 0


def entry_url(resource: Resource) -> str:
    """The URL a collector should fetch: the verified feed, else the page."""
    if resource.fetch_method in FEED_FETCH_METHODS and resource.feed_url:
        return resource.feed_url
    return resource.source_url or ""


def makes_a_lane(resource: Resource) -> bool:
    """Whether an active row is something an event collector can work."""
    return (
        resource.resource_type in LANE_RESOURCE_TYPES
        and resource.fetch_method not in EXCLUDED_FETCH_METHODS
        and bool(entry_url(resource))
    )


def _lane_order(resource: Resource) -> tuple[int, str]:
    """Highest trust first: the skill runs its first wave in registry order."""
    try:
        rank = TRUST_LEVELS.index(resource.trust)
    except ValueError:  # pragma: no cover - a CHECK constraint forbids it
        rank = len(TRUST_LEVELS)
    return rank, (resource.name or "").casefold()


def _jsonable(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def project(resource: Resource) -> dict[str, Any]:
    """One registry entry: the row as an event collector needs to see it.

    `organization` is kept because it is what a collector searches on when the
    calendar itself is thin - the body's own site announces what its calendar
    has not caught up with. `organization_type` is not: `trust` already carries
    how much weight the entry gets.
    """
    return {
        "name": resource.name,
        "url": entry_url(resource),
        "type": resource.resource_type,
        "scope": resource.scope,
        "country": resource.country,
        "trust": resource.trust,
        "fetch": resource.fetch_method,
        "notes": resource.notes,
        # The row's own entry point, kept even when `url` is the feed: it is
        # where a collector goes when the feed turns out to be empty or stale.
        "source_url": resource.source_url,
        "homepage_url": resource.homepage_url,
        "organization": resource.organization,
        "languages": list(resource.languages or []),
        "disciplines": list(resource.disciplines or []),
        "wakesurf_coverage": resource.wakesurf_coverage,
        "access": resource.access,
        "access_notes": resource.access_notes,
        "update_frequency": resource.update_frequency,
        # Directions, not URLs. A collector follows these from the event page it
        # is already on rather than re-deriving where this platform files its
        # entry lists.
        "participants_url_notes": resource.participants_url_notes,
        "judges_url_notes": resource.judges_url_notes,
        "last_verified_at": _jsonable(resource.last_verified_at),
    }


def _forced(resource: Resource, force: tuple[str, ...]) -> bool:
    """Whether this run puts a prefetched row back in as a lane."""
    text = f"{resource.source_url or ''} {resource.homepage_url or ''}".casefold()
    return resource.fetch_method == "prefetch" and any(host in text for host in force)


def build_registry(
    session: Session, *, force: tuple[str, ...] = ()
) -> tuple[list[dict[str, Any]], Counts]:
    """Every active, readable platform as a lane, highest trust first.

    `force` names hosts whose `prefetch` row becomes a `web` lane for this
    run: the fallback when that prefetch step could not read its source.
    """
    rows = list(session.scalars(select(Resource)))
    active = [r for r in rows if r.active]
    if not active:
        raise RegistryError(
            f"the resources table has no active row ({len(rows)} row(s)); "
            f"survey a platform first with `wsnotifier source <url>`"
        )
    forced = {r.id for r in active if _forced(r, force)}
    lanes = sorted(
        (r for r in active if makes_a_lane(r) or r.id in forced), key=_lane_order
    )
    records = [project(r) for r in lanes]
    for position, (record, resource) in enumerate(zip(records, lanes), start=1):
        if resource.id in forced:
            record["fetch"] = "web"
        # The lane's file name, `findings/<lane>.json`, decided here once
        # rather than slugged again by the model.
        if record["fetch"] in LANE_FETCH:
            record["lane"] = lane_key(position, record["name"] or "")

    return records, Counts(
        entries=len(records),
        rows=len(rows),
        retired=len(rows) - len(active),
        skipped=len(active) - len(lanes),
        blocked=sum(1 for r in records if r["access"] == "blocked"),
        unverified=sum(1 for r in records if r["last_verified_at"] is None),
        forced=len(forced),
    )


def write_registry(
    session: Session, out_path: Path, *, force: tuple[str, ...] = ()
) -> Counts:
    """Build it and write it atomically. Returns the counts for the run log."""
    records, counts = build_registry(session, force=force)
    payload = json.dumps(records, ensure_ascii=False, indent=2) + "\n"

    # Write-then-replace, as in export.py: the agent never sees a half-written
    # file, and a crash mid-write leaves the previous run's file intact.
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, out_path)
    return counts


def render_counts(counts: Counts, path: Path) -> str:
    message = (
        f"registry: {counts.entries} lane(s) -> {path} "
        f"(from {counts.rows} table row(s))"
    )
    if not counts.entries:
        message += "; search only"
    if counts.forced:
        message += f"; {counts.forced} prefetched row(s) forced back in as a lane"
    if counts.skipped:
        message += f"; {counts.skipped} active row(s) make no lane"
    if counts.retired:
        message += f"; {counts.retired} retired"
    if counts.blocked:
        message += f"; {counts.blocked} known blocked"
    if counts.unverified:
        message += f"; {counts.unverified} never verified"
    return message
