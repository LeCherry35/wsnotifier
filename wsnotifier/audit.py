"""`wsnotifier wsdb-audit`: one rider's bio through the wsdb MCP server, and a
check of what it read (docs/commands.md, wsdb-audit).

The agent (`wsdb_audit` on agent-no-web, wsnotifier/agents/wsdb_audit/) reads
wsdb exactly as any MCP client does, so what it finds wrong is what a reader of
wsdb would be misled by. This module is the app's half: it picks the rider, so
the choice is random rather than whatever a model finds first, and it checks
the ids in the answer against the database, so an id the agent made up is
reported as such instead of passing for a finding.
"""

from __future__ import annotations

import random
import uuid
from typing import Any

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from wsnotifier.models import (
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

#: The tables wsdb serves, by the names its tools and the schema use. Not
#: `mcp_tools.SPECS`: that module needs pydantic, which only the `mcp` extra
#: installs, and this runs in `app`. A test keeps the two in step.
TABLES: dict[str, type[Base]] = {
    "events": Event,
    "resources": Resource,
    "reports": Report,
    "telegram_posts": TelegramPost,
    "stream_watches": StreamWatch,
    "event_streams": EventStream,
    "locations": Location,
    "sportsmen": Sportsman,
    "medals": Medal,
    "not_duplicates": NotDuplicate,
}

#: BIGINT's range. A larger id would make Postgres raise, not answer "no row".
_MAX_ID = 2**63 - 1


def audited_ids(session: Session) -> set[int]:
    """Every rider an earlier audit already wrote about."""
    rows = session.scalars(
        select(Report.audit).where(Report.kind == "audit", Report.audit.is_not(None))
    )
    found = set()
    for audit in rows:
        value = audit.get("sportsman_id") if isinstance(audit, dict) else None
        if isinstance(value, int):
            found.add(value)
    return found


def pick_sportsman(session: Session, rng: random.Random | None = None) -> int | None:
    """A random rider no audit has covered yet; any rider once all have been. None on an empty table."""
    ids = sorted(session.scalars(select(Sportsman.id)))
    if not ids:
        return None
    fresh = sorted(set(ids) - audited_ids(session))
    return (rng or random.Random()).choice(fresh or ids)


def _pk_value(table: str, raw: Any) -> Any:
    """`raw` as the table's primary key takes it, or None when it cannot be one."""
    python_type = inspect(TABLES[table]).primary_key[0].type.python_type
    try:
        if python_type is int:
            value = int(str(raw).strip())
            return value if 1 <= value <= _MAX_ID else None
        if python_type is uuid.UUID:
            return uuid.UUID(str(raw).strip())
    except ValueError:
        return None
    return str(raw).strip()


def _exists(session: Session, table: str, raw: Any) -> bool:
    value = _pk_value(table, raw)
    return value is not None and session.get(TABLES[table], value) is not None


def unverified(session: Session, answer: dict[str, Any], subject_id: int) -> list[str]:
    """What in `answer` the database does not bear out, one readable line each.

    `similar` must be a stored rider other than the subject. Each issue's
    `row_ids` must be rows of its `table` - except for `missing`, whose whole
    point may be an id with no row behind it.
    """
    problems = []
    similar = answer.get("similar")
    if similar is not None:
        sid = similar.get("sportsman_id")
        if sid == subject_id:
            problems.append(f"the most similar rider is the rider themself (#{sid})")
        elif not _exists(session, "sportsmen", sid):
            problems.append(f"the most similar rider #{sid} ({similar.get('name')}) is not in sportsmen")
    for issue in answer.get("issues", []):
        if issue.get("kind") == "missing":
            continue
        table = issue.get("table")
        for raw in issue.get("row_ids", []):
            if table in TABLES and not _exists(session, table, raw):
                problems.append(f"an issue names {table} #{raw}, which is not stored")
    return problems


def subject(session: Session, sportsman_id: int) -> dict[str, Any] | None:
    """The picked rider as the alert names them."""
    row = session.get(Sportsman, sportsman_id)
    if row is None:
        return None
    return {"id": row.id, "name": row.name, "country": row.country}
