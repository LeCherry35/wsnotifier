"""Which events belong to `iwwf-research`, and what "the same competition" means.

An event whose `source_url` is an EMS detail page was written by
`wsnotifier/iwwf_research.py` from IWWF's own calendar, and nothing else edits
it. This module is the shared half of that rule, used from both sides:

- `iwwf_research` asks whether a competition on EMS is one the catalogue
  already holds under some other source, so it adopts that row instead of
  inserting a second one;
- `ingest` asks whether an agent's record is an IWWF competition in disguise -
  an EMS URL, or a federation's page for an event EMS already covers - and
  drops it (`ingest(protect=...)`);
- `research` writes the covered list (`write_covered`) so the agent does not
  spend a fetch on those competitions in the first place;
- `dedupe --events` pairs stored events with `same_competition`, EMS rows with
  each other included.

The matcher is deliberately a coarse, explainable test - one country, dates
within two days, one distinctive word in common - and not a similarity score.
Every drop it causes is logged by name, so a false match is one line to read,
not a mystery.

CWSA is owned the same way since `cwsa_research` reads thecwsa.org in Python:
"prefetched" below means either host set. `select_owned` stays IWWF-only,
because `iwwf_research` keys its rows by EMS id.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import unicodedata
import urllib.parse
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from sqlalchemy import Date, cast, func, or_, select
from sqlalchemy.orm import Session

from wsnotifier import countries
from wsnotifier.models import Event

#: Hosts whose pages only `iwwf-research` reads. An agent record sourced from
#: either is an IWWF competition by construction.
IWWF_HOSTS = ("ems.iwwf.sport", "iwwfed-ea.net")

#: The EMS competition GUID out of a detail page URL.
DETAIL_ID = re.compile(
    r"ems\.iwwf\.sport/Competitions/Details\?Id=([0-9a-fA-F-]{36})", re.I
)

#: How far apart two sources may put the same edition. A federation page and
#: EMS disagreeing by a day - a training day counted or not - is ordinary.
DATE_SLACK = dt.timedelta(days=2)

#: Words every other wakesurf event also has, in the languages that turn up.
#: What is left after removing them - a town, a lake, a sponsor, "categoria" -
#: is what tells two events apart.
_COMMON_WORDS = frozenset(
    """
    the and of for in at on with presented by
    de la le les du des di del della delle da do dos das et y e und der die das
    wakesurf wake surf surfing skim wakesurfing
    championship championships champ championnat championnats campionato
    campionati campeonato campeonatos meisterschaft meisterschaften
    cup coupe coppa copa pokal open series serie tour stop round etapa leg
    event competition contest festival fest final finals
    national nationals international world european europe asian asia
    iwwf wwa cwsa federation
    lake lago lac see club park resort cable school
    """.split()
)


def competition_id(url: str | None) -> str | None:
    """The EMS GUID a detail page URL names, lowercased, or None."""
    match = DETAIL_ID.search(url or "")
    return match.group(1).lower() if match else None


#: Hosts `cwsa-research` reads.
CWSA_HOSTS = ("thecwsa.org",)

#: Every host whose events Python owns, when every prefetch step succeeded.
PREFETCH_HOSTS = IWWF_HOSTS + CWSA_HOSTS


def is_prefetched_url(url: str | None, hosts: tuple[str, ...] = PREFETCH_HOSTS) -> bool:
    host = urllib.parse.urlsplit(url or "").hostname or ""
    return any(host == h or host.endswith("." + h) for h in hosts)


def is_iwwf_url(url: str | None) -> bool:
    return is_prefetched_url(url, IWWF_HOSTS)


def select_prefetched(
    session: Session, hosts: tuple[str, ...] = PREFETCH_HOSTS, *, upcoming_only: bool = True
) -> list[Event]:
    """Every event whose source is on one of `hosts`."""
    if not hosts:
        return []
    stmt = select(Event).where(
        or_(*(Event.source_url.ilike(f"%{host}%") for host in hosts))
    )
    if upcoming_only:
        today_utc = cast(func.timezone("utc", func.now()), Date)
        stmt = stmt.where(func.coalesce(Event.end_date, Event.start_date) >= today_utc)
    return [
        e
        for e in session.scalars(stmt.order_by(Event.start_date))
        if is_prefetched_url(e.source_url, hosts)
    ]


def select_owned(session: Session, *, upcoming_only: bool = True) -> list[Event]:
    """Every event `iwwf-research` owns: its source is an EMS detail page."""
    return select_prefetched(session, IWWF_HOSTS, upcoming_only=upcoming_only)


# --- the matcher ---------------------------------------------------------


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"[^0-9a-z]+", " ", stripped.casefold())


def distinctive_words(*texts: str | None) -> set[str]:
    words: set[str] = set()
    for text in texts:
        for word in _fold(text or "").split():
            if len(word) >= 3 and not word.isdigit() and word not in _COMMON_WORDS:
                words.add(word)
    return words


def _get(record: Any, field: str) -> Any:
    if isinstance(record, Mapping):
        return record.get(field)
    return getattr(record, field, None)


def _date(value: Any) -> dt.date | None:
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _span(record: Any) -> tuple[dt.date, dt.date] | None:
    start = _date(_get(record, "start_date"))
    if start is None:
        return None
    end = _date(_get(record, "end_date")) or start
    return start, max(start, end)


def shared_words(a: Any, b: Any) -> set[str]:
    def words(record: Any) -> set[str]:
        return distinctive_words(
            _get(record, "name"),
            _get(record, "name_en"),
            _get(record, "venue"),
            _get(record, "city"),
        )

    return words(a) & words(b)


def same_competition(a: Any, b: Any) -> bool:
    """Whether two records - dicts or Events - plainly describe one competition.

    Same country, date ranges overlapping once each is widened by
    `DATE_SLACK`, and at least one distinctive word in common across name,
    English name, venue and city.
    """
    if countries.canonical(_get(a, "country")) != countries.canonical(_get(b, "country")):
        return False
    span_a, span_b = _span(a), _span(b)
    if span_a is None or span_b is None:
        return False
    if span_a[0] - DATE_SLACK > span_b[1] or span_b[0] - DATE_SLACK > span_a[1]:
        return False
    return bool(shared_words(a, b))


def find_match(record: Any, candidates: Iterable[Any]) -> Any | None:
    return next((c for c in candidates if same_competition(record, c)), None)


# --- the covered file ----------------------------------------------------

COVERED_FIELDS = (
    "name",
    "name_en",
    "start_date",
    "end_date",
    "country",
    "city",
    "venue",
    "source_url",
)


def covered_entry(event: Event) -> dict[str, Any]:
    entry = {}
    for field in COVERED_FIELDS:
        value = getattr(event, field)
        entry[field] = value.isoformat() if isinstance(value, dt.date) else value
    return entry


def write_covered(
    session: Session, path: Path, hosts: tuple[str, ...] = PREFETCH_HOSTS
) -> int:
    """Write the events the research agent must leave alone. Returns the count.

    Read from the table, not from this run's fetch, so it is just as complete
    when EMS was unreachable today. Atomic, as every handoff file is. `hosts`
    is this run's owned hosts: without CWSA when its step failed and the agent
    covers CWSA instead.
    """
    records = [covered_entry(e) for e in select_prefetched(session, hosts)]
    body = json.dumps(records, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)
    return len(records)
