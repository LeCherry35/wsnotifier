"""`research_merge.assemble`: the merge's judgement and the lanes' findings into the contract."""

from __future__ import annotations

import json

import pytest

from wsnotifier import research_merge
from wsnotifier.config import SCHEMA_PATH
from wsnotifier.models import Event
from wsnotifier.research_merge import AssembleError, assemble
from wsnotifier.validate import validate_payload

STORED_ID = "4c2bd470-6dc4-4f31-b847-93f5a318d7da"

REGISTRY = [
    {"name": "Low calendar", "url": "https://low.example/cal", "trust": "low", "fetch": "web"},
    {"name": "IWWF EMS", "url": "https://ems.iwwf.sport", "trust": "high", "fetch": "prefetch"},
    {"name": "High calendar", "url": "https://high.example/cal", "trust": "high", "fetch": "web"},
]
LOW, HIGH = "source-01-low-calendar", "source-03-high-calendar"


def _event(**overrides) -> dict:
    record = {name: None for name in Event.SCHEMA_FIELDS}
    record |= {
        "name": "Lake Cup",
        "level": "local",
        "start_date": "2026-11-01",
        "date_confidence": "announced",
        "country": "Italy",
        "city": "Como",
        "categories": [],
        "towboats": [],
        "source_url": "https://high.example/lake-cup",
        "wakesurf_only": True,
    }
    return record | overrides


def _lane(*candidates, suggested=()) -> dict:
    return {
        "source": {"name": "x", "url": None, "status": "ok"},
        "candidates": list(candidates),
        "report": {"comment": "", "suggested_sources": list(suggested)},
    }


def _known(**overrides) -> dict:
    return {"id": STORED_ID, **_event(**overrides)}


def _judge(*groups, comment="All lanes worked.") -> dict:
    return {"groups": list(groups), "comment": comment}


def test_a_new_event_is_the_most_authoritative_member_with_nulls_filled():
    findings = {
        "search": _lane(_event(source_url="https://search.example/x", venue="Lido", city=None)),
        LOW: _lane(_event(source_url="https://low.example/x", organizer="Club")),
        HIGH: _lane(_event(notes=None)),
    }
    payload = assemble(
        findings,
        _judge({"members": [["search", 0], [LOW, 0], [HIGH, 0]], "match": None}),
        [],
        registry=REGISTRY,
    )
    (event,) = payload["new_events"]
    assert event["source_url"] == "https://high.example/lake-cup"  # high trust wins
    assert event["organizer"] == "Club"  # filled from the next member
    assert event["venue"] == "Lido"
    assert list(event) == list(Event.SCHEMA_FIELDS)
    validate_payload(payload, SCHEMA_PATH)


def test_a_changed_field_is_kept_only_when_it_really_differs():
    findings = {HIGH: _lane(_event(start_date="2026-11-02", city="COMO ", categories=["B", "A"]))}
    known = [_known(categories=["A", "B"])]
    payload = assemble(
        findings,
        _judge(
            {
                "members": [[HIGH, 0]],
                "match": STORED_ID,
                "changed": ["start_date", "city", "categories", "organizer"],
            }
        ),
        known,
        registry=REGISTRY,
    )
    # city and categories differ only in spelling and order; organizer is null in the lane.
    assert payload["changed_events"] == [{"id": STORED_ID, "start_date": "2026-11-02"}]
    assert payload["verified_unchanged"] == []


def test_a_match_with_nothing_changed_is_verified():
    payload = assemble(
        {HIGH: _lane(_event())},
        _judge({"members": [[HIGH, 0]], "match": STORED_ID, "changed": []}),
        [_known()],
        registry=REGISTRY,
    )
    assert payload["changed_events"] == []
    assert payload["verified_unchanged"] == [STORED_ID]


def test_clears_are_explicit_nulls_and_never_of_a_required_field():
    known = [_known(registration_url="https://high.example/register", towboats=["Nautique G23"])]
    payload = assemble(
        {HIGH: _lane(_event())},
        _judge(
            {
                "members": [[HIGH, 0]],
                "match": STORED_ID,
                "clears": ["registration_url", "towboats", "country", "judges_url"],
            }
        ),
        known,
        registry=REGISTRY,
    )
    assert payload["changed_events"] == [
        {"id": STORED_ID, "registration_url": None, "towboats": []}
    ]
    assert "clear of country" in payload["report"]["comment"]
    validate_payload(payload, SCHEMA_PATH)


def test_the_judged_level_wins():
    payload = assemble(
        {HIGH: _lane(_event(level="national")), LOW: _lane(_event(level="local"))},
        _judge({"members": [[HIGH, 0], [LOW, 0]], "match": None, "level": "local"}),
        [],
        registry=REGISTRY,
    )
    assert payload["new_events"][0]["level"] == "local"


def test_a_known_event_no_group_matched_is_in_neither_list():
    payload = assemble({}, _judge(), [_known()], registry=REGISTRY)
    assert payload["changed_events"] == [] and payload["verified_unchanged"] == []


