"""The four event fields a calendar parser cannot read: one small model call.

The prefetched calendars, IWWF's EMS (`wsnotifier/iwwf.py:parse_detail`) and
thecwsa.org (`wsnotifier/cwsa.py`), state everything else as a label and a
value. These four they state only as prose:

- `name_en` - a translation of the event's name, which the page does not carry;
- `city` - out of a free-text `Area` that is sometimes a town ("Kyiv") and
  sometimes a street address with a postcode in it;
- `timezone` - placing that city in its IANA zone;
- `towboats` - a maker and model out of whatever was typed
  ("G-23 Super Air Nautique 2018" is "Nautique G23").

All four go out in one batched `prefetch_enrich` job on agent-no-web, with no
tools (docs/workers.md), and come back as one JSON object keyed by each item's
`key`. The brief is `wsnotifier/agents/prefetch_enrich/prompt.md`. The callers
(`iwwf_research`, `cwsa_research`) decide which events need asking at all, and
most weeks that is none: a stored event whose inputs have not moved keeps what
it has.

A failed call is never fatal. It returns None, and the caller stores nothing
for these fields rather than a guess.
"""

from __future__ import annotations

import zoneinfo
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from wsnotifier import agent, workers
from wsnotifier.config import Config

#: Seconds. Eight events in, a few hundred tokens out.
TIMEOUT_SECONDS = 180


def _clean_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _clean_zone(value: Any) -> str | None:
    """An IANA Area/Location name, or None.

    The tz database also answers to legacy abbreviations - `CET`, `EST` - which
    the schema forbids because they are ambiguous across the year, so a name
    with no slash is refused unless it is `UTC`.
    """
    zone = _clean_text(value)
    if zone is None or ("/" not in zone and zone != "UTC"):
        return None
    return zone if zone in zoneinfo.available_timezones() else None


def entries(payload: Any, keys: list[str]) -> dict[str, dict[str, Any]] | None:
    """The worker's answer as {key: fields}, or None if it is not usable at all.

    Lenient per entry and strict about shape: a key the model left out, or a
    field of the wrong type, becomes null for that field. A zone the tz
    database does not know is dropped here rather than stored and rejected
    later.
    """
    if not isinstance(payload, dict):
        return None

    answer: dict[str, dict[str, Any]] = {}
    for key in keys:
        entry = payload.get(key)
        if not isinstance(entry, dict):
            continue
        boats = entry.get("towboats")
        answer[key] = {
            "name_en": _clean_text(entry.get("name_en")),
            "city": _clean_text(entry.get("city")),
            "timezone": _clean_zone(entry.get("timezone")),
            "towboats": (
                [b for b in (_clean_text(x) for x in boats) if b]
                if isinstance(boats, list)
                else None
            ),
        }
    return answer


@dataclass(frozen=True, slots=True)
class Enrichment:
    #: {key: fields}, or None when the call failed or its answer was unusable.
    answer: dict[str, dict[str, Any]] | None
    #: What the call cost, when one was made and reported it.
    cost_usd: Decimal | None = None
    called: bool = False
    #: Why the call failed, when it did - for the alert. The step is optional
    #: and research carries on without it, which is why it needs saying.
    failure: agent.AgentFailure | None = None


def enrich(
    cfg: Config, items: list[dict[str, Any]], log_path: Path | None = None
) -> Enrichment:
    """Ask once for every item.

    Each item carries `key`, `name`, `country`, `location`, `area` and
    `towboat`.
    """
    if not items:
        return Enrichment(answer={})
    keys = [item["key"] for item in items]
    payload, result = workers.run_job(
        cfg,
        "prefetch_enrich",
        items,
        model=cfg.iwwf_model,
        timeout=TIMEOUT_SECONDS,
        log_path=log_path,
    )
    answer = entries(payload, keys) if result.ok else None
    failure = result.failure
    if failure is None and answer is None:
        failure = agent.AgentFailure(
            kind="invalid_output",
            summary=(
                "invalid_output: the enrichment answer did not parse. "
                + agent.FAILURE_HINTS["invalid_output"]
            ),
            detail=f"log {log_path}\n{(result.result_text or '')[:1500]}",
        )
    return Enrichment(
        answer=answer, cost_usd=result.cost_usd, called=True, failure=failure
    )
