"""Generic reads over the ten tables, for the MCP server.

Protocol-free on purpose: every function here takes a `Session` and returns
plain data, the same shape the rest of the package uses (export.py,
resources.py). `wsnotifier/mcp_server.py` is the only thing that knows about
MCP, which is what keeps these testable without standing up a transport.

There is no write half. Not a mode that is switched off - there is no
`create_row` to call, no column allow-list to get wrong, and nothing in this
module emits anything but a SELECT. The server layer adds two more guarantees on
top (only read tools are registered, and the connection is held read-only by
Postgres), and the deployment adds a third (`wsn_ro` holds SELECT and nothing
else) - but this file is the reason none of that has to be load-bearing.
"""

from __future__ import annotations

import datetime as dt
import decimal
import uuid
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field
from sqlalchemy import func, inspect, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from wsnotifier.agent import FAILURE_KINDS
from wsnotifier.models import (
    ACCESS_LEVELS,
    COVERAGES,
    DATE_CONFIDENCES,
    FETCH_METHODS,
    LEVELS,
    NOT_DUPLICATE_KINDS,
    ORGANIZATION_TYPES,
    POST_KINDS,
    POST_STATUSES,
    RESOURCE_TYPES,
    RUN_KINDS,
    RUN_STATUSES,
    STREAM_ACCESSES,
    STREAM_ROLES,
    TRUST_LEVELS,
    WATCH_STATES,
    Base,
    Event,
    EventStream,
    Location,
    Medal,
    NotDuplicate,
    Report,
    Resource,
    Sportsman,
    StreamWatch,
    TelegramPost,
)

#: Hard ceiling on `limit`, so a careless call cannot pull the whole events
#: table down one HTTP response.
MAX_LIMIT = 500
DEFAULT_LIMIT = 50


class QueryError(Exception):
    """A bad request, or something the database refused.

    Raised instead of letting a SQLAlchemy traceback reach the caller: an agent
    on the other end of the wire can act on "unknown filter 'levl'", and can do
    nothing at all with a stack trace through the ORM.
    """


# --- typing ----------------------------------------------------------------
# The enum columns, as the value tuples models.py already declares. These become
# Literal annotations, so the legal values land in the tool's JSON schema
# instead of being discovered by trial and error. The database CHECKs stay the
# actual enforcement; this is only what the caller gets to see.
ENUMS: dict[tuple[str, str], tuple[str, ...]] = {
    ("events", "level"): LEVELS,
    ("events", "date_confidence"): DATE_CONFIDENCES,
    ("resources", "organization_type"): ORGANIZATION_TYPES,
    ("resources", "resource_type"): RESOURCE_TYPES,
    ("resources", "fetch_method"): FETCH_METHODS,
    ("resources", "access"): ACCESS_LEVELS,
    ("resources", "trust"): TRUST_LEVELS,
    ("resources", "wakesurf_coverage"): COVERAGES,
    ("resources", "stream_role"): STREAM_ROLES,
    ("resources", "stream_access"): STREAM_ACCESSES,
    ("reports", "status"): RUN_STATUSES,
    ("reports", "kind"): RUN_KINDS,
    ("reports", "failure_kind"): FAILURE_KINDS,
    ("telegram_posts", "kind"): POST_KINDS,
    ("telegram_posts", "status"): POST_STATUSES,
    ("stream_watches", "state"): WATCH_STATES,
    ("not_duplicates", "kind"): NOT_DUPLICATE_KINDS,
}

