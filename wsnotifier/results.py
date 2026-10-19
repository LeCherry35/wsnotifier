"""Riders and podiums of finished events that no scraper covers, found by an agent.

`select_pending` picks the events, `export` writes them with their platform's
notes (`resources.results_url_notes`, ...), one lane per event finds its
results (a `results_lane` job on agent-web), `assemble` turns the lanes' findings into the output, and `ingest`
records it through `athletes.record_results` with `source='agent'`.
Docs: docs/results.md.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pycountry
from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wsnotifier import athletes, countries, cwsa, iwwfea
from wsnotifier import locations as locations_mod
from wsnotifier.agents import load_schema
from wsnotifier.models import Event, Resource

#: Days after the last day before results are looked for, and the last day
#: they are looked for without `--force`.
MIN_DAYS = 2
MAX_DAYS = 30

def select_pending(
    session: Session,
    today: dt.date,
    *,
    event_ids: list[uuid.UUID] | None = None,
    force: bool = False,
) -> list[Event]:
    """Finished events with no recorded results that are not CWSA's (its scraper's).

    Named events are taken as asked (`force` also re-records them); otherwise
    events whose last day is `MIN_DAYS`..`MAX_DAYS` ago (no upper bound with
    `force`), and never IWWF-coded ones: iwwfed-ea.net is read for those, and
    a gap there is an alert, not an agent run.
    """
    last = func.coalesce(Event.end_date, Event.start_date)
    query = select(Event).where(Event.cancelled.is_(False), last.is_not(None))
    if event_ids:
        query = query.where(Event.id.in_(event_ids))
        if not force:
            query = query.where(Event.results_source.is_(None))
    else:
        query = query.where(
            Event.results_source.is_(None),
            func.coalesce(func.btrim(Event.iwwf_ea_code), "") == "",
            last <= today - dt.timedelta(days=MIN_DAYS),
        )
        if not force:
            query = query.where(last >= today - dt.timedelta(days=MAX_DAYS))
    cwsa_ids = cwsa.resource_ids(session)
    return [
        e for e in session.scalars(query.order_by(last)) if not cwsa.looks_cwsa(e, cwsa_ids)
    ]


def _resource(session: Session, event: Event) -> Resource | None:
    return session.get(Resource, event.resource_id) if event.resource_id else None


def export_entry(session: Session, event: Event) -> dict[str, Any]:
    """One event as the skill reads it: what it is, and where its platform files results."""
    resource = _resource(session, event)
    code = (event.iwwf_ea_code or "").strip()
    return {
        "id": str(event.id),
        "name": event.name,
        "name_en": event.name_en,
        "start_date": event.start_date.isoformat() if event.start_date else None,
        "end_date": event.end_date.isoformat() if event.end_date else None,
        "country": event.country,
        "city": event.city,
        "venue": event.venue,
        "organizer": event.organizer,
        "source_url": event.source_url,
        "participants_url": event.participants_url
        or (iwwfea.startlist_url(code) if code else None),
        "podiums_known": event.iwwf_ea_podiums,
        "platform": None
        if resource is None
        else {
            "name": resource.name,
            "source_url": resource.source_url,
            "results_url_notes": resource.results_url_notes,
            "athletes_url_notes": resource.athletes_url_notes,
            "participants_url_notes": resource.participants_url_notes,
            "access_notes": resource.access_notes,
        },
    }


def export(session: Session, events: list[Event], path: Path) -> int:
    payload = [export_entry(session, e) for e in events]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(payload)


def read_findings(directory: Path) -> tuple[list[dict], list[str]]:
    """The lane files in `directory` that match the lane schema, and why the rest do not."""
    validator = Draft202012Validator(load_schema("results_lane"), format_checker=FormatChecker())
    found: list[dict] = []
    problems: list[str] = []
    for path in sorted(directory.glob("*.json")):
        try:
            lane = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{path.name}: unreadable ({exc})")
            continue
        error = next(iter(validator.iter_errors(lane)), None)
        if error is not None:
            problems.append(f"{path.name}: invalid ({error.message[:200]})")
        else:
            found.append(lane)
    return found, problems


def _url(url: str) -> str:
    return url.strip().rstrip("/")


def assemble(
    events: list[dict], lanes: list[dict], failed: dict[str, str] | None = None
) -> dict[str, Any]:
    """The results output from the lanes' findings: every event once, in `results`
    or `not_found`.

    A lane counts as found only with a result whose evidence it loaded
    (`pages_checked`). An event with no lane goes to `not_found` with the
    reason from `failed`, if any. Lanes for ids not exported are left out
    and named in the comment.
    """
    failed = failed or {}
    by_id: dict[str, dict] = {}
    for lane in lanes:
        by_id.setdefault(lane["event_id"], lane)
    results: list[dict] = []
    not_found: list[dict] = []
    lines: list[str] = []
    for event in events:
        event_id, lane = event["id"], by_id.pop(event["id"], None)
        if lane is None:
            note = f"lane failed: {failed.get(event_id, 'no findings')}"
        else:
            note = lane["note"]
            result = lane["result"]
            if lane["status"] == "found" and result is not None:
                checked = {_url(url) for url in lane["pages_checked"]}
                unloaded = [e["url"] for e in result["evidence"] if _url(e["url"]) not in checked]
                if not unloaded:
                    results.append({**result, "event_id": event_id})
                    lines.append(f"{event['name']}: found. {note}")
                    continue
                note = f"evidence not in pages_checked: {', '.join(unloaded)}"
            elif lane["status"] == "found":
                note = f"found without a result. {note}"
        not_found.append({"event_id": event_id, "note": note[:300]})
        lines.append(f"{event['name']}: not found. {note}")
    lines += [f"stray lane for {event_id}, not exported" for event_id in by_id]
    return {"results": results, "not_found": not_found, "report": {"comment": "\n".join(lines)}}


def _entrants(rows: list[dict]) -> list[iwwfea.Entrant]:
    return [
        iwwfea.Entrant(
            name=r["name"],
            country=r.get("country"),
            division=r["division"],
            club=r.get("club") or "",
            birth_year=r.get("birth_year"),
            gender=r.get("gender"),
            printed=r.get("name_printed"),
        )
        for r in rows
    ]


def _country_name(ioc: str, event: Event) -> str | None:
    """The country as `locations.country` spells it: the event's own name when
    it is the same country, else pycountry's."""
    iso = countries.ioc_iso2(ioc)
    if iso is None:
        return None
    if countries.iso2(event.country) == iso:
        return event.country
    found = pycountry.countries.get(alpha_2=iso)
    return found.name if found else None


