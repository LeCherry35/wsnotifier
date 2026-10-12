from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import func, select

from wsnotifier.ingest import ingest
from wsnotifier.models import Event, Report


def _open_report(session) -> Report:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    return report


def test_ingests_the_real_run(session, payload):
    report = _open_report(session)
    counts = ingest(session, payload, report)
    session.flush()

    assert counts.new == 10
    assert session.scalar(select(func.count()).select_from(Event)) == 10
    assert (report.new_count, report.changed_count, report.verified_count) == (10, 0, 0)


def test_records_the_agent_report_on_the_run_row(session, payload):
    report = _open_report(session)
    ingest(session, payload, report)
    session.flush()

    assert report.comment == payload["report"]["comment"]
    assert report.suggested_sources == payload["report"]["suggested_sources"]


def test_every_event_is_traceable_to_its_run(session, payload):
    report = _open_report(session)
    ingest(session, payload, report)
    session.flush()

    events = session.scalars(select(Event)).all()
    assert {e.first_seen_report_id for e in events} == {report.id}
    assert all(isinstance(e.id, uuid.UUID) for e in events)
    assert all(e.first_seen_at is not None for e in events)


def test_text_survives_the_round_trip(session, payload):
    report = _open_report(session)
    ingest(session, payload, report)
    session.flush()
    session.expire_all()

    names = set(session.scalars(select(Event.name)))
    # Emoji and original casing, verbatim: the skill never normalizes a name and
    # neither does the pipeline.
    assert "Centurion I❤️Surf Classic" in names
    assert "SURF PLAY CHAMP 2026" in names


def test_types_are_real_types_not_strings(session, payload):
    report = _open_report(session)
    ingest(session, payload, report)
    session.flush()
    session.expire_all()

    event = session.scalars(
        select(Event).where(Event.name == "Nautique Masters Wakesurf Championships presented by GM Marine")
    ).one()
    assert isinstance(event.start_date, dt.date)
    assert isinstance(event.categories, list)
    assert isinstance(event.wakesurf_only, bool)

    with_categories = session.scalars(
        select(Event).where(func.array_length(Event.categories, 1) > 0)
    ).all()
    assert with_categories, "expected at least one event with wakesurf divisions"
    assert all(isinstance(c, str) for e in with_categories for c in e.categories)


def test_verified_ids_are_counted_and_otherwise_ignored(session, payload):
    """verified_unchanged is a count and nothing more - there is no column for it."""
    report = _open_report(session)
    stubbed = dict(payload)
    stubbed["new_events"] = []
    stubbed["changed_events"] = []
    stubbed["verified_unchanged"] = ["a", "b", "c"]

    counts = ingest(session, stubbed, report)
    session.flush()

    assert (counts.new, counts.changed, counts.verified) == (0, 0, 3)
    assert session.scalar(select(func.count()).select_from(Event)) == 0


# --- the update path -------------------------------------------------------
#
# `changed_events` used to be ids the pipeline counted and threw away. It now
# carries complete re-extracted records, which is the only way an event stored
# months ago ever gains a start time.


def _stored(session, payload, **overrides) -> Event:
    """Ingest one event from the fixture and hand back the stored row."""
    report = _open_report(session)
    first = dict(payload["new_events"][0], **overrides)
    ingest(session, {**payload, "new_events": [first], "changed_events": []}, report)
    session.flush()
    return session.scalars(select(Event)).one()


def _apply(session, payload, *changes) -> "Counts":
    """Run one ingest carrying nothing but these corrections."""
    report = _open_report(session)
    counts = ingest(
        session,
        {**payload, "new_events": [], "changed_events": list(changes)},
        report,
    )
    session.flush()
    return counts


def test_a_correction_updates_the_field_it_names(session, payload):
    event = _stored(session, payload)
    counts = _apply(session, payload, {"id": str(event.id), "city": "Biarritz"})

    assert (counts.changed, counts.unmatched) == (1, 0)
    assert session.scalar(select(func.count()).select_from(Event)) == 1
    assert session.scalars(select(Event)).one().city == "Biarritz"