#: Per-column prose for the tool schema, where the column name alone misleads.
#: Only the ones that have actually caused confusion - a description on every
#: column would bury these.
NOTES: dict[tuple[str, str], str] = {
    ("events", "timezone"): "IANA name, such as Europe/Zurich.",
    ("events", "end_date"): "Null on a one-day event; `start_date` is the day.",
    ("events", "resource_id"): (
        "The platform this event was found on, or null if nothing matched."
    ),
    ("resources", "source_url"): (
        "The entry point the pipeline fetches, not the homepage. Unique - this "
        "is the natural key resources round-trip on."
    ),
    ("resources", "stream_link_location"): (
        "Directions, not a URL: which page, which tab, what the link is called."
    ),
    ("resources", "active"): (
        "False is a retired platform, kept with everything that was learned "
        "about it rather than deleted."
    ),
    ("reports", "kind"): (
        "Which pipeline ran. `live` is the day-of sweep and a targeted "
        "re-check; `live_due` is one tick of the retry ladder; `iwwf` is "
        "IWWF research run on its own (inside `research` it writes onto the "
        "research row); `review` is the daily feed review (`review_passed`, "
        "`review_cause`, `review_issues`); `audit` is the twice-weekly wsdb "
        "audit (`audit`: the rider, bio, most similar rider and problems). The count "
        "columns mean different things per kind, so a query that does not "
        "filter on this is answering the wrong question."
    ),
    ("reports", "failure_kind"): (
        "Why the agent step failed, when it did: `auth` (expired or refused "
        "CLAUDE_CODE_OAUTH_TOKEN), `limit` (subscription/rate limit), "
        "`api_error`, `timeout`, `no_output`/`invalid_output` (clean exit, "
        "unusable file), and so on. `error` holds the readable detail. Null on "
        "runs that succeeded or failed outside the agent."
    ),
    ("reports", "known_exported"): (
        "What the run handed its agent: events for research and live/live_due, "
        "platforms for resource, channel posts for review."
    ),
    ("reports", "review_passed"): (
        "review runs only: whether the channel's last days read right."
    ),
    ("reports", "review_cause"): (
        "review runs only: why it failed - `duplicate` (one competition posted "
        "as two), `drift` (the channel no longer matches telegram_posts: a post "
        "deleted, added, left up or edited outside the pipeline) or `other` - "
        "null when it passed."
    ),
    ("reports", "review_issues"): (
        "review runs only: every issue found, each with its cause, the "
        "channel message ids, the event ids and a note."
    ),
    ("reports", "audit"): (
        "audit runs only: the rider picked (`sportsman_id`), the agent's `bio`, "
        "`similar` rider, `issues` and `rows_read`, and `unverified` - ids it "
        "named that are not stored. A failed run holds `sportsman_id` alone."
    ),
    ("reports", "new_count"): (
        "Research and iwwf: events discovered. Resource: platforms added. live and "
        "live_due: event_streams rows written."
    ),
    ("reports", "verified_count"): (
        "Research and resource: rows re-checked and unchanged. live and "
        "live_due: events a stream was actually found for."
    ),
    ("reports", "unmatched_count"): (
        "Research and resource: keys the agent returned matching nothing it "
        "was sent - the hallucination detector. live and live_due: watches "
        "left open, and null on a targeted re-check, which touches no watch. A "
        "livestream run cannot carry the first meaning: an invented id there "
        "fails the whole payload rather than being counted."
    ),
    ("reports", "platform_notes"): (
        "Older livestream runs only: the check's feedback on each platform's "
        "stored stream directions. Null since the check moved to lanes."
    ),
    ("events", "merged_source_urls"): (
        "Source URLs of duplicate rows `wsnotifier dedupe --events` merged into this one."
    ),
    ("stream_watches", "watch_day"): (
        "The day the watch is about, not the day it was created."
    ),
    ("stream_watches", "deadline_at"): (
        "UTC, already converted from the venue-local giving-up hour."
    ),
    ("telegram_posts", "body"): (
        "The message text. Named `body`, not `text`, to avoid shadowing "
        "sqlalchemy.text in the model."
    ),
    ("telegram_posts", "post_day"): (
        "The day the post is about - today for a day-of post, the week's Monday "
        "for a weekly roundup, null otherwise."
    ),
    ("event_streams", "url"): (
        "Null on a placeholder row: a check that knew the hour but not yet the "
        "link. Such a row carries `starts_at` instead."
    ),
    ("event_streams", "day_number"): "1-based; day 1 is the event's `start_date`.",
    ("event_streams", "started_at"): (
        "When YouTube says the broadcast actually began. Once set, it decides "
        "`day_number`; null until the Data API has been asked after the start."
    ),
    ("event_streams", "live_seen_at"): (
        "When the YouTube Data API last said this broadcast was on air. A post "
        "says LIVE NOW only while this is recent and `ended_at` is null. Cleared "
        "when the API calls it live with 0 viewers at three reads 5 minutes apart."
    ),
    ("event_streams", "title"): (
        "The broadcast's own title, verbatim as the platform shows it. The link "
        "text in the day-of post; null when the check found no title."
    ),
    ("resources", "youtube_channels_url"): (
        "Every YouTube channel a stream of this platform's events was found on, "
        "added by the livestream check."
    ),
    ("event_streams", "title_en"): (
        "`title` in English, or null when the title already is English. Printed "
        "in brackets after the link."
    ),
    ("event_streams", "review_state"): (
        "Whether a person checked this link: pending (new, still posted), "
        "verified, or declined (kept so it cannot come back, left out of posts "
        "and searches). Set by the chat's stream review buttons."
    ),
    ("event_streams", "reviewed_at"): (
        "When `review_state` last changed by hand: a Verify, a Decline or an Undo."
    ),
}


def _base_type(column: Any) -> Any:
    """The Python type behind one column, for pydantic to validate against."""
    if isinstance(column.type, ARRAY):
        # Every array in this schema is TEXT[]: categories, towboats,
        # languages, disciplines, stream_platforms, youtube_channels_url.
        return list[str]
    if isinstance(column.type, JSONB):
        return Any
    try:
        return column.type.python_type
    except NotImplementedError:  # pragma: no cover - no such column today
        return str


