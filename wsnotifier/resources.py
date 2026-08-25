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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier.models import Report, Resource

#: The three arrays of the skill's output, in the order ingest applies them.
#: Order matters: a URL the agent put in two of them is resolved by the first
#: one that claims it, and a full record is a stronger claim than a bare URL.
ARRAYS = ("resources", "verified_unchanged", "retired")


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


def serialize_resource(resource: Resource) -> dict[str, Any]:
    """One known-resources entry: the schema fields plus `active`.

    No `id`. The resource contract is keyed on `source_url` from end to end -
    the agent never sees a uuid and never has to echo one back, which is one
    whole class of handoff error that cannot happen here.

    `active` is pipeline-owned and read-only to the skill. It is exported
    because a retired platform the skill cannot see is a platform it researches
    again next run.
    """
    record: dict[str, Any] = {field: getattr(resource, field) for field in Resource.SCHEMA_FIELDS}
    record["active"] = resource.active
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


def _by_source_url(session: Session) -> dict[str, Resource]:
    return {r.source_url: r for r in select_known_resources(session)}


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
    return "resources: " + " ".join(parts)
