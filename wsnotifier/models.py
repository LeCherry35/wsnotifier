"""Declarative models: the tables this pipeline owns."""

from __future__ import annotations

import datetime as dt
import decimal
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    Text,
    Uuid,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

from wsnotifier.agent import FAILURE_KINDS

# Enums are VARCHAR + CHECK (native_enum=False), never a PG native enum:
# `level` and `date_confidence` will change, and native enums are painful to
# alter through Alembic.
LEVELS = ("local", "national", "international", "continental", "world", "pro_tour")
DATE_CONFIDENCES = ("confirmed", "announced", "tentative")
#: `livestream` is history: the standalone stream notice was folded into the
#: day-of post, which says the same thing without a second message. Kept in
#: the tuple because rows written before that still carry it.
POST_KINDS = (
    "text", "event", "livestream", "digest", "weekly", "daily", "monthly",
    "timecodes",
)
POST_STATUSES = ("sending", "sent", "failed", "superseded")

#: What a stream watch is doing. `pending` is the only state the ticker acts on;
#: the other two are terminal and kept as the record of how the day ended.
#: `resolved` means a stream was found, `expired` means 20:00 came first.
WATCH_STATES = ("pending", "resolved", "expired")

#: Whether a person has checked a stored broadcast link. Every new link starts
#: `pending` and is still posted - a live link matters on the day - until someone
#: presses Verify or Decline under the chat bot's notice (docs/ops.md). A
#: `declined` row is kept rather than deleted, so the lane re-reporting it cannot
#: bring it back; everything that drives the work skips it.
STREAM_REVIEW_STATES = ("pending", "declined", "verified")

#: What one segment of a broadcast is. `division` is a category taking the water,
#: `round` a stage within one (heat, semi, final), `ceremony` the podium and the
#: opening, and `other` the honest answer for a weather hold or a filler segment
#: that is still worth being able to skip to.
TIMECODE_KINDS = ("division", "round", "ceremony", "other")

#: What a proposed platform is doing. `pending` is the only state `wsnotifier
#: leads` shows by default and the only one `source --from-live` surveys.
#: `surveyed` is stamped by the resource ingest when a row for that URL lands,
#: whichever way the survey was aimed; `dismissed` is an operator saying this
#: channel is not worth a survey, and both are kept so the same lead is not
#: proposed again tomorrow.
LEAD_STATES = ("pending", "surveyed", "dismissed")

RUN_STATUSES = (
    "running",
    "ok",
    "failed_agent",
    "failed_validation",
    "failed_ingest",
    "locked_out",
)
#: Which pipeline a report row belongs to. Their counts mean different things,
#: so a query that does not filter on this is answering the wrong question.
#: `live` is the day-of sweep and the targeted re-check; `live_due` is one tick
#: of the retry ladder - its own agent run, so its own row. `iwwf` is
#: `wsnotifier iwwf-research` run on its own; inside `research` the IWWF step
#: writes onto the research row instead. `review` is `wsnotifier review-feed`.
#: `dedupe` is one dedupe agent call, direct or handed pairs by `review-feed`.
#: `cwsa` is `wsnotifier cwsa-research` run on its own, as `iwwf` is.
#: `audit` is `wsnotifier wsdb-audit`: one rider's bio, read through the wsdb
#: MCP server, and whatever looked wrong on the way (`reports.audit`).
#:
#: Every member is eight characters or fewer, and that is load-bearing: `_enum`
#: sizes the column to its longest member, so `run_kind` is still the VARCHAR(8)
#: revision 6b990c45db10 created, and adding kinds has needed no alter_column.
#: A longer kind would need one - revision 60b52dcc26cd is what that costs.
RUN_KINDS = (
    "research", "resource", "live", "live_due", "iwwf", "review", "dedupe", "cwsa",
    "audit",
)

#: Why a feed review failed (`reports.review_cause`): one competition posted
#: as two, the channel no longer matching `telegram_posts`, or anything else.
#: Kept in step with the feed-review schema.
REVIEW_CAUSES = ("duplicate", "drift", "other")

# --- resources -------------------------------------------------------------
#: Who runs the platform.
ORGANIZATION_TYPES = (
    "federation",
    "series",
    "club",
    "brand",
    "event_organizer",
    "media",
    "aggregator",
    "timing_provider",
    "community",
    "other",
)
#: What the platform *is*, which is a separate question from who runs it: one
#: federation can hold a calendar row, a results-portal row and a
#: streaming-channel row.
RESOURCE_TYPES = (
    "calendar",
    "results_portal",
    "news",
    "social_profile",
    "streaming_channel",
    "forum",
    "other",
)
#: How a platform is read. `prefetch` is the odd one: Python reads it end to
#: end (wsnotifier/iwwf_research.py) and it makes no research lane.
FETCH_METHODS = ("web", "rss", "ics", "api", "prefetch", "manual")
ACCESS_LEVELS = ("open", "registration", "paywalled", "blocked")
TRUST_LEVELS = ("high", "medium", "low")
#: How much of the platform is wakesurf: a wakesurf-only site, a multi-discipline
#: calendar with a real wakesurf division, or one that mentions it in passing.
COVERAGES = ("dedicated", "mixed", "incidental")
#: What the platform does about streams. `broadcaster` runs the stream itself,
#: `aggregator` links to streams hosted elsewhere, `announcer` says an event
#: will be streamed without carrying a player link. `unknown` is the
#: not-yet-researched state, not a finding.
STREAM_ROLES = ("broadcaster", "aggregator", "announcer", "none", "unknown")
STREAM_ACCESSES = ("free", "registration", "paid", "geo_restricted", "unknown")


def _enum(*values: str, name: str) -> Enum:
    """VARCHAR + a Python-side value check, but no type-bound CHECK.

    The CHECK is declared by hand in __table_args__ instead: Alembic skips
    type-bound constraints on the metadata side while still reflecting them from
    the database, so an Enum-generated CHECK shows up as a phantom "removed
    constraint" in every autogenerate run.
    """
    return Enum(*values, name=name, native_enum=False, create_constraint=False)


def _check_in(column: str, values: tuple[str, ...], *, name: str) -> CheckConstraint:
    allowed = ", ".join(f"'{value}'" for value in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=name)


class Base(DeclarativeBase):
    pass


