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
from wsnotifier.countries import is_neutral
from wsnotifier.models import Event, Medal, Sportsman


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


@dataclass(frozen=True, slots=True)
class Recorded:
    """What one `record_results` call wrote, for the log line."""

    riders: int
    new_riders: int
    medals: int
    #: Podium riders the participant list did not hold (`roster_gaps`).
    unlisted: tuple[str, ...] = ()
    #: How many participants the source gave.
    entrants: int = 0
    #: New riders sharing a name and country with an older row (`_namesakes`).
    namesakes: tuple[str, ...] = ()

    def gaps(self, listed: int | None = None) -> list[str]:
        """Where participants and results disagree, one line each, for an alert.
        `listed`: how many riders the results page names, when known."""
        lines = []
        if self.unlisted:
            shown = ", ".join(self.unlisted[:5])
            more = len(self.unlisted) - 5
            lines.append(
                f"{len(self.unlisted)} podium rider(s) not among {self.entrants} "
                f"participant(s): {shown}" + (f" and {more} more" if more > 0 else "")
            )
        if listed is not None and listed != self.entrants:
            lines.append(f"results page lists {listed} rider(s), {self.entrants} given")
        return lines


class RefusedRiders(ValueError):
    """`record_results` would not store this event's riders.

    The whole event stays unrecorded (callers run it in a savepoint) and is
    asked about again next run. `reason` says why, for the alert.
    """

    reason = "refused"

    def __init__(self, event_name: str, names: list[tuple[str, str]]):
        self.event_name = event_name
        #: (name, where it was read: "start list" or "podium <division>")
        self.names = names
        shown = ", ".join(repr(name) for name, _ in names[:5])
        super().__init__(f"{event_name}: {len(names)} rider name(s) {self.reason}: {shown}")


class BadRiderNames(RefusedRiders):
    """A results source handed over names that are not names. Raised before
    anything is written."""

    reason = "refused"


class AmbiguousRiders(RefusedRiders):
    """A name that fits two riders of one country, born in different years,
    with nothing to choose between them: a podium line without a bib, or a
    stored rider with no birth year when the start list holds namesakes.

    Fixed by a person: give the stored rider its birth year, then `--force`.
    """

    reason = "ambiguous between namesakes"


class _Ambiguous(Exception):
    """Raised inside the lookup; `record_results` turns it into
    `AmbiguousRiders` with the event's name."""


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
    found = [
        (name, "start list")
        for e in entrants
        for name in (e.name, e.printed)
        if name is not None and bad_name(name)
    ]
    found += [
        (name, f"podium {division}")
        for division, placing in _placings(podiums)
        for name in (placing["name"], placing["printed"])
        if name is not None and bad_name(name)
    ]
    return found


def roster_gaps(entrants: list[iwwfea.Entrant], podiums: Any) -> list[str]:
    """Podium riders the participant list does not hold, each named once.

    A podium rider and an entrant are one when their names have the same words
    (`name_key`) and their countries agree, where both have one. An empty list
    with podiums gives every podium rider: a source that names the medallists
    and no field was read short. Reported, never refused - IWWF's skiers list
    can miss a late entry who then medals.
    """
    listed = [(name_key(e.name) or (e.name.strip().lower(),), e.country) for e in entrants]
    missing: list[str] = []
    for _, placing in _placings(podiums):
        key = name_key(placing["name"]) or (placing["name"].lower(),)
        country = placing["country"]
        found = any(
            k == key and (not c or not country or c.strip().upper() == country)
            for k, c in listed
        )
        if not found and placing["name"] not in missing:
            missing.append(placing["name"])
    return missing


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


def _same_name(name: str, rider: Sportsman) -> bool:
    key = name_key(name)
    names = (rider.name, *(rider.aliases or []))
    return any(n.strip().lower() == name.strip().lower() for n in names) or bool(
        key and any(name_key(n) == key for n in names)
    )


def _choose(
    found: list[Sportsman], name: str, birth_year: int | None, crowded: bool = False
) -> Sportsman | None:
    """One rider out of those a name matched, or None.

    A rider born in another year than `birth_year` is a namesake, not a match.
    Of the rest, one born that year wins; else one with no year stored, whose
    year the caller fills - unless the start list is `crowded` (it holds
    namesakes for this name), since then which of them the old row is cannot be
    told. With no `birth_year`, riders of different years are not chosen
    between either. Both raise `_Ambiguous`.
    """
    fits = [r for r in found if birth_year is None or r.birth_year in (None, birth_year)]
    if not fits:
        return None
    if birth_year is not None:
        exact = [r for r in fits if r.birth_year == birth_year]
        if exact:
            return exact[0]
        if crowded:
            raise _Ambiguous(name)
        return fits[0]
    if len({r.birth_year for r in fits}) > 1:
        raise _Ambiguous(name)
    return fits[0]


