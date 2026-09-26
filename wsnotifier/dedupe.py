"""Duplicate riders and places: found here, judged by a skill, merged here.

`candidates` pairs rows that might be one rider or one place, and start-list
teams that might be a stored club. The wakesurf-dedupe skill answers `same`
true or false per pair and nothing else. `apply` does the rest: which row to
keep, the merge, the losing spellings into `aliases`, and a "no" into
`not_duplicates` so the pair is not asked about again. `merge_*` and
`add_*_alias` are also the manual `wsnotifier merge` / `wsnotifier alias`.
"""

from __future__ import annotations

import datetime as dt
import difflib
import re
import unicodedata
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from wsnotifier import athletes, countries
from wsnotifier import locations as locations_mod
from wsnotifier.models import Event, Location, Medal, NotDuplicate, Sportsman

#: Lowest `difflib` ratio at which two name tokens count as one spelled two
#: ways: Hrytsutenko / Hryttsutenko is 0.96, Oleksandr / Volodymyr far below.
TOKEN_RATIO = 0.85
#: Shorter tokens match too easily to mean anything.
MIN_TOKEN = 4


class AliasError(ValueError):
    """The alias already names another row."""


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _tokens(name: str) -> list[str]:
    """Letters only, accents off, lowercase: `Sereda Vasyl'` → sereda, vasyl."""
    ascii_ = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return [t for t in re.findall(r"[a-z]+", ascii_.lower()) if len(t) >= MIN_TOKEN]


def _alike(a: str, b: str) -> bool:
    return any(
        difflib.SequenceMatcher(None, x, y).ratio() >= TOKEN_RATIO
        for x in _tokens(a)
        for y in _tokens(b)
    )


def _pair(kind: str, a: Any, b: Any) -> tuple[str, str, str]:
    left, right = sorted((str(a), str(b)))
    return kind, left, right


def team_key(team: str, country: str) -> str:
    """How an unresolved team is named in `not_duplicates`."""
    return f"team:{country.upper()}:{' '.join(team.split()).lower()}"


# --- candidates --------------------------------------------------------------
def _rider(session: Session, rider: Sportsman) -> dict:
    medals = session.execute(
        select(Event.name, Event.start_date, Medal.division, Medal.rank)
        .join(Event, Event.id == Medal.event_id)
        .where(Medal.sportsman_id == rider.id)
        .order_by(Event.start_date)
    ).all()
    seen = [
        session.get(Event, i)
        for i in (rider.first_seen_event_id, rider.last_seen_event_id)
        if i is not None
    ]
    return {
        "id": rider.id,
        "name": rider.name,
        "aliases": rider.aliases,
        "country": rider.country,
        "birth_year": rider.birth_year,
        "gender": rider.gender,
        "teams": rider.teams,
        "seen_at": sorted({f"{e.name} ({e.start_date})" for e in seen if e}),
        "medals": [f"{r.rank} {r.division}, {r.name} ({r.start_date})" for r in medals],
    }


def _place(session: Session, location: Location) -> dict:
    events = session.execute(
        select(Event.name, Event.start_date)
        .where(Event.location_id == location.id)
        .order_by(Event.start_date)
    ).all()
    return {
        "id": str(location.id),
        "name": location.name,
        "venue": location.venue,
        "city": location.city,
        "country": location.country,
        "aliases": location.aliases,
        "events": [f"{e.name} ({e.start_date})" for e in events],
    }