class Report(Base):
    """One row per pipeline run, opened at start and closed at the end."""

    __tablename__ = "reports"
    __table_args__ = (
        _check_in("status", RUN_STATUSES, name="ck_reports_status"),
        _check_in("kind", RUN_KINDS, name="ck_reports_kind"),
        _check_in("failure_kind", FAILURE_KINDS, name="ck_reports_failure_kind"),
        _check_in("review_cause", REVIEW_CAUSES, name="ck_reports_review_cause"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    started_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        _enum(*RUN_STATUSES, name="run_status"), nullable=False
    )
    #: Which pipeline this row is from. Defaulted to 'research' because every
    #: row that existed before the resource pipeline was one.
    kind: Mapped[str] = mapped_column(
        _enum(*RUN_KINDS, name="run_kind"),
        nullable=False,
        server_default=text("'research'"),
    )

    lookahead_days: Mapped[int | None] = mapped_column(Integer)
    known_exported: Mapped[int | None] = mapped_column(Integer)
    new_count: Mapped[int | None] = mapped_column(Integer)
    # Recorded here and nowhere else: the only trace that the
    # compare-against-known pass ran at all.
    changed_count: Mapped[int | None] = mapped_column(Integer)
    verified_count: Mapped[int | None] = mapped_column(Integer)
    #: Resource runs only: platforms this run marked inactive.
    retired_count: Mapped[int | None] = mapped_column(Integer)
    #: Keys the agent returned that match nothing in the set it was exported.
    #: Dropped rather than acted on, and counted here because a number that
    #: climbs is the pipeline's only hallucination detector.
    unmatched_count: Mapped[int | None] = mapped_column(Integer)

    agent_exit_code: Mapped[int | None] = mapped_column(Integer)
    agent_duration_seconds: Mapped[decimal.Decimal | None] = mapped_column(Numeric(10, 3))
    agent_cost_usd: Mapped[decimal.Decimal | None] = mapped_column(Numeric(12, 6))

    error: Mapped[str | None] = mapped_column(Text)
    #: Why the agent step failed, when it did: one of agent.FAILURE_KINDS
    #: ('auth', 'limit', 'timeout', 'no_output', ...). `error` holds the
    #: readable version - what the CLI said, the fix, the envelope's fields and
    #: the log path. Null on runs that failed elsewhere or not at all.
    failure_kind: Mapped[str | None] = mapped_column(Text)
    # The agent's own report. Storing these is what replaces the Telegram DM
    # until the notifier half exists: the operator reads them with a query.
    comment: Mapped[str | None] = mapped_column(Text)
    suggested_sources: Mapped[list | None] = mapped_column(JSONB)
    #: The livestream check's corrections to the platform registry, one entry
    #: per platform whose stored `stream_link_location` this run actually
    #: exercised. Research's `suggested_sources` says where to look next; this
    #: says which of the directions already stored held up, and it is the field
    #: that explains a day the check found nothing.
    platform_notes: Mapped[list | None] = mapped_column(JSONB)
    #: Feed reviews only: whether the last days of the channel read right, why
    #: not (one of REVIEW_CAUSES, null when passed), and every issue found -
    #: `[{"cause", "message_ids", "event_ids", "note"}]`.
    review_passed: Mapped[bool | None] = mapped_column(Boolean)
    review_cause: Mapped[str | None] = mapped_column(Text)
    review_issues: Mapped[list | None] = mapped_column(JSONB)
    #: wsdb audits only: `{"sportsman_id", "bio", "similar", "issues",
    #: "rows_read", "unverified"}` - the rider picked, the agent's answer, and
    #: the ids it named that the database does not hold. A failed run keeps
    #: `sportsman_id` alone.
    audit: Mapped[dict | None] = mapped_column(JSONB)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Report id={self.id} status={self.status}>"


class Event(Base):
    """A wakesurf event.

    The skill-facing columns are one-per-`$defs/event` field in schema.json,
    under the same names, so ingest stays a dict-splat with no translation
    layer. Anything below the divider is pipeline-owned; the skill never sees it.
    """

    __tablename__ = "events"
    __table_args__ = (
        _check_in("level", LEVELS, name="ck_events_level"),
        _check_in("date_confidence", DATE_CONFIDENCES, name="ck_events_date_confidence"),
    )

    name: Mapped[str] = mapped_column(Text, nullable=False)
    name_en: Mapped[str | None] = mapped_column(Text)
    level: Mapped[str] = mapped_column(_enum(*LEVELS, name="event_level"), nullable=False)
    start_date: Mapped[dt.date] = mapped_column(Date, nullable=False, index=True)
    end_date: Mapped[dt.date | None] = mapped_column(Date)
    #: IANA name for the venue - 'Europe/Zurich'. Null when nothing placed the
    #: event in a zone, and everything that reads this must have an answer for
    #: null, because most stored rows predate the column.
    #:
    #: This is the only per-event timezone in a project that is otherwise UTC
    #: throughout (docs/schedule.md), and it answers two questions, both about
    #: the venue rather than about us. What hour is it there, so the day-of check
    #: knows when to stop looking (`watches.deadline_for`); and **which day a
    #: broadcast belongs to** (`render.link_day`). The second was not always its
    #: business, and had to become so: `stream_day` is a calendar date at the
    #: venue, so a broadcast dated in UTC lands on the wrong one in both
    #: directions - a 19:00 final in America/Chicago is midnight the next day,
    #: an 08:00 heat in Asia/Tokyo is the evening before.
    timezone: Mapped[str | None] = mapped_column(Text)
    date_confidence: Mapped[str] = mapped_column(
        _enum(*DATE_CONFIDENCES, name="date_confidence"), nullable=False
    )
    country: Mapped[str] = mapped_column(Text, nullable=False)
    city: Mapped[str | None] = mapped_column(Text)
    venue: Mapped[str | None] = mapped_column(Text)
    organizer: Mapped[str | None] = mapped_column(Text)
    sanctioning_body: Mapped[str | None] = mapped_column(Text)
    registration_deadline: Mapped[dt.date | None] = mapped_column(Date)
    registration_url: Mapped[str | None] = mapped_column(Text)
    #: Where this event's entry list, start list or heat draw is published.
    #: A page a research pass actually loaded for *this* competition - never the
    #: platform's standing `/athletes` index, which is a different claim.
    #:
    #: Expected null far more often than not: an entry list appears weeks after
    #: the event row does, so null here means "not published yet", and the
    #: platform-level directions for finding it live in
    #: `resources.participants_url_notes`.
    participants_url: Mapped[str | None] = mapped_column(Text)
    #: The judging panel or officials list for this event. Not a federation's
    #: standing roster of certified judges - that says who *could* judge, and
    #: this column is about who is.
    judges_url: Mapped[str | None] = mapped_column(Text)
    categories: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    #: The boat pulling this competition, as maker plus model - 'Nautique G23'.
    #: An array because a stop can run more than one: a manufacturer-backed event
    #: naming its demo fleet, an open running two boats across the divisions.
    #:
    #: Empty is the ordinary answer, not a gap - most sources never name a boat,
    #: and the ones that do often say "To Be Advised" months out, which is the
    #: absence of a boat rather than one. Not null for the same reason
    #: `categories` is not: null and `{}` would both mean "the source names
    #: none", and one way of saying that is enough.
    towboats: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    wakesurf_only: Mapped[bool] = mapped_column(Boolean, nullable=False)

    # --- pipeline-owned ---------------------------------------------------
    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    #: The platform this event was found on, matched by URL host at ingest.
    #: What the livestream check joins on to reach that platform's stream_*
    #: knowledge (wsnotifier/resources.py:link_events, docs/resources.md).
    #:
    #: Nullable, and expected to be null often: an event whose platform nobody
    #: has surveyed yet has nothing to point at. `link_events` is re-runnable
    #: precisely so that surveying the platform later fills these in.
    resource_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("resources.id"), index=True
    )
    #: This competition's IWWF code - '26UKR003'. The key to everything
    #: `wsnotifier/iwwfea.py` can answer, because every address on that platform
    #: is a pure function of it.
    #:
    #: Pipeline-owned and pointedly not in SCHEMA_FIELDS. It is read off the EMS
    #: detail page the event was found on, deterministically, by the day-of
    #: probe - not extracted by an agent - so putting it in the skill's schema
    #: would only give a later research pass the power to clear it.
    #:
    #: Null on every event not discovered through IWWF, which is the coverage
    #: limit of the start-list and results lines and is meant to be.
    iwwf_ea_code: Mapped[str | None] = mapped_column(Text)
    #: When the platform was last asked about this event, whatever the answer.
    #:
    #: The negative cache, and the only reason this column exists: most events
    #: are run on other software and will never have a code, and without a
    #: "already looked today" stamp the probe would ask the same hopeless
    #: question every quarter hour of every day of the run.
    iwwf_ea_checked_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    #: Entrants on the start list, and how many countries they came from.
    #:
    #: Re-read rather than written once: riders withdraw during a run and the
    #: published list shrinks with them. Both null together - `iwwfea.roster`
    #: refuses to answer partially - so a post either carries the counts or
    #: carries the bare link, never a half of one.
    iwwf_ea_riders: Mapped[int | None] = mapped_column(Integer)
    iwwf_ea_countries: Mapped[int | None] = mapped_column(Integer)
    #: When the combined results file was first seen on the platform.
    #:
    #: Written once and never cleared - a file that has been published stays published,
    #: and a timed-out request must not unsay it. The file does not exist until
    #: the last division is scored, so this stamp is the competition declaring
    #: itself over in its own voice, which is better evidence than any date
    #: arithmetic. Null is the ordinary state and renders as no results line.
    iwwf_ea_results_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    #: The top three of every scored final, in timetable order:
    #: `[{"division": "Open Men Wake Surf", "placings": [{"rank": 1, "name":
    #: "Edwards Anthony", "country": "GBR"}, ...]}, ...]`, country as an IOC
    #: code. Written by `cli._read_podiums`; null until a final is scored.
    iwwf_ea_podiums: Mapped[list[dict] | None] = mapped_column(JSONB)
    #: When `athletes.record_results` wrote this event's riders and medals.
    #: Stops later ticks re-reading a settled start list.
    athletes_recorded_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    #: Podiums from any source but IWWF, same shape as `iwwf_ea_podiums`.
    #: The post renders this first, then `iwwf_ea_podiums`.
    podiums: Mapped[list[dict] | None] = mapped_column(JSONB)
    #: Who recorded this event's riders and medals: `iwwf`, `cwsa`, `rideline` or `agent`.
    #: Null until recorded; the results agent only picks up nulls.
    results_source: Mapped[str | None] = mapped_column(Text)
    #: The results page those came from.
    results_url: Mapped[str | None] = mapped_column(Text)
    #: The `locations` row for its venue, city and country. Set on insert by
    #: the `before_flush` hook below; moved by `locations.link_locations`.
    location_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("locations.id"), nullable=False, index=True
    )
    location: Mapped["Location"] = relationship()
    #: The organiser called it off. Set and cleared only by `iwwf-research`,
    #: from EMS's own `IsCancelled` (`iwwf.fetch_by_id`), and pointedly not in
    #: SCHEMA_FIELDS for the reason `iwwf_ea_code` is not.
    #:
    #: Kept rather than deleted: its streams and posts stay attached, and EMS
    #: un-cancelling it clears the flag instead of inserting a new row. Every
    #: date-window selection in `publish` and `livestream` skips it; naming the
    #: event by id still reaches it.
    cancelled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    first_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    first_seen_report_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("reports.id"), nullable=False
    )
    #: When a research pass last corrected this row. Null - and null on most
    #: rows - means nothing has changed since it was found, which is why this is
    #: nullable rather than defaulted to `first_seen_at`: "never edited" and
    #: "edited the moment it arrived" are different facts and a default would
    #: merge them.
    #:
    #: Only `changed_events` moves it, and only when a correction actually
    #: writes a field. A correction whose every value matched the stored row
    #: leaves this alone, so the column means "this row is different from what
    #: was first found", not "a run mentioned it".
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: The `source_url`s of rows merged into this one (`dedupe.merge_events`).
    #: What stops a merged EMS id that comes back on the calendar from being
    #: inserted again: `iwwf_research.build_payload` maps it to this row.
    merged_source_urls: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        server_default=text("'{}'::text[]"),
        default=list,
    )

    #: Skill-facing fields, in schema order. Export and ingest both walk this.
    SCHEMA_FIELDS = (
        "name",
        "name_en",
        "level",
        "start_date",
        "end_date",
        "timezone",
        "date_confidence",
        "country",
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
        "source_url",
        "notes",
        "wakesurf_only",
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Event {self.start_date} {self.name!r}>"


class TelegramPost(Base):
    """One row per message this pipeline sends to Telegram.

    Written *before* the API call, not after. Sending first and recording second
    leaves a window where a message is live in the channel and unknown to the
    database, which is exactly how an event gets published twice; the same
    reasoning as opening the report row up front in cli.py.

    That is why message_id is nullable: the row exists before Telegram has
    issued one.
    """

    __tablename__ = "telegram_posts"
    __table_args__ = (
        _check_in("kind", POST_KINDS, name="ck_telegram_posts_kind"),
        _check_in("status", POST_STATUSES, name="ck_telegram_posts_status"),
        # The no-double-publish guarantee, enforced by Postgres rather than by
        # application logic. Three partial indexes, because the channel now
        # carries three shapes of post and they are deduplicated differently.
        #
        # 1. One post per event per kind, for good. The announcement a research
        #    pass earns an event: `post_day IS NULL` keeps the day-of posts out
        #    of it, which would otherwise collide on their second day.
        #
        #    Partial on the other counts for the original reasons: ad-hoc text
        #    and the period digest (`event_id IS NULL`) are not deduplicated,
        #    because sending the same text twice is legitimate; a `failed` row
        #    is not a publication, so it must never block a retry; and a
        #    `superseded` one describes a message that has since been deleted.
        Index(
            "uq_telegram_posts_event",
            "chat_id",
            "event_id",
            "kind",
            unique=True,
            postgresql_where=text(
                "event_id IS NOT NULL AND post_day IS NULL AND stream_id IS NULL "
                "AND status NOT IN ('failed', 'superseded')"
            ),
        ),
        # 2. One day-of post per event, for the whole run. This used to include
        #    `post_day` in the key, and a three-day championship put three
        #    messages in the channel - each showing one day, each forgetting the
        #    days before it, and the reader scrolling past all three.
        #
        #    Now `post_day` is not part of the key at all; it records which day
        #    the one post is currently showing, and `publish.update_day` moves it
        #    (a new day re-sends, so the post is at the foot of the channel; a
        #    new part of the same day is an edit). The index is what makes that
        #    a guarantee rather than an intention: a second live post for a
        #    running event cannot be stored, whatever a caller thinks it is
        #    doing. A replaced post left up for its comments (`kept_at`) is
        #    `superseded`, so it is outside this.
        Index(
            "uq_telegram_posts_event_daily",
            "chat_id",
            "event_id",
            "kind",
            unique=True,
            postgresql_where=text(
                "event_id IS NOT NULL AND post_day IS NOT NULL AND stream_id IS NULL "
                "AND status NOT IN ('failed', 'superseded')"
            ),
        ),
        # 3. One roundup per period. A Monday post belongs to no single event, so
        #    it is keyed on the week it covers instead: a cron that fires twice
        #    on a Monday, or a retry after a failure, sends once. Both Monday
        #    roundups are that bargain - the week (`kind='weekly'`) and the
        #    thirty days ahead (`kind='monthly'`) - and their different kinds are
        #    what lets them share a post_day without masking each other.
        #
        #    `part` is in the key because a roundup is not always one message. A
        #    window too big for 4096 units is split rather than truncated and
        #    each part is its own row; without it, part 2 collides with part 1
        #    and the roundup most worth splitting is the one that cannot be sent.
        #
        #    The rolling `digest` deliberately sits outside this by leaving
        #    `post_day` null - "what is coming up in the next 30 days" asked for
        #    by hand on a Wednesday is a different post, so it is repeatable.
        #    That is the whole difference between `post-digest` and `post-month`.
        Index(
            "uq_telegram_posts_period",
            "chat_id",
            "kind",
            "post_day",
            "part",
            unique=True,
            postgresql_where=text(
                "event_id IS NULL AND post_day IS NOT NULL "
                "AND status NOT IN ('failed', 'superseded')"
            ),
        ),
        # 4. One post per broadcast. `event_id` cannot key this - a three-day
        #    run is three videos of one event - which is also why indexes 1 and
        #    2 exclude these rows: both are about a post belonging to an event
        #    as a whole. `part` for the same reason index 3 has it.
        Index(
            "uq_telegram_posts_stream",
            "chat_id",
            "stream_id",
            "kind",
            "part",
            unique=True,
            postgresql_where=text(
                "stream_id IS NOT NULL AND status NOT IN ('failed', 'superseded')"
            ),
        ),
        Index("ix_telegram_posts_chat_message", "chat_id", "message_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    #: As configured, verbatim: '@channelname' or a numeric '-100...' id.
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(_enum(*POST_KINDS, name="post_kind"), nullable=False)
    status: Mapped[str] = mapped_column(
        _enum(*POST_STATUSES, name="post_status"), nullable=False
    )

    event_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("events.id"))

    #: Which broadcast this post is about, for the ones that are about one.
    #: SET NULL rather than CASCADE: the row is the record of a message that was
    #: sent, so `stream-forget` should orphan it, not erase it.
    stream_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("event_streams.id", ondelete="SET NULL")
    )
    message_id: Mapped[int | None] = mapped_column(BigInteger)

    #: Where this post's comments live: the linked discussion group, and the id
    #: of the copy Telegram auto-forwarded into it. A comment is a message in
    #: that group replying to that copy, and the Bot API never returns its id
    #: from `sendMessage` - it arrives once, as an update with
    #: `is_automatic_forward`, and expires from the update queue after 24 hours.
    #: So it is captured when the post is sent and kept here; a chapter list
    #: published days later has no other way to find what to hang under.
    #:
    #: Null on every post that has no comments thread: a roundup nobody replies
    #: to, a channel with no linked group, a send that happened before the bot
    #: could see the forward. `cli.cmd_link_discussion` fills those in by hand.
    discussion_chat_id: Mapped[str | None] = mapped_column(Text)
    discussion_message_id: Mapped[int | None] = mapped_column(BigInteger)

    #: What was actually sent, and its fingerprint - so a later pass can ask
    #: whether an event's post has gone stale without keeping a second copy.
    #: Named `body`, not `text`: a column called `text` would shadow
    #: sqlalchemy.text inside this class body and break every server_default.
    body: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)

    error: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    #: When the pipeline last edited this message in place (`publish.update_day`),
    #: null if it never has. A day's post reaches its final form by edits - the
    #: stream link, the results - so the daily review asks for these as well as
    #: for new sends, or the post's last state is never read.
    edited_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    #: When this message was pinned, and null once it is not. The record of what
    #: the bot itself pinned, which is what lets a new digest unpin the previous
    #: one without ever touching a message somebody pinned by hand.
    pinned_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    #: Reader comments the bot has seen under this post - messages in the
    #: discussion group in this post's thread. The bot's own chapter lists
    #: never arrive as updates, so they are not in it. Only zero or not is
    #: relied on: a deleted comment stays counted, and an update read twice
    #: counts twice.
    reader_comments: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )

    #: When this post was replaced by a newer one and its message left in the
    #: channel, because readers had commented under it (`publish.supersede`).
    #: The row is `superseded` like any replaced post; this says the message is
    #: still there. Null on every other row.
    kept_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    #: The day this post is *about*, not the day it was sent: today for a day-of
    #: post, the week's Monday for either Monday roundup, null for everything
    #: else. It is what the two dated unique indexes above are keyed on.
    post_day: Mapped[dt.date | None] = mapped_column(Date)

    #: Which message of a roundup this is, counting from 1. A window too big for
    #: Telegram's 4096 units is sent as several messages (`render._pack`), and
    #: each is its own row - so the period index has to key on this too, or part
    #: 2 collides with part 1 and a roundup big enough to split cannot be
    #: published at all. 1 for every post that is not part of a split one.
    part: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("1"), default=1
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<TelegramPost id={self.id} {self.kind} {self.status} msg={self.message_id}>"


