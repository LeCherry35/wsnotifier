"""IWWF research: the EMS calendar into the events table, without a skill.

`wsnotifier iwwf-research` on its own, and the first step of `research`.

1. **Fetch** the window's wakesurf competitions and their detail pages
   (`iwwf.fetch_leads`).
2. **Read** each page's template (`iwwf.parse_detail`) into an event record.
   Everything a label states is taken as stated, and the rules for turning it
   into a record live here, once, instead of in a prompt read afresh each run.
3. **Match** each record to the stored row with the same EMS id. Failing that,
   to a stored row from another source that plainly describes the same
   competition, which this run then adopts (`iwwf_owned.same_competition`).
   Neither step is a judgement call: the id is a key, and the fallback is a
   test that logs what it matched.
4. **Ask** a small model only for the fields no label states (`prefetch_enrich`),
   and only for events that are new or whose inputs moved.
5. **Diff and ingest** through the same contract and the same `ingest` the
   agent's output goes through, so a record from here gets no easier ride.
6. **Re-check** stored upcoming competitions the window left out
   (`recheck_missing`): a postponed one comes back as a lead, a cancelled one
   sets `cancelled` (`apply_cancellations`).

Why this is not the agent's job any more: the pages are one template, and
having a model re-read the template every week produced a new reading every
week - categories with and without Surf/Skim, `sanctioning_body` changing
between IWWF, the national federation and null, a towboat read as "Axix A24".
The research orchestrator then spent a paragraph of every report explaining
which of those it had declined to apply.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wsnotifier import countries, iwwf, iwwf_owned, iwwfea, prefetch_enrich
from wsnotifier.agent import AgentFailure
from wsnotifier.config import Config
from wsnotifier.ingest import Counts, ingest
from wsnotifier.models import Event, Report
from wsnotifier.validate import validate_payload

#: IWWF's competition types, long form, to `level`. Only its own type grants a
#: title: an "International competition" named "European Cup" is
#: `international`, not `continental`.
LEVELS = {
    "world championships": "world",
    "confederation championships": "continental",
    "national championships": "national",
    "national competition": "national",
    "international competition": "international",
}

#: The grid's abbreviations, for a lead whose detail page did not load.
TYPE_ABBREVIATIONS = {
    "WC": "World Championships",
    "NatCH": "National Championships",
    "NAT": "National competition",
    "INTER": "International competition",
    "RG": "Regional competition",
    "GSRT": "Grassroot competition",
}

#: Words that make a wakesurf-listed competition a combined weekend. Checked
#: against the name, the attachment filenames and the free-text information
#: block - the only three places a page admits to other disciplines.
OTHER_DISCIPLINES = re.compile(
    r"wake\s*board|water\s*-?\s*ski|kneeboard|wake\s*skate|slalom|barefoot", re.I
)

#: A boat nobody has chosen yet. Not a boat.
UNDECIDED_BOAT = re.compile(r"^\s*(to\s+be\s+advised|tba|tbd|tbc|n/?a|-+)\s*$", re.I)

#: Fields whose empty value on a page that loaded is a fact about the event,
#: so a correction may clear them. Every other empty value is "not read" and is
#: left out of a correction - see `diff`.
CLEARABLE = frozenset({"registration_deadline", "judges_url", "towboats"})

#: Fields compared as sets: the same divisions or boats in another order are
#: the same value.
SET_FIELDS = frozenset({"categories", "towboats"})


def level_for(competition_type: str | None) -> str:
    """IWWF's own type to a level. Anything unrecognised is `local`."""
    text = (competition_type or "").strip()
    text = TYPE_ABBREVIATIONS.get(text, text).casefold()
    if text in LEVELS:
        return LEVELS[text]
    if "world championship" in text:
        return "world"
    if "confederation championship" in text or "continental championship" in text:
        return "continental"
    return "local"


def _squash(text: str | None) -> str:
    return "".join(iwwf_owned._fold(text or "").split())


def boat_undecided(raw: str | None) -> bool:
    return raw is None or not raw.strip() or bool(UNDECIDED_BOAT.match(raw))


