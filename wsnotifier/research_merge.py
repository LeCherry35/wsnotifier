"""The research merge's judgement, assembled into `research-output.json`.

The merge model only judges: which candidates are one competition, which
stored event each is, which fields materially changed, which the source
dropped, and the lower level where lanes disagree (`merge.json`, schema
`agents/event_merge/schema.json`). Everything mechanical is here, once:

- **Winner.** Each group's record is its most authoritative member's - a
  registry lane before search, then higher trust - with a null filled from
  the next member that has a value.
- **New, changed, verified.** An unmatched group is a new event. A matched one
  is a correction of the fields named in `changed`, each kept only when it
  differs from the stored value after normalisation, plus an explicit null for
  each of `clears`. A matched group left with nothing is `verified_unchanged`.
- **Report.** The judgement's comment, one line per failed lane and per dropped
  candidate, and the lanes' `suggested_sources` deduplicated by URL, minus
  what the registry already has.

So every value comes from a lane candidate, no correction rewrites a value as
itself, a lane's null is never a clear, and no id is in both lists. Python is
the only writer of the research contract (`agents/research/schema.json`).

A judgement that names an unknown candidate or id, or one candidate twice, is
refused with `AssembleError`: it is the model's output failing its contract,
recorded as `invalid_output`. One id matched by two groups is a slip, not a
broken contract: the first group stands and the later ones are dropped, each
named on the comment.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import urllib.parse
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from wsnotifier.config import SCHEMA_PATH
from wsnotifier.models import TRUST_LEVELS, Event

MERGE_SCHEMA_PATH = Path(__file__).resolve().parent / "agents" / "event_merge" / "schema.json"

#: Registry entries that get a lane, as `research_lanes.plan` and the legacy
#: skill both plan them.
LANE_FETCH = frozenset({"web", "rss", "ics"})

SEARCH = "search"

URL_FIELDS = frozenset({"source_url", "registration_url", "participants_url", "judges_url"})
SET_FIELDS = frozenset({"categories", "towboats"})

#: Fields the schema never lets be null. A clear of one is ignored and noted.
REQUIRED_FIELDS = frozenset(
    {"name", "level", "start_date", "date_confidence", "country", "source_url", "wakesurf_only"}
)


class AssembleError(ValueError):
    """The judgement cannot be assembled: the merge broke its contract."""


# --- normalisation -------------------------------------------------------


def url_key(url: str) -> str:
    """A URL without scheme, `www.`, trailing slash or fragment, casefolded."""
    parts = urllib.parse.urlsplit(url.strip())
    host = parts.netloc.casefold().removeprefix("www.")
    query = f"?{parts.query}" if parts.query else ""
    return f"{host}{parts.path.rstrip('/')}{query}".casefold()


def _text(value: str) -> str:
    return " ".join(value.split()).casefold()


def normalise(field: str, value: Any) -> Any:
    """One value as it is compared. Two values that normalise alike are the same.

    Strings are stripped, inner whitespace collapsed and casefolded; lists are
    sets; URLs are `url_key`s; dates are ISO strings; empty is None.
    """
    if value is None or value == [] or value == "":
        return None
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, (list, tuple, set, frozenset)):
        return frozenset(_text(str(v)) for v in value)
    if isinstance(value, str):
        return url_key(value) if field in URL_FIELDS else _text(value)
    return value


def same(field: str, a: Any, b: Any) -> bool:
    return normalise(field, a) == normalise(field, b)


def _empty(value: Any) -> bool:
    return value is None or value == [] or value == ""


# --- lanes ---------------------------------------------------------------


def lane_key(position: int, name: str) -> str:
    """`source-<nn>-<slug>`: the 1-based registry position and the name.

    `source-<nn>` alone when the name has nothing to slug: the JWSA row's name
    is all Japanese.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return f"source-{position:02d}-{slug}" if slug else f"source-{position:02d}"


def entry_key(position: int, entry: dict[str, Any]) -> str:
    """A registry entry's lane key: the `lane` `registry.build_registry` wrote.

    Computed again only for a registry written before entries carried one.
    """
    return entry.get("lane") or lane_key(position, entry.get("name") or "")