def test_a_field_the_correction_omits_is_left_alone(session, payload):
    """Absence is a claim about nothing, which is most fields on most corrections."""
    event = _stored(session, payload, city="Annecy", organizer="Someone", venue="Lac")
    _apply(session, payload, {"id": str(event.id), "city": "Annecy-le-Vieux"})

    stored = session.scalars(select(Event)).one()
    assert stored.city == "Annecy-le-Vieux"
    assert stored.organizer == "Someone"
    assert stored.venue == "Lac"


def test_an_explicit_null_clears_the_column(session, payload):
    """The whole reason corrections are diffs: removal is something the agent can say."""
    event = _stored(session, payload, city="Annecy", venue="Lac", organizer="Someone")
    _apply(session, payload, {"id": str(event.id), "organizer": None})

    assert session.scalars(select(Event)).one().organizer is None


def test_a_correction_cannot_clear_the_last_location(session, payload):
    """An event has to keep a city or a venue - the rule new_events lives under."""
    event = _stored(session, payload, city="Annecy", venue=None)
    counts = _apply(
        session,
        payload,
        {"id": str(event.id), "city": None, "start_date": "2026-10-01"},
    )

    stored = session.scalars(select(Event)).one()
    assert stored.city == "Annecy", "the clear was refused"
    assert stored.start_date == dt.date(2026, 10, 1), "the rest of the record still landed"
    assert counts.refused_clears == 1


def test_a_location_may_be_swapped_in_one_correction(session, payload):
    """Clearing one while setting the other is legitimate and must not be refused."""
    event = _stored(session, payload, city=None, venue="Lac d'Annecy")
    counts = _apply(
        session, payload, {"id": str(event.id), "city": "Annecy", "venue": None}
    )

    stored = session.scalars(select(Event)).one()
    assert (stored.city, stored.venue) == ("Annecy", None)
    assert counts.refused_clears == 0


def test_a_zone_reaches_an_event_stored_without_one(session, payload):
    """The whole reason the update path exists: nothing else can fill this in."""
    event = _stored(session, payload, timezone=None)
    assert event.timezone is None

    _apply(session, payload, {"id": str(event.id), "timezone": "Europe/Paris"})

    assert session.scalars(select(Event)).one().timezone == "Europe/Paris"


def test_a_correction_can_clear_a_zone(session, payload):
    """`null` is a claim that the source dropped it, and the pipeline acts on it."""
    event = _stored(session, payload, timezone="Europe/Paris", city="Annecy")
    _apply(session, payload, {"id": str(event.id), "timezone": None})

    stored = session.scalars(select(Event)).one()
    assert stored.timezone is None
    assert stored.city == "Annecy", "only what was named changed"


def test_a_stream_field_is_not_a_field_the_research_pass_can_write(session, payload):
    """Where a broadcast is is a fact about one day, and research does not carry it.

    Not a schema test - `unevaluatedProperties` catches it there. This pins the
    column being gone: even a payload that slipped past validation has nothing
    on `Event` to write into.
    """
    assert "livestream_url" not in Event.SCHEMA_FIELDS
    assert not hasattr(Event, "livestream_url")
    assert "start_time" not in Event.SCHEMA_FIELDS
    assert not hasattr(Event, "start_time")


def test_a_new_event_has_no_updated_at(session, payload):
    """Null means "nothing has changed since this row was found"."""
    event = _stored(session, payload)
    assert event.first_seen_at is not None
    assert event.updated_at is None


def test_a_correction_stamps_updated_at(session, payload):
    event = _stored(session, payload, city="Annecy")
    _apply(session, payload, {"id": str(event.id), "city": "Biarritz"})

    stored = session.scalars(select(Event)).one()
    assert stored.updated_at is not None
    assert stored.updated_at >= stored.first_seen_at