def candidates(session: Session) -> list[dict]:
    """Every pair worth asking about, numbered `c1`…, evidence attached."""
    locations_mod.fill_country_codes(session)
    judged = {
        (n.kind, n.left_id, n.right_id) for n in session.scalars(select(NotDuplicate))
    }
    found: list[dict] = []

    def add(kind: str, pair: tuple[str, str, str], **body: Any) -> None:
        if pair not in judged:
            found.append({"id": f"c{len(found) + 1}", "kind": kind, **body})

    riders = list(session.scalars(select(Sportsman).order_by(Sportsman.id)))
    by_country: dict[str, list[Sportsman]] = defaultdict(list)
    for rider in riders:
        by_country[rider.country].append(rider)
    def rider_pair(a: Sportsman, b: Sportsman) -> None:
        if a.birth_year and b.birth_year and a.birth_year != b.birth_year:
            return
        if a.gender and b.gender and a.gender != b.gender:
            return
        add("rider", _pair("sportsman", a.id, b.id), a=_rider(session, a), b=_rider(session, b))

    for group in by_country.values():
        for i, a in enumerate(group):
            for b in group[i + 1 :]:
                if _alike(a.name, b.name):
                    rider_pair(a, b)
    # One rider under two flags (a federation's list and another circuit):
    # only the same words, in any order, since nothing else ties them.
    by_key: dict[tuple[str, ...], dict[int, Sportsman]] = defaultdict(dict)
    for rider in riders:
        for name in (rider.name, *(rider.aliases or [])):
            if key := athletes.name_key(name):
                by_key[key][rider.id] = rider
    paired: set[tuple[int, int]] = set()
    for group in by_key.values():
        same_key = list(group.values())
        for i, a in enumerate(same_key):
            for b in same_key[i + 1 :]:
                if a.country != b.country and (a.id, b.id) not in paired:
                    paired.add((a.id, b.id))
                    rider_pair(a, b)

    places = list(session.scalars(select(Location).order_by(Location.first_seen_at)))
    by_code: dict[str, list[Location]] = defaultdict(list)
    for place in places:
        by_code[place.country_code or place.country.strip().lower()].append(place)
    for group in by_code.values():
        for i, a in enumerate(group):
            for b in group[i + 1 :]:
                add(
                    "place",
                    _pair("location", a.id, b.id),
                    a=_place(session, a),
                    b=_place(session, b),
                )

    teams: dict[tuple[str, str], dict] = {}
    for rider in riders:
        for team in rider.teams or []:
            if locations_mod.club_for(session, team, rider.country) is not None:
                continue
            key = (" ".join(team.split()).lower(), rider.country)
            entry = teams.setdefault(key, {"team": team, "country": rider.country, "riders": 0})
            entry["riders"] += 1
    for (_, ioc), entry in sorted(teams.items()):
        iso = countries.ioc_iso2(ioc)
        for place in by_code.get(iso or "", []):
            add(
                "team",
                _pair("location", team_key(entry["team"], ioc), place.id),
                team=entry["team"],
                country=ioc,
                riders=entry["riders"],
                place=_place(session, place),
            )
    return found


# --- aliases -----------------------------------------------------------------
def _append(aliases: list[str] | None, value: Any, own: set[str]) -> list[str]:
    """`aliases` plus `value`, unless it is blank or already spelled there."""
    text = " ".join(str(value or "").split())
    have = own | {a.lower() for a in aliases or []}
    return [*(aliases or []), text] if text and text.lower() not in have else list(aliases or [])


def add_sportsman_alias(session: Session, rider: Sportsman, alias: str) -> bool:
    """Another spelling of this rider. False if it was already there."""
    other = athletes._find(session, alias, rider.country)
    if other is not None and other.id != rider.id:
        raise AliasError(f"{alias!r} already names rider {other.id} ({other.name})")
    before = list(rider.aliases or [])
    rider.aliases = _append(before, alias, {rider.name.lower()})
    return rider.aliases != before


def add_location_alias(session: Session, location: Location, alias: str) -> bool:
    """Another spelling of this place. False if it was already there.

    Refused when it is another place's club or venue in the same country; a
    city is shared by many places and is not checked.
    """
    wanted = " ".join(alias.split()).lower()
    clash = session.scalars(
        select(Location).where(
            Location.id != location.id,
            func.lower(func.btrim(Location.country)) == location.country.strip().lower(),
            (func.lower(func.btrim(Location.name)) == wanted)
            | (func.lower(func.btrim(Location.venue)) == wanted),
        )
    ).first()
    if clash is not None:
        raise AliasError(f"{alias!r} already names {clash.name or clash.venue} ({clash.id})")
    before = list(location.aliases or [])
    location.aliases = _append(before, alias, locations_mod.names_of(location))
    return location.aliases != before