def boats_still_match(stored: list[str] | None, raw: str | None) -> bool:
    """Whether the stored boats are still what the page prints.

    Every word of every stored boat has to appear in the page's value, spacing
    and punctuation aside: "Nautique G23" survives "G-23 Super Air Nautique
    2018", and "Axix A24" does not survive "AXIS A24". That keeps a stored,
    already-normalised boat from being re-asked for every week.
    """
    if not stored or boat_undecided(raw):
        return False
    page = _squash(raw)
    return all(
        word in page
        for boat in stored
        for word in iwwf_owned._fold(boat).split()
    )


def _notes(detail: dict[str, Any], lead: dict[str, Any]) -> str:
    """The page's facts that have no column, in one fixed sentence."""
    head = detail.get("type") or "IWWF competition"
    rating = detail.get("rating")
    if rating and re.match(r"^\d+\s*STAR$", rating, re.I):
        head += f" ({rating} homologation)"
    parts = [head]
    if detail.get("open_to_foreign") is not None:
        parts.append(
            "open to foreign skiers" if detail["open_to_foreign"] else "closed to foreign skiers"
        )
    if detail.get("cash_prize") is not None:
        parts.append("cash prize" if detail["cash_prize"] else "no cash prize")
    if lead.get("is_pending_approval"):
        parts.append("pending IWWF approval")
    if lead.get("dates_agree") is False:
        parts.append("the calendar's dates and its printed date label disagree")
    note = ", ".join(parts) + "."
    if detail.get("code"):
        note += f" Competition code {detail['code']}."
    return note


@dataclass(slots=True)
class Candidate:
    """One EMS competition as this run read it."""

    key: str
    lead: dict[str, Any]
    detail: dict[str, Any] | None
    #: Schema fields this run can vouch for. Enriched fields are added later.
    record: dict[str, Any]

    @property
    def towboat_raw(self) -> str | None:
        return (self.detail or {}).get("towboat")


def build_candidate(lead: dict[str, Any]) -> Candidate | None:
    """A lead as schema fields, minus the four `prefetch_enrich` supplies.

    Without a detail page only the grid's own fields are known, and the record
    says nothing about the rest - it can correct a stored event's dates, never
    create one.
    """
    if not lead.get("competition_id") or not lead.get("detail_url"):
        return None
    detail = iwwf.parse_detail(lead.get("detail_text"))
    pending = bool(lead.get("is_pending_approval"))
    record: dict[str, Any] = {
        "name": lead["name"],
        "start_date": lead["start_date"],
        "end_date": lead["end_date"],
        "date_confidence": (
            "tentative" if pending or lead.get("dates_agree") is False else "confirmed"
        ),
        "level": level_for((detail or {}).get("type") or lead.get("competition_type")),
        "venue": (detail or {}).get("site") or lead.get("site_name"),
        "source_url": lead["detail_url"],
        "sanctioning_body": "IWWF",
    }
    if detail is not None:
        haystack = " ".join(
            [lead["name"], *lead.get("attachments", []), detail.get("information") or ""]
        )
        # EMS prints a federation's name here ("Hong Kong, China"). Stored under
        # the country's one name, as `ingest` would, so `diff` compares like
        # with like; a name that resolves to nothing is left for it to refuse.
        raw_country = detail.get("country") or lead.get("country_code")
        resolved = countries.event_country(raw_country)
        record |= {
            "country": resolved[0] if resolved else raw_country,
            "organizer": detail.get("organizer"),
            "registration_deadline": detail.get("deadline"),
            "registration_url": None,
            "participants_url": None,
            "judges_url": lead["detail_url"] if detail.get("jury") else None,
            "categories": [*detail.get("disciplines", []), *detail.get("age_groups", [])],
            "notes": _notes(detail, lead),
            "wakesurf_only": not OTHER_DISCIPLINES.search(haystack),
        }
        if boat_undecided(detail.get("towboat")):
            record["towboats"] = []
    return Candidate(
        key=lead["competition_id"].lower(), lead=lead, detail=detail, record=record
    )


# --- matching and diffing ------------------------------------------------


def _comparable(field_name: str, value: Any) -> Any:
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, str):
        return value.strip()
    if field_name in SET_FIELDS and isinstance(value, list):
        return frozenset(str(v).strip() for v in value)
    return value


def _empty(value: Any) -> bool:
    return value is None or value == []


