"""A finished competition's riders and medals, into `sportsmen` and `medals`.

Called on a day-of post's final version (`cli.cmd_post_today`), by
`wsnotifier record-results` and by `wsnotifier results`. Sources: IWWF's start
list (`iwwfea.entrants`) and stored podiums, a CWSA page (`cwsa.results`), or the
results agent. Rules: docs/iwwf.md § *Riders and medals*, docs/results.md.
"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from wsnotifier import cwsa, iwwfea
from wsnotifier import locations as locations_mod
from wsnotifier.models import Event, Medal, Sportsman


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


@dataclass(frozen=True, slots=True)
class Recorded:
    """What one `record_results` call wrote, for the log line."""

    riders: int
    new_riders: int
    medals: int


class BadRiderNames(ValueError):
    """A results source handed over names that are not names.

    Raised by `record_results` before it writes anything, so the whole event
    stays unrecorded and is asked about again next run.
    """

    def __init__(self, event_name: str, names: list[tuple[str, str]]):
        self.event_name = event_name
        #: (name, where it was read: "start list" or "podium <division>")
        self.names = names
        shown = ", ".join(repr(name) for name, _ in names[:5])
        super().__init__(f"{event_name}: {len(names)} rider name(s) refused: {shown}")


#: What may join the words of a name. Anything else - a digit, a bracket, a
#: comma, a dot - means the source was read wrong: the 2026 Worlds start list
#: stored 120 riders as their bibs, `(56)`.
_JOINERS = re.compile(r"[ '\-]")


def bad_name(name: Any) -> bool:
    """True unless `name` is letters, in any script, joined by single spaces,
    hyphens or apostrophes. One trailing apostrophe is a letter's: `Vasyl'`."""
    text = unicodedata.normalize("NFC", " ".join(str(name or "").split()))
    if text.endswith("'"):
        text = text[:-1]
    if not text:
        return True
    for word in _JOINERS.split(text):
        if not word or not unicodedata.category(word[0]).startswith("L"):
            return True
        if any(unicodedata.category(ch)[0] not in "LM" for ch in word):
            return True
    return False


def _refused(
    entrants: list[iwwfea.Entrant], podiums: Any
) -> list[tuple[str, str]]:
    """Every bad name this write would store, and where each came from."""
    found = [(e.name, "start list") for e in entrants if bad_name(e.name)]
    found += [
        (placing["name"], f"podium {division}")
        for division, placing in _placings(podiums)
        if bad_name(placing["name"])
    ]
    return found


def ready(event: Event, *, force: bool = False) -> bool:
    """Is there anything to record for this event, and is it settled?

    IWWF: once `wsnotifier iwwfea` has seen the results file. CWSA: any time, since
    only its page says whether results are posted (`cwsa.results`); the callers
    ask only once the run is over.
    """
    if not force and event.athletes_recorded_at is not None:
        return False
    if (event.iwwf_ea_code or "").strip():
        return event.iwwf_ea_results_at is not None
    return not event.cancelled and cwsa.page_for(event, lookup=False) is not None


def name_key(name: str) -> tuple[str, ...]:
    """A name's words, accents off, lowercase, in order: IWWF's `Scokaert
    Olivier` and CWSA's `Olivier Scokaert` are one key."""
    ascii_ = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return tuple(sorted(re.findall(r"[a-z]+", ascii_.lower())))


def _find(session: Session, name: str, country: str) -> Sportsman | None:
    """The stored rider this name and code identify - `uq_sportsmen_identity`,
    then a rider of that country who carries the name as an alias, then one of
    that country whose name or alias has the same words in another order, then
    an alias in any country (aliases are judged identities, and a merge may
    have kept the other flag)."""
    with session.no_autoflush:
        for match in (
            func.lower(func.btrim(Sportsman.name)) == name.strip().lower(),
            locations_mod.has_alias("sportsmen.aliases", name),
        ):
            rider = session.scalars(
                select(Sportsman).where(match, Sportsman.country == country)
            ).first()
            if rider is not None:
                return rider
        key = name_key(name)
        if key:
            for rider in session.scalars(
                select(Sportsman).where(Sportsman.country == country).order_by(Sportsman.id)
            ):
                if any(name_key(n) == key for n in (rider.name, *(rider.aliases or []))):
                    return rider
        return session.scalars(
            select(Sportsman)
            .where(locations_mod.has_alias("sportsmen.aliases", name))
            .order_by(Sportsman.id)
        ).first()


def _upsert(
    session: Session,
    cache: dict[tuple[tuple[str, ...], str], Sportsman],
    *,
    name: str,
    country: str,
    event: Event,
    now: dt.datetime,
) -> tuple[Sportsman, bool]:
    """The rider, created if new, and stamped as seen at this event."""
    name = " ".join(name.split())
    country = country.strip().upper()
    key = (name_key(name) or (name.lower(),), country)
    rider = cache.get(key) or _find(session, name, country)
    created = rider is None
    if rider is None:
        rider = Sportsman(
            name=name, country=country, teams=[], first_seen_event_id=event.id
        )
        session.add(rider)
    cache[key] = rider
    rider.last_seen_at = now
    rider.last_seen_event_id = event.id
    return rider, created


def _fill(rider: Sportsman, entrant: iwwfea.Entrant, now: dt.datetime) -> None:
    """Fill what this start list knows and the row does not. Never clears."""
    changed = False
    if entrant.birth_year and rider.birth_year is None:
        rider.birth_year = entrant.birth_year
        changed = True
    if entrant.gender and rider.gender is None:
        rider.gender = entrant.gender
        changed = True
    team = " ".join(entrant.club.split())
    if team and team.lower() not in {t.lower() for t in rider.teams or []}:
        rider.teams = [*(rider.teams or []), team]
        changed = True
    if changed:
        rider.updated_at = now


def record_results(
    session: Session,
    event: Event,
    *,
    entrants: list[iwwfea.Entrant] | None = None,
    podiums: list[dict] | None = None,
    source: str = "iwwf",
    now: dt.datetime | None = None,
) -> Recorded | None:
    """Write this event's start list into `sportsmen` and its podiums into `medals`.

    With no `entrants`, reads the IWWF start list; None, writing nothing, when
    there is no code or it could not be read, and the next tick asks again. An
    explicit `[]` records podiums alone. `podiums` (CWSA, the results agent) is
    stored on `events.podiums`; without it, `iwwf_ea_podiums` is used. Stamps
    `athletes_recorded_at` and `results_source`. Medals are replaced whole, so a
    re-run corrects rather than doubles.
    """
    now = now or _now()
    if entrants is None:
        code = (event.iwwf_ea_code or "").strip()
        if not code:
            return None
        entrants = iwwfea.entrants(code)
    if entrants is None:
        return None
    # The podiums the medal loop below will read, checked before anything is set.
    stored = (podiums if podiums is not None else event.podiums) or event.iwwf_ea_podiums
    refused = _refused(entrants, stored)
    if refused:
        raise BadRiderNames(event.name, refused)
    if podiums is not None:
        event.podiums = podiums

    # Migrated places have no code until something fills it, and `club_for`
    # matches on it.
    locations_mod.fill_country_codes(session)
    cache: dict[tuple[tuple[str, ...], str], Sportsman] = {}
    seen: set[int] = set()
    new_riders = 0
    for entrant in entrants:
        rider, created = _upsert(
            session, cache, name=entrant.name, country=entrant.country, event=event, now=now
        )
        new_riders += created
        seen.add(id(rider))
        _fill(rider, entrant, now)
        club = locations_mod.club_for(session, entrant.club, entrant.country)
        if club is not None:
            club.last_seen_at = now
            if rider.club_id != club.id:
                rider.club_id = club.id
                rider.updated_at = now

    session.flush()
    session.execute(delete(Medal).where(Medal.event_id == event.id))
    placed: set[tuple[str, int]] = set()
    medals = 0
    for division, placing in _placings(event.podiums or event.iwwf_ea_podiums):
        rider, created = _upsert(
            session,
            cache,
            name=placing["name"],
            country=placing["country"],
            event=event,
            now=now,
        )
        new_riders += created
        seen.add(id(rider))
        session.flush()
        if (division, rider.id) in placed:
            continue
        placed.add((division, rider.id))
        session.add(
            Medal(
                event_id=event.id,
                sportsman_id=rider.id,
                division=division,
                rank=placing["rank"],
                country=placing["country"].strip().upper(),
            )
        )
        medals += 1

    event.athletes_recorded_at = now
    event.results_source = source
    session.flush()
    return Recorded(riders=len(seen), new_riders=new_riders, medals=medals)


def relink_clubs(session: Session, now: dt.datetime | None = None) -> int:
    """Give a club to every rider without one whose team now resolves.

    Run after a location gains an alias. Returns how many riders were linked.
    """
    now = now or _now()
    locations_mod.fill_country_codes(session)
    linked = 0
    riders = list(session.scalars(select(Sportsman).where(Sportsman.club_id.is_(None))))
    for rider in riders:
        for team in reversed(rider.teams or []):
            club = locations_mod.club_for(session, team, rider.country)
            if club is not None:
                rider.club_id = club.id
                rider.updated_at = now
                linked += 1
                break
    session.flush()
    return linked


def _placings(podiums: Any):
    """(division, placing) for every medal-ranked rider in the stored podiums."""
    for entry in podiums or []:
        division = " ".join(str(entry.get("division") or "").split())
        if not division:
            continue
        for placing in entry.get("placings") or []:
            name = str(placing.get("name") or "").strip()
            country = str(placing.get("country") or "").strip()
            rank = placing.get("rank")
            if name and country and isinstance(rank, int) and 1 <= rank <= 3:
                yield division, {"name": name, "country": country, "rank": rank}
