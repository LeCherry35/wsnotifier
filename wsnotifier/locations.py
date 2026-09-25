"""Where competitions are held, matched deterministically into `locations`.

"The same place" is equal venue, city, country and club `name`, ignoring case
and outer whitespace - exactly `uq_locations_place`. A place not stored yet is
inserted. No judgement, so no agent.

Every flush that inserts an event places it (`assign_new_events`, via the
`before_flush` hook in models.py); every ingest re-points events a correction
moved (`link_locations`). A start-list team becomes a rider's club only when it
names exactly one stored place in the rider's country (`club_for`).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from wsnotifier import countries
from wsnotifier.models import Event, Location

#: Where `find_or_create` keeps the rows it has handed out in this session, so
#: twenty events at one venue in one ingest - or in one flush, before any of
#: them is in the database - make one row.
_CACHE = "wsnotifier.locations"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _clean(value: Any) -> str | None:
    """Trimmed, and None for empty - what the index's `btrim`/`coalesce` see."""
    text = str(value).strip() if value is not None else ""
    return text or None


def place_key(
    country: Any, city: Any, venue: Any, name: Any = None
) -> tuple[str, str, str, str]:
    """What `uq_locations_place` compares, computed in Python."""
    return tuple(  # type: ignore[return-value]
        (_clean(value) or "").lower() for value in (country, city, venue, name)
    )


def _key_of(location: Location) -> tuple[str, str, str, str]:
    return place_key(location.country, location.city, location.venue, location.name)


def find_or_create(
    session: Session,
    *,
    country: Any,
    city: Any = None,
    venue: Any = None,
    name: Any = None,
    report_id: int | None = None,
    now: dt.datetime | None = None,
) -> tuple[Location, bool]:
    """The stored row for this place, inserting it if there is none.

    Returns (row, created). A hit bumps `last_seen_at`. Filters on the unique
    index's own expressions, so a match here is what Postgres would refuse twice.
    """
    now = now or _now()
    country, city, venue, name = (_clean(v) for v in (country, city, venue, name))
    if country is None:
        raise ValueError("a location needs a country")

    key = place_key(country, city, venue, name)
    cache: dict = session.info.setdefault(_CACHE, {})
    location = cache.get(key)

    if location is None:
        with session.no_autoflush:
            location = session.scalars(
                select(Location).where(
                    func.lower(func.btrim(Location.country)) == key[0],
                    func.lower(func.coalesce(func.btrim(Location.city), "")) == key[1],
                    func.lower(func.coalesce(func.btrim(Location.venue), "")) == key[2],
                    func.lower(func.coalesce(func.btrim(Location.name), "")) == key[3],
                )
            ).first()

    created = False
    if location is None:
        location = Location(
            country=country,
            city=city,
            venue=venue,
            name=name,
            country_code=countries.iso2(country),
            first_seen_report_id=report_id,
            last_seen_at=now,
        )
        session.add(location)
        created = True
    else:
        location.last_seen_at = now

    cache[key] = location
    return location, created


def _matches(event: Event, location: Location | None) -> bool:
    return location is not None and _key_of(location) == place_key(
        event.country, event.city, event.venue, location.name
    )


def assign_new_events(session: Session) -> int:
    """Point every event pending insert, and still unplaced, at its location.

    Called from the `before_flush` hook, so it runs for ingest, `iwwf-research`,
    tests and a hand-added row alike. Returns how many it placed.
    """
    placed = 0
    for obj in list(session.new):
        if not isinstance(obj, Event):
            continue
        if obj.location_id is not None or obj.location is not None:
            continue
        obj.location, _ = find_or_create(
            session,
            country=obj.country,
            city=obj.city,
            venue=obj.venue,
            report_id=obj.first_seen_report_id,
        )
        placed += 1
    return placed


def link_locations(
    session: Session, *, report_id: int | None = None, now: dt.datetime | None = None
) -> tuple[int, int]:
    """Re-point every event whose place no longer matches its location.

    Returns (re-pointed, created). The old row is kept: a rider's club may
    point at it. A row's club `name` is ignored in the comparison, so naming a
    place as a club does not move its events off it.
    """
    now = now or _now()
    linked = created_count = 0
    with session.no_autoflush:
        rows = session.execute(
            select(Event, Location).join(Location, Event.location_id == Location.id)
        ).all()
    for event, location in rows:
        if _matches(event, location):
            continue
        location_new, created = find_or_create(
            session,
            country=event.country,
            city=event.city,
            venue=event.venue,
            report_id=report_id,
            now=now,
        )
        event.location = location_new
        linked += 1
        created_count += created

    fill_country_codes(session)
    return linked, created_count


def fill_country_codes(session: Session) -> None:
    """Set `country_code` where it is null - new rows, and every row the
    migration backfilled in SQL, which cannot call pycountry."""
    for location in session.scalars(
        select(Location).where(Location.country_code.is_(None))
    ):
        location.country_code = countries.iso2(location.country)


def club_for(session: Session, team: Any, ioc_country: Any) -> Location | None:
    """The stored place a start-list team names, in the rider's country.

    Matches a row's club `name` or `venue`, ignoring case and outer whitespace.
    Only a single match counts: guessing between two would attach a rider to
    the wrong club for good.
    """
    team = _clean(team)
    iso = countries.ioc_iso2(ioc_country)
    if team is None or iso is None:
        return None
    wanted = team.lower()
    with session.no_autoflush:
        found = list(
            session.scalars(
                select(Location).where(
                    Location.country_code == iso,
                    or_(
                        func.lower(func.btrim(Location.name)) == wanted,
                        func.lower(func.btrim(Location.venue)) == wanted,
                    ),
                )
            )
        )
    return found[0] if len(found) == 1 else None
