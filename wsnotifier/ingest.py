"""Write the validated payload into the database. One transaction, one report row."""

from __future__ import annotations

import datetime as dt
import urllib.parse
import zoneinfo
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier import countries, iwwf_owned
from wsnotifier import locations as locations_mod
from wsnotifier import resources as resources_mod
from wsnotifier.models import Event, Report

DATE_FIELDS = ("start_date", "end_date", "registration_deadline")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


@dataclass(frozen=True, slots=True)
class Counts:
    new: int
    changed: int
    verified: int
    #: Events now pointing at the platform they were found on. Deterministic
    #: work, not the agent's - see wsnotifier/resources.py:link_events.
    linked: int = 0
    #: Events with no platform row to point at. Expected to be large while the
    #: resources table is young; it is what a targeted `wsnotifier source` run
    #: exists to shrink.
    unlinked: int = 0
    #: Ids in `changed_events` matching no stored event. Dropped rather than
    #: inserted as a discovery: the agent was handed these ids, so one it cannot
    #: match is a mistake, not a find. Counted for the same reason
    #: `resources.unmatched_count` is - a number that climbs is the hallucination
    #: detector.
    unmatched: int = 0
    #: Zone names the agent returned that `zoneinfo` does not recognise. Stored
    #: as null and counted; see `_timezone_or_none`.
    bad_timezones: int = 0
    #: Corrections that tried to clear an event's last city or venue. Applied
    #: without that one clear; see `_keep_a_location`.
    refused_clears: int = 0
    #: What the agent returned about competitions a prefetch step owns, dropped
    #: rather than applied - one human-readable line each. See `_without_prefetched`.
    owned_skipped: tuple[str, ...] = ()
    #: Events a correction moved to another place (`locations.link_locations`).
    relocated: int = 0
    #: Places seen for the first time.
    new_locations: int = 0
    #: Records whose country names no country `countries.event_country` knows -
    #: one human-readable line each. A new event is skipped, a correction keeps
    #: the stored country; see `_country_or_none`.
    bad_countries: tuple[str, ...] = ()

    @property
    def country_note(self) -> str:
        """`bad_countries` as one sentence for the report row, or ""."""
        if not self.bad_countries:
            return ""
        return f"Unrecognised country, not stored: {'; '.join(self.bad_countries)}."


def _timezone_or_none(value: Any) -> tuple[str | None, bool]:
    """(zone, was_rejected). An unrecognised zone becomes null rather than raising.

    A bad zone costs one event its retry deadline, which then falls back to UTC.
    Failing the whole ingest over it would cost forty good events their existence,
    and the payload has already passed the schema - "is this a real IANA name" is
    a question only the tz database can answer, and it answers it here.
    """
    if value is None:
        return None, False
    if str(value) in zoneinfo.available_timezones():
        return str(value), False
    return None, True


def _country_or_none(value: Any) -> str | None:
    """The one name this country is stored under, or None if it is not a country.

    "Hong Kong, China" passes the schema - it is a non-empty string - and only
    an ISO lookup can say it is a federation's name rather than a country's.
    Like a bad zone, a miss costs one event and never the whole ingest; unlike
    one, it costs that event its row, because the country is printed in every
    post about it.
    """
    found = countries.event_country(value)
    return found[0] if found else None


def _coerce(field: str, value: Any) -> Any:
    """One schema value as its column type. Dates and times arrive as strings."""
    if isinstance(value, str) and field in DATE_FIELDS:
        return dt.date.fromisoformat(value)
    return value


