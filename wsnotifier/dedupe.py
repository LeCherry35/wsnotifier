"""Duplicate riders, places and events: found here, judged by an agent, merged here.

`candidates` pairs rows that might be one rider, one place or one competition,
and start-list teams that might be a stored club. A `dedupe` job on
agent-no-web answers `same` true or false per pair and nothing else. `apply`
does the rest: which row to keep, the merge, the losing spellings into
`aliases`, and a "no" into `not_duplicates` so the pair is not asked about
again. `merge_*` and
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
from typing import Any, Callable

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from wsnotifier import athletes, countries, iwwf_owned
from wsnotifier import locations as locations_mod
from wsnotifier.models import (
    Event,
    EventStream,
    Location,
    Medal,
    NotDuplicate,
    ResourceLead,
    Sportsman,
    StreamTimecode,
    StreamWatch,
    TelegramPost,
)

#: Lowest `difflib` ratio at which two name tokens count as one spelled two
#: ways: Hrytsutenko / Hryttsutenko is 0.96, Oleksandr / Volodymyr far below.
TOKEN_RATIO = 0.85
#: Shorter tokens match too easily to mean anything.
MIN_TOKEN = 4

#: What `wsnotifier dedupe --riders/--places/--events` each ask about.
#: Start-list teams ride with places: a team is matched to a place.
KINDS = ("riders", "places", "events")

#: How far back an event stays a candidate. A duplicate is worth merging while
#: its posts are still being written and its results recorded; older pairs are
#: history.
EVENT_WINDOW = dt.timedelta(days=30)

#: Post statuses that no longer describe a message in the channel.
_DEAD_POSTS = ("failed", "superseded")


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


def _posts_sent(session: Session, event: Event) -> int:
    return session.scalar(
        select(func.count())
        .select_from(TelegramPost)
        .where(TelegramPost.event_id == event.id, TelegramPost.status == "sent")
    )


def _event(session: Session, event: Event) -> dict:
    streams = session.scalars(
        select(EventStream.url)
        .where(EventStream.event_id == event.id, EventStream.url.is_not(None))
        .order_by(EventStream.stream_day)
    ).all()
    return {
        "id": str(event.id),
        "name": event.name,
        "name_en": event.name_en,
        "start_date": event.start_date.isoformat(),
        "end_date": event.end_date.isoformat() if event.end_date else None,
        "country": event.country,
        "city": event.city,
        "venue": event.venue,
        "organizer": event.organizer,
        "sanctioning_body": event.sanctioning_body,
        "level": event.level,
        "categories": event.categories,
        "source_url": event.source_url,
        "ems_id": iwwf_owned.competition_id(event.source_url),
        "iwwf_ea_code": event.iwwf_ea_code,
        "streams": list(streams),
        "posts_sent": _posts_sent(session, event),
    }


def candidates(
    session: Session,
    kinds: tuple[str, ...] = KINDS,
    flagged_events: list[tuple[str, str]] | None = None,
) -> list[dict]:
    """Every pair worth asking about, numbered `c1`…, evidence attached.

    `kinds` is any of KINDS. `flagged_events` are event id pairs something
    else noticed - the feed review - asked about whether or not the matcher
    pairs them, unless they were judged different before.
    """
    judged = {
        (n.kind, n.left_id, n.right_id) for n in session.scalars(select(NotDuplicate))
    }
    found: list[dict] = []

    def add(kind: str, pair: tuple[str, str, str], **body: Any) -> None:
        if pair not in judged:
            judged.add(pair)
            found.append({"id": f"c{len(found) + 1}", "kind": kind, **body})

    if "riders" in kinds:
        _rider_candidates(session, add)
    if "places" in kinds:
        _place_candidates(session, add)
    if "events" in kinds or flagged_events:
        _event_candidates(session, add, flagged_events or [], matcher="events" in kinds)
    return found


def _rider_candidates(session: Session, add: Callable[..., None]) -> None:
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


def _place_candidates(session: Session, add: Callable[..., None]) -> None:
    locations_mod.fill_country_codes(session)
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
    for rider in session.scalars(select(Sportsman).order_by(Sportsman.id)):
        if rider.country is None:
            # A club is placed in its rider's country; with none there is
            # nowhere to look.
            continue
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


def _event_candidates(
    session: Session,
    add: Callable[..., None],
    flagged: list[tuple[str, str]],
    *,
    matcher: bool,
) -> None:
    """Recent, not-cancelled events `iwwf_owned.same_competition` pairs - one
    country, overlapping dates, a distinctive word in common - plus the flagged
    pairs. IWWF rows are paired with each other too: EMS re-listing one
    competition under a second id is how the first duplicate got in."""

    def event_pair(a: Event, b: Event) -> None:
        add("event", _pair("event", a.id, b.id), a=_event(session, a), b=_event(session, b))

    if matcher:
        since = _now().date() - EVENT_WINDOW
        events = list(
            session.scalars(
                select(Event)
                .where(
                    Event.cancelled.is_(False),
                    func.coalesce(Event.end_date, Event.start_date) >= since,
                )
                .order_by(Event.start_date, Event.first_seen_at)
            )
        )
        for i, a in enumerate(events):
            for b in events[i + 1 :]:
                if iwwf_owned.same_competition(a, b):
                    event_pair(a, b)
    for left, right in flagged:
        try:
            a = session.get(Event, uuid.UUID(str(left)))
            b = session.get(Event, uuid.UUID(str(right)))
        except ValueError:
            continue
        if a is not None and b is not None and a.id != b.id:
            event_pair(a, b)


# --- aliases -----------------------------------------------------------------
def _append(aliases: list[str] | None, value: Any, own: set[str]) -> list[str]:
    """`aliases` plus `value`, unless it is blank or already spelled there."""
    text = " ".join(str(value or "").split())
    have = own | {a.lower() for a in aliases or []}
    return [*(aliases or []), text] if text and text.lower() not in have else list(aliases or [])


def add_sportsman_alias(session: Session, rider: Sportsman, alias: str) -> bool:
    """Another spelling of this rider. False if it was already there."""
    # Without the year: an alias that is a namesake's name would make a
    # podium line, which has no year, ambiguous.
    try:
        other = athletes._find(session, alias, rider.country)
    except athletes._Ambiguous:
        raise AliasError(f"{alias!r} already names namesakes of {rider.country}") from None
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
    """Fold `dup` into `keep` and delete it. `dup`'s spellings become aliases.

    Refused for riders born in different years: namesakes, not one rider.
    """
    if keep.id == dup.id:
        raise ValueError("a rider cannot be merged into itself")
    if keep.birth_year and dup.birth_year and keep.birth_year != dup.birth_year:
        raise ValueError(
            f"born {keep.birth_year} and {dup.birth_year}: namesakes, not one rider"
        )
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
    flag = dup.country
    session.delete(dup)
    session.flush()
    if keep.country is None and flag is not None:
        # After the delete: the duplicate may hold this very name and flag.
        keep.country = flag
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


#: Filled on the keeper from the duplicate where the keeper has nothing.
_EVENT_FILL = (
    "name_en",
    "timezone",
    "city",
    "venue",
    "organizer",
    "sanctioning_body",
    "registration_deadline",
    "registration_url",
    "participants_url",
    "judges_url",
    "categories",
    "towboats",
    "notes",
    "resource_id",
    "iwwf_ea_code",
    "iwwf_ea_checked_at",
    "iwwf_ea_riders",
    "iwwf_ea_countries",
    "iwwf_ea_results_at",
    "iwwf_ea_podiums",
    "athletes_recorded_at",
    "podiums",
    "results_source",
    "results_url",
)


def _live(post: TelegramPost) -> bool:
    return post.status not in _DEAD_POSTS


def _retire(post: TelegramPost, retired: list[tuple[str, int]]) -> None:
    """Mark a post superseded and queue its message for deletion.

    The delete happens after commit (`cli._delete_retired`), not here: a merge
    runs in a savepoint, and a Telegram call cannot be rolled back with it.
    """
    post.status = "superseded"
    if post.message_id is not None:
        retired.append((post.chat_id, post.message_id))


def merge_events(session: Session, keep: Event, dup: Event) -> list[tuple[str, int]]:
    """Fold `dup` into `keep` and delete it. Returns the messages to delete.

    Everything pointing at `dup` moves to `keep`. Where both hold the same
    thing - a post of one kind, a broadcast URL, a watch for one day, a medal -
    the keeper's stays; a duplicate post is marked `superseded` and its
    (chat_id, message_id) returned. `dup.source_url` joins
    `keep.merged_source_urls`, so IWWF research maps it here if EMS lists it again.
    """
    if keep.id == dup.id:
        raise ValueError("an event cannot be merged into itself")
    retired: list[tuple[str, int]] = []

    # Broadcasts first, with the posts and chapters that hang off them.
    kept = list(session.scalars(select(EventStream).where(EventStream.event_id == keep.id)))
    by_url = {s.url: s for s in kept if s.url}
    by_day = {s.day_number: s for s in kept if s.url is None}
    for stream in list(session.scalars(select(EventStream).where(EventStream.event_id == dup.id))):
        twin = by_url.get(stream.url) if stream.url else by_day.get(stream.day_number)
        if twin is None:
            stream.event_id = keep.id
            day = (stream.stream_day - keep.start_date).days + 1
            if day >= 1:
                stream.day_number = day
            continue
        held = {
            (p.chat_id, p.kind, p.part)
            for p in session.scalars(select(TelegramPost).where(TelegramPost.stream_id == twin.id))
            if _live(p)
        }
        for post in session.scalars(select(TelegramPost).where(TelegramPost.stream_id == stream.id)):
            if _live(post) and (post.chat_id, post.kind, post.part) in held:
                _retire(post, retired)
            post.stream_id = twin.id
            post.event_id = keep.id
        chapters = session.scalar(
            select(func.count())
            .select_from(StreamTimecode)
            .where(StreamTimecode.stream_id == twin.id)
        )
        if not chapters:
            session.execute(
                update(StreamTimecode)
                .where(StreamTimecode.stream_id == stream.id)
                .values(stream_id=twin.id)
            )
        session.flush()
        session.delete(stream)
    session.flush()

    # The event's own posts: one per chat and kind, dated (day-of) or not.
    def slot(post: TelegramPost) -> tuple:
        return (post.chat_id, post.kind, post.post_day is None)

    held = {
        slot(p)
        for p in session.scalars(
            select(TelegramPost).where(
                TelegramPost.event_id == keep.id, TelegramPost.stream_id.is_(None)
            )
        )
        if _live(p)
    }
    for post in session.scalars(select(TelegramPost).where(TelegramPost.event_id == dup.id)):
        if post.stream_id is None and _live(post) and slot(post) in held:
            _retire(post, retired)
        post.event_id = keep.id
    session.flush()

    days = set(
        session.scalars(select(StreamWatch.watch_day).where(StreamWatch.event_id == keep.id))
    )
    for watch in session.scalars(select(StreamWatch).where(StreamWatch.event_id == dup.id)):
        if watch.watch_day in days:
            session.delete(watch)
        else:
            watch.event_id = keep.id

    medals = set(
        session.execute(
            select(Medal.division, Medal.sportsman_id).where(Medal.event_id == keep.id)
        ).all()
    )
    for medal in session.scalars(select(Medal).where(Medal.event_id == dup.id)):
        if (medal.division, medal.sportsman_id) in medals:
            session.delete(medal)
        else:
            medal.event_id = keep.id

    session.execute(
        update(Sportsman)
        .where(Sportsman.first_seen_event_id == dup.id)
        .values(first_seen_event_id=keep.id)
    )
    session.execute(
        update(Sportsman)
        .where(Sportsman.last_seen_event_id == dup.id)
        .values(last_seen_event_id=keep.id)
    )
    session.execute(
        update(ResourceLead).where(ResourceLead.event_id == dup.id).values(event_id=keep.id)
    )

    for name in _EVENT_FILL:
        if getattr(keep, name) in (None, []) and getattr(dup, name) not in (None, []):
            setattr(keep, name, getattr(dup, name))
    if dup.first_seen_at < keep.first_seen_at:
        keep.first_seen_at = dup.first_seen_at
        keep.first_seen_report_id = dup.first_seen_report_id
    urls = list(keep.merged_source_urls or [])
    for url in (dup.source_url, *(dup.merged_source_urls or [])):
        if url and url != keep.source_url and url not in urls:
            urls.append(url)
    keep.merged_source_urls = urls
    keep.updated_at = _now()

    session.flush()
    session.delete(dup)
    session.flush()
    return retired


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


def keep_event(session: Session, a: Event, b: Event) -> tuple[Event, Event]:
    """(keep, dup): the one iwwfed-ea.net knows (a code), then the one with
    more posts in the channel, then the older row."""
    ranked = sorted(
        (a, b),
        key=lambda e: (e.iwwf_ea_code is None, -_posts_sent(session, e), e.first_seen_at),
    )
    return ranked[0], ranked[1]


# --- apply -------------------------------------------------------------------
@dataclass
class Applied:
    riders_merged: int = 0
    places_merged: int = 0
    events_merged: int = 0
    aliases: int = 0
    #: `same: false` verdicts newly recorded in not_duplicates; one already
    #: there changed nothing.
    distinct: int = 0
    clubs_linked: int = 0
    skipped: list[str] = field(default_factory=list)
    #: One line per merge or alias, for the log and the alert chat.
    lines: list[str] = field(default_factory=list)
    #: (chat_id, message_id) of posts an event merge retired, to delete once
    #: the merge is committed.
    retired: list[tuple[str, int]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(
            self.riders_merged
            or self.places_merged
            or self.events_merged
            or self.aliases
            or self.distinct
            or self.clubs_linked
        )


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
    if kind == "event":
        a, b = candidate["a"], candidate["b"]
        return (
            f"event {a['name']} ({a['start_date']}) ~ {b['name']} ({b['start_date']})"
            f" {a['country']}"
        )
    return f"team {candidate['team']} ({candidate['country']}) ~ {candidate['place']['venue']}"


def _distinct(session: Session, candidate: dict) -> bool:
    """Remember a `same: false`. False when the pair was already remembered."""
    kind = candidate["kind"]
    if kind == "rider":
        pair = _pair("sportsman", candidate["a"]["id"], candidate["b"]["id"])
    elif kind == "place":
        pair = _pair("location", candidate["a"]["id"], candidate["b"]["id"])
    elif kind == "event":
        pair = _pair("event", candidate["a"]["id"], candidate["b"]["id"])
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
    if exists is not None:
        return False
    session.add(NotDuplicate(kind=pair[0], left_id=pair[1], right_id=pair[2]))
    return True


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
        line = f"rider {dup.name} ({dup.country}) → {keep.name} #{keep.id}"
        merge_sportsmen(session, keep, dup)
        result.riders_merged += 1
        result.lines.append(line)
    elif kind == "place":
        a = live(Location, uuid.UUID(candidate["a"]["id"]))
        b = live(Location, uuid.UUID(candidate["b"]["id"]))
        if a is None or b is None or a.id == b.id:
            raise LookupError("already merged or gone")
        keep, dup = keep_place(session, a, b)
        moved[dup.id] = keep.id
        line = (
            f"place {dup.venue or dup.name}, {dup.city} → "
            f"{keep.venue or keep.name}, {keep.city} ({keep.country})"
        )
        merge_locations(session, keep, dup)
        result.places_merged += 1
        result.lines.append(line)
    elif kind == "event":
        a = live(Event, uuid.UUID(candidate["a"]["id"]))
        b = live(Event, uuid.UUID(candidate["b"]["id"]))
        if a is None or b is None or a.id == b.id:
            raise LookupError("already merged or gone")
        keep, dup = keep_event(session, a, b)
        moved[dup.id] = keep.id
        line = f"event {dup.name} ({dup.start_date}) {str(dup.id)[:8]} → {str(keep.id)[:8]}"
        retired = merge_events(session, keep, dup)
        result.events_merged += 1
        result.retired += retired
        result.lines.append(line + (f", {len(retired)} post(s) deleted" if retired else ""))
    else:
        place = live(Location, uuid.UUID(candidate["place"]["id"]))
        if place is None:
            raise LookupError("place gone")
        added = add_location_alias(session, place, candidate["team"])
        result.aliases += added
        if added:
            result.lines.append(f"team {candidate['team']} → {place.name or place.venue}")
        session.flush()


def apply(session: Session, found: list[dict], verdicts: list[dict]) -> Applied:
    """Act on the agent's verdicts. Unknown ids and failing pairs are skipped,
    each in its own savepoint, so one bad pair costs only itself."""
    by_id = {c["id"]: c for c in found}
    result = Applied()
    moved: dict = {}
    for verdict in verdicts:
        candidate = by_id.get(verdict.get("id"))
        if candidate is None:
            result.skipped.append(f"{verdict.get('id')}: not a candidate")
            continue
        retired_before = len(result.retired)
        try:
            with session.begin_nested():
                if verdict.get("same"):
                    _same(session, candidate, moved, result)
                else:
                    result.distinct += _distinct(session, candidate)
        except (LookupError, ValueError) as exc:
            # A rolled-back merge retired nothing.
            del result.retired[retired_before:]
            result.skipped.append(f"{candidate['id']} {describe(candidate)}: {exc}")
    result.clubs_linked = athletes.relink_clubs(session)
    return result