def test_an_entry_list_reaches_an_event_stored_without_one(session, payload):
    """The ordinary life of `participants_url`: null at discovery, filled later.

    An entry list is published weeks after the calendar row it belongs to, so
    the column is null on almost every event when it is first stored and only a
    later research pass ever fills it. That makes the correction path, not the
    insert path, the one that matters for it.
    """
    event = _stored(session, payload)
    assert event.participants_url is None

    _apply(
        session,
        payload,
        {
            "id": str(event.id),
            "participants_url": "https://example.org/test-cup/start-list",
            "judges_url": "https://example.org/test-cup/officials.pdf",
        },
    )

    stored = session.scalars(select(Event)).one()
    assert stored.participants_url == "https://example.org/test-cup/start-list"
    assert stored.judges_url == "https://example.org/test-cup/officials.pdf"
    assert stored.updated_at is not None


def test_towboats_round_trip_as_an_array(session, payload):
    """The boat is a text[] like `categories`, not a sentence in `notes`."""
    report = _open_report(session)
    ingest(session, payload, report)
    session.flush()
    session.expire_all()

    annecy = session.scalars(select(Event).where(Event.name == "Annecy Cup")).one()
    assert annecy.towboats == ["Centurion Fe23"]

    # And the source that names none gets an empty array, never a null: the
    # column is NOT NULL precisely so there is one spelling of "no boat".
    quiet = session.scalars(select(Event).where(Event.name == "Surf The Lake")).one()
    assert quiet.towboats == []
    assert all(
        isinstance(b, str)
        for e in session.scalars(select(Event))
        for b in e.towboats
    )


def test_a_series_sponsor_is_not_a_towboat(session, payload):
    """Two fixture events are named for a boat brand and name no towboat.

    The trap the field rule exists for: "Centurion World Series" is who backs
    the series, not what is pulling. Inferring one from the other is exactly the
    kind of plausible reconstruction the accuracy rules forbid, and the fixture
    is the real run that would catch it going wrong.
    """
    report = _open_report(session)
    ingest(session, payload, report)
    session.flush()
    session.expire_all()

    branded = session.scalars(
        select(Event).where(Event.name.like("Centurion%"))
    ).all()
    assert branded, "the fixture carries the Centurion-series stops"
    assert all(e.towboats == [] for e in branded)


def test_a_correction_rewrites_the_whole_towboat_array(session, payload):
    """An array correction replaces, it does not append - a boat swap is a swap."""
    event = _stored(session, payload, towboats=["Centurion Fe23"])
    _apply(session, payload, {"id": str(event.id), "towboats": ["Nautique G23"]})

    stored = session.scalars(select(Event)).one()
    assert stored.towboats == ["Nautique G23"]
    assert stored.updated_at is not None


def test_a_correction_can_empty_the_towboat_array(session, payload):
    """An event whose boat fell through is `[]`, and that is a real correction.

    The array's answer to the null-means-removed rule: there is no null to send,
    so an empty array is how the agent says the source has dropped the boat.
    """
    event = _stored(session, payload, towboats=["Centurion Fe23"])
    _apply(session, payload, {"id": str(event.id), "towboats": []})

    stored = session.scalars(select(Event)).one()
    assert stored.towboats == []
    assert stored.updated_at is not None


def test_a_correction_that_changes_nothing_does_not_stamp(session, payload):
    """"This row differs from what was found", not "a run mentioned it"."""
    event = _stored(session, payload, city="Annecy")
    counts = _apply(session, payload, {"id": str(event.id), "city": "Annecy"})

    stored = session.scalars(select(Event)).one()
    assert counts.changed == 1, "the record still matched its event"
    assert stored.updated_at is None, "but nothing about the row moved"


def test_a_refused_clear_alone_does_not_stamp(session, payload):
    """The one write it would have made was refused, so nothing changed."""
    event = _stored(session, payload, city="Annecy", venue=None)
    _apply(session, payload, {"id": str(event.id), "city": None})

    stored = session.scalars(select(Event)).one()
    assert stored.city == "Annecy"
    assert stored.updated_at is None


def test_a_changed_id_matching_nothing_is_dropped_and_counted(session, payload):
    """The agent was handed these ids. One it cannot match is a mistake, not a find."""
    report = _open_report(session)
    counts = ingest(
        session,
        {
            **payload,
            "new_events": [],
            "changed_events": [{"id": str(uuid.uuid4()), "city": "Nowhere"}],
        },
        report,
    )
    session.flush()

    assert (counts.changed, counts.unmatched) == (0, 1)
    assert report.unmatched_count == 1
    assert session.scalar(select(func.count()).select_from(Event)) == 0


