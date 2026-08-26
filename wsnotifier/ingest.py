"""Write the validated payload into the database. One transaction, one report row."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from wsnotifier import resources as resources_mod
from wsnotifier.models import Event, Report

DATE_FIELDS = ("start_date", "end_date", "registration_deadline")


@dataclass(frozen=True, slots=True)
class Counts:
    new: int
    changed: int
    verified: int
    #: Events now pointing at the platform they were found on. Deterministic
    #: work, not the agent's - see wsnotifier/resources.py:link_events.
    linked: int = 0
    #: Events with no platform row to point at. Expected to be large while the
    #: resources table is young; it is what a targeted `wsnotifier source` run
    #: exists to shrink.
    unlinked: int = 0


def _to_event_kwargs(record: dict[str, Any]) -> dict[str, Any]:
    """Schema field names are column names, so this is a copy plus date parsing."""
    kwargs = {field: record[field] for field in Event.SCHEMA_FIELDS}
    for field in DATE_FIELDS:
        value = kwargs[field]
        if isinstance(value, str):
            kwargs[field] = dt.date.fromisoformat(value)
    return kwargs


def ingest(session: Session, payload: dict[str, Any], report: Report) -> Counts:
    """Insert new_events and fold the rest of the payload onto the report row.

    `changed_events` and `verified_unchanged` are counted and otherwise ignored:
    no rows are updated, no timestamps stamped. Those counts are the only trace
    that the compare-against-known pass ran, and the signal for when the update
    path is worth building.

    New events are inserted as given - there is no deterministic dedup guard, so
    a match the agent misses becomes a duplicate row. The daily export is what
    prevents that.
    """
    new_events = payload["new_events"]
    for record in new_events:
        session.add(Event(**_to_event_kwargs(record), first_seen_report_id=report.id))

    # Point the new rows at the platform they came from, so the livestream check
    # can reach that platform's stream_* knowledge. Deterministic URL matching -
    # the research skill is never told the resources table exists. Flush first:
    # an Event added above has no id yet, and `link_events` queries.
    session.flush()
    linked, unlinked = resources_mod.link_events(session)

    counts = Counts(
        new=len(new_events),
        changed=len(payload["changed_events"]),
        verified=len(payload["verified_unchanged"]),
        linked=linked,
        unlinked=unlinked,
    )

    report.new_count = counts.new
    report.changed_count = counts.changed
    report.verified_count = counts.verified
    report.comment = payload["report"]["comment"]
    report.suggested_sources = payload["report"]["suggested_sources"]

    return counts
