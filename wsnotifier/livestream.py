"""The day-of livestream check: export today's events, verify the agent's answer.

The second pipeline, and a read-only one. It exports the competitions running
today, hands them to the `wakesurf-livestream-check` skill, and prints what came
back. Nothing here writes to the database - see `docs/livestream.md`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from sqlalchemy import Date, cast, func, select
from sqlalchemy.orm import Session

from wsnotifier import iwwf
from wsnotifier.export import serialize_event
from wsnotifier.models import Event
from wsnotifier.validate import ValidationFailed, load_and_validate

#: Ordered worst-news-last, which is also the order the summary groups them in.
STREAM_STATUSES = ("confirmed", "scheduled", "likely", "none_found", "unreachable")

#: Roughly a third of stored events point their source_url here, and the agent
#: cannot read any of them: Cloudflare serves 403 to WebFetch on every path.
#: See wsnotifier/iwwf.py - the pipeline fetches these pages the same way it
#: fetches the calendar, and hands over the text.
IWWF_HOST = "ems.iwwf.sport"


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
        .where(Event.start_date <= today_utc)
        .where(func.coalesce(Event.end_date, Event.start_date) >= today_utc)
        .order_by(Event.start_date, Event.name)
    )
    return list(session.scalars(stmt))


def build_todays_records(session: Session) -> list[dict[str, Any]]:
    """Today's events as the skill receives them.

    The known-events shape - id plus the schema fields - so the skill reads a
    format it already knows, plus `source_text` (see attach_source_text).
    """
    records = [serialize_event(event) for event in select_todays_events(session)]
    for record in records:
        record["source_text"] = None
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

    Transport only, exactly as the research pipeline's IWWF prefetch is: the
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


def write_todays_events(path: Path, records: list[dict[str, Any]]) -> int:
    """Write the today's-events JSON array. Returns the number of events."""
    payload = json.dumps(records, ensure_ascii=False, indent=2) + "\n"

    # Write-then-replace, as in export.py: the agent never sees a half-written
    # file, and a crash mid-write leaves the previous file intact.
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)
    return len(records)


def export_todays_events(
    session: Session, path: Path, *, with_source_text: bool = True
) -> tuple[int, int, int]:
    """Build, fetch what the agent cannot, write. Returns (events, fetched, failed)."""
    records = build_todays_records(session)
    attempted = failed = 0
    if with_source_text:
        attempted, failed = attach_source_text(records)
    return write_todays_events(path, records), attempted, failed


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


def load_and_verify(output_path: Path, schema_path: Path, events_path: Path) -> dict[str, Any]:
    """Schema-validate the agent's output, then cross-check it against the input."""
    payload = load_and_validate(output_path, schema_path)
    errors = id_errors(payload, events_path)
    if errors:
        raise ValidationFailed(output_path, errors)
    return payload


def _best_link(item: dict[str, Any]) -> dict[str, Any] | None:
    """The link worth putting on the summary line: a stream if there is one."""
    for kind in ("event_stream", "channel", "announcement"):
        for link in item["links"]:
            if link["kind"] == kind:
                return link
    return None


def render_summary(payload: dict[str, Any], today: dt.date | None = None) -> str:
    """The run's answer, for the cron log. This is the pipeline's whole output."""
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
        lines.append(f"  [{item['stream_status']}] {item['name']}")
        link = _best_link(item)
        if link is not None:
            label = f" — {link['label']}" if link["label"] else ""
            starts = f" (starts {link['starts_at']})" if link["starts_at"] else ""
            lines.append(f"      {link['kind']}: {link['url']}{label}{starts}")
        if item["stored_url_status"] == "dead":
            lines.append("      stored livestream_url is dead")
        if item["note"]:
            lines.append(f"      note: {item['note']}")

    comment = payload["report"]["comment"]
    if comment:
        lines.extend(["", "agent comment:", f"  {comment}"])
    return "\n".join(lines)