def test_an_unrecognised_zone_in_a_correction_leaves_the_stored_one(session, payload):
    """A malformed claim is not a claim of removal, and must not delete a good zone."""
    event = _stored(session, payload, timezone="Europe/Paris")
    counts = _apply(
        session,
        payload,
        {"id": str(event.id), "timezone": "Mars/Olympus", "city": "Annecy"},
    )

    stored = session.scalars(select(Event)).one()
    assert counts.bad_timezones == 1
    assert stored.timezone == "Europe/Paris", "the bad zone was dropped, not written"
    assert stored.city == "Annecy", "the rest of the correction still landed"


def test_a_correction_can_still_clear_a_timezone(session, payload):
    """An explicit null IS a claim, and clears - unlike a zone that failed to parse."""
    event = _stored(session, payload, timezone="Europe/Paris")
    counts = _apply(session, payload, {"id": str(event.id), "timezone": None})

    assert counts.bad_timezones == 0
    assert session.scalars(select(Event)).one().timezone is None


def test_an_unrecognised_timezone_is_stored_as_null_and_counted(session, payload):
    """One bad zone costs that event its local deadline, never the whole ingest."""
    report = _open_report(session)
    bogus = dict(payload["new_events"][0], timezone="Mars/Olympus")

    counts = ingest(session, {**payload, "new_events": [bogus], "changed_events": []}, report)
    session.flush()

    assert counts.new == 1
    assert counts.bad_timezones == 1
    assert session.scalars(select(Event)).one().timezone is None


def test_a_real_timezone_survives_ingest(session, payload):
    report = _open_report(session)
    record = dict(payload["new_events"][0], timezone="Asia/Tokyo")

    ingest(session, {**payload, "new_events": [record], "changed_events": []}, report)
    session.flush()

    assert session.scalars(select(Event)).one().timezone == "Asia/Tokyo"


def test_a_country_that_is_not_one_costs_that_event_only(session, payload):
    """A federation's name passes the schema; the event is skipped, the run is not."""
    report = _open_report(session)
    good, bad = payload["new_events"][:2]
    bad = dict(bad, country="Atlantis")

    counts = ingest(session, {**payload, "new_events": [good, bad], "changed_events": []}, report)
    session.flush()

    assert counts.new == 1
    assert report.new_count == 1
    assert counts.bad_countries == (f"new {bad['name']!r}: country 'Atlantis'",)
    assert session.scalars(select(Event.name)).all() == [good["name"]]
    assert report.comment.endswith(
        f"Unrecognised country, not stored: new {bad['name']!r}: country 'Atlantis'."
    )


def test_a_country_is_stored_under_its_one_name(session, payload):
    event = _stored(session, payload, country="Hong Kong, China", city="Hong Kong")

    assert event.country == "China"
    assert event.location.country == "China"
    assert event.location.country_code == "CN"


def test_a_resolved_country_leaves_the_report_comment_alone(session, payload):
    report = _open_report(session)
    counts = ingest(session, payload, report)

    assert counts.bad_countries == ()
    assert report.comment == payload["report"]["comment"]


def test_a_correction_to_a_country_that_is_not_one_keeps_the_stored_one(session, payload):
    event = _stored(session, payload, country="France")
    counts = _apply(
        session, payload, {"id": str(event.id), "country": "Atlantis", "city": "Annecy"}
    )

    stored = session.scalars(select(Event)).one()
    assert counts.bad_countries == (f"correction to {stored.name!r}: country 'Atlantis'",)
    assert stored.country == "France", "the bad country was dropped, not written"
    assert stored.city == "Annecy", "the rest of the correction still landed"


def test_a_correction_writes_a_country_under_its_one_name(session, payload):
    event = _stored(session, payload, country="France")
    counts = _apply(session, payload, {"id": str(event.id), "country": "USA"})

    assert counts.bad_countries == ()
    assert session.scalars(select(Event)).one().country == "United States"
