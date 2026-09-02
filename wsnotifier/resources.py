"""The resource pipeline's two ends: export the table, write the answer back.

The third pipeline, and the first one whose agent both reads and writes the same
table. It still never touches the database: `export_known_resources` writes the
stored rows to a file, the `wakesurf-resource-research` skill reads that file and
writes another, and `ingest_resources` is the only thing that runs a statement.
The determinism boundary is exactly where it is for the other two - see
`docs/resources.md`.

What makes this one different is the key. Events have no natural key, so ingest
inserts blindly and the export is all that prevents duplicates; resources are
keyed on `source_url` by a real unique index, so ingest is an upsert and the
export is context rather than a guard.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier import leads as leads_mod
from wsnotifier import ytchannel
from wsnotifier.models import TRUST_LEVELS, Event, Report, Resource

#: The three arrays of the skill's output, in the order ingest applies them.
#: Order matters: a URL the agent put in two of them is resolved by the first
#: one that claims it, and a full record is a stronger claim than a bare URL.
ARRAYS = ("resources", "verified_unchanged", "retired")

#: A channel URL read into its broadcast list, or None when it could not be
#: read. `ytchannel.listing` is the one implementation; the argument exists so
#: the tests can hand over a list without a network.
Listing = Callable[[str], "list[Any] | None"]


@dataclass(frozen=True, slots=True)
class Counts:
    new: int
    updated: int
    verified: int
    retired: int
    #: Keys returned in `verified_unchanged` or `retired` that match no stored
    #: row. Dropped, never inserted: those two arrays carry claims *about*
    #: stored rows, so a key that matches nothing is a mistake, not a discovery.
    unmatched: int
    #: Keys the agent put in more than one array. Counted, then resolved by
    #: ARRAYS order rather than failing the run.
    conflicts: int
    #: Events this run could finally point at a platform, because the survey
    #: described one they had been waiting for. Nothing the agent said - see
    #: `link_events`.
    linked: int = 0


#: Pipeline-owned columns the skill is shown but must never echo back. The
#: output schema sets `additionalProperties: false`, so one of these copied into
#: an emitted record fails the whole run at validation - SKILL.md's emit
#: checklist says so in as many words.
READ_ONLY_FIELDS = ("active", "last_verified_at")


def serialize_resource(resource: Resource) -> dict[str, Any]:
    """One known-resources entry: the schema fields plus READ_ONLY_FIELDS.

    No `id`. The resource contract is keyed on `source_url` from end to end -
    the agent never sees a uuid and never has to echo one back, which is one
    whole class of handoff error that cannot happen here.

    The two read-only fields are both here to steer lane planning:

    - `active`, because a retired platform the skill cannot see is a platform it
      researches again next run.
    - `last_verified_at`, because a sweep run picks its lanes from the rows
      whose verification is "old or null" (SKILL.md step 2), and it cannot apply
      half a rule it cannot see. ISO-8601, as `registry.project` renders it, so
      the two files date a row the same way.
    """
    record: dict[str, Any] = {field: getattr(resource, field) for field in Resource.SCHEMA_FIELDS}
    record["active"] = resource.active
    # json.dumps has no opinion about datetimes; the export would raise.
    verified = resource.last_verified_at
    record["last_verified_at"] = verified.isoformat() if verified is not None else None
    return record


def select_known_resources(session: Session) -> list[Resource]:
    """Every stored platform, retired ones included. See serialize_resource."""
    return list(session.scalars(select(Resource).order_by(Resource.name)))


def export_known_resources(session: Session, path: Path) -> int:
    """Write the known-resources JSON array. Returns the number of platforms."""
    records = [serialize_resource(r) for r in select_known_resources(session)]
    payload = json.dumps(records, ensure_ascii=False, indent=2) + "\n"

    # Write-then-replace, as in export.py: the agent never sees a half-written
    # file, and a crash mid-write leaves the previous run's file intact.
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)
    return len(records)


class TargetError(ValueError):
    """A `wsnotifier source <url>` argument that is not a URL to survey."""


def normalize_target(raw: str) -> str:
    """One command-line target, verified as an http(s) URL and left otherwise
    verbatim.

    Deliberately no tidying - no trailing slash added, no scheme upgraded. The
    URL the operator types becomes the row's `source_url`, and `source_url` is
    the upsert key: a "helpfully" corrected one creates a second row instead of
    updating the first (see `_apply_record`).
    """
    url = (raw or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise TargetError(f"not an http(s) URL: {raw!r}")
    return url


def write_targets(
    path: Path, urls: Sequence[str], *, fetch_listing: Listing | None = None
) -> list[str]:
    """Write the targets handoff file. Returns the targets, deduplicated.

    An empty list is written as an empty array rather than skipped: the skill is
    handed this path either way, and a missing file would send it looking for
    one somewhere else in the repo.

    A target that is a **YouTube channel** is written with the channel's listing
    attached, under the same `channel_streams` key and in the same shape the
    day-of check receives. It has to be: the collector's fetcher renders the tab
    to markdown and the listing is built in JavaScript, so a channel comes back
    as footer links and reads as a channel that broadcasts nothing
    (`livestream.attach_channel_streams` says the same thing at more length).
    Without this a channel target could only ever be surveyed as `blocked`.

    `fetch_listing` is injected so the tests do not reach the network; the CLI
    passes `ytchannel.listing`.
    """
    seen: dict[str, None] = {}
    for raw in urls:
        seen.setdefault(normalize_target(raw), None)
    targets = list(seen)

    records: list[dict[str, Any]] = []
    for url in targets:
        entry: dict[str, Any] = {"url": url}
        channel = ytchannel.channel_url(url) if fetch_listing else None
        if channel is not None:
            videos = fetch_listing(url)  # type: ignore[misc]
            if videos is not None:
                entry["channel_streams"] = {
                    "channel_url": channel,
                    "videos": [video.as_dict() for video in videos],
                }
        records.append(entry)

    payload = json.dumps(records, ensure_ascii=False, indent=2)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return targets


def _by_source_url(session: Session) -> dict[str, Resource]:
    return {r.source_url: r for r in select_known_resources(session)}


# --- the join to events --------------------------------------------------
#
# `events.resource_id` is what lets the livestream check reach a platform's
# stream_* knowledge for a given event (docs/skills.md). Nothing the agent
# returns decides it: the research skill is never told about the resources
# table, and matching an event to its platform is deterministic work.


def _host(url: str | None) -> str:
    """The comparable host of a URL: lowercased, without `www.` or a port.

    `www.` is dropped because a platform's calendar and the event links on it
    disagree about it constantly, and treating them as two hosts would mean no
    event ever matched the row it came from.
    """
    netloc = urlsplit(url or "").netloc.lower()
    host = netloc.rsplit("@", 1)[-1].split(":", 1)[0]
    return host[4:] if host.startswith("www.") else host


def _resource_hosts(resource: Resource) -> set[str]:
    """Every host this platform is reachable at, `source_url` first in spirit.

    `homepage_url` and `feed_url` count: the WWA's `?ical=1` feed and its human
    calendar can sit on different hosts, and an event linked from either came
    from this platform.
    """
    urls = (resource.source_url, resource.homepage_url, resource.feed_url)
    return {host for host in (_host(url) for url in urls) if host}


def match_resource(resources: Iterable[Resource], source_url: str) -> Resource | None:
    """The platform an event with this `source_url` was found on, or None.

    Host match, then a deterministic tiebreak, because one host carrying several
    platform rows is the normal case rather than the exception - `ems.iwwf.sport`
    is a calendar row and could equally be a streaming-channel row, and a
    federation's site is routinely a calendar, a results portal and a news row.

    The tiebreak, in order:

    1. **Longest `source_url` prefix.** A row whose entry point is a prefix of
       the event's URL is describing the section the event actually lives in,
       and the longest such prefix is the most specific row that can claim it.
    2. **Highest `trust`**, when no row is a prefix or two tie - the same order
       `registry.py` runs its lanes in.
    3. **Nothing.** An arbitrary pick would be a silent wrong answer, and a null
       here only costs the check the platform's directions.

    Retired rows never match: `active: false` is the operator saying the
    platform is gone, and linking new events to it would quietly resurrect it.
    """
    host = _host(source_url)
    if not host:
        return None

    # `is not False`, not a truth test: `active` carries a server default, so a
    # row that has not been flushed yet reads None rather than True. Retirement
    # is an explicit false, and only an explicit false should disqualify a row.
    candidates = [
        r for r in resources if r.active is not False and host in _resource_hosts(r)
    ]
    if not candidates:
        return None

    def rank(resource: Resource) -> tuple[int, int, str]:
        entry = resource.source_url or ""
        prefix = len(entry) if source_url.startswith(entry) and entry else 0
        try:
            trust = TRUST_LEVELS.index(resource.trust)
        except ValueError:  # pragma: no cover - a CHECK constraint forbids it
            trust = len(TRUST_LEVELS)
        # Negated so that `min` reads as "longest prefix, then highest trust",
        # with the name last only to keep the result stable run to run.
        return (-prefix, trust, entry)

    return min(candidates, key=rank)


def link_events(session: Session) -> tuple[int, int]:
    """Fill `events.resource_id` wherever it is null and a platform now matches.

    Returns (linked, still unmatched).

    Re-runnable on purpose, and run from three places (`ingest.ingest`,
    `ingest_resources`, `livestream.export_events`). The common case is not an
    event arriving before its platform is known - it is a platform being
    surveyed months after its events were ingested, and a once-at-insert fill
    would leave the column permanently null for exactly those rows.

    Only null links are filled. An existing link is left alone even if a newer,
    more specific row would now win it: re-pointing an event at a different
    platform is a decision, not a backfill, and nothing here is entitled to
    make it.
    """
    resources = list(session.scalars(select(Resource)))
    unlinked = list(
        session.scalars(select(Event).where(Event.resource_id.is_(None)))
    )

    linked = 0
    for event in unlinked:
        match = match_resource(resources, event.source_url or "")
        if match is None:
            continue
        event.resource_id = match.id
        linked += 1

    return linked, len(unlinked) - linked


def _claimed_keys(payload: dict[str, Any]) -> dict[str, str]:
    """Every source_url the payload mentions, mapped to the array that wins it."""
    claimed: dict[str, str] = {}
    for array in ARRAYS:
        for item in payload[array]:
            url = item["source_url"] if array == "resources" else item
            claimed.setdefault(url, array)
    return claimed


def _conflicts(payload: dict[str, Any]) -> int:
    """URLs named by more than one array. JSON Schema cannot see across arrays."""
    seen: Counter[str] = Counter()
    for array in ARRAYS:
        urls = {item["source_url"] if array == "resources" else item for item in payload[array]}
        seen.update(urls)
    return sum(1 for count in seen.values() if count > 1)


def _apply_record(resource: Resource, record: dict[str, Any], now: dt.datetime) -> None:
    """Overwrite every skill-facing field, then stamp the row as verified.

    A full replace, not a merge of the non-null fields. The skill is handed the
    stored row and told to carry forward what it did not re-check, which makes
    a null here the claim "there is none" rather than "I did not look" - and
    that is the only reading under which a field can ever be corrected back to
    empty. `docs/resources.md` says what that costs.
    """
    for field in Resource.SCHEMA_FIELDS:
        setattr(resource, field, record[field])
    # Re-emitting a retired platform as a full record is the claim it is back.
    resource.active = True
    resource.last_verified_at = now


def ingest_resources(
    session: Session, payload: dict[str, Any], report: Report
) -> Counts:
    """Upsert the researched platforms, touch the verified, retire the dead.

    One transaction, keyed on `source_url` throughout. Unlike the event ingest
    this one updates existing rows, which is what the unique index buys.
    """
    now = dt.datetime.now(dt.timezone.utc)
    stored = _by_source_url(session)
    claimed = _claimed_keys(payload)
    counts = {"new": 0, "updated": 0, "verified": 0, "retired": 0, "unmatched": 0}

    for record in payload["resources"]:
        url = record["source_url"]
        if claimed[url] != "resources":  # pragma: no cover - resources wins ARRAYS
            continue
        existing = stored.get(url)
        if existing is None:
            resource = Resource(first_seen_report_id=report.id, last_verified_at=now)
            for field in Resource.SCHEMA_FIELDS:
                setattr(resource, field, record[field])
            session.add(resource)
            stored[url] = resource
            counts["new"] += 1
        else:
            _apply_record(existing, record, now)
            counts["updated"] += 1

    for url in payload["verified_unchanged"]:
        if claimed[url] != "verified_unchanged":
            continue
        existing = stored.get(url)
        if existing is None:
            counts["unmatched"] += 1
            continue
        existing.last_verified_at = now
        counts["verified"] += 1

    for url in payload["retired"]:
        if claimed[url] != "retired":
            continue
        existing = stored.get(url)
        if existing is None:
            counts["unmatched"] += 1
            continue
        existing.active = False
        existing.last_verified_at = now
        counts["retired"] += 1

    # A survey that adds a platform is the moment the events already sitting in
    # the table can finally be pointed at it. Flush first: a Resource added this
    # transaction has no id until the INSERT runs, and an event cannot be linked
    # to a row that does not have one yet.
    session.flush()
    linked, _ = link_events(session)
    counts["linked"] = linked

    # A surveyed platform is a lead answered. Closed here rather than in the CLI
    # so it happens however the survey was aimed - `source --from-live`, or an
    # operator typing the channel out by hand months later.
    leads_mod.mark_surveyed(session, [r["source_url"] for r in payload["resources"]], now=now)

    result = Counts(**counts, conflicts=_conflicts(payload))

    report.new_count = result.new
    report.changed_count = result.updated
    report.verified_count = result.verified
    report.retired_count = result.retired
    report.unmatched_count = result.unmatched
    report.comment = payload["report"]["comment"]

    return result


def render_summary(counts: Counts) -> str:
    """The one line a `source` run logs beyond its report row."""
    parts = [
        f"new={counts.new}",
        f"updated={counts.updated}",
        f"verified={counts.verified}",
        f"retired={counts.retired}",
    ]
    if counts.unmatched:
        parts.append(f"unmatched={counts.unmatched}")
    if counts.conflicts:
        parts.append(f"conflicts={counts.conflicts}")
    if counts.linked:
        parts.append(f"events linked={counts.linked}")
    return "resources: " + " ".join(parts)
