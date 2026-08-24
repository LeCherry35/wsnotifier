"""Declarative models: the three tables this pipeline owns."""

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
    Text,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Enums are VARCHAR + CHECK (native_enum=False), never a PG native enum:
# `level` and `date_confidence` will change, and native enums are painful to
# alter through Alembic.
LEVELS = ("local", "national", "continental", "world", "pro_tour")
DATE_CONFIDENCES = ("confirmed", "announced", "tentative")
#: `livestream` is history: the standalone stream notice was folded into the
#: day-of post, which says the same thing without a second message. Kept in
#: the tuple because rows written before that still carry it.
POST_KINDS = ("text", "event", "livestream", "digest", "weekly", "daily", "monthly")
POST_STATUSES = ("sending", "sent", "failed", "superseded")
RUN_STATUSES = (
    "running",
    "ok",
    "failed_agent",
    "failed_validation",
    "failed_ingest",
    "locked_out",
)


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
    __table_args__ = (_check_in("status", RUN_STATUSES, name="ck_reports_status"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    started_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        _enum(*RUN_STATUSES, name="run_status"), nullable=False
    )

    lookahead_days: Mapped[int | None] = mapped_column(Integer)
    known_exported: Mapped[int | None] = mapped_column(Integer)
    new_count: Mapped[int | None] = mapped_column(Integer)
    # Recorded here and nowhere else: the only trace that the
    # compare-against-known pass ran at all.
    changed_count: Mapped[int | None] = mapped_column(Integer)
    verified_count: Mapped[int | None] = mapped_column(Integer)

    agent_exit_code: Mapped[int | None] = mapped_column(Integer)
    agent_duration_seconds: Mapped[decimal.Decimal | None] = mapped_column(Numeric(10, 3))
    agent_cost_usd: Mapped[decimal.Decimal | None] = mapped_column(Numeric(12, 6))

    error: Mapped[str | None] = mapped_column(Text)
    # The agent's own report. Storing these is what replaces the Telegram DM
    # until the notifier half exists: the operator reads them with a query.
    comment: Mapped[str | None] = mapped_column(Text)
    suggested_sources: Mapped[list | None] = mapped_column(JSONB)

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
    categories: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    livestream_url: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    wakesurf_only: Mapped[bool] = mapped_column(Boolean, nullable=False)

    # --- pipeline-owned ---------------------------------------------------
    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    first_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    first_seen_report_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("reports.id"), nullable=False
    )

    #: Skill-facing fields, in schema order. Export and ingest both walk this.
    SCHEMA_FIELDS = (
        "name",
        "name_en",
        "level",
        "start_date",
        "end_date",
        "date_confidence",
        "country",
        "city",
        "venue",
        "organizer",
        "sanctioning_body",
        "registration_deadline",
        "registration_url",
        "categories",
        "source_url",
        "livestream_url",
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
                "event_id IS NOT NULL AND post_day IS NULL "
                "AND status NOT IN ('failed', 'superseded')"
            ),
        ),
        # 2. One post per event per kind per day. A championship runs for three
        #    days and earns a post on each of them, so the day is part of the
        #    key - but a second pass on the same day must still send nothing.
        Index(
            "uq_telegram_posts_event_day",
            "chat_id",
            "event_id",
            "kind",
            "post_day",
            unique=True,
            postgresql_where=text(
                "event_id IS NOT NULL AND post_day IS NOT NULL "
                "AND status NOT IN ('failed', 'superseded')"
            ),
        ),
        # 3. One roundup per period. The Monday post belongs to no single event,
        #    so it is keyed on the week it covers instead: a cron that fires
        #    twice on a Monday, or a retry after a failure, sends once. The
        #    monthly roundup (`kind='monthly'`, post_day the 1st) is the same
        #    bargain a month at a time, which is what makes the 1st-of-the-month
        #    cron safe to fire twice.
        #
        #    The rolling `digest` deliberately sits outside this by leaving
        #    `post_day` null - "what is coming up in the next 30 days" is a
        #    different post every day it is asked for, so it is repeatable. That
        #    is the whole difference between `post-digest --days` and
        #    `post-digest --month`.
        Index(
            "uq_telegram_posts_period",
            "chat_id",
            "kind",
            "post_day",
            unique=True,
            postgresql_where=text(
                "event_id IS NULL AND post_day IS NOT NULL "
                "AND status NOT IN ('failed', 'superseded')"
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
    message_id: Mapped[int | None] = mapped_column(BigInteger)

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

    #: When this message was pinned, and null once it is not. The record of what
    #: the bot itself pinned, which is what lets a new digest unpin the previous
    #: one without ever touching a message somebody pinned by hand.
    pinned_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    #: The day this post is *about*, not the day it was sent: today for a day-of
    #: post, the week's Monday for a weekly roundup, null for everything else.
    #: It is what the two dated unique indexes above are keyed on.
    post_day: Mapped[dt.date | None] = mapped_column(Date)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<TelegramPost id={self.id} {self.kind} {self.status} msg={self.message_id}>"