def annotation_for(table: str, column: Any, *, optional: bool) -> Any:
    """The annotation one column gets as a tool parameter."""
    values = ENUMS.get((table, column.name))
    inner: Any = Literal[values] if values else _base_type(column)
    if optional and inner is not Any:
        inner = inner | None
    note = NOTES.get((table, column.name))
    return Annotated[inner, Field(description=note)] if note else inner


# --- table specs -----------------------------------------------------------
@dataclass(frozen=True, slots=True)
class RangeFilter:
    """A `list` parameter that bounds a column rather than matching it."""

    param: str
    column: str
    op: str


@dataclass(frozen=True, slots=True)
class TableSpec:
    name: str
    model: type[Base]
    pk: str
    #: Columns exposed as exact-match filters on `list`, combined with AND and
    #: every one optional.
    filters: tuple[str, ...]
    #: ORDER BY, "-" for descending. The primary key is appended as a tiebreaker
    #: so `offset` paginates deterministically.
    order_by: tuple[str, ...]
    #: Columns the free-text `q` parameter searches, case-insensitively. An
    #: array column matches if any element does.
    search: tuple[str, ...] = ()
    ranges: tuple[RangeFilter, ...] = ()


SPECS: dict[str, TableSpec] = {
    "events": TableSpec(
        name="events",
        model=Event,
        pk="id",
        filters=(
            "level",
            "country",
            "city",
            "date_confidence",
            "wakesurf_only",
            "resource_id",
            "first_seen_report_id",
            "start_date",
        ),
        order_by=("start_date",),
        search=("name", "name_en", "city", "venue", "organizer"),
        ranges=(
            RangeFilter("start_from", "start_date", ">="),
            RangeFilter("start_to", "start_date", "<="),
        ),
    ),
    "resources": TableSpec(
        name="resources",
        model=Resource,
        pk="id",
        filters=(
            "organization_type",
            "resource_type",
            "scope",
            "country",
            "wakesurf_coverage",
            "fetch_method",
            "access",
            "trust",
            "stream_role",
            "stream_access",
            "active",
        ),
        order_by=("name",),
        search=("name", "organization", "source_url", "notes"),
    ),
    "reports": TableSpec(
        name="reports",
        model=Report,
        pk="id",
        filters=("status", "kind", "review_passed"),
        # Newest first: this table is a run log, and the last run is the one
        # anybody is ever asking about.
        order_by=("-started_at",),
        ranges=(RangeFilter("started_from", "started_at", ">="),),
    ),
    "telegram_posts": TableSpec(
        name="telegram_posts",
        model=TelegramPost,
        pk="id",
        filters=(
            "chat_id",
            "kind",
            "status",
            "event_id",
            "message_id",
            "post_day",
            "part",
        ),
        order_by=("-created_at",),
        search=("body",),
        ranges=(RangeFilter("created_from", "created_at", ">="),),
    ),
    "stream_watches": TableSpec(
        name="stream_watches",
        model=StreamWatch,
        pk="id",
        filters=("event_id", "watch_day", "state", "last_status"),
        order_by=("next_attempt_at",),
        ranges=(RangeFilter("due_before", "next_attempt_at", "<="),),
    ),
    "event_streams": TableSpec(
        name="event_streams",
        model=EventStream,
        pk="id",
        filters=("event_id", "day_number", "stream_day", "review_state"),
        # Newest day first, for the same reason `reports` is: this table only
        # grows, and the broadcast anybody is asking about is a recent one.
        order_by=("-stream_day",),
        search=("url",),
        ranges=(
            RangeFilter("day_from", "stream_day", ">="),
            RangeFilter("day_to", "stream_day", "<="),
        ),
    ),
    "locations": TableSpec(
        name="locations",
        model=Location,
        pk="id",
        filters=("country", "country_code", "city"),
        order_by=("country", "city", "venue"),
        search=("name", "venue", "city", "country", "aliases"),
    ),
    "sportsmen": TableSpec(
        name="sportsmen",
        model=Sportsman,
        pk="id",
        filters=("country", "club_id", "gender", "birth_year"),
        order_by=("name",),
        search=("name", "aliases"),
    ),
    "medals": TableSpec(
        name="medals",
        model=Medal,
        pk="id",
        filters=("event_id", "sportsman_id", "division", "rank", "country"),
        order_by=("event_id", "division", "rank"),
        search=("division",),
    ),
    "not_duplicates": TableSpec(
        name="not_duplicates",
        model=NotDuplicate,
        pk="id",
        filters=("kind", "left_id", "right_id"),
        order_by=("-created_at",),
    ),
}


def columns_of(spec: TableSpec) -> dict[str, Any]:
    return {column.name: column for column in inspect(spec.model).columns}


