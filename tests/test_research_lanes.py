from __future__ import annotations

from wsnotifier import research_lanes

REGISTRY = [
    {"name": "Low calendar", "trust": "low", "fetch": "web", "country": "Italy", "scope": "national"},
    {"name": "IWWF EMS", "trust": "high", "fetch": "prefetch", "scope": "international"},
    {"name": "Blocked feed", "trust": "medium", "fetch": "rss", "access": "blocked", "country": "Japan"},
    {"name": "WWA", "trust": "high", "fetch": "ics", "lane": "source-04-wwa", "scope": "international"},
    {"name": "Odd", "trust": None, "fetch": "web"},
]


def test_one_lane_per_readable_entry_by_trust_then_search():
    lanes = research_lanes.plan(REGISTRY)
    assert [lane.key for lane in lanes] == [
        "source-04-wwa",
        "source-03-blocked-feed",
        "source-01-low-calendar",
        "source-05-odd",
        "search",
    ]


def test_a_lane_carries_its_entry_whole():
    first = research_lanes.plan(REGISTRY)[0]
    assert first.trust == "high"
    assert first.assignment is REGISTRY[3]


def test_search_looks_where_the_registry_does():
    search = research_lanes.plan(REGISTRY)[-1]
    assert search.trust is None
    assert search.assignment == {
        "search": True,
        "regions": ["Italy", "national", "international", "Japan"],
    }


def test_an_empty_registry_is_one_worldwide_search():
    assert [(lane.key, lane.assignment) for lane in research_lanes.plan([])] == [
        ("search", {"search": True, "regions": ["worldwide"]})
    ]


def test_seeds_go_to_the_search_lane_only():
    lanes = research_lanes.plan(REGISTRY, ["https://jwsa.example/final"])
    assert lanes[-1].assignment["seeds"] == ["https://jwsa.example/final"]
    assert all("seeds" not in lane.assignment for lane in lanes[:-1])
