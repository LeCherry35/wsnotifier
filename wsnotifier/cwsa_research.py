"""CWSA research: thecwsa.org's season lists into the events table, without a skill.

`wsnotifier cwsa-research` on its own, and step 1b of `research`, after IWWF.
Built like `iwwf_research`, and reusing its diff, its enrichment and `ingest`:

1. **Read** this season's list and the next (`cwsa.parse_season`). The next is
   a 404 until CWSA publishes it, which is skipped.
2. **Filter** to cards in the window. Online cards ("Drop & 45") have no place
   to go and nothing to stream, and a `Postponed - Until <year>` card is not
   happening on its dates.
3. **Read** each kept card's event page (`cwsa.parse_event`): dates, level,
   the two location lines, the towboat.
4. **Build** a record by fixed rules. Fields the source does not carry -
   organizer, notes, categories, the URL fields - are left out of it, so no run
   can rewrite them. That is the whole fix for the churn the agent lane had:
   an organizer flipping between "CWSA Japan" and the parent body, `notes`
   rewritten every week.
5. **Match** by canonical event URL, else adopt a stored row from another
   source that plainly describes the same competition.
6. **Ask** `prefetch_enrich` for `name_en`, `city`, `timezone` and `towboats`, only
   for events that are new or whose inputs moved.
7. **Diff and ingest**, then set `cancelled` from the postponed cards.

The parser can break silently when the site changes, so the run checks
itself and raises `cwsa.CwsaError` rather than writing a thin week: a season
list that parses to nothing, an event page without its block, or a list with
fewer than half the cards the last good run saw. `research` then alerts and
gives the agent its CWSA lane back for that run (`cli._cwsa_step`).
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier import countries, cwsa, iwwf_owned, prefetch_enrich
from wsnotifier.agent import AgentFailure
from wsnotifier.config import Config
from wsnotifier.ingest import Counts, ingest
from wsnotifier.iwwf_research import SET_FIELDS, _squash, boat_undecided, boats_still_match, diff
from wsnotifier.models import Event, Report
from wsnotifier.validate import validate_payload

#: CWSA's tiers to `level`. The tier is CWSA's own ranking-points scale: only
#: the World Championship is Diamond, and the three continental championships
#: are Platinum. Everything below is a stop on CWSA's world tour.
LEVELS = {
    "diamond": "world",
    "platinum": "continental",
    "gold": "pro_tour",
    "silver": "pro_tour",
    "bronze": "pro_tour",
}

SANCTIONING_BODY = "Competitive Wake Surf Association (CWSA)"

#: Each season's card count, on the report comment, for the next run's count
#: guard: `cwsa cards: 2026=24 2027=3`.
COUNT_LINE = re.compile(r"cwsa cards:((?:\s+\d{4}=\d+)+)")


def level_for(tier: str | None) -> str:
    """A tier to a level. An unknown tier is `local`, the most conservative."""
    return LEVELS.get((tier or "").strip().casefold(), "local")


def seasons(today: dt.date) -> tuple[int, int]:
    """The two season lists that can hold the window: this year's and the next.

    A CWSA season starts in October of the year before its name, so in
    October the next season's events may already be in the window.
    """
    return today.year, today.year + 1


@dataclass(slots=True)
class Candidate:
    """One CWSA event as this run read it."""

    #: `2026/world-championship`: the season and slug, also the enrichment key.
    key: str
    card: cwsa.Card
    page: dict[str, Any]
    record: dict[str, Any]

    @property
    def towboat_raw(self) -> str | None:
        return self.page.get("towboat")


def build_candidate(card: cwsa.Card, page: dict[str, Any]) -> Candidate:
    """A card and its page as schema fields, minus the four `prefetch_enrich` supplies."""
    lines = page["location"]
    country = lines[-1].rsplit(",", 1)[-1].strip()
    # "USA" as `ingest` stores it; what resolves to nothing is left for it to refuse.
    resolved = countries.event_country(country)
    country = resolved[0] if resolved else country
    head = [part.strip() for part in lines[0].split(",")] if len(lines) > 1 else []
    url = cwsa.canonical_url(card.url) or card.url
    season, slug = cwsa.slug_of(url) or (0, url)
    record: dict[str, Any] = {
        "name": card.name,
        "start_date": page["start"].isoformat(),
        "end_date": page["end"].isoformat() if page["end"] else None,
        "date_confidence": "confirmed",
        "level": level_for(page.get("level") or card.tier),
        "country": country or None,
        "venue": ", ".join(head[:-1]) or None,
        "sanctioning_body": SANCTIONING_BODY,
        "wakesurf_only": True,
        "source_url": url,
    }
    if boat_undecided(page.get("towboat")):
        record["towboats"] = []
    return Candidate(key=f"{season}/{slug}", card=card, page=page, record=record)


def enrichment_needs(candidate: Candidate, stored: Event | None) -> set[str]:
    """Which of the four model-supplied fields this event needs asking for.

    The same rules as `iwwf_research.enrichment_needs`: a stored event whose
    name, place, country and boat did not move is not asked about.
    """
    boat_needed = not boat_undecided(candidate.towboat_raw)
    if stored is None:
        return {"name_en", "city", "timezone"} | ({"towboats"} if boat_needed else set())
    needs: set[str] = set()
    if stored.name != candidate.record["name"]:
        needs.add("name_en")
    if not stored.city or _squash(stored.city) not in _squash(" ".join(candidate.page["location"])):
        needs.add("city")
    if not stored.timezone or countries.canonical(stored.country) != countries.canonical(
        candidate.record.get("country")
    ):
        needs.add("timezone")
    if boat_needed and not boats_still_match(stored.towboats, candidate.towboat_raw):
        needs.add("towboats")
    return needs


def enrichment_item(candidate: Candidate) -> dict[str, Any]:
    lines = candidate.page["location"]
    return {
        "key": candidate.key,
        "name": candidate.record["name"],
        "country": candidate.record.get("country"),
        "location": lines[0],
        "area": lines[1] if len(lines) > 1 else None,
        "towboat": None if boat_undecided(candidate.towboat_raw) else candidate.towboat_raw,
    }


def _same_spelling(stored: Event, record: dict[str, Any]) -> None:
    """Drop what differs from the stored row only in how it is written.

    CWSA prints "VOLGA RIVER" where a row says "Volga River", and "Chinese
    Taipei" where one says "Taiwan". Neither is a correction.
    """
    venue = record.get("venue")
    if venue and stored.venue and venue.casefold() == stored.venue.casefold():
        del record["venue"]
    country = record.get("country")
    if country and countries.canonical(country) == countries.canonical(stored.country):
        del record["country"]


# --- the run -------------------------------------------------------------


@dataclass(slots=True)
class Outcome:
    payload: dict[str, Any]
    #: Cards per season list read: {2026: 24}.
    cards: dict[int, int] = field(default_factory=dict)
    #: Cards in the window, online and postponed ones included.
    in_window: int = 0
    online: int = 0
    adopted: list[str] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    #: Stored rows this run set `cancelled` on, and cleared it on.
    cancelled: list[str] = field(default_factory=list)
    reinstated: list[str] = field(default_factory=list)
    #: Stored upcoming CWSA events on no list that parsed. Alerted, never cancelled.
    missing: list[str] = field(default_factory=list)
    enrich_called: bool = False
    enrich_failed: bool = False
    enrich_cost_usd: Decimal | None = None
    enrich_failure: AgentFailure | None = None
    counts: Counts | None = None
    #: Postponed cards of stored events, by their stored row: set after ingest.
    postponed: list[Event] = field(default_factory=list)
    #: Stored cancelled rows whose card is listed as running again.
    relisted: list[Event] = field(default_factory=list)

    def count_line(self) -> str:
        return "cwsa cards: " + " ".join(f"{season}={n}" for season, n in sorted(self.cards.items()))

    def summary(self) -> str:
        payload = self.payload
        line = (
            f"CWSA: {self.in_window} card(s) in the window; "
            f"{len(payload['new_events'])} new, {len(payload['changed_events'])} changed, "
            f"{len(payload['verified_unchanged'])} unchanged"
        )
        extras = []
        if self.online:
            extras.append(f"{self.online} online event(s) skipped")
        if self.adopted:
            extras.append(f"adopted {len(self.adopted)} row(s) found elsewhere: {', '.join(self.adopted)}")
        if self.incomplete:
            extras.append(f"skipped as incomplete: {', '.join(self.incomplete)}")
        if self.cancelled:
            extras.append(f"postponed on CWSA: {', '.join(self.cancelled)}")
        if self.reinstated:
            extras.append(f"no longer postponed: {', '.join(self.reinstated)}")
        if self.missing:
            extras.append(f"no longer on CWSA's lists, left as stored: {', '.join(self.missing)}")
        if self.enrich_called:
            extras.append("enrichment failed" if self.enrich_failed else "enriched")
        text = line + ("; " + "; ".join(extras) if extras else "") + "."
        note = self.counts.country_note if self.counts else ""
        if note:
            text = f"{text} {note}"
        return f"{text}\n{self.count_line()}"


def last_counts(session: Session, before: int | None = None) -> dict[int, int]:
    """Each season's card count as the last run that read it recorded it."""
    stmt = select(Report.comment).where(Report.comment.like("%cwsa cards:%"))
    if before is not None:
        stmt = stmt.where(Report.id != before)
    for comment in session.scalars(stmt.order_by(Report.id.desc()).limit(1)):
        match = COUNT_LINE.search(comment or "")
        if match:
            return {
                int(season): int(n)
                for season, n in (pair.split("=") for pair in match.group(1).split())
            }
    return {}