def diff(stored: Event, record: dict[str, Any], *, page_loaded: bool) -> dict[str, Any]:
    """The fields of `record` whose value differs from the stored row.

    A null or empty value is only a claim when the field is in `CLEARABLE` and
    the page loaded - the page printing no deadline is a fact, a page that
    failed to load is not. Anywhere else an empty value is left out, which
    leaves the stored value alone.
    """
    changes: dict[str, Any] = {}
    for name, value in record.items():
        current = getattr(stored, name)
        if _empty(value):
            if name in CLEARABLE and page_loaded and not _empty(current):
                changes[name] = value
            continue
        if _comparable(name, value) != _comparable(name, current):
            changes[name] = value
    return changes


def enrichment_needs(candidate: Candidate, stored: Event | None) -> set[str]:
    """Which of the four model-supplied fields this event needs asking for."""
    if candidate.detail is None:
        return set()
    boat_needed = not boat_undecided(candidate.towboat_raw)
    if stored is None:
        return {"name_en", "city", "timezone"} | ({"towboats"} if boat_needed else set())

    needs: set[str] = set()
    record = candidate.record
    if stored.name != record["name"]:
        needs.add("name_en")
    place = " ".join(
        filter(None, [candidate.detail.get("header_location"), candidate.detail.get("area")])
    )
    if not stored.city or _squash(stored.city) not in _squash(place):
        needs.add("city")
    if not stored.timezone or countries.canonical(stored.country) != countries.canonical(
        record.get("country")
    ):
        needs.add("timezone")
    if boat_needed and not boats_still_match(stored.towboats, candidate.towboat_raw):
        needs.add("towboats")
    return needs


def enrichment_item(candidate: Candidate) -> dict[str, Any]:
    detail = candidate.detail or {}
    return {
        "key": candidate.key,
        "name": candidate.record["name"],
        "country": candidate.record.get("country"),
        "location": detail.get("header_location"),
        "area": detail.get("area"),
        "towboat": None if boat_undecided(candidate.towboat_raw) else candidate.towboat_raw,
    }


# --- the run -------------------------------------------------------------


@dataclass(slots=True)
class Recheck:
    """Stored competitions the window left out, looked up directly (`recheck_missing`)."""

    #: How many were missing from the window.
    asked: int = 0
    #: Their EMS ids that EMS lists as cancelled, and their stored names.
    cancelled_ids: set[str] = field(default_factory=set)
    cancelled: list[str] = field(default_factory=list)
    #: Names EMS no longer lists at all. Left as stored, for the operator.
    not_on_ems: list[str] = field(default_factory=list)
    #: The lookup's own error, if it failed.
    failed: str | None = None


@dataclass(slots=True)
class Outcome:
    payload: dict[str, Any]
    #: One line per adopted row: stored name -> IWWF name.
    adopted: list[str] = field(default_factory=list)
    #: Leads that could not become an event: no detail page, or no location.
    incomplete: list[str] = field(default_factory=list)
    leads: int = 0
    details_failed: int = 0
    enrich_called: bool = False
    enrich_failed: bool = False
    enrich_cost_usd: Decimal | None = None
    enrich_failure: AgentFailure | None = None
    codes: dict[str, str] = field(default_factory=dict)
    counts: Counts | None = None
    recheck: Recheck = field(default_factory=Recheck)
    #: Stored rows whose `cancelled` flag this run cleared.
    reinstated: list[str] = field(default_factory=list)
    #: Leads under an EMS id merged into a row whose own id EMS also lists.
    merged_skipped: list[str] = field(default_factory=list)

    def summary(self) -> str:
        payload = self.payload
        line = (
            f"IWWF: {self.leads} competition(s) on EMS; "
            f"{len(payload['new_events'])} new, {len(payload['changed_events'])} changed, "
            f"{len(payload['verified_unchanged'])} unchanged"
        )
        extras = []
        if self.adopted:
            extras.append(f"adopted {len(self.adopted)} row(s) found elsewhere: {', '.join(self.adopted)}")
        if self.details_failed:
            extras.append(f"{self.details_failed} detail page(s) failed")
        if self.incomplete:
            extras.append(f"skipped as incomplete: {', '.join(self.incomplete)}")
        recheck = self.recheck
        if recheck.asked:
            extras.append(f"re-checked {recheck.asked} stored competition(s) missing from the window")
        if recheck.failed:
            extras.append(f"re-check failed: {recheck.failed}")
        if recheck.cancelled:
            extras.append(f"cancelled on EMS: {', '.join(recheck.cancelled)}")
        if recheck.not_on_ems:
            extras.append(f"no longer on EMS, left as stored: {', '.join(recheck.not_on_ems)}")
        if self.reinstated:
            extras.append(f"no longer cancelled: {', '.join(self.reinstated)}")
        if self.merged_skipped:
            extras.append(f"merged duplicate still on EMS, skipped: {', '.join(self.merged_skipped)}")
        if self.enrich_called:
            extras.append("enrichment failed" if self.enrich_failed else "enriched")
        text = line + ("; " + "; ".join(extras) if extras else "") + "."
        note = self.counts.country_note if self.counts else ""
        return f"{text} {note}" if note else text


