"""Riders and podiums of finished events that no scraper covers, found by an agent.

`select_pending` picks the events, `export` writes them with their platform's
notes (`resources.results_url_notes`, ...), the `wakesurf-results-research`
skill finds the results, and `ingest` records them through
`athletes.record_results` with `source='agent'`. Docs: docs/results.md.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pycountry
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wsnotifier import athletes, countries, iwwfea
from wsnotifier import locations as locations_mod
from wsnotifier.models import Event, Resource

#: Days after the last day before results are looked for, and the last day
#: they are looked for without `--force`.
MIN_DAYS = 2
MAX_DAYS = 30

#: Platforms with their own scraper; their events never reach the agent.
SCRAPER_HOSTS = frozenset({"thecwsa.org"})


def _host(url: str | None) -> str:
    host = urlsplit(url or "").hostname or ""
    return host.removeprefix("www.")


def _scraped(event: Event, resource: Resource | None) -> bool:
    urls = [event.source_url]
    if resource is not None:
        urls += [resource.source_url, resource.homepage_url]
    return any(_host(u) in SCRAPER_HOSTS for u in urls if u)


def select_pending(
    session: Session,
    today: dt.date,
    *,
    event_ids: list[uuid.UUID] | None = None,
    force: bool = False,
) -> list[Event]:
    """Finished events with no recorded results and no scraper.

    Named events are taken as asked (`force` also re-records them); otherwise
    events whose last day is `MIN_DAYS`..`MAX_DAYS` ago (no upper bound with
    `force`). IWWF-coded events are included once they are old enough: a
    missing IWWF start list (26GRE013) is exactly what the agent is for.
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
            last <= today - dt.timedelta(days=MIN_DAYS),
        )
        if not force:
            query = query.where(last >= today - dt.timedelta(days=MAX_DAYS))
    events = list(session.scalars(query.order_by(last)))
    return [e for e in events if not _scraped(e, _resource(session, e))]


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


def _entrants(rows: list[dict]) -> list[iwwfea.Entrant]:
    return [
        iwwfea.Entrant(
            name=r["name"],
            country=r["country"],
            division=r["division"],
            club=r.get("club") or "",
            birth_year=r.get("birth_year"),
            gender=r.get("gender"),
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
        except Exception as exc:  # noqa: BLE001 - one event must not cost the rest
            out.failed.append(f"{event.name}: {exc!r}")
            continue
        if recorded is not None:
            out.recorded.append(event)
            out.riders += recorded.riders
            out.medals += recorded.medals
    return out