# --- merges ------------------------------------------------------------------
def merge_sportsmen(
    session: Session, keep: Sportsman, dup: Sportsman, now: dt.datetime | None = None
) -> None:
    """Fold `dup` into `keep` and delete it. `dup`'s spellings become aliases."""
    if keep.id == dup.id:
        raise ValueError("a rider cannot be merged into itself")
    now = now or _now()
    held = set(
        session.execute(
            select(Medal.event_id, Medal.division).where(Medal.sportsman_id == keep.id)
        ).all()
    )
    for medal in session.scalars(select(Medal).where(Medal.sportsman_id == dup.id)):
        if (medal.event_id, medal.division) in held:
            session.delete(medal)
        else:
            medal.sportsman_id = keep.id

    own = {keep.name.lower()}
    for value in (dup.name, *(dup.aliases or [])):
        keep.aliases = _append(keep.aliases, value, own)
    for team in dup.teams or []:
        keep.teams = _append(keep.teams, team, set())
    keep.birth_year = keep.birth_year or dup.birth_year
    keep.gender = keep.gender or dup.gender
    keep.club_id = keep.club_id or dup.club_id

    first = [
        session.get(Event, i)
        for i in (keep.first_seen_event_id, dup.first_seen_event_id)
        if i is not None
    ]
    if any(first):
        keep.first_seen_event_id = min(filter(None, first), key=lambda e: e.start_date).id
    if dup.last_seen_at > keep.last_seen_at:
        keep.last_seen_at = dup.last_seen_at
        keep.last_seen_event_id = dup.last_seen_event_id or keep.last_seen_event_id
    keep.updated_at = now

    session.flush()
    session.delete(dup)
    session.flush()


def merge_locations(session: Session, keep: Location, dup: Location) -> None:
    """Fold `dup` into `keep` and delete it. `dup`'s names become aliases."""
    if keep.id == dup.id:
        raise ValueError("a place cannot be merged into itself")
    if keep.country.strip().lower() != dup.country.strip().lower():
        raise ValueError(f"{keep.country} and {dup.country} are different countries")
    session.execute(
        update(Event).where(Event.location_id == dup.id).values(location_id=keep.id)
    )
    session.execute(
        update(Sportsman).where(Sportsman.club_id == dup.id).values(club_id=keep.id)
    )
    for value in (dup.name, dup.venue, dup.city, *(dup.aliases or [])):
        keep.aliases = _append(keep.aliases, value, locations_mod.names_of(keep))
    if dup.last_seen_at > keep.last_seen_at:
        keep.last_seen_at = dup.last_seen_at
    # `find_or_create` may still hold `dup` for this session.
    session.info.pop(locations_mod._CACHE, None)
    session.flush()
    session.expire_all()
    session.delete(session.get(Location, dup.id))
    session.flush()


def _medal_count(session: Session, rider: Sportsman) -> int:
    return session.scalar(
        select(func.count()).select_from(Medal).where(Medal.sportsman_id == rider.id)
    )


def _event_count(session: Session, location: Location) -> int:
    return session.scalar(
        select(func.count()).select_from(Event).where(Event.location_id == location.id)
    )


def keep_rider(session: Session, a: Sportsman, b: Sportsman) -> tuple[Sportsman, Sportsman]:
    """(keep, dup): more medals wins, then the older row."""
    ranked = sorted((a, b), key=lambda r: (-_medal_count(session, r), r.id))
    return ranked[0], ranked[1]


def keep_place(session: Session, a: Location, b: Location) -> tuple[Location, Location]:
    """(keep, dup): more events wins, then the older row."""
    ranked = sorted((a, b), key=lambda p: (-_event_count(session, p), p.first_seen_at))
    return ranked[0], ranked[1]


# --- apply -------------------------------------------------------------------
@dataclass
class Applied:
    riders_merged: int = 0
    places_merged: int = 0
    aliases: int = 0
    distinct: int = 0
    clubs_linked: int = 0
    skipped: list[str] = field(default_factory=list)