def _to_event_kwargs(record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """A whole new event's fields, as column values. Returns (kwargs, bad zone).

    `country` is None when it did not resolve, which the caller must not insert.
    """
    kwargs = {field: _coerce(field, record[field]) for field in Event.SCHEMA_FIELDS}
    kwargs["timezone"], rejected = _timezone_or_none(kwargs["timezone"])
    kwargs["country"] = _country_or_none(kwargs["country"])
    return kwargs, rejected


def _to_change_kwargs(record: dict[str, Any]) -> tuple[dict[str, Any], bool, bool]:
    """Only the fields a correction actually names. Returns (kwargs, bad zone,
    bad country).

    Absence is the point: a field this record does not mention is one the agent
    is saying nothing about, so it must not appear in the result at all. An
    explicit null does appear, and means the source no longer carries the value.
    """
    kwargs = {
        field: _coerce(field, record[field])
        for field in Event.SCHEMA_FIELDS
        if field in record
    }

    # A zone the tz database does not know is a malformed claim, not a claim of
    # removal, so it is dropped rather than written - which for a correction is
    # the difference between ignoring a mistake and letting one delete a stored
    # zone that was right. An explicit null still clears: that one IS a claim.
    rejected = False
    if kwargs.get("timezone") is not None:
        zone, rejected = _timezone_or_none(kwargs["timezone"])
        if rejected:
            del kwargs["timezone"]
        else:
            kwargs["timezone"] = zone

    # Likewise a country that is not one: the stored country stays.
    bad_country = False
    if "country" in kwargs:
        country = _country_or_none(kwargs["country"])
        if country is None:
            del kwargs["country"]
            bad_country = True
        else:
            kwargs["country"] = country
    return kwargs, rejected, bad_country


def _apply_changes(
    session: Session, records: list[dict[str, Any]]
) -> tuple[int, int, int, list[str]]:
    """Apply per-event corrections. Returns (matched, bad zones, refused clears,
    bad countries).

    A correction names only the fields that moved, and the two ways of not
    naming a value mean different things:

    - **Absent** - the agent is saying nothing about this field, so the stored
      value is kept. This is most fields on most corrections.
    - **Explicit null** - the agent is saying the source no longer carries this
      value, so the column is cleared.

    That distinction is the whole reason corrections are diffs rather than whole
    records. A complete re-extraction cannot express removal at all, because a
    null in it is indistinguishable from "this run did not find it".

    One exception, and it is the schema's own rule rather than a new one: an
    event must have a city or a venue. A correction that would clear the last of
    the two is applied without that clear, and counted. Everything else in the
    record still lands - the location rule should cost a stale venue, not a
    corrected date.

    An id matching no stored event is dropped and counted, never inserted. The
    agent was handed these ids from the known-events file; one it cannot match is
    a mistake rather than a discovery, and `new_events` is where discoveries go.
    """
    if not records:
        return 0, 0, 0, []

    by_id = {record["id"]: record for record in records}
    stored = {
        str(event.id): event
        for event in session.scalars(select(Event).where(Event.id.in_(list(by_id))))
    }

    matched = bad_zones = refused = 0
    bad_countries: list[str] = []
    for identifier, record in by_id.items():
        event = stored.get(identifier)
        if event is None:
            continue
        matched += 1
        kwargs, rejected, bad_country = _to_change_kwargs(record)
        bad_zones += rejected
        if bad_country:
            bad_countries.append(
                f"correction to {event.name!r}: country {record['country']!r}"
            )

        refused += _keep_a_location(event, kwargs)

        # Compared before writing, so `updated_at` means "this row is different
        # from what was first found" rather than "a run mentioned it". A
        # correction whose every value already matched - the agent noticing a
        # change the pipeline had already been told about - leaves the timestamp
        # alone, which is what makes it worth querying.
        touched = [f for f, value in kwargs.items() if getattr(event, f) != value]
        for field in touched:
            setattr(event, field, kwargs[field])
        if touched:
            event.updated_at = _now()
    return matched, bad_zones, refused, bad_countries


def _keep_a_location(event: Event, kwargs: dict[str, Any]) -> int:
    """Drop a clear that would leave the event with neither city nor venue.

    Mutates `kwargs`; returns how many clears it refused. The schema requires
    one of the two on every new event, and a correction has no business
    smuggling past a rule a discovery cannot.

    Only the clear is dropped, not the record: a correction that fixes the date
    and over-eagerly empties the venue should still fix the date.
    """
    refused = 0
    for field, other in (("city", "venue"), ("venue", "city")):
        clearing_this = field in kwargs and kwargs[field] is None
        if not clearing_this:
            continue
        # What the other column will hold once this record is applied - which is
        # not necessarily what it holds now, since one record can set one and
        # clear the other.
        other_after = kwargs[other] if other in kwargs else getattr(event, other)
        if other_after is None:
            del kwargs[field]
            refused += 1
    return refused


def _without_prefetched(
    session: Session, payload: dict[str, Any], hosts: tuple[str, ...]
) -> tuple[dict[str, Any], list[str]]:
    """The agent's payload minus anything about a competition Python owns.

    `iwwf-research` and `cwsa-research` read those competitions from the
    sources' own pages, and the research briefs say to skip everything in
    `covered`. This is what holds when a lane does not, so the rule does not
    rest on a prompt. `hosts` is this run's owned hosts (`iwwf_owned`):

    - a correction or a verification of an owned event is dropped;
    - a new event sourced from an owned host is dropped;
    - a new event that plainly describes an upcoming owned event - a
      federation's page for a covered national championship - is dropped.

    Returns the filtered payload and one line per drop, for the run log.
    """
    owned = iwwf_owned.select_prefetched(session, hosts, upcoming_only=False)
    by_id = {str(e.id): e for e in owned}
    today = _now().date()
    covered = [e for e in owned if (e.end_date or e.start_date) >= today]

    skipped: list[str] = []
    new_events = []
    for record in payload["new_events"]:
        if iwwf_owned.is_prefetched_url(record.get("source_url"), hosts):
            skipped.append(f"new {record.get('name')!r}: sourced from {_host(record)}")
            continue
        match = iwwf_owned.find_match(record, covered)
        if match is not None:
            skipped.append(f"new {record.get('name')!r}: likely duplicate of owned {match.name!r}")
            continue
        new_events.append(record)

    changed = []
    for record in payload["changed_events"]:
        event = by_id.get(record["id"])
        if event is not None:
            skipped.append(f"correction to owned event {event.name!r}")
            continue
        changed.append(record)

    verified = [i for i in payload["verified_unchanged"] if i not in by_id]
    if len(verified) != len(payload["verified_unchanged"]):
        skipped.append(
            f"{len(payload['verified_unchanged']) - len(verified)} verification(s) of owned events"
        )

    return (
        {**payload, "new_events": new_events, "changed_events": changed, "verified_unchanged": verified},
        skipped,
    )


def _host(record: dict[str, Any]) -> str:
    return urllib.parse.urlsplit(record.get("source_url") or "").hostname or "?"


def ingest(
    session: Session,
    payload: dict[str, Any],
    report: Report,
    *,
    protect: tuple[str, ...] = (),
) -> Counts:
    """Insert new_events, apply changed_events, fold the rest onto the report row.

    `changed_events` carries per-event diffs - an id and only the fields that
    moved - and each one is written onto its stored row. That is the only path
    by which a stored event is ever edited.

    `verified_unchanged` is counted and otherwise ignored: there is no column to
    stamp it onto yet. That count is the only trace that the compare-against-known
    pass ran.

    New events are inserted as given, under the country's one stored name
    (`_country_or_none`; an event whose country is not one is skipped) - apart
    from `protect` below there is no deterministic dedup guard, so a match the
    agent misses becomes a duplicate row. The daily export is what prevents that.

    `protect` is for the agent's payload: the hosts this run's prefetch steps
    own (`iwwf_owned.PREFETCH_HOSTS`). Whatever the agent said about their
    competitions is dropped (`_without_prefetched`).
    """
    owned_skipped: list[str] = []
    if protect:
        payload, owned_skipped = _without_prefetched(session, payload, protect)

    new_events = payload["new_events"]
    bad_timezones = 0
    new_locations = 0
    inserted = 0
    bad_countries: list[str] = []
    for record in new_events:
        kwargs, rejected = _to_event_kwargs(record)
        if kwargs["country"] is None:
            bad_countries.append(f"new {record['name']!r}: country {record['country']!r}")
            continue
        inserted += 1
        bad_timezones += rejected
        # Placed here rather than by the flush hook, to count new places.
        location, created = locations_mod.find_or_create(
            session,
            country=kwargs["country"],
            city=kwargs["city"],
            venue=kwargs["venue"],
            report_id=report.id,
        )
        new_locations += created
        session.add(Event(**kwargs, location=location, first_seen_report_id=report.id))

    changed_events = payload["changed_events"]
    matched, changed_bad_zones, refused_clears, changed_bad_countries = _apply_changes(
        session, changed_events
    )
    bad_timezones += changed_bad_zones
    bad_countries += changed_bad_countries

    # Point the new rows at the platform they came from, so the livestream check
    # can reach that platform's stream_* knowledge. Deterministic URL matching -
    # the research skill is never told the resources table exists. Flush first:
    # an Event added above has no id yet, and `link_events` queries.
    session.flush()
    linked, unlinked = resources_mod.link_events(session)
    # Likewise for places a correction moved.
    relocated, created = locations_mod.link_locations(session, report_id=report.id)
    new_locations += created

    counts = Counts(
        new=inserted,
        changed=matched,
        verified=len(payload["verified_unchanged"]),
        linked=linked,
        unlinked=unlinked,
        unmatched=len(changed_events) - matched,
        bad_timezones=bad_timezones,
        refused_clears=refused_clears,
        owned_skipped=tuple(owned_skipped),
        relocated=relocated,
        new_locations=new_locations,
        bad_countries=tuple(bad_countries),
    )

    report.new_count = counts.new
    report.changed_count = counts.changed
    report.verified_count = counts.verified
    report.unmatched_count = counts.unmatched
    report.comment = " ".join(
        filter(None, [payload["report"]["comment"], counts.country_note])
    )
    report.suggested_sources = payload["report"]["suggested_sources"]

    return counts