def _clubs(session: Session, event: Event, rows: list[dict]) -> int:
    """A club place for every entrant whose page stated the club's city.

    Without a city the club stays a team string; `dedupe` links teams to places.
    """
    created = 0
    for row in rows:
        club, city = row.get("club"), row.get("club_city")
        country = _country_name(row["country"], event)
        if club and city and country:
            _, new = locations_mod.find_or_create(
                session, country=country, city=city, name=club
            )
            created += new
    return created


@dataclass
class Ingested:
    recorded: list[Event] = field(default_factory=list)
    riders: int = 0
    medals: int = 0
    clubs: int = 0
    unknown: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    #: Events not stored because a rider name was not a name, or fit two
    #: namesakes; also in `failed`.
    refused: list[athletes.RefusedRiders] = field(default_factory=list)
    #: Recorded events whose participants and results disagree: (event name,
    #: `Recorded.gaps` lines). Stored all the same; alerted.
    mismatched: list[tuple[str, list[str]]] = field(default_factory=list)
    #: (event name, `Recorded.namesakes` lines). Stored all the same; alerted.
    namesakes: list[tuple[str, list[str]]] = field(default_factory=list)


def ingest(session: Session, payload: dict, *, allowed: set[str] | None = None) -> Ingested:
    """Record every found event, each in its own savepoint.

    `allowed` limits ingest to the exported ids, so a stray id is reported
    rather than written.
    """
    out = Ingested()
    for result in payload["results"]:
        event_id = result["event_id"]
        event = session.get(Event, uuid.UUID(event_id))
        if event is None or (allowed is not None and event_id not in allowed):
            out.unknown.append(event_id)
            continue
        try:
            with session.begin_nested():
                out.clubs += _clubs(session, event, result["entrants"])
                recorded = athletes.record_results(
                    session,
                    event,
                    entrants=_entrants(result["entrants"]),
                    podiums=result["podiums"],
                    source="agent",
                )
                event.results_url = result["results_url"]
        except athletes.RefusedRiders as exc:
            out.refused.append(exc)
            out.failed.append(str(exc))
            continue
        except Exception as exc:  # noqa: BLE001 - one event must not cost the rest
            out.failed.append(f"{event.name}: {exc!r}")
            continue
        if recorded is not None:
            gaps = recorded.gaps(result.get("listed"))
            if gaps:
                out.mismatched.append((event.name, gaps))
            if recorded.namesakes:
                out.namesakes.append((event.name, list(recorded.namesakes)))
            out.recorded.append(event)
            out.riders += recorded.riders
            out.medals += recorded.medals
    return out
