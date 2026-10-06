"""Rules on the research payload that Python checks rather than a prompt asks for.

Run between `load_and_validate` and `ingest`, on the agent's payload only.
Each check drops or moves something and never adds data; each drop is one
line for the report comment.

- A new event starting outside the window is dropped.
- A new event without a `source_url` is dropped (the schema also requires it).
- A correction field equal to the stored value after normalisation is
  dropped, and a correction left with nothing moves to `verified_unchanged`.
- An id in both lists keeps its correction and loses its verification.

`research_merge.assemble` already makes the last two impossible; they stay as
a guard because they cost nothing. A no-op correction was never a database
write (`ingest._apply_changes` writes only values that differ): it costs a
wrong `changed_count` and a report line an operator has to read past.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier.models import Event
from wsnotifier.research_merge import same


def _ids(values: list[str]) -> list[uuid.UUID]:
    out = []
    for value in values:
        try:
            out.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    return out


def apply(
    session: Session, payload: dict[str, Any], window: tuple[dt.date, dt.date]
) -> tuple[dict[str, Any], list[str]]:
    """The payload with every check applied, and one line per thing dropped."""
    start, end = window
    dropped: list[str] = []

    new_events = []
    for record in payload["new_events"]:
        name = record.get("name")
        if not record.get("source_url"):
            dropped.append(f"new {name!r}: no source_url")
            continue
        try:
            day = dt.date.fromisoformat(record["start_date"])
        except (KeyError, TypeError, ValueError):
            dropped.append(f"new {name!r}: no readable start_date")
            continue
        if not start <= day <= end:
            dropped.append(f"new {name!r}: starts {day}, outside {start}..{end}")
            continue
        new_events.append(record)

    stored = {
        str(e.id): e
        for e in session.scalars(
            select(Event).where(Event.id.in_(_ids([r["id"] for r in payload["changed_events"]])))
        )
    }
    verified = list(payload["verified_unchanged"])
    changed = []
    for record in payload["changed_events"]:
        event = stored.get(str(record["id"]))
        if event is None:
            changed.append(record)  # `ingest` counts it as unmatched
            continue
        kept = {
            field: value
            for field, value in record.items()
            if field == "id" or not same(field, value, getattr(event, field, None))
        }
        noops = sorted(set(record) - set(kept))
        if noops:
            dropped.append(f"correction to {event.name!r}: no-op {', '.join(noops)}")
        if len(kept) > 1:
            changed.append(kept)
        elif record["id"] not in verified:
            verified.append(record["id"])

    corrected = {record["id"] for record in changed}
    both = [i for i in verified if i in corrected]
    if both:
        dropped.append(f"{len(both)} id(s) both corrected and verified; kept the correction")
        verified = [i for i in verified if i not in corrected]

    return (
        {**payload, "new_events": new_events, "changed_events": changed, "verified_unchanged": verified},
        dropped,
    )
