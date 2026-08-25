"""Join `sources.yaml` against the resources table into the file the agent reads.

The registry and the `resources` table describe the same platforms and answer
different questions. `sources.yaml` is a **worklist**: the short, hand-maintained
list of what the weekly research run must cover, in trust order, and the human
floor under the one expensive job. `resources` is a **catalogue**: everything
learned about every platform, filled by an agent (`docs/resources.md`).

A catalogue is not a worklist, and an agent-maintained input to the research run
is how "we quietly stopped looking at Japan" happens. So the registry still
decides the lanes, entry for entry, and this module only attaches what the survey
established about each one - the verified feed URL, the 403, the languages - so a
collector stops re-deriving it from prose.

Degrades to today's behaviour by construction: a registry entry with no matching
row comes through with `resource: null`, which is every entry until the survey
has run.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml
from sqlalchemy.orm import Session

from wsnotifier.models import Resource

#: The registry's own keys, passed through untouched. Keeping them verbatim is
#: what lets SKILL.md go on describing a registry entry the way it always has.
REGISTRY_FIELDS = ("name", "url", "type", "scope", "trust", "fetch", "notes")

#: What a *event* collector is given from a matched resource row. Deliberately
#: not every column: the seven `stream_*` fields are withheld, because an event
#: collector handed a platform's standing channel URL will put it in the event's
#: `livestream_url`, and a channel is not an event's stream. Getting that right
#: per event is the whole job of the livestream check (docs/livestream.md).
PROJECTED_FIELDS = (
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
    "trust",
    "notes",
)


class RegistryError(RuntimeError):
    """The registry file could not be read as a registry."""


@dataclass(frozen=True, slots=True)
class Counts:
    entries: int
    enriched: int
    #: Rows in the table that no registry entry claims. Not an error - the
    #: catalogue is meant to be wider than the worklist - but a number worth
    #: seeing, because it is the pool a future extra-lanes pass would draw on.
    unmatched_rows: int
    #: Registry URLs that matched two different rows. Left unenriched rather
    #: than guessed at.
    ambiguous: int


def match_key(url: str) -> str:
    """A URL reduced to what makes two of them the same platform entry point.

    Scheme and host lowercased, a default port dropped, one trailing slash
    trimmed. Query kept: `?ical=1` is the difference between the WWA's feed and
    its HTML calendar, and collapsing those two would attach a row about one to
    an assignment about the other.
    """
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").lower()
    if parts.port and not (
        (parts.scheme == "https" and parts.port == 443)
        or (parts.scheme == "http" and parts.port == 80)
    ):
        host = f"{host}:{parts.port}"
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), host, path, parts.query, ""))


def load_registry(path: Path) -> list[dict[str, Any]]:
    """Parse `sources.yaml` into its list of entries, or raise RegistryError."""
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RegistryError(f"{path} does not exist") from exc
    except yaml.YAMLError as exc:
        raise RegistryError(f"{path} is not valid YAML: {exc}") from exc

    if not isinstance(document, dict) or "sources" not in document:
        raise RegistryError(f"{path} has no top-level 'sources' key")
    entries = document["sources"]
    if not isinstance(entries, list) or not entries:
        raise RegistryError(f"{path} lists no sources")

    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or not str(entry.get("url", "")).strip():
            raise RegistryError(f"{path} entry {index} has no url")
    return entries


def _jsonable(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def project(resource: Resource) -> dict[str, Any]:
    """A resource row as a collector sees it: the fetch-and-filter fields."""
    record = {field: _jsonable(getattr(resource, field)) for field in PROJECTED_FIELDS}
    record["last_verified_at"] = _jsonable(resource.last_verified_at)
    return record


def _index(session: Session) -> tuple[dict[str, Resource], set[str]]:
    """Every active row, keyed by both URLs it can be recognised by.

    `feed_url` as well as `source_url`, because the registry routinely points at
    a feed the survey stored as the calendar's feed rather than as its entry
    point - the WWA's `?ical=1` is exactly that. A key that two rows claim is
    dropped from the index: an ambiguous match is worse than none.
    """
    index: dict[str, Resource] = {}
    ambiguous: set[str] = set()
    rows = [r for r in session.query(Resource).all() if r.active]
    for resource in rows:
        for url in (resource.source_url, resource.feed_url):
            if not url:
                continue
            key = match_key(url)
            if key in ambiguous:
                continue
            if key in index and index[key] is not resource:
                del index[key]
                ambiguous.add(key)
                continue
            index[key] = resource
    return index, ambiguous


def build_registry(session: Session, path: Path) -> tuple[list[dict[str, Any]], Counts]:
    """The registry, entry for entry, with each entry's resource row attached."""
    entries = load_registry(path)
    index, ambiguous = _index(session)

    records: list[dict[str, Any]] = []
    matched: set[int] = set()
    ambiguous_hits = 0
    for entry in entries:
        record = {field: entry.get(field) for field in REGISTRY_FIELDS}
        key = match_key(str(entry["url"]))
        resource = index.get(key)
        if resource is None and key in ambiguous:
            ambiguous_hits += 1
        record["resource"] = project(resource) if resource is not None else None
        if resource is not None:
            matched.add(id(resource))
        records.append(record)

    distinct_rows = {id(r) for r in index.values()}
    return records, Counts(
        entries=len(records),
        enriched=sum(1 for r in records if r["resource"] is not None),
        unmatched_rows=len(distinct_rows - matched),
        ambiguous=ambiguous_hits,
    )


def write_registry(session: Session, source_path: Path, out_path: Path) -> Counts:
    """Build it and write it atomically. Returns the counts for the run log."""
    records, counts = build_registry(session, source_path)
    payload = json.dumps(records, ensure_ascii=False, indent=2) + "\n"

    # Write-then-replace, as in export.py: the agent never sees a half-written
    # file, and a crash mid-write leaves the previous run's file intact.
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, out_path)
    return counts


def render_counts(counts: Counts, path: Path) -> str:
    message = (
        f"registry: {counts.entries} entr(y/ies) -> {path} "
        f"({counts.enriched} enriched from the resources table)"
    )
    if counts.unmatched_rows:
        message += f"; {counts.unmatched_rows} table row(s) in no registry entry"
    if counts.ambiguous:
        message += f"; {counts.ambiguous} ambiguous URL(s) left unenriched"
    return message