def _find_unflagged(
    session: Session, name: str, birth_year: int | None = None, crowded: bool = False
) -> Sportsman | None:
    """The rider a name with no country is: this name's own no-country row,
    else the one rider of any country it names. Two or more flagged riders
    with the name are not chosen between; a new row is left for dedupe."""
    matches = [
        r
        for r in session.scalars(select(Sportsman).order_by(Sportsman.id))
        if _same_name(name, r) and (birth_year is None or r.birth_year in (None, birth_year))
    ]
    unflagged = [r for r in matches if r.country is None]
    if unflagged:
        return _choose(unflagged, name, birth_year, crowded)
    return _choose(matches, name, birth_year, crowded) if len(matches) == 1 else None


def _find(
    session: Session,
    name: str,
    country: str | None,
    birth_year: int | None = None,
    *,
    crowded: bool = False,
) -> Sportsman | None:
    """The stored rider this name, code and birth year identify -
    `uq_sportsmen_identity`, then a rider of that country who carries the name
    as an alias, then one of that country whose name or alias has the same
    words in another order, then a no-country rider of that name (whose flag
    this fills), then an alias in any country (aliases are judged identities,
    and a merge may have kept the other flag). With no code: `_find_unflagged`.

    Each step's riders go through `_choose`: a rider born in another year is
    a namesake and the search goes on past it.
    """
    with session.no_autoflush:
        if country is None:
            return _find_unflagged(session, name, birth_year, crowded)
        steps = [
            lambda: session.scalars(
                select(Sportsman)
                .where(
                    func.lower(func.btrim(Sportsman.name)) == name.strip().lower(),
                    Sportsman.country == country,
                )
                .order_by(Sportsman.id)
            ).all(),
            lambda: session.scalars(
                select(Sportsman)
                .where(
                    locations_mod.has_alias("sportsmen.aliases", name),
                    Sportsman.country == country,
                )
                .order_by(Sportsman.id)
            ).all(),
            lambda: [
                rider
                for rider in session.scalars(
                    select(Sportsman).where(Sportsman.country == country).order_by(Sportsman.id)
                )
                if name_key(name)
                and any(name_key(n) == name_key(name) for n in (rider.name, *(rider.aliases or [])))
            ],
            lambda: [
                rider
                for rider in session.scalars(
                    select(Sportsman).where(Sportsman.country.is_(None)).order_by(Sportsman.id)
                )
                if _same_name(name, rider)
            ],
            lambda: session.scalars(
                select(Sportsman)
                .where(locations_mod.has_alias("sportsmen.aliases", name))
                .order_by(Sportsman.id)
            ).all(),
        ]
        for step in steps:
            rider = _choose(step(), name, birth_year, crowded)
            if rider is not None:
                return rider
        return None


def _stamp(
    rider: Sportsman,
    *,
    country: str | None,
    printed: str | None,
    event: Event,
    now: dt.datetime,
) -> None:
    """Seen at this event. Takes the first country a source prints, and keeps a
    non-Latin printed name as an alias. A neutral code is not a country."""
    if rider.country is None and country is not None and not is_neutral(country):
        rider.country = country
        rider.updated_at = now
    if printed and printed.lower() not in {
        n.lower() for n in (rider.name, *(rider.aliases or []))
    }:
        rider.aliases = [*(rider.aliases or []), printed]
        rider.updated_at = now
    rider.last_seen_at = now
    rider.last_seen_event_id = event.id


def _upsert(
    session: Session,
    cache: dict[tuple, list[Sportsman]],
    *,
    name: str,
    country: str | None,
    event: Event,
    now: dt.datetime,
    printed: str | None = None,
    birth_year: int | None = None,
    crowded: bool = False,
) -> tuple[Sportsman, bool]:
    """The rider, created if new, and stamped as seen at this event. A rider
    stored without a country takes the first one a source prints.

    `printed` (a non-Latin name as the page prints it) is looked up first and
    kept as an alias: an agent romanizes kanji differently each run, and the
    kanji never change. `birth_year` tells namesakes apart (`_choose`);
    `crowded` says this start list holds namesakes for the name.
    """
    name = " ".join(name.split())
    printed = " ".join((printed or "").split()) or None
    country = (country or "").strip().upper() or None
    if is_neutral(country):
        # A neutral athlete printed no nationality: matched like a rider with
        # no flag, so the same person's RUS row elsewhere is found. The medal
        # keeps the code (`record_results`).
        country = None
    key = (name_key(name) or (name.lower(),), country)
    printed_key = (("printed", printed.lower()), country) if printed else None
    rider = (
        (printed_key and _choose(cache.get(printed_key, []), name, birth_year, crowded))
        or _choose(cache.get(key, []), name, birth_year, crowded)
        or (printed and _find(session, printed, country, birth_year, crowded=crowded))
        or _find(session, name, country, birth_year, crowded=crowded)
    )
    created = rider is None
    if rider is None:
        rider = Sportsman(
            name=name,
            country=country,
            birth_year=birth_year,
            teams=[],
            first_seen_event_id=event.id,
        )
        session.add(rider)
    _stamp(rider, country=country, printed=printed, event=event, now=now)
    for k in (key, printed_key):
        if k and all(r is not rider for r in cache.get(k, [])):
            cache.setdefault(k, []).append(rider)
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
    unlisted = roster_gaps(entrants, stored)
    if podiums is not None:
        event.podiums = podiums

    # Migrated places have no code until something fills it, and `club_for`
    # matches on it.
    locations_mod.fill_country_codes(session)
    cache: dict[tuple, list[Sportsman]] = {}
    seen: set[int] = set()
    new_riders = 0
    created_riders: list[Sportsman] = []
    listed: list[tuple[iwwfea.Entrant, Sportsman]] = []
    crowded = _crowded(entrants)
    for entrant in entrants:
        try:
            rider, created = _upsert(
                session,
                cache,
                name=entrant.name,
                country=entrant.country,
                event=event,
                now=now,
                printed=entrant.printed,
                birth_year=entrant.birth_year or None,
                crowded=_entry_key(entrant.name, entrant.country) in crowded,
            )
        except _Ambiguous as exc:
            raise AmbiguousRiders(event.name, [(str(exc), "start list")]) from None
        new_riders += created
        if created:
            created_riders.append(rider)
        seen.add(id(rider))
        listed.append((entrant, rider))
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
        try:
            rider = _listed_rider(listed, placing)
            created = False
            if rider is None:
                rider, created = _upsert(
                    session,
                    cache,
                    name=placing["name"],
                    country=placing["country"],
                    event=event,
                    now=now,
                    printed=placing["printed"],
                )
            else:
                _stamp(
                    rider,
                    country=placing["country"],
                    printed=placing["printed"],
                    event=event,
                    now=now,
                )
        except _Ambiguous as exc:
            raise AmbiguousRiders(event.name, [(str(exc), f"podium {division}")]) from None
        new_riders += created
        if created:
            created_riders.append(rider)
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
                country=placing["country"],
            )
        )
        medals += 1

    event.athletes_recorded_at = now
    event.results_source = source
    session.flush()
    return Recorded(
        riders=len(seen),
        new_riders=new_riders,
        medals=medals,
        unlisted=tuple(unlisted),
        entrants=len(entrants),
        namesakes=tuple(_namesakes(session, created_riders)),
    )