class Resource(Base):
    """One platform that publishes wakesurf competitions.

    The registry. A long researched description of each platform - who runs
    it, what it covers, how to read it, and above all where its competition
    streams are announced - and the only thing that decides what the research
    run works through, by way of the projection in wsnotifier/registry.py.

    Same layout as Event: everything above the divider is skill-facing and will
    be one-per-field in the resource skill's schema.json, so its ingest stays a
    dict-splat; everything below is pipeline-owned.
    """

    __tablename__ = "resources"
    __table_args__ = (
        _check_in("organization_type", ORGANIZATION_TYPES, name="ck_resources_org_type"),
        _check_in("resource_type", RESOURCE_TYPES, name="ck_resources_resource_type"),
        _check_in("fetch_method", FETCH_METHODS, name="ck_resources_fetch_method"),
        _check_in("access", ACCESS_LEVELS, name="ck_resources_access"),
        _check_in("trust", TRUST_LEVELS, name="ck_resources_trust"),
        _check_in("wakesurf_coverage", COVERAGES, name="ck_resources_wakesurf_coverage"),
        _check_in("stream_role", STREAM_ROLES, name="ck_resources_stream_role"),
        _check_in("stream_access", STREAM_ACCESSES, name="ck_resources_stream_access"),
        # The point of the table. A platform that carries stream information at
        # all must say where that information lives; only 'none' and 'unknown'
        # have nothing to describe, and 'unknown' is the not-yet-researched
        # state rather than an answer.
        CheckConstraint(
            "stream_link_location IS NOT NULL OR stream_role IN ('none', 'unknown')",
            name="ck_resources_stream_link_location",
        ),
        # One row per platform, keyed on the URL the pipeline would fetch. The
        # natural key events deliberately lack: resources are
        # researched repeatedly and re-inserting one is a plain mistake, not a
        # judgement call.
        Index("uq_resources_source_url", "source_url", unique=True),
    )

    #: Human label, as the platform calls itself.
    name: Mapped[str] = mapped_column(Text, nullable=False)
    #: The entry point the pipeline would actually fetch - the calendar or feed,
    #: not the homepage, unless the homepage is the calendar.
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    #: The site root, when source_url points somewhere inside it.
    homepage_url: Mapped[str | None] = mapped_column(Text)

    #: The body behind the platform: 'IWWF', 'World Wake Association', a club.
    organization: Mapped[str | None] = mapped_column(Text)
    organization_type: Mapped[str] = mapped_column(
        _enum(*ORGANIZATION_TYPES, name="organization_type"), nullable=False
    )
    #: What the resource *is*, which is not what its owner is: a federation can
    #: run a calendar, a results portal and a YouTube channel as three rows.
    resource_type: Mapped[str] = mapped_column(
        _enum(*RESOURCE_TYPES, name="resource_type"), nullable=False
    )

    #: 'world', a continent code (EU, NA, AS, OC, SA, AF) or an ISO country
    #: code.
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    #: ISO 3166-1 alpha-2, only for a resource that covers one country.
    country: Mapped[str | None] = mapped_column(Text)
    #: ISO 639-1 codes of the languages the pages are published in. A hint for
    #: the collector, which otherwise discovers a Japanese-only page the hard
    #: way.
    languages: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    #: 'wakesurf', 'wakeboard', 'wakeskate', 'waterski' - what the platform
    #: covers, of which wakesurf is usually one of several.
    disciplines: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    wakesurf_coverage: Mapped[str] = mapped_column(
        _enum(*COVERAGES, name="wakesurf_coverage"), nullable=False
    )

    #: How to read it. `prefetch` means Python reads it end to end and it
    #: makes no lane - today IWWF alone (wsnotifier/iwwf_research.py).
    fetch_method: Mapped[str] = mapped_column(
        _enum(*FETCH_METHODS, name="fetch_method"), nullable=False
    )
    #: The ICS or RSS URL when the platform offers one, which is always
    #: preferred over scraping the human page.
    feed_url: Mapped[str | None] = mapped_column(Text)
    access: Mapped[str] = mapped_column(
        _enum(*ACCESS_LEVELS, name="access_level"), nullable=False
    )
    #: What stands between a fetch and the data: a Cloudflare 403, a login wall,
    #: a DataTables shell whose HTML holds no rows. The prose behind `access`.
    access_notes: Mapped[str | None] = mapped_column(Text)
    #: How often the platform itself publishes - 'weekly in season', 'once when
    #: the season calendar drops'. Governs how often re-reading it is worth it.
    update_frequency: Mapped[str | None] = mapped_column(Text)

    # --- entry lists and officials ----------------------------------------
    #: **Where to find an event's entry list on this platform.** Directions, not
    #: a URL, in the same register as `stream_link_location`: which page, which
    #: tab, what the link is labelled in the platform's own language, and what
    #: the page looks like before entries close. Written for an event collector
    #: that has one of this platform's event pages open.
    #:
    #: Null means the survey did not establish it - either nobody has looked, or
    #: a lane looked and the platform publishes no entry lists at all. The two
    #: read the same here, which is the price of not carrying a `role` enum
    #: beside it the way the stream block does.
    participants_url_notes: Mapped[str | None] = mapped_column(Text)
    #: The same, for the judging panel or officials list. Usually a different
    #: page from the entry list and often a PDF hung off a federation's own
    #: section rather than off the event, which is exactly why it is worth
    #: writing down once per platform instead of re-deriving per event.
    judges_url_notes: Mapped[str | None] = mapped_column(Text)

    # --- results and athletes ---------------------------------------------
    #: **Where an event's results are on this platform**: page, format (HTML
    #: table, PDF, article), how soon after the event. Directions, not a URL.
    results_url_notes: Mapped[str | None] = mapped_column(Text)
    #: **What rider data the platform has and how to reach it**: which fields
    #: (name, country, club, birth year, division, place, score) and where -
    #: start lists, results, profiles, rankings. What a per-platform results
    #: pipeline is built from.
    athletes_url_notes: Mapped[str | None] = mapped_column(Text)

    # --- livestreams ------------------------------------------------------
    #: What this platform does about streams, which is the question the
    #: livestream check needs answered before it starts opening pages.
    stream_role: Mapped[str] = mapped_column(
        _enum(*STREAM_ROLES, name="stream_role"),
        nullable=False,
        server_default=text("'unknown'"),
    )
    #: **Where to find stream links for competitions here.** Directions, not a
    #: URL: which page, which tab, how far down, what the link is labelled, and
    #: what the page looks like when an event is not streamed. Written for an
    #: agent that has this platform's event page open and needs to know where to
    #: look.
    stream_link_location: Mapped[str | None] = mapped_column(Text)
    #: Where the streams actually run. Same vocabulary as the livestream-check
    #: schema's `platform` enum, so the two are comparable.
    stream_platforms: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    #: The channel or profile new streams appear on, when there is a standing
    #: one - the thing that makes a `likely` verdict defensible.
    stream_channel_url: Mapped[str | None] = mapped_column(Text)
    #: A broadcast schedule page, where the platform keeps one separate from the
    #: event listing.
    stream_schedule_url: Mapped[str | None] = mapped_column(Text)
    stream_access: Mapped[str] = mapped_column(
        _enum(*STREAM_ACCESSES, name="stream_access"),
        nullable=False,
        server_default=text("'unknown'"),
    )
    #: How far ahead of an event the link appears - 'a week out', 'the morning
    #: of', 'only once the stream is live'. Tells the day-of check whether
    #: finding nothing yet means anything.
    stream_lead_time: Mapped[str | None] = mapped_column(Text)
    #: Whether past streams stay up as VOD. Null while unknown: a false here is
    #: the claim that they are taken down, which is worth distinguishing.
    stream_archive: Mapped[bool | None] = mapped_column(Boolean)
    #: Anything else about the streaming: geo-blocks, a paywall that only
    #: applies to the finals, a channel that also carries wakeboard.
    stream_notes: Mapped[str | None] = mapped_column(Text)
    # ----------------------------------------------------------------------

    trust: Mapped[str] = mapped_column(
        _enum(*TRUST_LEVELS, name="trust_level"), nullable=False
    )
    notes: Mapped[str | None] = mapped_column(Text)

    # --- pipeline-owned ---------------------------------------------------
    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    #: False retires a platform that has gone dead without losing what was
    #: learned about it - a deleted row gets re-researched from scratch.
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    first_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    #: When a run last confirmed the row against the live platform. Null on a
    #: hand-written row that no run has revisited.
    last_verified_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: Nullable, unlike events.first_seen_report_id: a row seeded by hand
    #: belongs to no run.
    first_seen_report_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("reports.id")
    )
    #: Every YouTube channel a stream of this platform's events was found on,
    #: canonical (`ytchannel.channel_url`). Appended by the livestream check
    #: (`streams.record_channels`) and read by its export (`channel_urls_for`).
    youtube_channels_url: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )

    #: Skill-facing fields, in schema order. The resource skill's ingest walks
    #: this the way export and ingest walk Event.SCHEMA_FIELDS.
    SCHEMA_FIELDS = (
        "name",
        "source_url",
        "homepage_url",
        "organization",
        "organization_type",
        "resource_type",
        "scope",
        "country",
        "languages",
        "disciplines",
        "wakesurf_coverage",
        "fetch_method",
        "feed_url",
        "access",
        "access_notes",
        "update_frequency",
        "participants_url_notes",
        "judges_url_notes",
        "results_url_notes",
        "athletes_url_notes",
        "stream_role",
        "stream_link_location",
        "stream_platforms",
        "stream_channel_url",
        "stream_schedule_url",
        "stream_access",
        "stream_lead_time",
        "stream_archive",
        "stream_notes",
        "trust",
        "notes",
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Resource {self.organization_type} {self.name!r}>"


class ResourceLead(Base):
    """A platform a broadcast was found on that the registry does not describe.

    The day-of check finds a stream, `event_streams` keeps the URL, and where it
    was found is thrown away - `record_check` stores a URL and a time and drops
    the rest. So the pipeline used to discover a federation's channel every
    morning and forget it every morning, while `resources` - the table whose one
    job is to say where a stream link lives on a platform - had no way to hear
    about it short of an operator reading a run summary.

    A lead is the missing half, and it is deliberately only half: the live run
    *proposes* a platform, and `wsnotifier source` is what describes one. That
    boundary is the human floor in `docs/resources.md` - an agent-maintained
    registry decides what the weekly research run looks at, so nothing automatic
    writes a row in `resources`.
    """

    __tablename__ = "resource_leads"

    __table_args__ = (
        _check_in("state", LEAD_STATES, name="ck_resource_leads_state"),
        # One row per channel, so a second sighting bumps a counter rather than
        # queueing the same survey twice. The URL is canonical
        # (`ytchannel.channel_url`), which is what makes that safe: `/@x`,
        # `/@x/live` and `/@x/streams` arrive here as one string.
        Index("uq_resource_leads_url", "url", unique=True),
        Index("ix_resource_leads_state", "state", "last_seen_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    #: Becomes the surveyed row's `source_url` verbatim if this is ever taken up,
    #: which is why it is stored canonical rather than as it was found.
    url: Mapped[str] = mapped_column(Text, nullable=False)
    #: The channel's own title, when the page gave one. Context for the operator
    #: reading the queue; the survey establishes the real `name`.
    name: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(
        _enum(*LEAD_STATES, name="lead_state"), nullable=False, server_default=text("'pending'")
    )
    #: The event whose broadcast was found here. Nullable because the event may
    #: be gone long before anyone works the queue.
    event_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("events.id", ondelete="SET NULL")
    )
    first_seen_report_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("reports.id")
    )
    #: How many runs have found a broadcast here. A channel seen six times in a
    #: month is a platform the registry is actively missing, which is a stronger
    #: claim on an operator's attention than one seen once.
    times_seen: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    first_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    last_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    #: Which broadcast made the case, in words: "day 2 of <event>, 2026-08-30".
    note: Mapped[str | None] = mapped_column(Text)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ResourceLead {self.state} {self.url!r}>"


class EventStream(Base):
    """Where one broadcast of one competition is, and what it is called.

    A competition that runs three days is at least three broadcasts: a different
    video on a different channel page, starting at a different hour. `events`
    held one `livestream_url` and one `start_time`, so a three-day championship
    either carried day 1's link on all three days or carried nothing at all.

    **One row per broadcast, not per day.** A day is not one video either: the
    CWSA North American final of 2026-08-29 went out as four as the feed dropped
    and restarted, from 14:43 to 22:51. One row per day meant three of those four
    were invisible the moment the check that found them was overwritten, and the
    day's coverage looked as though it ended at 15:37. Each part now keeps its
    own URL, start and title.

    Deliberately its own table for the same reason `stream_watches` is: this is
    a fact about one broadcast, and `events` is the catalogue of competitions.
    The three-day championship earns a row per part and keeps one event row.

    **Written by the day-of livestream check**, and by nothing else. Research
    runs weekly and months ahead, when no broadcast exists to find; the check is
    the only pass that opens a live event page on the day it matters. That makes
    this the one table an agent's answer reaches directly (docs/commands.md).
    """

    __tablename__ = "event_streams"
    __table_args__ = (
        # One row per broadcast. The check re-runs all day - the 07:00 sweep and
        # every `live-due` tick after it - and each run must correct the row for
        # a broadcast it has already seen rather than add another, which is what
        # keys this on the URL. `streams.upsert` is keyed on this.
        Index(
            "uq_event_streams_event_url",
            "event_id",
            "url",
            unique=True,
            postgresql_where=text("url IS NOT NULL"),
        ),
        # And one placeholder per day: the row a `scheduled` check writes when it
        # knows the hour and not yet the link. Without this the same answer on
        # two ticks would leave two timed rows with nowhere to watch.
        Index(
            "uq_event_streams_event_day_pending",
            "event_id",
            "day_number",
            unique=True,
            postgresql_where=text("url IS NULL"),
        ),
        # How the day-of post and the export find a row: by event and date, not
        # by counting days. Everything upstream of here works in dates.
        Index("ix_event_streams_event_day_date", "event_id", "stream_day"),
        CheckConstraint("day_number >= 1", name="ck_event_streams_day_number"),
        # A row exists to say something. A check that found neither a URL nor a
        # time has nothing to record, and an empty row would be indistinguishable
        # from one whose stream was taken down.
        CheckConstraint(
            "url IS NOT NULL OR starts_at IS NOT NULL",
            name="ck_event_streams_says_something",
        ),
        _check_in(
            "review_state", STREAM_REVIEW_STATES, name="ck_event_streams_review_state"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    event_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("events.id"), nullable=False
    )
    #: Which day of the competition, 1-based: day 1 is `events.start_date`. Not
    #: what the row is keyed on any more - the URL is - but still what the
    #: channel calls it: broadcasts are titled "Day 2", not by date, and it is
    #: how the post groups the parts of one day onto one line.
    day_number: Mapped[int] = mapped_column(Integer, nullable=False)
    #: That same day as a calendar date, `start_date + (day_number - 1)`. Stored
    #: rather than derived because every query that reaches this table arrives
    #: holding a date: the export asks about today, the post asks about the day
    #: it is rendering. Kept in step by `streams.upsert`, which takes the event.
    stream_day: Mapped[dt.date] = mapped_column(Date, nullable=False)

    #: This broadcast. Only ever a URL the check loaded and called an
    #: `event_stream`: a channel URL is where a stream will appear, which is a
    #: different claim and does not belong in the column a post links to.
    #:
    #: Nullable, because a `scheduled` check knows the hour before it knows the
    #: link - see the CHECK above, which is what stops both being null. Such a
    #: row is the day's placeholder and `streams.upsert` fills it in rather than
    #: adding a second row when the link finally turns up.
    url: Mapped[str | None] = mapped_column(Text)
    #: When this broadcast starts, in UTC. Already converted: the check
    #: emits RFC 3339 with an offset and reports no time at all when it would
    #: have had to guess a zone, so unlike `stream_watches.deadline_at` there is
    #: no arithmetic to do here.
    starts_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: When YouTube says this broadcast actually began and ended
    #: (`youtube_api.py`). `started_at` is what files the row under a day: once
    #: set, no title and no check moves it (`streams.upsert`). Null until the
    #: API has been asked after the broadcast started, and on every row of a
    #: host with no API key.
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: When the API last said this broadcast was on air. LIVE NOW is printed
    #: only off a recent one (`render.is_live`), so a read that stops arriving
    #: takes the claim down by itself. Cleared for a broadcast still "live" with
    #: nobody watching (`streams.empty_broadcasts`).
    live_seen_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    #: The broadcast's own title, verbatim - what the platform calls it, in
    #: whatever language the organiser wrote it. It is the link's text in the
    #: day-of post. Null when the check found the link but no title for it.
    title: Mapped[str | None] = mapped_column(Text)
    #: `title` in English, or null when `title` already is English - the same
    #: rule as `events.name_en`. Printed in brackets after the link.
    title_en: Mapped[str | None] = mapped_column(Text)

    #: Whether a person has checked this link (`STREAM_REVIEW_STATES`). Set to
    #: `pending` by `streams.upsert` when a link first lands, and moved only by
    #: the `ops` service's buttons or `wsnotifier stream-review`.
    review_state: Mapped[str] = mapped_column(
        Text, nullable=False, default="pending", server_default=text("'pending'")
    )
    #: When `review_state` last changed by hand - a Verify, a Decline or an Undo.
    #: `wsnotifier stream-reviews` refreshes the posts of rows changed lately.
    reviewed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    #: When a later check corrected this row. Null means the first answer of the
    #: day was the last one, which is the common case.
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<EventStream day {self.day_number} {self.url} event={self.event_id}>"


class StreamWatch(Base):
    """One event's outstanding livestream question, for one day.

    The day-of check answers "is this being streamed" once, in the morning, and
    for a great many events the honest answer at 07:00 is "not yet" - a platform
    whose `stream_lead_time` reads *only once the stream is live* has told you
    that much. This table is what remembers to ask again.

    A watch is opened by the tick when a day begins at the venue with no stream
    link, or by the morning sweep for an event it could not resolve, and closed either by a later check finding a stream or by the day's deadline
    passing. `wsnotifier live-due` is the only thing that moves one.

    Deliberately not a column on `events`: this is scheduling state about one
    day, not a fact about the competition, and the events table is the catalogue.
    A three-day championship earns three watches and keeps one row.
    """

    __tablename__ = "stream_watches"
    __table_args__ = (
        _check_in("state", WATCH_STATES, name="ck_stream_watches_state"),
        # One watch per event per day, the same bargain
        # `uq_telegram_posts_event_day` strikes for posts: the morning sweep and
        # a re-run of it on the same day must produce one watch, not two, so a
        # cron tick that fires twice costs nothing.
        #
        # Unconditional, unlike the post indexes - a closed watch still occupies
        # its day. Reopening one would be re-asking a question the deadline
        # already answered.
        Index("uq_stream_watches_event_day", "event_id", "watch_day", unique=True),
        # The ticker's query: pending watches that have come due. Most ticks
        # match nothing, and that is the case worth making cheap.
        Index("ix_stream_watches_due", "state", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    event_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("events.id"), nullable=False
    )
    #: The day this watch is *about* - today for the morning sweep - not the day
    #: it was created. Same distinction `telegram_posts.post_day` draws, and it
    #: is what the unique index above is keyed on.
    watch_day: Mapped[dt.date] = mapped_column(Date, nullable=False)

    state: Mapped[str] = mapped_column(
        _enum(*WATCH_STATES, name="watch_state"), nullable=False
    )

    #: When the next check should look again. UTC, like every other timestamp
    #: here.
    next_attempt_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    #: The hour the day gives up, **already converted to UTC when the watch was
    #: opened**. That conversion is the only timezone arithmetic in the pipeline,
    #: and doing it once here is what keeps the ticker to a timestamp comparison
    #: rather than a zone lookup per row - including for the events whose zone is
    #: unknown, which deadline in UTC and must not look different later.
    deadline_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    #: How many checks this watch has cost. Not used to decide anything - the
    #: deadline does that - but a watch on its sixth attempt is how an operator
    #: notices a platform that is never going to answer.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    #: The `stream_status` of the last check to look. Null until one has.
    last_status: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    #: When this watch stopped being `pending`, whichever way it ended.
    closed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<StreamWatch {self.watch_day} {self.state} event={self.event_id}>"


class StreamTimecode(Base):
    """One segment of one broadcast: an offset into the video, and what is on.

    A wakesurf broadcast is nine to twelve hours long and arrives with no
    chapters, so a reader who wants the women's skim final has to scrub. The
    commentary says where the divisions change; `transcript.py` fetches it and
    the `wakesurf-timecodes` skill reads it. These are the rows that come out.

    **Its own table for the reason `EventStream` is one.** This is a fact about
    a single broadcast - the same division starts at a different offset in each
    day's video, and a day that went out as four parts as the feed dropped has
    four different zeroes - so it hangs off the broadcast and not off the event.

    **Most broadcasts will never have a row here.** Two of the three streams
    this was built against carry no caption track at all, and YouTube never
    revisits that. An absent set of timecodes is the ordinary case and means
    nothing was readable, not that nothing happened.
    """

    __tablename__ = "stream_timecodes"
    __table_args__ = (
        _check_in("kind", TIMECODE_KINDS, name="ck_stream_timecodes_kind"),
        # One segment per offset per broadcast. Re-running the skill on the same
        # transcript must correct the set rather than double it, and an offset
        # is what identifies a segment: the label is the thing being revised.
        Index(
            "uq_stream_timecodes_stream_offset",
            "stream_id",
            "offset_seconds",
            unique=True,
        ),
        CheckConstraint("offset_seconds >= 0", name="ck_stream_timecodes_offset"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    #: The broadcast this is an offset into. Cascades: timecodes are derived
    #: from one video and mean nothing once the row for it is gone.
    stream_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("event_streams.id", ondelete="CASCADE"),
        nullable=False,
    )

    #: Seconds from the start of *this* video, which is what a `&t=` needs and
    #: is why no wall-clock time is stored: the reader's question is "where do I
    #: drag the bar to", and a broadcast that began late would answer it wrong.
    offset_seconds: Mapped[int] = mapped_column(Integer, nullable=False)

    #: What is on, in the words a reader would recognise - `Women's Surf Final`.
    #: Not normalised against anything: divisions are named differently by every
    #: sanctioning body, and a label invented to fit a scheme would match
    #: neither the broadcast nor the start list.
    label: Mapped[str] = mapped_column(Text, nullable=False)

    kind: Mapped[str] = mapped_column(
        _enum(*TIMECODE_KINDS, name="timecode_kind"), nullable=False
    )

    #: The rider, when this segment is one run and the name could be matched
    #: against the start list. **Never the transcript's spelling**: auto-captions
    #: mangle proper nouns, and half the field is non-anglophone, so a name that
    #: `iwwfea.entrants` did not confirm is left null rather than guessed.
    rider: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<StreamTimecode {self.offset_seconds}s {self.label!r} stream={self.stream_id}>"


class Location(Base):
    """A place competitions are held, and a club riders enter from.

    One table because a club is a place. `name` (the club) is optional - most
    venues are a lake - and `country` is not, so every event can point at one.
    Written by matching only (wsnotifier/locations.py).
    """

    __tablename__ = "locations"
    __table_args__ = (
        # What "the same place" means. `locations.find_or_create` filters on
        # these same expressions.
        Index(
            "uq_locations_place",
            func.lower(func.btrim(text("country"))),
            func.lower(func.coalesce(func.btrim(text("city")), "")),
            func.lower(func.coalesce(func.btrim(text("venue")), "")),
            func.lower(func.coalesce(func.btrim(text("name")), "")),
            unique=True,
        ),
    )

    #: Client-side default as well as the server's, so a row added inside a
    #: flush already has the id an event is about to point at.
    id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    #: The club, when the place is one. Null for a lake, a river, a resort.
    name: Mapped[str | None] = mapped_column(Text)
    #: The exact location, as the event gave it: `Lago d'Orta - Gozzano`.
    venue: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(Text)
    #: English name, as `events.country` stores it.
    country: Mapped[str] = mapped_column(Text, nullable=False)
    #: ISO 3166-1 alpha-2 (`countries.iso2`). What a rider's IOC code is
    #: compared on; null when the name did not resolve.
    country_code: Mapped[str | None] = mapped_column(Text)
    #: Other spellings of this place's club, venue or city: `BreakWater`,
    #: `Kiev`. Matched like the columns (wsnotifier/locations.py).
    aliases: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        server_default=text("'{}'::text[]"),
        default=list,
    )

    first_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    first_seen_report_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("reports.id")
    )
    #: When something last matched this row: an ingest linking an event to it,
    #: or a start-list team resolving to it.
    last_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Location {self.name or self.venue!r} {self.city} {self.country}>"


class Sportsman(Base):
    """One rider from an IWWF start list or podium (wsnotifier/athletes.py).

    Identity is name, IOC code and birth year: two riders of one name and
    country are namesakes when born in different years (Solovev Andrei, IWF,
    1985 and 2014, at the 2026 Worlds). A podium line carries no year, so
    `athletes` ties a medal to one of them by bib or refuses to guess. The code
    or year is NULL when no source printed one; the identity index treats NULL
    as a value, so one name holds one such row.
    """

    __tablename__ = "sportsmen"
    __table_args__ = (
        Index(
            "uq_sportsmen_identity",
            func.lower(func.btrim(text("name"))),
            text("country"),
            text("birth_year"),
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    #: As the jury typed it, surname first: `Edwards Anthony`.
    name: Mapped[str] = mapped_column(Text, nullable=False)
    #: The IOC code off the flag's `alt` - `GBR` - like the podium JSON. None
    #: when no source printed one.
    country: Mapped[str | None] = mapped_column(Text)
    birth_year: Mapped[int | None] = mapped_column(SmallInteger)
    #: `M` or `F`, the last token of the start-list category (`Ope F`).
    gender: Mapped[str | None] = mapped_column(Text)
    #: The located club from the rider's latest start list. Left alone when a
    #: later team does not resolve, so a known club is never unlearned.
    club_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("locations.id", ondelete="SET NULL"), index=True
    )
    #: Every club or team the rider has entered under, as printed, located or
    #: not. Only ever appended to: a rider can represent several.
    teams: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        server_default=text("'{}'::text[]"),
        default=list,
    )
    #: Other spellings of `name` in the same `country`, found by
    #: `athletes._find`: merged duplicates, hand-added transliterations.
    aliases: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        server_default=text("'{}'::text[]"),
        default=list,
    )

    first_seen_event_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("events.id", ondelete="SET NULL")
    )
    last_seen_event_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("events.id", ondelete="SET NULL")
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: When the rider last appeared on a recorded start list or podium.
    last_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Sportsman {self.name!r} {self.country}>"