def build_payload(
    session: Session,
    cfg: Config,
    leads_payload: dict[str, Any],
    *,
    enrich=None,
    log_path: Path | None = None,
    recheck: Recheck | None = None,
) -> Outcome:
    """Everything up to ingest. Writes nothing to the database."""
    # Looked up per call, not bound as a default, so a stubbed module attribute
    # is the one that runs.
    enrich = enrich or prefetch_enrich.enrich
    # Every owned row, past ones included: an edition EMS has moved forward out
    # of the past is still the same competition id, not a new event.
    owned = {
        iwwf_owned.competition_id(e.source_url): e
        for e in iwwf_owned.select_owned(session, upcoming_only=False)
    }
    others = [
        e for e in session.scalars(select(Event)) if not iwwf_owned.is_iwwf_url(e.source_url)
    ]
    # EMS ids of rows `dedupe --events` folded into another (merged_source_urls),
    # so EMS listing one again updates the keeper instead of re-inserting it.
    merged: dict[str, Event] = {}
    with_merged = select(Event).where(func.cardinality(Event.merged_source_urls) > 0)
    for event in session.scalars(with_merged):
        for url in event.merged_source_urls:
            key = iwwf_owned.competition_id(url)
            if key and key not in owned:
                merged.setdefault(key, event)
    listed = {(lead.get("competition_id") or "").lower() for lead in leads_payload["leads"]}

    outcome = Outcome(
        payload={},
        leads=len(leads_payload["leads"]),
        details_failed=leads_payload.get("details_failed", 0),
        recheck=recheck or Recheck(),
    )

    matched: list[tuple[Candidate, Event | None]] = []
    for lead in leads_payload["leads"]:
        candidate = build_candidate(lead)
        if candidate is None:
            outcome.incomplete.append(lead.get("name") or "?")
            continue
        stored = owned.get(candidate.key)
        if stored is None and candidate.key in merged:
            keeper = merged[candidate.key]
            if iwwf_owned.competition_id(keeper.source_url) in listed:
                # Both ids are on EMS: the keeper's own lead speaks for it.
                outcome.merged_skipped.append(candidate.record["name"])
                continue
            stored = keeper
            candidate.record["source_url"] = keeper.source_url
        if stored is None and candidate.detail is not None:
            stored = iwwf_owned.find_match(candidate.record, others)
            if stored is not None:
                outcome.adopted.append(f"{stored.name!r} -> {candidate.record['name']!r}")
                others.remove(stored)
        if candidate.detail and candidate.detail.get("code"):
            outcome.codes[candidate.record["source_url"]] = candidate.detail["code"]
        matched.append((candidate, stored))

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
            if candidate.detail is None or not record.get("country") or not (
                record.get("city") or record.get("venue")
            ):
                outcome.incomplete.append(candidate.record["name"])
                continue
            for name in Event.SCHEMA_FIELDS:
                record.setdefault(name, [] if name in SET_FIELDS else None)
            new_events.append({name: record[name] for name in Event.SCHEMA_FIELDS})
            continue

        changes = diff(stored, record, page_loaded=candidate.detail is not None)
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


