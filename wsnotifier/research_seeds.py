"""Where the search lane looks first: pages this pipeline already knows publish events.

Without them the lane starts blind every week. Measured on 2026-10-06, the
lane with no seeds found no candidates in any of 7 runs: the current brief,
the legacy brief, a market list, and a longer search section. Each run made
12-23 searches in up to 8 languages, and all of them missed the WWA Japan
Series Final, which JWSA posts only on its own site. With seeds, it found the
final in 4 of 4 runs, for about the same cost.

Two kinds, both from the database:

- the `source_url` of every stored event this run's prefetch does not own,
  upcoming first, then recent past editions: a series page that carried last
  round carries the next;
- the `suggested_sources` of recent research runs: calendars the lanes found
  and the registry never took in.

The legacy skill got the same effect by accident: its orchestrator had read
the known events before it wrote the search lane's prompt.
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

#: Enough to cover every series the database knows, few enough that opening
#: them all stays a minute of the lane's time.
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
        if not url or not url.startswith(("http://", "https://")):
            continue
        if is_prefetched_url(url, exclude_hosts) or url in out:
            continue
        out.append(url)
        if len(out) == limit:
            break
    return out


def select_seeds(
    session: Session, hosts: tuple[str, ...] = PREFETCH_HOSTS, *, today: dt.date | None = None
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
    return seeds([r.source_url for r in [*upcoming, *past]], suggested, exclude_hosts=hosts)


def write_seeds(session: Session, path: Path, hosts: tuple[str, ...] = PREFETCH_HOSTS) -> int:
    """Write the search lane's seeds. Atomic, as every handoff file is. Returns the count."""
    found = select_seeds(session, hosts)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(found, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return len(found)