def test_the_report_names_failed_lanes_and_dropped_candidates():
    broken = _event()
    del broken["source_url"]
    payload = assemble(
        {HIGH: _lane(_event(), broken), "search": _lane(_event(name="Other"))},
        _judge({"members": [[HIGH, 0], [HIGH, 1]], "match": None}, comment="Thin week."),
        [],
        registry=REGISTRY,
        failed={LOW: "no findings file"},
    )
    comment = payload["report"]["comment"]
    assert comment.startswith("Thin week.")
    assert f"lane {LOW} failed: no findings file" in comment
    assert f"{HIGH}[1]" in comment and "dropped" in comment
    assert "1 candidate(s) in no merge group" in comment and "'Other'" in comment
    assert len(payload["new_events"]) == 1


def test_suggested_sources_are_a_union_by_url_minus_the_registry():
    a = {"name": "A", "url": "https://www.a.example/cal/", "note": "monthly"}
    findings = {
        HIGH: _lane(suggested=[a, {"name": "Known", "url": "http://low.example/cal", "note": "x"}]),
        "search": _lane(suggested=[{"name": "A again", "url": "https://a.example/cal", "note": "y"}]),
    }
    payload = assemble(findings, _judge(), [], registry=REGISTRY)
    assert payload["report"]["suggested_sources"] == [a]


@pytest.mark.parametrize(
    "groups, message",
    [
        ([{"members": [["search", 5]], "match": None}], "no such candidate"),
        (
            [
                {"members": [["search", 0]], "match": None},
                {"members": [["search", 0]], "match": None},
            ],
            "two groups",
        ),
        ([{"members": [["search", 0]], "match": "nope"}], "unknown id"),
        ([{"members": [["search", 0]], "match": None, "changed": ["colour"]}], "schema"),
    ],
)
def test_a_judgement_that_breaks_its_contract_is_refused(groups, message):
    with pytest.raises(AssembleError, match=message):
        assemble({"search": _lane(_event())}, _judge(*groups), [], registry=REGISTRY)


def test_one_id_matched_twice_keeps_the_first_group_and_notes_the_rest():
    """One model slip must not cost the week: the later group is dropped, by name."""
    findings = {"search": _lane(_event(city="Lecco"), _event(name="Lake Cup II"))}
    payload = assemble(
        findings,
        _judge(
            {"members": [["search", 0]], "match": STORED_ID, "changed": ["city"]},
            {"members": [["search", 1]], "match": STORED_ID},
        ),
        [_known()],
    )
    assert payload["changed_events"] == [{"id": STORED_ID, "city": "Lecco"}]
    assert payload["new_events"] == [] and payload["verified_unchanged"] == []
    assert "matched again" in payload["report"]["comment"]
    assert "'Lake Cup II'" in payload["report"]["comment"]


@pytest.mark.parametrize(
    "field, a, b, equal",
    [
        ("name", " Lake  Cup", "lake cup", True),
        ("source_url", "https://www.x.org/a/#top", "http://x.org/a", True),
        ("source_url", "https://x.org/a", "https://x.org/b", False),
        ("towboats", ["Nautique G23", "Axis A24"], ["axis a24", "Nautique G23"], True),
        ("organizer", None, [], True),
        ("start_date", "2026-11-01", __import__("datetime").date(2026, 11, 1), True),
    ],
)
def test_normalisation(field, a, b, equal):
    assert research_merge.same(field, a, b) is equal


def test_lane_keys_follow_the_registry():
    assert research_merge.lane_keys(REGISTRY) == [LOW, HIGH, "search"]
    assert research_merge.lane_key(7, "WWA — World Wake Association") == (
        "source-07-wwa-world-wake-association"
    )


def test_a_name_with_nothing_to_slug_keys_by_position():
    assert research_merge.lane_key(3, "一般社団法人日本ウェイクサーフィン協会") == "source-03"


def test_the_registrys_own_lane_key_wins():
    registry = [{**REGISTRY[0], "lane": "source-01-from-the-registry"}]
    assert research_merge.lane_keys(registry) == ["source-01-from-the-registry", "search"]


def test_write_output_reads_the_run_files(tmp_path):
    findings = tmp_path / "findings"
    findings.mkdir()
    (findings / "search.json").write_text(json.dumps(_lane(_event())), encoding="utf-8")
    (tmp_path / "merge.json").write_text(
        json.dumps(_judge({"members": [["search", 0]], "match": None})), encoding="utf-8"
    )
    (tmp_path / "registry.json").write_text("[]", encoding="utf-8")
    (tmp_path / "known.json").write_text("[]", encoding="utf-8")
    out = tmp_path / "research-output.json"

    payload = research_merge.write_output(
        findings_dir=findings,
        merge_path=tmp_path / "merge.json",
        known_path=tmp_path / "known.json",
        registry_path=tmp_path / "registry.json",
        output_path=out,
    )
    assert json.loads(out.read_text(encoding="utf-8")) == payload
    assert len(payload["new_events"]) == 1


def test_write_output_without_a_judgement_refuses_and_leaves_no_output(tmp_path):
    out = tmp_path / "research-output.json"
    out.write_text("{}", encoding="utf-8")
    with pytest.raises(AssembleError, match="does not exist"):
        research_merge.write_output(
            findings_dir=tmp_path / "findings",
            merge_path=tmp_path / "merge.json",
            known_path=tmp_path / "known.json",
            registry_path=tmp_path / "registry.json",
            output_path=out,
        )
    assert not out.exists()
