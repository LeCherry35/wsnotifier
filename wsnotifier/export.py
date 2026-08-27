"""Export the known-events file the agent diffs against.

This step carries the whole no-duplicates property of the build: with no
deterministic dedup guard, a missing or truncated known-events file means the
agent re-emits everything as new. A failure here is fatal, never "run with an
empty known set".
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Any

from sqlalchemy import Date, cast, func, select
from sqlalchemy.orm import Session

from wsnotifier.models import Event


def _jsonable(value: Any) -> Any:
    if isinstance(value, dt.time):
        # dt.time is not a dt.date, so it needs its own branch - and "09:00"
        # rather than "09:00:00", which is what the schema's HH:MM pattern
        # accepts and what the source printed in the first place.
        return value.isoformat("minutes")
    if isinstance(value, dt.date):
        return value.isoformat()
    return value


def serialize_event(event: Event) -> dict[str, Any]:
    """One known-events entry: the id as a string plus the schema fields."""
    record: dict[str, Any] = {"id": str(event.id)}
    for field in Event.SCHEMA_FIELDS:
        record[field] = _jsonable(getattr(event, field))
    return record


def select_known_events(session: Session) -> list[Event]:
    """Every event that has not already happened, in UTC.

    Deliberately *not* filtered by the lookahead window (docs/commands.md):
    the window scopes discovery, but a known event whose date shifts beyond it
    must still be re-matched, or it is re-emitted as new forever.
    """
    today_utc = cast(func.timezone("utc", func.now()), Date)
    stmt = (
        select(Event)
        .where(Event.start_date >= today_utc)
        .order_by(Event.start_date, Event.name)
    )
    return list(session.scalars(stmt))


def export_known_events(session: Session, path: Path) -> int:
    """Write the known-events JSON array. Returns the number of events."""
    records = [serialize_event(event) for event in select_known_events(session)]
    payload = json.dumps(records, ensure_ascii=False, indent=2) + "\n"

    # Write-then-replace: the agent never sees a half-written file, and a crash
    # mid-write leaves the previous run's file intact rather than truncated.
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)
    return len(records)
