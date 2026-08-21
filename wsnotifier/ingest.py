"""Write the validated payload into the database. One transaction, one report row."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from wsnotifier.models import Event, Report

DATE_FIELDS = ("start_date", "end_date", "registration_deadline")


@dataclass(frozen=True, slots=True)
class Counts:
    new: int
    changed: int
    verified: int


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
    path is worth building (docs/todo.md).

    New events are inserted as given - there is no deterministic dedup guard, so
    a match the agent misses becomes a duplicate row. The daily export is what
    prevents that.
    """
    new_events = payload["new_events"]
    for record in new_events:
        session.add(Event(**_to_event_kwargs(record), first_seen_report_id=report.id))

    counts = Counts(
        new=len(new_events),
        changed=len(payload["changed_events"]),
        verified=len(payload["verified_unchanged"]),
    )

    report.new_count = counts.new
    report.changed_count = counts.changed
    report.verified_count = counts.verified
    report.comment = payload["report"]["comment"]
    report.suggested_sources = payload["report"]["suggested_sources"]

    return counts