def read_cards(session: Session, today: dt.date, fetch, report_id: int | None) -> dict[int, list[cwsa.Card]]:
    """Both season lists, checked. Raises `cwsa.CwsaError` when one cannot be trusted."""
    previous = last_counts(session, before=report_id)
    found: dict[int, list[cwsa.Card]] = {}
    this_season, next_season = seasons(today)
    for season in (this_season, next_season):
        raw = fetch(cwsa.season_url(season))
        if raw is None:
            if season == this_season:
                raise cwsa.CwsaError(f"{cwsa.season_url(season)}: no season list (404)")
            continue
        cards = cwsa.parse_season(raw)
        if not cards:
            raise cwsa.CwsaError(
                f"{cwsa.season_url(season)} loaded but parsed to no cards: the markup moved"
            )
        if season in previous and len(cards) * 2 < previous[season]:
            raise cwsa.CwsaError(
                f"{cwsa.season_url(season)} parsed to {len(cards)} card(s), "
                f"against {previous[season]} last time: the markup moved"
            )
        found[season] = cards
    return found


def owned_events(session: Session) -> dict[str, Event]:
    """Stored events whose source is a thecwsa.org event page, by canonical URL."""
    owned: dict[str, Event] = {}
    for event in iwwf_owned.select_prefetched(session, iwwf_owned.CWSA_HOSTS, upcoming_only=False):
        url = cwsa.canonical_url(event.source_url)
        if url:
            owned.setdefault(url, event)
    return owned