def missing_owned(
    session: Session, leads: list[dict[str, Any]], today: dt.date
) -> dict[str, Event]:
    """Stored, not yet finished EMS competitions this window's leads left out.

    The window drops cancelled rows and rows outside it, so these are exactly
    the ones EMS may have cancelled or postponed - `recheck_missing` asks.
    """
    listed = {(lead.get("competition_id") or "").lower() for lead in leads}
    missing: dict[str, Event] = {}
    for event in iwwf_owned.select_owned(session, upcoming_only=False):
        key = iwwf_owned.competition_id(event.source_url)
        last_day = event.end_date or event.start_date
        if key and key not in listed and last_day >= today:
            missing[key] = event
    return missing


def recheck_missing(
    session: Session,
    leads_payload: dict[str, Any],
    today: dt.date,
    fetch_by_id,
) -> tuple[dict[str, Any], Recheck]:
    """The window's leads plus what EMS now says about the stored ones it missed.

    A postponed competition comes back as an ordinary lead, so `build_payload`
    corrects its dates like any other. A cancelled one comes back as an id
    only, for `apply_cancellations`. A failed lookup is logged, not raised: it
    costs this run the re-check, not the window.
    """
    recheck = Recheck()
    missing = missing_owned(session, leads_payload["leads"], today)
    if not missing:
        return leads_payload, recheck

    recheck.asked = len(missing)
    try:
        found = fetch_by_id(set(missing), today)
    except iwwf.IwwfError as exc:
        recheck.failed = str(exc)
        return leads_payload, recheck

    recheck.cancelled_ids = {i.lower() for i in found["cancelled"]} & set(missing)
    returned = {lead["competition_id"].lower() for lead in found["leads"]}
    for key, event in missing.items():
        if key in recheck.cancelled_ids:
            recheck.cancelled.append(event.name)
        elif key not in returned:
            recheck.not_on_ems.append(event.name)
    merged = dict(leads_payload)
    merged["leads"] = [*leads_payload["leads"], *found["leads"]]
    merged["details_failed"] = leads_payload.get("details_failed", 0) + found["details_failed"]
    return merged, recheck


def apply_cancellations(
    session: Session, outcome: Outcome, leads: list[dict[str, Any]]
) -> None:
    """Set `cancelled` from EMS: on for its cancelled ids, off for any it lists.

    Only touches rows whose flag actually moves. Clearing one is named in the
    outcome; setting one already is, as `recheck.cancelled`.
    """
    listed = {(lead.get("competition_id") or "").lower() for lead in leads}
    for event in iwwf_owned.select_owned(session, upcoming_only=False):
        key = iwwf_owned.competition_id(event.source_url)
        if key in outcome.recheck.cancelled_ids:
            event.cancelled = True
        elif key in listed and event.cancelled:
            event.cancelled = False
            outcome.reinstated.append(event.name)


def run(
    session: Session,
    cfg: Config,
    report: Report,
    *,
    today: dt.date | None = None,
    fetch=None,
    fetch_by_id=None,
    enrich=None,
    dry_run: bool = False,
    log_path: Path | None = None,
) -> Outcome:
    """Fetch, read, diff, ingest and set `cancelled`. Raises `iwwf.IwwfError`
    if EMS is down.

    Leaves the transaction to the caller, like `ingest`. With `dry_run` the
    payload is built and validated, and nothing is written.
    """
    today = today or dt.datetime.now(dt.timezone.utc).date()
    leads_payload = (fetch or iwwf.fetch_leads)(today, cfg.lookahead_days)
    leads_payload, recheck = recheck_missing(
        session, leads_payload, today, fetch_by_id or iwwf.fetch_by_id
    )
    outcome = build_payload(
        session, cfg, leads_payload, enrich=enrich, log_path=log_path, recheck=recheck
    )
    validate_payload(outcome.payload, cfg.schema_path, "iwwf-research payload")
    if dry_run:
        return outcome

    outcome.counts = ingest(session, outcome.payload, report)
    session.flush()
    for source_url, code in outcome.codes.items():
        for event in session.scalars(select(Event).where(Event.source_url == source_url)):
            # EMS hands out a code to every competition, scored on iwwfed-ea or
            # not, and a stored code is read everywhere as "this one is there":
            # start-list links, results, the results agent standing aside. So it
            # is stored only once the platform has the page; until then the
            # event-day probe keeps asking (`cli._probe_iwwfea`).
            if event.iwwf_ea_code is None and iwwfea.has_page(code) is True:
                event.iwwf_ea_code = code
    apply_cancellations(session, outcome, leads_payload["leads"])
    return outcome