def _entry_key(name: str, country: str | None) -> tuple:
    name = " ".join(name.split())
    return (name_key(name) or (name.lower(),), (country or "").strip().upper() or None)


def _crowded(entrants: list[iwwfea.Entrant]) -> set[tuple]:
    """Names this start list gives to riders born in different years: two
    people, not one rider entered twice."""
    years: dict[tuple, set[int]] = {}
    for entrant in entrants:
        if entrant.birth_year:
            years.setdefault(_entry_key(entrant.name, entrant.country), set()).add(
                entrant.birth_year
            )
    return {key for key, found in years.items() if len(found) > 1}


def _listed_rider(
    listed: list[tuple[iwwfea.Entrant, Sportsman]], placing: dict
) -> Sportsman | None:
    """The start-list rider a podium line is, or None if it names nobody listed.

    By bib first: a world championship prints one on both pages, and it is the
    only thing that tells two riders of one name apart. Else by name and
    country (or the name as printed); two namesakes raise `_Ambiguous`.
    """
    words = name_key(placing["name"]) or (placing["name"].lower(),)
    bib = placing.get("bib")
    if bib:
        for entrant, rider in listed:
            if entrant.bib == bib and (name_key(entrant.name) or (entrant.name.lower(),)) == words:
                return rider
    printed = (placing.get("printed") or "").lower()
    country = placing["country"]
    found: dict[int, Sportsman] = {}
    for entrant, rider in listed:
        same = (name_key(entrant.name) or (entrant.name.lower(),)) == words or (
            printed and (entrant.printed or "").lower() == printed
        )
        if same and (not entrant.country or not country or entrant.country.upper() == country):
            found[id(rider)] = rider
    if len(found) > 1:
        raise _Ambiguous(placing["name"])
    return next(iter(found.values()), None)


def _namesakes(session: Session, created: list[Sportsman]) -> list[str]:
    """New riders who share a name and country with a rider born another year:
    a namesake, or a mistyped birth year a person should look at."""
    lines = []
    for rider in created:
        words = name_key(rider.name)
        others = [
            other
            for other in session.scalars(
                select(Sportsman).where(
                    Sportsman.id != rider.id,
                    Sportsman.country.is_(None)
                    if rider.country is None
                    else Sportsman.country == rider.country,
                )
            )
            if any(
                n.strip().lower() == rider.name.strip().lower() or (words and name_key(n) == words)
                for n in (other.name, *(other.aliases or []))
            )
        ]
        if others:
            born = ", ".join(f"#{o.id} {o.birth_year or 'year unknown'}" for o in others)
            lines.append(
                f"{rider.name} ({rider.country or 'no country'}, {rider.birth_year or 'year unknown'})"
                f" #{rider.id}, beside {born}"
            )
    return lines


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
            country = str(placing.get("country") or "").strip().upper() or None
            printed = str(placing.get("name_printed") or "").strip() or None
            bib = str(placing.get("bib") or "").strip("() ") or None
            rank = placing.get("rank")
            if name and isinstance(rank, int) and 1 <= rank <= 3:
                yield division, {
                    "name": name,
                    "country": country,
                    "rank": rank,
                    "printed": printed,
                    "bib": bib,
                }