def build_payload(
    session: Session,
    cfg: Config,
    lists: dict[int, list[cwsa.Card]],
    today: dt.date,
    fetch,
    *,
    enrich=None,
    log_path: Path | None = None,
) -> Outcome:
    """Everything up to ingest. Writes nothing to the database."""
    enrich = enrich or prefetch_enrich.enrich
    window_end = today + dt.timedelta(days=cfg.lookahead_days)
    owned = owned_events(session)
    others = [
        e
        for e in session.scalars(select(Event))
        if not iwwf_owned.is_prefetched_url(e.source_url)
    ]
    outcome = Outcome(payload={}, cards={season: len(cards) for season, cards in lists.items()})

    listed: set[str] = set()
    matched: list[tuple[Candidate, Event | None]] = []
    for card in (card for cards in lists.values() for card in cards):
        url = cwsa.canonical_url(card.url) or card.url
        listed.add(url)
        stored = owned.get(url)
        if card.postponed:
            if stored is not None and not stored.cancelled:
                last_day = stored.end_date or stored.start_date
                if last_day >= today:
                    outcome.postponed.append(stored)
            continue
        if stored is not None and stored.cancelled:
            outcome.relisted.append(stored)
        if card.start is None or card.start > window_end or (card.end or card.start) < today:
            continue
        outcome.in_window += 1
        if card.online:
            outcome.online += 1
            continue
        raw = fetch(url)
        page = cwsa.parse_event(raw) if raw is not None else None
        if page is None:
            raise cwsa.CwsaError(f"{url}: no Dates/Location block on the event page")
        candidate = build_candidate(card, page)
        if stored is None:
            stored = iwwf_owned.find_match(candidate.record, others)
            if stored is not None:
                outcome.adopted.append(f"{stored.name!r} -> {candidate.record['name']!r}")
                others.remove(stored)
        matched.append((candidate, stored))

    for url, event in owned.items():
        last_day = event.end_date or event.start_date
        if url not in listed and last_day >= today and not event.cancelled:
            outcome.missing.append(event.name)

    needs = {c.key: enrichment_needs(c, s) for c, s in matched}
    items = [enrichment_item(c) for c, _ in matched if needs[c.key]]
    result = enrich(cfg, items, log_path=log_path)
    outcome.enrich_called = result.called
    outcome.enrich_cost_usd = result.cost_usd
    outcome.enrich_failed = bool(items) and result.answer is None
    outcome.enrich_failure = result.failure
    answer = result.answer or {}

    new_events: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    verified: list[str] = []
    for candidate, stored in matched:
        record = dict(candidate.record)
        got = answer.get(candidate.key)
        for name in needs[candidate.key]:
            value = got.get(name) if got else None
            if stored is None:
                record[name] = [] if name == "towboats" and value is None else value
            elif value is not None and not (name == "towboats" and not value):
                record[name] = value

        if stored is None:
            if not record.get("country") or not (record.get("city") or record.get("venue")):
                outcome.incomplete.append(candidate.record["name"])
                continue
            for name in Event.SCHEMA_FIELDS:
                record.setdefault(name, [] if name in SET_FIELDS else None)
            new_events.append({name: record[name] for name in Event.SCHEMA_FIELDS})
            continue

        _same_spelling(stored, record)
        changes = diff(stored, record, page_loaded=True)
        if changes:
            changed.append({"id": str(stored.id), **changes})
        else:
            verified.append(str(stored.id))

    outcome.payload = {
        "new_events": new_events,
        "changed_events": changed,
        "verified_unchanged": verified,
        "report": {"comment": "", "suggested_sources": []},
    }
    outcome.payload["report"]["comment"] = outcome.summary()
    return outcome