# --- serialisation ---------------------------------------------------------
def _plain(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        # JSON has no decimal. These are durations and costs at NUMERIC(12,6),
        # well inside float, and the caller wants to do arithmetic on them.
        return float(value)
    return value


def row_to_dict(spec: TableSpec, row: Any) -> dict[str, Any]:
    """Every column, JSON-ready.

    Deliberately not `export.serialize_event` or `resources.serialize_resource`:
    those are shaped to the skill handoff contract - `serialize_resource` drops
    `id` on purpose - and reusing them would drag that contract into a consumer
    it was never written for.
    """
    return {name: _plain(getattr(row, name)) for name in columns_of(spec)}


# --- reads -----------------------------------------------------------------
def _order_clauses(spec: TableSpec) -> list[Any]:
    clauses = []
    for term in (*spec.order_by, spec.pk):
        descending = term.startswith("-")
        column = getattr(spec.model, term.lstrip("-"))
        clauses.append(column.desc() if descending else column.asc())
    return clauses


def _like_pattern(q: str) -> str:
    """`q` as a LIKE pattern, with its own wildcards defanged.

    Without this a caller typing `%` matches every row and a caller searching
    for a literal underscore gets a single-character wildcard - both silently,
    and both looking like the search is broken rather than over-eager.
    """
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _searchable(column: Any) -> Any:
    """The column as text to ILIKE: an array's elements joined by newlines."""
    if isinstance(column.type, ARRAY):
        return func.array_to_string(column, "\n")
    return column


def _conditions(
    spec: TableSpec,
    filters: dict[str, Any] | None,
    ranges: dict[str, Any] | None,
    q: str | None,
) -> list[Any]:
    conditions: list[Any] = []

    for name, value in (filters or {}).items():
        if value is None:
            continue
        if name not in spec.filters:
            raise QueryError(
                f"unknown filter {name!r} for {spec.name}; "
                f"available: {', '.join(spec.filters)}"
            )
        conditions.append(getattr(spec.model, name) == value)

    rules = {rule.param: rule for rule in spec.ranges}
    for name, value in (ranges or {}).items():
        if value is None:
            continue
        rule = rules.get(name)
        if rule is None:
            raise QueryError(
                f"unknown range {name!r} for {spec.name}; "
                f"available: {', '.join(rules) or 'none'}"
            )
        column = getattr(spec.model, rule.column)
        conditions.append(column >= value if rule.op == ">=" else column <= value)

    if q:
        if not spec.search:
            raise QueryError(f"{spec.name} has no free-text search")
        pattern = _like_pattern(q)
        conditions.append(
            or_(
                *(
                    _searchable(getattr(spec.model, name)).ilike(pattern, escape="\\")
                    for name in spec.search
                )
            )
        )

    return conditions


def list_rows(
    session: Session,
    spec: TableSpec,
    *,
    filters: dict[str, Any] | None = None,
    ranges: dict[str, Any] | None = None,
    q: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    """Matching rows plus the full total.

    The total is counted separately and may exceed `limit`, which is how a
    caller knows it is looking at a page rather than at the whole answer.
    """
    if not 1 <= limit <= MAX_LIMIT:
        raise QueryError(f"limit must be between 1 and {MAX_LIMIT}, got {limit}")
    if offset < 0:
        raise QueryError(f"offset must not be negative, got {offset}")

    conditions = _conditions(spec, filters, ranges, q)
    try:
        total = session.scalar(
            select(func.count()).select_from(spec.model).where(*conditions)
        )
        rows = session.scalars(
            select(spec.model)
            .where(*conditions)
            .order_by(*_order_clauses(spec))
            .limit(limit)
            .offset(offset)
        ).all()
    except SQLAlchemyError as exc:
        raise QueryError(_reason(exc)) from exc

    return {
        "table": spec.name,
        "total": int(total or 0),
        "limit": limit,
        "offset": offset,
        "rows": [row_to_dict(spec, row) for row in rows],
    }


def get_row(session: Session, spec: TableSpec, pk: Any) -> dict[str, Any]:
    """One row, every column. A missing row is an error, not an empty result."""
    try:
        row = session.get(spec.model, pk)
    except SQLAlchemyError as exc:
        raise QueryError(_reason(exc)) from exc
    if row is None:
        raise QueryError(f"no {spec.name} row with {spec.pk} {pk!r}")
    return row_to_dict(spec, row)


def _reason(exc: SQLAlchemyError) -> str:
    """The database's own message, without the statement echo.

    SQLAlchemy appends the SQL and its parameters to `str(exc)`. That is useful
    in a traceback and is noise in a tool result - the caller wrote no SQL and
    can do nothing with it.
    """
    orig = getattr(exc, "orig", None)
    return str(orig) if orig is not None else str(exc).split("\n", 1)[0]