def lane_keys(registry: list[dict[str, Any]]) -> list[str]:
    """Every lane a run plans: one per readable registry entry, then search."""
    keys = [
        entry_key(n, entry)
        for n, entry in enumerate(registry, start=1)
        if entry.get("fetch") in LANE_FETCH
    ]
    return [*keys, SEARCH]


def _authority(registry: list[dict[str, Any]]) -> dict[str, tuple[int, int]]:
    """Lane key -> sort key: registry lanes by trust, then position; search last."""
    ranks: dict[str, tuple[int, int]] = {SEARCH: (len(TRUST_LEVELS) + 1, 0)}
    for n, entry in enumerate(registry, start=1):
        trust = entry.get("trust")
        rank = TRUST_LEVELS.index(trust) if trust in TRUST_LEVELS else len(TRUST_LEVELS)
        ranks[entry_key(n, entry)] = (rank, n)
    return ranks


def _event_validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator(
        {"$ref": "#/$defs/event", "$defs": schema["$defs"]}, format_checker=FormatChecker()
    )


def _judgement_errors(judgement: Any) -> list[str]:
    schema = json.loads(MERGE_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    return [
        f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}"
        for e in validator.iter_errors(judgement)
    ]


# --- assembly ------------------------------------------------------------


def assemble(
    findings: dict[str, dict[str, Any]],
    judgement: dict[str, Any],
    known: list[dict[str, Any]],
    *,
    registry: list[dict[str, Any]] = (),
    failed: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The research payload from the lanes' findings and the merge's judgement.

    `findings` maps a lane key to its findings object; `failed` maps a lane
    key to why it produced none. Pure: reads and writes nothing.
    """
    errors = _judgement_errors(judgement)
    if errors:
        raise AssembleError("merge judgement fails its schema: " + "; ".join(errors[:5]))

    notes: list[str] = [f"lane {key} failed: {why}" for key, why in (failed or {}).items()]
    validator = _event_validator()
    candidates: dict[tuple[str, int], dict[str, Any]] = {}
    exists: set[tuple[str, int]] = set()
    for key, found in findings.items():
        for index, candidate in enumerate(found.get("candidates") or []):
            exists.add((key, index))
            problems = sorted(validator.iter_errors(candidate), key=lambda e: list(e.absolute_path))
            if problems:
                name = candidate.get("name") if isinstance(candidate, dict) else None
                notes.append(f"{key}[{index}] {name!r} dropped: {problems[0].message}")
                continue
            candidates[(key, index)] = candidate

    known_by_id = {str(record["id"]): record for record in known}
    ranks = _authority(list(registry))
    seen: set[tuple[str, int]] = set()
    matched: set[str] = set()
    new_events: list[dict[str, Any]] = []
    changed_events: list[dict[str, Any]] = []
    verified: list[str] = []

    for number, group in enumerate(judgement["groups"]):
        members = [(str(key), int(index)) for key, index in group["members"]]
        for member in members:
            if member not in exists:
                raise AssembleError(f"group {number} names no such candidate {list(member)}")
            if member in seen:
                raise AssembleError(f"candidate {list(member)} is in two groups")
            seen.add(member)
        match = group.get("match")
        if match is not None:
            if match not in known_by_id:
                raise AssembleError(f"group {number} matches unknown id {match!r}")
            if match in matched:
                # A slip, not a broken contract: the first group stands, and
                # this one is dropped by name rather than costing the week.
                names = ", ".join(
                    repr(candidates[m].get("name")) for m in members if m in candidates
                )
                notes.append(
                    f"{known_by_id[match].get('name')!r} matched again by group {number} "
                    f"({names}), dropped"
                )
                continue
            matched.add(match)

        valid = [m for m in members if m in candidates]
        if not valid:
            continue
        valid.sort(key=lambda m: (ranks.get(m[0], (len(TRUST_LEVELS), 0)), m[1]))
        record = dict(candidates[valid[0]])
        for field in Event.SCHEMA_FIELDS:
            if _empty(record.get(field)):
                for other in valid[1:]:
                    value = candidates[other].get(field)
                    if not _empty(value):
                        record[field] = value
                        break
        if group.get("level"):
            record["level"] = group["level"]

        if match is None:
            new_events.append({field: record.get(field) for field in Event.SCHEMA_FIELDS})
            continue

        stored = known_by_id[match]
        change: dict[str, Any] = {}
        for field in group.get("changed") or []:
            value = record.get(field)
            if not _empty(value) and not same(field, value, stored.get(field)):
                change[field] = value
        for field in group.get("clears") or []:
            if field in change or _empty(stored.get(field)):
                continue
            if field in REQUIRED_FIELDS:
                notes.append(f"clear of {field} on {stored.get('name')!r} ignored: it cannot be empty")
                continue
            change[field] = [] if field in SET_FIELDS else None
        if change:
            changed_events.append({"id": match, **change})
        else:
            verified.append(match)

    left = sorted(set(candidates) - seen)
    if left:
        names = ", ".join(f"{k}[{i}] {candidates[(k, i)].get('name')!r}" for k, i in left)
        notes.append(f"{len(left)} candidate(s) in no merge group, dropped: {names}")

    comment = "\n".join(filter(None, [judgement.get("comment", "").strip(), *notes]))
    return {
        "new_events": new_events,
        "changed_events": changed_events,
        "verified_unchanged": verified,
        "report": {
            "comment": comment,
            "suggested_sources": _suggested(findings, registry),
        },
    }


def _suggested(
    findings: dict[str, dict[str, Any]], registry: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Every lane's suggestions, once per URL, minus what the registry has."""
    have = {
        url_key(entry[field])
        for entry in registry
        for field in ("url", "source_url", "homepage_url")
        if entry.get(field)
    }
    out: list[dict[str, Any]] = []
    for found in findings.values():
        for source in (found.get("report") or {}).get("suggested_sources") or []:
            if not isinstance(source, dict) or not source.get("url"):
                continue
            key = url_key(source["url"])
            if key in have:
                continue
            have.add(key)
            out.append({k: source.get(k) for k in ("name", "url", "note")})
    return out


# --- the files -----------------------------------------------------------


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def load_findings(
    findings_dir: Path, registry: list[dict[str, Any]]
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Every lane's findings, and why each planned lane without any has none.

    Every file in the directory is read, planned or not: the merge refers to
    candidates by the file's own name.
    """
    findings: dict[str, dict[str, Any]] = {}
    failed: dict[str, str] = {
        key: "no findings file"
        for key in lane_keys(registry)
        if not (findings_dir / f"{key}.json").exists()
    }
    for path in sorted(findings_dir.glob("*.json")) if findings_dir.is_dir() else []:
        key = path.stem
        try:
            found = _read_json(path)
        except (OSError, ValueError) as exc:
            failed[key] = f"unreadable findings: {exc}"
            continue
        if not isinstance(found, dict):
            failed[key] = "findings are not an object"
            continue
        findings[key] = found
    return findings, failed


def write_output(
    *,
    findings_dir: Path,
    merge_path: Path,
    known_path: Path,
    registry_path: Path,
    output_path: Path,
) -> dict[str, Any]:
    """Assemble the run's files into `output_path`, atomically. Returns the payload.

    Raises `AssembleError` for a missing or unusable judgement.
    """
    output_path.unlink(missing_ok=True)
    try:
        judgement = _read_json(merge_path)
    except FileNotFoundError as exc:
        raise AssembleError(f"{merge_path} does not exist") from exc
    except ValueError as exc:
        raise AssembleError(f"{merge_path} is not valid JSON: {exc}") from exc
    registry = _read_json(registry_path) if registry_path.exists() else []
    known = _read_json(known_path) if known_path.exists() else []
    findings, failed = load_findings(findings_dir, registry)
    payload = assemble(findings, judgement, known, registry=registry, failed=failed)
    tmp = output_path.with_suffix(output_path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, output_path)
    return payload