def apply_cancellations(outcome: Outcome) -> None:
    """Set `cancelled` on postponed stored events, and clear it on relisted ones."""
    for event in outcome.postponed:
        event.cancelled = True
        outcome.cancelled.append(event.name)
    for event in outcome.relisted:
        event.cancelled = False
        outcome.reinstated.append(event.name)


def run(
    session: Session,
    cfg: Config,
    report: Report,
    *,
    today: dt.date | None = None,
    fetch=None,
    enrich=None,
    dry_run: bool = False,
    log_path: Path | None = None,
) -> Outcome:
    """Read, check, diff, ingest and set `cancelled`. Raises `cwsa.CwsaError`.

    Leaves the transaction to the caller, like `ingest`. With `dry_run` the
    payload is built and validated, and nothing is written.
    """
    today = today or dt.datetime.now(dt.timezone.utc).date()
    fetch = fetch or cwsa.read_page
    lists = read_cards(session, today, fetch, report.id)
    outcome = build_payload(session, cfg, lists, today, fetch, enrich=enrich, log_path=log_path)
    validate_payload(outcome.payload, cfg.schema_path, "cwsa-research payload")
    if dry_run:
        return outcome
    outcome.counts = ingest(session, outcome.payload, report)
    apply_cancellations(outcome)
    outcome.payload["report"]["comment"] = report.comment = outcome.summary()
    return outcome