class Medal(Base):
    """One podium placing in any scored final, age groups included.

    Rewritten whole per event by `athletes.record_results`.
    """

    __tablename__ = "medals"
    __table_args__ = (
        CheckConstraint("rank BETWEEN 1 AND 3", name="ck_medals_rank"),
        # Not keyed on rank: a tie puts two riders on one step.
        Index(
            "uq_medals_event_division_sportsman",
            "event_id",
            "division",
            "sportsman_id",
            unique=True,
        ),
        Index("ix_medals_sportsman", "sportsman_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("events.id", ondelete="CASCADE"), nullable=False
    )
    sportsman_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("sportsmen.id"), nullable=False
    )
    #: The final's name without ` Final`: `Open Men Wake Surf`.
    division: Mapped[str] = mapped_column(Text, nullable=False)
    rank: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    #: The IOC code off this podium's placing: the flag the rider competed
    #: under here, which a merged rider's `sportsmen.country` may not match.
    #: None when the results page printed no flag.
    country: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Medal {self.rank} {self.division!r} sportsman={self.sportsman_id}>"


NOT_DUPLICATE_KINDS = ("sportsman", "location", "event")


class NotDuplicate(Base):
    """Two rows the dedupe skill judged different, so it is not asked again.

    Ids as text, ordered `left_id < right_id` (wsnotifier/dedupe.py).
    """

    __tablename__ = "not_duplicates"
    __table_args__ = (
        _check_in("kind", NOT_DUPLICATE_KINDS, name="ck_not_duplicates_kind"),
        Index("uq_not_duplicates_pair", "kind", "left_id", "right_id", unique=True),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    left_id: Mapped[str] = mapped_column(Text, nullable=False)
    right_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<NotDuplicate {self.kind} {self.left_id} {self.right_id}>"


@event.listens_for(Session, "before_flush")
def _locate_new_events(session: Session, flush_context, instances) -> None:
    """Place every event being inserted, whoever added it: the column is NOT NULL."""
    if any(isinstance(obj, Event) for obj in session.new):
        from wsnotifier import locations

        locations.assign_new_events(session)
