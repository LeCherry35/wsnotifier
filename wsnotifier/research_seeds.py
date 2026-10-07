"""The search lane's seeds: pages it opens before it searches.

Two kinds, both from the database, at most `WSN_SEED_LIMIT` (default 20, 0 for
none):

- the `source_url` of each stored event this run's prefetch does not own,
  upcoming first, then past ones back `LOOKBACK_DAYS`: a series page that
  carried the last round carries the next;
- the `suggested_sources` of the last `RECENT_REPORTS` research runs:
  calendars lanes found that the registry never took in.

Why (lane bench, 2026-10-06): without seeds the lane found nothing in 7 of 7
runs, whatever the brief, and missed the WWA Japan Series Final, which only
JWSA's site carries. With seeds it found it in 10 of 12; both misses had the
calendars only, without the stored events' pages. The legacy skill got the
same effect because its orchestrator read the known events before writing the
search prompt.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from collections.abc import Iterable
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier.iwwf_owned import PREFETCH_HOSTS, is_prefetched_url
from wsnotifier.models import Event, Report

#: `WSN_SEED_LIMIT`'s default: every series the database knows, few enough to
#: open in about a minute of the lane's time.
SEED_LIMIT = 20
#: Past editions this far back still point at a live series page.
LOOKBACK_DAYS = 400
#: Research runs whose `suggested_sources` count.
RECENT_REPORTS = 6


def seeds(
    event_urls: Iterable[str | None],
    suggested_urls: Iterable[str | None],
    *,
    exclude_hosts: tuple[str, ...] = PREFETCH_HOSTS,
    limit: int = SEED_LIMIT,
) -> list[str]:
    """Event pages first, then suggested calendars: once each, none owned, at most `limit`."""
    out: list[str] = []
    for url in [*event_urls, *suggested_urls]:
        if len(out) >= limit:
            break
        if not url or not url.startswith(("http://", "https://")):
            continue
        if is_prefetched_url(url, exclude_hosts) or url in out:
            continue
        out.append(url)
    return out


def select_seeds(
    session: Session,
    hosts: tuple[str, ...] = PREFETCH_HOSTS,
    *,
    limit: int = SEED_LIMIT,
    today: dt.date | None = None,
) -> list[str]:
    today = today or dt.datetime.now(dt.timezone.utc).date()
    since = today - dt.timedelta(days=LOOKBACK_DAYS)
    rows = session.execute(
        select(Event.source_url, Event.start_date).where(
            Event.source_url.is_not(None), Event.start_date >= since
        )
    ).all()
    upcoming = sorted((r for r in rows if r.start_date >= today), key=lambda r: r.start_date)
    past = sorted((r for r in rows if r.start_date < today), key=lambda r: r.start_date, reverse=True)
    reports = session.scalars(
        select(Report.suggested_sources)
        .where(Report.kind == "research", Report.suggested_sources.is_not(None))
        .order_by(Report.started_at.desc())
        .limit(RECENT_REPORTS)
    ).all()
    suggested = [
        entry.get("url")
        for sources in reports
        for entry in sources or []
        if isinstance(entry, dict) and isinstance(entry.get("url"), str)
    ]
    return seeds([r.source_url for r in [*upcoming, *past]], suggested, exclude_hosts=hosts, limit=limit)


def write_seeds(
    session: Session, path: Path, hosts: tuple[str, ...] = PREFETCH_HOSTS, limit: int = SEED_LIMIT
) -> int:
    """Write `seeds.json`. Atomic, as every handoff file is. Returns the count."""
    found = select_seeds(session, hosts, limit=limit)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(found, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return len(found)
