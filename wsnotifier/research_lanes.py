"""Which lanes a research run on the workers sends, decided in Python.

The legacy skill plans the same lanes itself, from the same registry: one per
entry the event collectors can read, then exactly one open search. The keys
are the registry's own (`lane`, from `registry.build_registry`), so
`findings/<key>.json` reads the same on either path.

Pure: no I/O. `cli._research_agent` reads the files and sends the jobs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from wsnotifier.models import TRUST_LEVELS
from wsnotifier.research_merge import LANE_FETCH, SEARCH, entry_key


@dataclass(frozen=True)
class Lane:
    #: `source-01-competitive-wake-surf-association-cwsa`, `source-03`, `search`.
    key: str
    #: The entry's trust; None for search.
    trust: str | None
    #: What the lane brief calls `assignment`: the registry entry whole, or
    #: `{"search": true, "regions": [...], "seeds": [...]}`.
    assignment: dict[str, Any]


def regions(registry: list[dict[str, Any]]) -> list[str]:
    """Where the search lane looks: the registry's countries and scopes, once each.

    `["worldwide"]` for an empty registry, which is production once both known
    calendars are prefetched.
    """
    seen: list[str] = []
    for entry in registry:
        for value in (entry.get("country"), entry.get("scope")):
            if value and value not in seen:
                seen.append(value)
    return seen or ["worldwide"]


def plan(registry: list[dict[str, Any]], seeds: Sequence[str] = ()) -> list[Lane]:
    """Every lane of one run: highest trust first, search last.

    `seeds` go to the search lane only, and only when there are some
    (wsnotifier/research_seeds.py).

    Blocked entries get a lane too, as in the legacy skill: a blocked row that
    still has one is how an operator notices the contradiction.
    """
    rank = {trust: n for n, trust in enumerate(TRUST_LEVELS)}
    sources = [
        (rank.get(entry.get("trust"), len(TRUST_LEVELS)), position, entry)
        for position, entry in enumerate(registry, start=1)
        if entry.get("fetch") in LANE_FETCH
    ]
    lanes = [
        Lane(entry_key(position, entry), entry.get("trust"), entry)
        for _, position, entry in sorted(sources, key=lambda item: item[:2])
    ]
    assignment: dict[str, Any] = {"search": True, "regions": regions(registry)}
    if seeds:
        assignment["seeds"] = list(seeds)
    search = Lane(SEARCH, None, assignment)
    return [*lanes, search]