def describe(candidate: dict) -> str:
    """One line for the log."""
    kind = candidate["kind"]
    if kind == "rider":
        a, b = candidate["a"], candidate["b"]
        if a["country"] != b["country"]:
            return (
                f"rider {a['name']} ({a['birth_year']}, {a['country']})"
                f" ~ {b['name']} ({b['birth_year']}, {b['country']})"
            )
        return f"rider {a['name']} ({a['birth_year']}) ~ {b['name']} ({b['birth_year']}) {a['country']}"
    if kind == "place":
        a, b = candidate["a"], candidate["b"]
        return f"place {a['venue']}, {a['city']} ~ {b['venue']}, {b['city']} ({a['country']})"
    return f"team {candidate['team']} ({candidate['country']}) ~ {candidate['place']['venue']}"


def _distinct(session: Session, candidate: dict) -> None:
    kind = candidate["kind"]
    if kind == "rider":
        pair = _pair("sportsman", candidate["a"]["id"], candidate["b"]["id"])
    elif kind == "place":
        pair = _pair("location", candidate["a"]["id"], candidate["b"]["id"])
    else:
        pair = _pair(
            "location",
            team_key(candidate["team"], candidate["country"]),
            candidate["place"]["id"],
        )
    exists = session.scalar(
        select(NotDuplicate.id).where(
            NotDuplicate.kind == pair[0],
            NotDuplicate.left_id == pair[1],
            NotDuplicate.right_id == pair[2],
        )
    )
    if exists is None:
        session.add(NotDuplicate(kind=pair[0], left_id=pair[1], right_id=pair[2]))


def _same(session: Session, candidate: dict, moved: dict, result: Applied) -> None:
    """Act on one `same: true`. `moved` maps a merged-away id to its keeper,
    so a chain (a~b, b~c) lands everything on one row."""

    def live(model: Any, key: Any) -> Any:
        while key in moved:
            key = moved[key]
        return session.get(model, key)

    kind = candidate["kind"]
    if kind == "rider":
        a = live(Sportsman, candidate["a"]["id"])
        b = live(Sportsman, candidate["b"]["id"])
        if a is None or b is None or a.id == b.id:
            raise LookupError("already merged or gone")
        keep, dup = keep_rider(session, a, b)
        moved[dup.id] = keep.id
        merge_sportsmen(session, keep, dup)
        result.riders_merged += 1
    elif kind == "place":
        a = live(Location, uuid.UUID(candidate["a"]["id"]))
        b = live(Location, uuid.UUID(candidate["b"]["id"]))
        if a is None or b is None or a.id == b.id:
            raise LookupError("already merged or gone")
        keep, dup = keep_place(session, a, b)
        moved[dup.id] = keep.id
        merge_locations(session, keep, dup)
        result.places_merged += 1
    else:
        place = live(Location, uuid.UUID(candidate["place"]["id"]))
        if place is None:
            raise LookupError("place gone")
        result.aliases += add_location_alias(session, place, candidate["team"])
        session.flush()


def apply(session: Session, found: list[dict], verdicts: list[dict]) -> Applied:
    """Act on the skill's verdicts. Unknown ids and failing pairs are skipped,
    each in its own savepoint, so one bad pair costs only itself."""
    by_id = {c["id"]: c for c in found}
    result = Applied()
    moved: dict = {}
    for verdict in verdicts:
        candidate = by_id.get(verdict.get("id"))
        if candidate is None:
            result.skipped.append(f"{verdict.get('id')}: not a candidate")
            continue
        try:
            with session.begin_nested():
                if verdict.get("same"):
                    _same(session, candidate, moved, result)
                else:
                    _distinct(session, candidate)
                    result.distinct += 1
        except (LookupError, ValueError) as exc:
            result.skipped.append(f"{candidate['id']} {describe(candidate)}: {exc}")
    result.clubs_linked = athletes.relink_clubs(session)
    return result
